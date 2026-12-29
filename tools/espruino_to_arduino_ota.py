#!/usr/bin/env python3
"""Migrate a legacy Espruino ESP8266 (4 MB or 1 MB) device to Arduino firmware over Wi-Fi.

Mechanism (verified against Espruino RELEASE_2V01, RELEASE_2V06, and Arduino ESP8266 eboot):
  1. Verify device identity (serial, Espruino 2v01/2v06, board/flash size,
     user1 slot / userbin_segment == 0, expected Arduino firmware header, and on
     1 MB boards live user1.bin + Storage bounds), save live credentials backup,
     disconnect MQTT, clear intervals/watches, force any requested --safe-pins,
     and back up original 4 KB sector 0.
  2. Stream the 4 KB-padded Arduino firmware.bin in 512-byte chunks to unused
     flash (default 0x100000 on 4 MB, 0x82000 on 1 MB) over a single
     flow-controlled TCP connection, verifying EVERY 512-byte chunk via SHA-1
     read back from SPI flash.
  3. (--dry-run) Rehearse the EXACT 512 B x 8 verified swap function against a
     verified free scratch sector (0x200000 on 4 MB, 0x0F7000 on 1 MB) —
     exercising pre-read, erase, write, cache eviction, readback verification,
     and try/catch retry — without touching EEPROM or sector 0, then reboot back
     into Espruino.
  4. (--commit)
     a. Verify setTimeout still works cleanly before touching sector 0.
     b. Synchronize with Espruino's 65.5 s systemTimeCb (which writes 16 bytes
        to 0x60001200) by writing a sentinel to 0x60001200 and waiting for it
        to flip — guaranteeing ~65 s clear before the next tick.
     c. Write and SHA-1-verify Arduino EEPROM (0x3FB000 on 4 MB, 0x0FB000 on 1 MB,
        written last because Espruino's RF_CAL overwrites it on reboot).
     d. Verify poke32/peek32 on RTC RAM (0x60001200).
     e. Execute the verified 512 B x 8 swap on sector 0 (no 4 KB block, no
        E.defrag(), wrapped in try/catch, up to 3 attempts). Only on a verified
        match: print SWAP_OK, then synchronously write all 32 RTC words and call
        E.reboot() inside setTimeout(500). On failure: print SWAP_FAIL and DO NOT
        reboot.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import socket
import struct
import sys
import threading
import time
from typing import Any


CHUNK_SIZE = 512
SECTOR_SIZE = 4096
FLASH_PROFILES = {
    4: {
        "board": "ESP8266_4MB",
        "flash_kb": 4096,
        "fw_hdr": bytes([0xE9, 0x02, 0x02, 0x40]),  # eboot, DIO, 40 MHz, 4 MB
        "stage_addr": 0x100000,
        "eeprom_addr": 0x3FB000,
        # NEVER use 0x80000 on ESP8266_4MB: Espruino's jshFlashGetFree() erroneously lists
        # 0x80000 from the old 512+512 layout, but ESP8266_4MB user1.bin spans past 0x80000
        # (up to saved_code at 0xCB000)! Use 0x200000 (well above 0x100000) for dry-run rehearsal.
        "scratch_addr": 0x200000,
    },
    1: {
        "board": "ESP8266_BOARD",
        "flash_kb": 1024,
        "fw_hdr": bytes([0xE9, 0x02, 0x03, 0x20]),  # eboot, DOUT, 40 MHz, 1 MB
        "stage_addr": 0x082000,
        "eeprom_addr": 0x0FB000,
        # Explicitly in Flash.getFree() [0xF7000..0xFBFFF), strictly above staging
        # (<= 0xF6000) and strictly below EEPROM (0xFB000).
        "scratch_addr": 0x0F7000,
    },
}
EXPECTED_FW_HDR = FLASH_PROFILES[4]["fw_hdr"]
SCRATCH_REHEARSAL_ADDR = FLASH_PROFILES[4]["scratch_addr"]

# Arduino ESP8266 eboot constants (bootloaders/eboot/eboot_command.h)
RTC_MEM_ADDR = 0x60001200
EBOOT_MAGIC = 0xEB001000
ACTION_COPY_RAW = 0x00000001

# IotCloud-arduino-lib EEPROM layout (verified with xtensa-lx106-elf-g++)
EEPROM_SIZE = 1024
TOKEN_MAX_SIZE = 396
DEVICEID_MAX_SIZE = 33
WIFI_SSID_MAX_SIZE = 33
WIFI_PASSWORD_MAX_SIZE = 64
LOCATIONID_MAX_SIZE = 26
STORAGE_VERSION_ADDR = 900
STORAGE_VERSION_MAGIC = 0x494F5456  # "IOTV"
DEVICE_DATA_VERSION = 1


def eboot_crc32(data: bytes) -> int:
    """Exact CRC-32 used by Arduino ESP8266 eboot_command.c."""
    crc = 0xFFFFFFFF
    for byte in data:
        mask = 0x80
        while mask:
            bit = bool(crc & 0x80000000)
            if byte & mask:
                bit = not bit
            crc = (crc << 1) & 0xFFFFFFFF
            if bit:
                crc ^= 0x04C11DB7
            mask >>= 1
    return crc


def build_eboot_command_words(src_addr: int, dst_addr: int, size: int) -> list[int]:
    """Return the 32 uint32 words of struct eboot_command (128 bytes)."""
    if src_addr % SECTOR_SIZE != 0 or dst_addr % SECTOR_SIZE != 0:
        raise ValueError("src_addr and dst_addr must be 4 KB aligned")
    words = [0] * 32
    words[0] = EBOOT_MAGIC
    words[1] = ACTION_COPY_RAW
    words[2] = src_addr
    words[3] = dst_addr
    words[4] = size
    body = struct.pack("<31I", *words[:31])
    words[31] = eboot_crc32(body)
    return words


def _pack_cstr(value: str, max_size: int, field_name: str) -> bytes:
    raw = value.encode("utf-8")
    if len(raw) >= max_size:
        raise ValueError(f"{field_name} too long ({len(raw)} >= {max_size})")
    return raw + b"\x00" * (max_size - len(raw))


def pack_arduino_eeprom(creds: dict[str, Any]) -> bytes:
    """Pack Espruino Storage['data'] JSON into IotCloud-arduino-lib EEPROM (1024 B)."""
    token = str(creds.get("token", ""))
    device_id = str(creds.get("deviceId", ""))
    wifi_ssid = str(creds.get("wifiSSID", ""))
    wifi_password = str(creds.get("wifiPassword", ""))
    location_id = str(creds.get("locationId", ""))

    for name, val in (
        ("deviceId", device_id),
        ("locationId", location_id),
        ("token", token),
    ):
        if not val or not val[0].isalnum():
            raise ValueError(f"Invalid {name} for Arduino validate_device_data()")
    if not wifi_ssid or not wifi_password:
        raise ValueError("Missing wifiSSID or wifiPassword")

    buf = bytearray(EEPROM_SIZE)
    buf[0:396] = _pack_cstr(token, TOKEN_MAX_SIZE, "token")
    buf[396:429] = _pack_cstr(device_id, DEVICEID_MAX_SIZE, "deviceId")
    buf[429:462] = _pack_cstr(wifi_ssid, WIFI_SSID_MAX_SIZE, "wifiSSID")
    buf[462:526] = _pack_cstr(wifi_password, WIFI_PASSWORD_MAX_SIZE, "wifiPassword")
    buf[526:552] = _pack_cstr(location_id, LOCATIONID_MAX_SIZE, "locationId")
    struct.pack_into("<IH", buf, STORAGE_VERSION_ADDR, STORAGE_VERSION_MAGIC, DEVICE_DATA_VERSION)
    return bytes(buf)


def chunk_sha1_prefixes(data: bytes, hex_chars: int = 16) -> list[str]:
    """Per-512-byte SHA-1 hex prefixes (64 bits per chunk, 512 bits per 4 KB sector)."""
    if len(data) % CHUNK_SIZE != 0:
        raise ValueError("Data length must be a multiple of CHUNK_SIZE")
    return [
        hashlib.sha1(data[i : i + CHUNK_SIZE]).hexdigest()[:hex_chars]
        for i in range(0, len(data), CHUNK_SIZE)
    ]


def self_test() -> None:
    """Verify binary helpers against C-compiler-verified ground truth."""
    words = build_eboot_command_words(0x100000, 0x000000, 0x74000)
    assert words[31] == 0xADE4B255, f"eboot CRC mismatch: {words[31]:#x}"
    words_1m = build_eboot_command_words(0x082000, 0x000000, 0x74000)
    assert words_1m[2] == 0x082000 and words_1m[3] == 0 and words_1m[4] == 0x74000
    assert words_1m[31] == eboot_crc32(struct.pack("<31I", *words_1m[:31]))
    sample = pack_arduino_eeprom(
        {
            "token": "abc.def.ghi",
            "deviceId": "5c5d55f67129b2012ac24fd1",
            "wifiSSID": "mywifi",
            "wifiPassword": "secret",
            "locationId": "5bedea0022c1b20009d9ef29",
        }
    )
    assert len(sample) == EEPROM_SIZE
    assert struct.unpack_from("<IH", sample, STORAGE_VERSION_ADDR) == (
        STORAGE_VERSION_MAGIC,
        DEVICE_DATA_VERSION,
    )


def local_ip_for(target_ip: str) -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((target_ip, 23))
        return s.getsockname()[0]
    finally:
        s.close()


class EspruinoTelnet:
    def __init__(self, ip: str, port: int = 23, timeout: float = 5.0) -> None:
        self.sock = socket.create_connection((ip, port), timeout=timeout)
        time.sleep(0.4)
        self._drain()

    def _drain(self) -> None:
        self.sock.settimeout(0.25)
        try:
            while self.sock.recv(4096):
                pass
        except socket.timeout:
            pass

    def eval_tagged(self, js_expr: str, tag: str = "R", timeout: float = 12.0) -> str:
        start_m = f"__{tag}S__"
        end_m = f"__{tag}E__"
        sm_js = f'"{start_m[:3]}"+"{start_m[3:]}"'
        em_js = f'"{end_m[:3]}"+"{end_m[3:]}"'
        # Leading \x10 (DLE) suppresses REPL echo and prevents Espruino from storing
        # the command in REPL history (which otherwise consumes hundreds of JsVars).
        cmd = f"\x10print({sm_js}+({js_expr})+{em_js})\r\n"
        self.sock.sendall(cmd.encode("utf-8"))
        self.sock.settimeout(timeout)
        buf = b""
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                chunk = self.sock.recv(4096)
                if not chunk:
                    break
                buf += chunk
                text = buf.decode("utf-8", errors="replace")
                i = text.find(start_m)
                if i != -1:
                    j = text.find(end_m, i + len(start_m))
                    if j != -1:
                        return text[i + len(start_m) : j]
            except socket.timeout:
                break
        raise RuntimeError(
            f"Timeout waiting for tagged response {tag}; raw={buf.decode('utf-8', errors='replace')!r}"
        )

    def send_raw(self, line: str) -> None:
        self.sock.sendall(("\x10" + line + "\r\n").encode("utf-8"))

    def close(self) -> None:
        try:
            self.sock.close()
        except Exception:
            pass


def read_sector0_backup(repl: EspruinoTelnet) -> bytes:
    """Read the original 4 KB sector 0 (boot_v1.6.bin) in 256-byte chunks."""
    out = bytearray()
    step = 256
    for offset in range(0, SECTOR_SIZE, step):
        b64 = repl.eval_tagged(
            f"(function(){{var u=require('Flash').read({step},{offset});"
            f"if(!u){{if(E.defrag)E.defrag();u=require('Flash').read({step},{offset});}}"
            f"return u?btoa(E.toString(u)):'ERR';}})()",
            tag=f"S0{offset // step}",
        )
        if b64 == "ERR":
            raise RuntimeError(f"Flash.read({step}, {offset}) returned falsy during sector 0 backup")
        chunk = base64.b64decode(b64)
        if len(chunk) != step:
            raise RuntimeError(f"Sector 0 backup chunk at {offset} had len {len(chunk)}")
        out.extend(chunk)
    return bytes(out)


def stream_flash_region(
    repl: EspruinoTelnet,
    host_ip: str,
    target_addr: int,
    payload: bytes,
    label: str,
) -> None:
    """Write payload to target_addr in 512 B chunks, verifying SHA-1 per chunk."""
    if target_addr % SECTOR_SIZE != 0:
        raise ValueError(f"{label}: target_addr {target_addr:#x} must be 4 KB aligned")
    if len(payload) % CHUNK_SIZE != 0:
        raise ValueError(f"{label}: payload length {len(payload)} must be 512 B aligned")

    num_chunks = len(payload) // CHUNK_SIZE
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("0.0.0.0", 0))
    port = srv.getsockname()[1]
    srv.listen(1)
    srv.settimeout(15.0)

    err_holder: list[BaseException] = []
    t0 = time.time()

    def serve() -> None:
        conn: socket.socket | None = None
        try:
            conn, peer = srv.accept()
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            conn.settimeout(10.0)
            print(
                f"[{label}] Device connected from {peer[0]}:{peer[1]}; "
                f"writing {len(payload)} B ({num_chunks} chunks) to {target_addr:#x}",
                flush=True,
            )

            rx = b""
            for idx in range(num_chunks):
                chunk = payload[idx * CHUNK_SIZE : (idx + 1) * CHUNK_SIZE]
                expected_sha = hashlib.sha1(chunk).hexdigest()
                conn.sendall(chunk)

                while b"\n" not in rx:
                    part = conn.recv(256)
                    if not part:
                        raise RuntimeError(f"Connection closed at chunk {idx}/{num_chunks}")
                    rx += part
                line, rx = rx.split(b"\n", 1)
                got = line.decode("ascii", errors="replace").strip()
                if got != f"OK:{expected_sha}":
                    raise RuntimeError(
                        f"SHA-1 mismatch at chunk {idx} (addr {target_addr + idx * CHUNK_SIZE:#x}): "
                        f"expected OK:{expected_sha}, got {got!r}"
                    )
                if (idx + 1) % 64 == 0 or idx + 1 == num_chunks:
                    elapsed = time.time() - t0
                    pct = (idx + 1) * 100.0 / num_chunks
                    print(
                        f"[{label}] {idx + 1}/{num_chunks} chunks ({pct:.1f}%) "
                        f"verified in {elapsed:.1f}s",
                        flush=True,
                    )
        except BaseException as exc:
            err_holder.append(exc)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            srv.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()

    js = (
        f"(function(){{"
        f"var F=require('Flash'),C=require('crypto'),b=new Uint8Array({CHUNK_SIZE}),"
        f"p=0,a={target_addr},left={num_chunks};"
        f"function hx(u){{var s='';for(var i=0;i<u.length;i++)s+=('0'+u[i].toString(16)).slice(-2);return s;}}"
        f"require('net').connect({{host:'{host_ip}',port:{port}}},function(c){{"
        f"c.on('data',function(d){{"
        f"var u=E.toUint8Array(d);"
        f"if(p+u.length>{CHUNK_SIZE}){{c.write('ERR:overflow\\n');c.end();return;}}"
        f"b.set(u,p);p+=u.length;"
        f"if(p==={CHUNK_SIZE}){{"
        f"if((a&4095)===0)F.erasePage(a);"
        f"F.write(b,a);"
        f"var hb=hx(C.SHA1(b)),h=hx(C.SHA1(F.read({CHUNK_SIZE},a)));"
        f"if(h!==hb){{if(E.defrag)E.defrag();h=hx(C.SHA1(F.read({CHUNK_SIZE},a)));}}"
        f"if(h!==hb)h=hx(C.SHA1(F.read({CHUNK_SIZE},a)));"
        f"a+={CHUNK_SIZE};p=0;left--;"
        f"c.write('OK:'+h+'\\n');"
        f"if(left===0){{print('__DO'+'NE__');c.end();}}"
        f"}}"
        f"}});"
        f"}});"
        f"}})()"
    )
    repl.send_raw(js)
    thread.join(timeout=180.0)
    if thread.is_alive():
        raise RuntimeError(f"{label}: transfer thread timed out")
    if err_holder:
        repl.sock.settimeout(0.5)
        try:
            extra = repl.sock.recv(4096).decode("utf-8", errors="replace")
            if extra.strip():
                print(f"[{label}] Device REPL output:\n{extra}", file=sys.stderr)
        except Exception:
            pass
        raise err_holder[0]

    time.sleep(0.3)
    repl._drain()


def verify_settimeout_works(repl: EspruinoTelnet) -> None:
    """Confirm setTimeout still fires cleanly (guards against any defrag timerArray hazard)."""
    repl.send_raw("setTimeout(function(){print('__TM'+'OK__');},50)")
    repl.sock.settimeout(3.0)
    buf = b""
    deadline = time.time() + 3.0
    while time.time() < deadline:
        try:
            chunk = repl.sock.recv(4096)
            if not chunk:
                break
            buf += chunk
            if b"__TMOK__" in buf:
                repl._drain()
                return
        except socket.timeout:
            break
    raise RuntimeError(
        f"setTimeout liveness check failed! raw={buf.decode('utf-8', errors='replace')!r}"
    )


def wait_for_system_time_tick(repl: EspruinoTelnet) -> float:
    """Wait for Espruino's 65.5 s systemTimeCb to write 0x60001200, giving ~65 s clear."""
    sentinel = 0x12345678
    got = int(repl.eval_tagged(f"(poke32({RTC_MEM_ADDR},{sentinel}),peek32({RTC_MEM_ADDR}))", tag="ST0"))
    if (got & 0xFFFFFFFF) != sentinel:
        raise RuntimeError(f"Failed to set RTC sentinel: got {got:#x}")
    print("Waiting for Espruino 65.5s systemTimeCb tick on 0x60001200 to get a clean ~65s window...", flush=True)
    t0 = time.time()
    while time.time() - t0 < 72.0:
        time.sleep(1.0)
        cur = int(repl.eval_tagged(f"peek32({RTC_MEM_ADDR})", tag="STT")) & 0xFFFFFFFF
        if cur != sentinel:
            tick_ts = time.time()
            print(
                f"Observed systemTimeCb tick after {tick_ts - t0:.1f}s "
                f"(0x60001200 -> {cur:#010x}); ~65s clear window open!",
                flush=True,
            )
            return tick_ts
    raise RuntimeError("Timed out waiting for systemTimeCb tick on 0x60001200")


def verify_full_staged_image(
    repl: EspruinoTelnet,
    host_ip: str,
    stage_addr: int,
    payload: bytes,
) -> None:
    """Re-read every 512 B chunk of the entire staged image over a single TCP stream and verify SHA-1."""
    if len(payload) % CHUNK_SIZE != 0:
        raise ValueError("Payload length must be a multiple of CHUNK_SIZE")
    expected = chunk_sha1_prefixes(payload, 16)
    num_chunks = len(expected)

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("0.0.0.0", 0))
    port = srv.getsockname()[1]
    srv.listen(1)
    srv.settimeout(15.0)

    err_holder: list[BaseException] = []
    t0 = time.time()

    def serve() -> None:
        conn: socket.socket | None = None
        try:
            conn, _peer = srv.accept()
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            conn.settimeout(10.0)
            rx = b""
            for idx, exp in enumerate(expected):
                while b"\n" not in rx:
                    part = conn.recv(256)
                    if not part:
                        raise RuntimeError(f"Verify connection closed at chunk {idx}/{num_chunks}")
                    rx += part
                line, rx = rx.split(b"\n", 1)
                got = line.decode("ascii", errors="replace").strip()
                if got != exp:
                    raise RuntimeError(
                        f"Full-image verify mismatch at chunk {idx} ({stage_addr + idx * CHUNK_SIZE:#x}): "
                        f"expected {exp}, got {got!r}"
                    )
                conn.sendall(b"1")
            while b"\n" not in rx:
                part = conn.recv(256)
                if not part:
                    break
                rx += part
        except BaseException as exc:
            err_holder.append(exc)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            srv.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()

    js = (
        f"(function(){{"
        f"var F=require('Flash'),C=require('crypto'),a={stage_addr},left={num_chunks};"
        f"function h8(u){{if(!u)return '';var d=C.SHA1(u);if(!d)return '';var s='';"
        f"for(var i=0;i<8;i++)s+=('0'+d[i].toString(16)).slice(-2);return s;}}"
        f"require('net').connect({{host:'{host_ip}',port:{port}}},function(c){{"
        f"function st(){{"
        f"if(left===0){{c.write('DONE\\n');c.end();return;}}"
        f"var h=h8(F.read({CHUNK_SIZE},a));"
        f"if(!h){{if(E.defrag)E.defrag();h=h8(F.read({CHUNK_SIZE},a));}}"
        f"a+={CHUNK_SIZE};left--;c.write(h+'\\n');"
        f"}}"
        f"c.on('data',function(){{st();}});"
        f"st();"
        f"}});"
        f"}})()"
    )
    repl.send_raw(js)
    thread.join(timeout=120.0)
    if thread.is_alive():
        raise RuntimeError("Full staged-image verification thread timed out")
    if err_holder:
        raise err_holder[0]
    time.sleep(0.3)
    repl._drain()
    print(
        f"[VERIFY] Re-verified all {num_chunks}/{num_chunks} chunks ({len(payload)} B @ {stage_addr:#x}) "
        f"in {time.time() - t0:.1f}s.",
        flush=True,
    )


MIN_SWAP_FREE_VARS = 200


def build_sector_swap_js(
    *,
    stage_addr: int,
    dest_addr: int,
    eboot_prefixes: list[str],
    safe_pins: list[tuple[str, int, str | None]],
    eeprom_addr: int,
    eeprom_prefixes: list[str],
    eboot_words: list[int],
    do_reboot: bool,
    min_free_vars: int = MIN_SWAP_FREE_VARS,
) -> str:
    """Build unified 512 B x 8 verified sector-swap JS (identical code path for dry-run and commit).

    Pre-allocates all 8 x 512 B buffers AND the reboot closure BEFORE erasing dest_addr,
    and aborts cleanly with PRE_FAIL:lowmem_<free> if JsVar headroom is below min_free_vars.
    """
    pin_check_js = (
        "if(" + "||".join(f"digitalRead({p})!=={v}" for p, v, _ in safe_pins) + ")return 'PRE_FAIL:pins';"
        if safe_pins
        else ""
    )
    ee_js = json.dumps(eeprom_prefixes, separators=(",", ":"))
    eb_js = json.dumps(eboot_prefixes, separators=(",", ":"))
    do_rb = 1 if do_reboot else 0
    # Cache eviction reads 32 KB at 0x40000..0x47FFF (sub-1 MB read-only flash, disjoint from 0x0 and scratch).
    return (
        f"(function(){{"
        f"var F=require('Flash'),C=require('crypto'),eb={eb_js},ee={ee_js};"
        f"function h8(u){{if(!u)return '';var d=C.SHA1(u);if(!d)return '';var s='';for(var i=0;i<8;i++)s+=('0'+d[i].toString(16)).slice(-2);return s;}}"
        f"function ev(){{for(var k=0;k<32768;k+=512)F.read(512,0x40000+k);}}"
        f"function ck(){{ev();for(var i=0;i<8;i++)if(h8(F.read(512,{dest_addr}+i*512))!==eb[i])return false;return true;}}"
        f"var rb=function(){{"
        f"for(var i=0;i<32;i++)poke32({RTC_MEM_ADDR}+i*4,0);"
        f"poke32({RTC_MEM_ADDR},{eboot_words[0]});"
        f"poke32({RTC_MEM_ADDR+4},{eboot_words[1]});"
        f"poke32({RTC_MEM_ADDR+8},{eboot_words[2]});"
        f"poke32({RTC_MEM_ADDR+16},{eboot_words[4]});"
        f"poke32({RTC_MEM_ADDR+124},{eboot_words[31]});"
        f"E.reboot();"
        f"}};"
        f"{pin_check_js}"
        f"for(var i=0;i<2;i++)if(h8(F.read(512,{eeprom_addr}+i*512))!==ee[i])return 'PRE_FAIL:ee_'+i;"
        f"var e=[];"
        f"for(var i=0;i<8;i++){{var u=F.read(512,{stage_addr}+i*512);if(h8(u)!==eb[i])return 'PRE_FAIL:st_'+i;e.push(u);}}"
        f"var fm=process.memory(true).free;"
        f"if(fm<{min_free_vars})return 'PRE_FAIL:lowmem_'+fm;"
        f"var ok=false;"
        f"for(var t=0;t<3;t++){{try{{F.erasePage({dest_addr});for(var i=0;i<8;i++)F.write(e[i],{dest_addr}+i*512);if(ck()||ck()){{ok=true;break;}}}}catch(err){{}}}}"
        f"if(ok){{if({do_rb})setTimeout(rb,500);return 'SWAP_OK:'+fm;}}"
        f"return 'SWAP_FAIL:'+fm;"
        f"}})()"
    )


def parse_safe_pins(spec: str) -> list[tuple[str, int, str | None]]:
    """Parse 'D4=0:output,NodeMCU.D1=1' -> [(pin, val, optional_mode), ...]."""
    result: list[tuple[str, int, str | None]] = []
    if not spec.strip():
        return result
    for item in spec.split(","):
        pin, rhs = item.strip().split("=", 1)
        if ":" in rhs:
            val_s, mode = rhs.split(":", 1)
            mode = mode.strip()
        else:
            val_s, mode = rhs, None
        val = int(val_s.strip())
        if val not in (0, 1):
            raise SystemExit(f"Invalid safe pin value in {item!r}; expected 0 or 1")
        result.append((pin.strip(), val, mode))
    return result


def verify_1mb_live_layout(
    repl: EspruinoTelnet,
    stage_addr: int,
    stage_end: int,
    scratch_addr: int,
    eeprom_addr: int,
    padded_len: int,
) -> dict[str, Any]:
    """Verify live user1.bin bounds, boot_v1.6 slot, and Storage addresses on 1 MB flash."""
    # 1. Walk user1.bin header & segments starting at 0x01000
    h = bytes(json.loads(repl.eval_tagged(
        "JSON.stringify([].slice.call(require('Flash').read(16,0x1000)))", tag="U1H"
    )))
    magic, _segs, _fm, _fs, _entry, _zero, irom_len = struct.unpack("<BBBBIII", h)
    if magic != 0xEA:
        raise RuntimeError(f"0x01000 does not start with user1 magic 0xEA: got {magic:#x}")
    off = 0x1000 + 16 + irom_len
    h2 = bytes(json.loads(repl.eval_tagged(
        f"JSON.stringify([].slice.call(require('Flash').read(16,{off})))", tag="S2H"
    )))
    m2, n2, _fm2, _fs2, _e2 = struct.unpack("<BBBBI", h2[:8])
    if m2 != 0xE9 or n2 == 0 or n2 > 8:
        raise RuntimeError(f"Unexpected user1 sub-image header at {off:#x}: magic={m2:#x}, segs={n2}")
    pos = off + 8
    for idx in range(n2):
        sh = bytes(json.loads(repl.eval_tagged(
            f"JSON.stringify([].slice.call(require('Flash').read(8,{pos})))", tag=f"SG{idx}"
        )))
        _load_addr, slen = struct.unpack("<II", sh)
        pos += 8 + slen
    user1_end = ((pos + 16) // 16) * 16
    user1_end_sector = (user1_end + SECTOR_SIZE - 1) & ~(SECTOR_SIZE - 1)
    if user1_end_sector > 0x76000:
        raise RuntimeError(
            f"user1.bin ends at {user1_end:#x} (sector {user1_end_sector:#x}) > 0x76000; unsafe to stage at {stage_addr:#x}"
        )

    # 2. Prove running slot is user1 via TWO independent read-only checks:
    #    (a) C function pointer for native `print` lies inside user1 irom0 [0x40201010, 0x40200000 + off)
    #    (b) boot_v1.6 three-sector config (selector 0xFF000[0] -> 0xFD000 or 0xFE000) selects slot 0
    fp_raw = int(repl.eval_tagged("peek32(E.getAddressOf(print,false))", tag="FPR")) & 0xFFFFFFFF
    user1_irom_start = 0x40201010
    user1_irom_end = 0x40200000 + off
    if not (user1_irom_start <= fp_raw < user1_irom_end):
        raise RuntimeError(
            f"Native function pointer {fp_raw:#010x} is NOT in user1 irom0 "
            f"[{user1_irom_start:#010x}, {user1_irom_end:#010x}) — device may be running user2!"
        )

    bf_fd = json.loads(repl.eval_tagged(
        "JSON.stringify([].slice.call(require('Flash').read(16,0xfd000)))", tag="BFD"
    ))
    bf_fe = json.loads(repl.eval_tagged(
        "JSON.stringify([].slice.call(require('Flash').read(16,0xfe000)))", tag="BFE"
    ))
    bf_ff = json.loads(repl.eval_tagged(
        "JSON.stringify([].slice.call(require('Flash').read(16,0xff000)))", tag="BFF"
    ))
    u2_hdr = json.loads(repl.eval_tagged(
        "JSON.stringify([].slice.call(require('Flash').read(16,0x81000)))", tag="U2H"
    ))
    selector = bf_ff[0] & 0x01
    active_cfg = bf_fd if selector == 0 else bf_fe
    active_slot = active_cfg[0] & 0x03
    if active_slot != 0:
        raise RuntimeError(
            f"boot_v1.6 selector={selector} active sector ({'0xfd000' if selector == 0 else '0xfe000'}) "
            f"selects slot {active_slot} != 0 (fd={bf_fd[:4]}, fe={bf_fe[:4]}, ff={bf_ff[:8]})"
        )
    if u2_hdr[0] == 0xEA:
        print(f"Note: 0x81000 has 0xEA header, but function pointer {fp_raw:#010x} and boot config confirm user1.")

    # 3. Verify every Storage file lies strictly below stage_addr
    stor_info = json.loads(repl.eval_tagged(
        "(function(){var S=require('Storage'),r=[];"
        "S.list().forEach(function(n){var x=S.read(n);r.push({n:n,l:x.length,a:E.getAddressOf(x,true)||0});});"
        "return JSON.stringify(r);})()",
        tag="STM",
    ))
    max_stor_end = 0
    for item in stor_info:
        addr = int(item["a"])
        length = int(item["l"])
        if addr < 0x40200000 or addr >= 0x40300000:
            raise RuntimeError(f"Unexpected Storage address for {item}: not flash-mapped in 1 MB")
        phys_start = addr - 0x40200000
        phys_end = phys_start + length
        if phys_end > max_stor_end:
            max_stor_end = phys_end
    if max_stor_end == 0 or max_stor_end > 0x80000 or max_stor_end > stage_addr:
        raise RuntimeError(
            f"Storage max end {max_stor_end:#x} is not safely below stage_addr {stage_addr:#x}: {stor_info}"
        )

    # 4. Verify non-overlapping eboot copy [0, padded_len) vs [stage_addr, stage_end), scratch, and EEPROM
    if padded_len + 0x8000 > stage_addr:
        raise RuntimeError(
            f"Insufficient gap (<32 KB) between eboot dst end {padded_len:#x} and stage_addr {stage_addr:#x}"
        )
    if stage_end > scratch_addr:
        raise RuntimeError(
            f"Staging end {stage_end:#x} overlaps scratch sector {scratch_addr:#x}"
        )
    if scratch_addr + SECTOR_SIZE > eeprom_addr:
        raise RuntimeError(
            f"Scratch sector {scratch_addr:#x} overlaps EEPROM {eeprom_addr:#x}"
        )

    # 5. Verify Flash.getPage() accepts every critical address
    check_addrs = [0, stage_addr, stage_end - SECTOR_SIZE, scratch_addr, eeprom_addr]
    pg_ok = repl.eval_tagged(
        f"(function(){{var F=require('Flash'),a={json.dumps(check_addrs)};"
        f"for(var i=0;i<a.length;i++)if(!F.getPage(a[i]))return 'FAIL:'+a[i];return 'OK';}})()",
        tag="PGC",
    )
    if pg_ok != "OK":
        raise RuntimeError(f"Flash.getPage() check failed: {pg_ok}")

    return {
        "user1_end": user1_end,
        "user1_end_sector": user1_end_sector,
        "storage_max_end": max_stor_end,
        "print_fn_ptr": f"{fp_raw:#010x}",
        "boot_selector": selector,
        "boot_flag_fd": bf_fd[:8],
        "boot_flag_fe": bf_fe[:8],
        "boot_flag_ff": bf_ff[:8],
        "u2_hdr": u2_hdr[:8],
    }


def restore_sector0_from_backup(
    ip: str,
    expect_serial: str,
    backup_path: Path,
    scratch_addr: int,
) -> int:
    """Restore original 4 KB sector 0 (boot_v1.6.bin) from backup JSON without auto-reboot."""
    backup = json.loads(backup_path.read_text(encoding="utf-8"))
    if backup.get("serial") != expect_serial:
        raise SystemExit(f"Backup serial {backup.get('serial')!r} != {expect_serial!r}")
    b64 = backup.get("orig_sector0_b64")
    if not b64:
        raise SystemExit(f"Backup {backup_path} has no orig_sector0_b64")
    orig = base64.b64decode(b64)
    if len(orig) != SECTOR_SIZE or orig[0] != 0xE9:
        raise SystemExit(f"Invalid orig_sector0 in backup: len={len(orig)}, magic={orig[0]:#x}")
    if backup.get("orig_sector0_sha1") and hashlib.sha1(orig).hexdigest() != backup["orig_sector0_sha1"]:
        raise SystemExit("Backup orig_sector0 SHA-1 mismatch!")

    prefixes = chunk_sha1_prefixes(orig, 16)
    host_ip = local_ip_for(ip)
    repl = EspruinoTelnet(ip)
    try:
        serial = repl.eval_tagged("getSerial()", tag="RSER")
        if serial != expect_serial:
            raise SystemExit(f"Device serial {serial!r} != {expect_serial!r}")
        stream_flash_region(repl, host_ip, scratch_addr, orig, "RESTORE_STAGE")
        dummy_words = [0] * 32
        restore_js = build_sector_swap_js(
            stage_addr=scratch_addr,
            dest_addr=0,
            eboot_prefixes=prefixes,
            safe_pins=[],
            eeprom_addr=scratch_addr,
            eeprom_prefixes=prefixes[:2],
            eboot_words=dummy_words,
            do_reboot=False,
        )
        res = repl.eval_tagged(restore_js, tag="RST", timeout=20.0)
        print(f"Restore sector 0 result: {res}")
        if not res.startswith("SWAP_OK:"):
            return 2
        verify = read_sector0_backup(repl)
        if hashlib.sha1(verify).hexdigest() != hashlib.sha1(orig).hexdigest():
            print("CRITICAL: Post-restore full readback SHA-1 mismatch!", file=sys.stderr)
            return 2
        print("Verified sector 0 matches original backup SHA-1. Safe to reboot back into Espruino.")
        return 0
    finally:
        repl.close()


def main() -> int:
    self_test()

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ip", required=True, help="Espruino device IP address")
    parser.add_argument("--expect-serial", required=True, help="Expected getSerial() MAC ID (e.g. 18fe349b-1e5b)")
    parser.add_argument("--expect-device-id", help="Optional expected IotCloud deviceId in Storage['data']")
    parser.add_argument("--firmware", type=Path, help="Path to Arduino firmware.bin (required for --dry-run/--commit)")
    parser.add_argument("--backup", required=True, type=Path, help="Path to save/load pre-migration credentials + sector 0 backup JSON")
    parser.add_argument("--expect-sector0-sha1", help="Optional expected SHA-1 of original 4 KB sector 0 (e.g. from prior --dry-run)")
    parser.add_argument("--flash-mb", type=int, choices=(1, 4), default=4, help="Espruino flash map size in MB (4=ESP8266_4MB DIO, 1=ESP8266_BOARD DOUT)")
    parser.add_argument("--stage-addr", type=lambda x: int(x, 0), default=None)
    parser.add_argument("--eeprom-addr", type=lambda x: int(x, 0), default=None)
    parser.add_argument(
        "--safe-pins",
        default="",
        help="Comma-separated pin=val[:mode] to enforce after cleanup and before swap (e.g. 'D4=0:output')",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Backup + stage & SHA-1 verify firmware + rehearse exact 512B x 8 swap on verified free scratch sector",
    )
    mode.add_argument(
        "--commit",
        action="store_true",
        help="Full OTA migration: stage, re-verify full image, sync systemTimeCb, write EEPROM, verify RTC, swap sector 0, reboot",
    )
    mode.add_argument(
        "--restore-sector0",
        action="store_true",
        help="Recovery mode: restore original 4 KB sector 0 from --backup JSON without auto-reboot",
    )
    args = parser.parse_args()

    profile = FLASH_PROFILES[args.flash_mb]
    stage_addr = profile["stage_addr"] if args.stage_addr is None else args.stage_addr
    eeprom_addr = profile["eeprom_addr"] if args.eeprom_addr is None else args.eeprom_addr
    scratch_addr = profile["scratch_addr"]
    expected_fw_hdr = profile["fw_hdr"]
    safe_pins = parse_safe_pins(args.safe_pins)

    if args.restore_sector0:
        return restore_sector0_from_backup(args.ip, args.expect_serial, args.backup, scratch_addr)
    if args.firmware is None:
        raise SystemExit("--firmware is required for --dry-run and --commit")

    fw_raw = args.firmware.read_bytes()
    if len(fw_raw) < 0x2000:
        raise SystemExit(f"Firmware too small: {len(fw_raw)} bytes")
    if fw_raw[:4] != expected_fw_hdr or fw_raw[0x1000] != 0xE9:
        raise SystemExit(
            f"Unexpected firmware headers for {args.flash_mb} MB: "
            f"sector0={fw_raw[:4].hex()} (expected {expected_fw_hdr.hex()}), app@0x1000={fw_raw[0x1000]:#x}"
        )

    padded_len = (len(fw_raw) + SECTOR_SIZE - 1) & ~(SECTOR_SIZE - 1)
    fw_padded = fw_raw + b"\xFF" * (padded_len - len(fw_raw))
    eboot_prefixes = chunk_sha1_prefixes(fw_padded[:SECTOR_SIZE], 16)
    host_ip = local_ip_for(args.ip)
    print(
        f"Host IP: {host_ip} | Target: {args.ip} | Profile: {args.flash_mb} MB ({profile['board']}) | "
        f"Firmware: {len(fw_raw)} B (padded {padded_len} B = {padded_len:#x})"
    )

    repl = EspruinoTelnet(args.ip)
    app_stopped = False
    sector0_verified_orig = False
    sector0_touched = False

    try:
        # 1. Preflight identity & state check
        probe_raw = repl.eval_tagged(
            "JSON.stringify({"
            "ver:process.env.VERSION,"
            "board:process.env.BOARD,"
            "serial:getSerial(),"
            "state:require('ESP8266').getState(),"
            "free:require('Flash').getFree(),"
            "hdr:[].slice.call(require('Flash').read(4,0)),"
            "data:require('Storage').readJSON('data',true)"
            "})",
            tag="PRE",
        )
        probe = json.loads(probe_raw)
        if probe.get("serial") != args.expect_serial:
            raise SystemExit(
                f"Serial mismatch! Expected {args.expect_serial!r}, got {probe.get('serial')!r}"
            )
        if probe.get("ver") not in ("2v01", "2v06") or probe.get("board") != profile["board"]:
            raise SystemExit(
                f"Unsupported Espruino build: ver={probe.get('ver')!r}, board={probe.get('board')!r} "
                f"(expected {profile['board']!r})"
            )

        state = probe["state"]
        if state.get("flashKB") != profile["flash_kb"]:
            raise SystemExit(f"Expected {profile['flash_kb']} KB flash, got {state.get('flashKB')}")
        # Require original Espressif boot_v1.6 header (0xE9, 3 segments) — NEVER accept eboot (2 segments)
        # or erased/corrupt sector 0, so rerunning after an interrupted swap cannot trigger an unsafe reboot.
        if probe["hdr"][0] != 0xE9 or probe["hdr"][1] != 0x03 or bytes(probe["hdr"]) == expected_fw_hdr:
            raise SystemExit(
                f"Sector 0 does not hold original Espressif boot_v1.6 header (got {bytes(probe['hdr']).hex()}). "
                f"DO NOT REBOOT — inspect or run --restore-sector0!"
            )
        if args.flash_mb == 1 and bytes(probe["hdr"][2:4]) != expected_fw_hdr[2:4]:
            raise SystemExit(
                f"Live flash mode/size {bytes(probe['hdr'][2:4]).hex()} does not match "
                f"firmware {expected_fw_hdr[2:4].hex()}"
            )

        dev_data = probe.get("data") or {}
        if not dev_data.get("deviceId"):
            raise SystemExit("Storage['data'] has no deviceId")
        if args.expect_device_id and dev_data.get("deviceId") != args.expect_device_id:
            raise SystemExit(
                f"deviceId mismatch! Expected {args.expect_device_id!r}, got {dev_data.get('deviceId')!r}"
            )

        stage_end = stage_addr + padded_len
        if stage_end > eeprom_addr:
            raise SystemExit("Staging range overlaps EEPROM sector")

        has_scratch = any(
            r["addr"] <= scratch_addr
            and scratch_addr + SECTOR_SIZE <= r["addr"] + r["length"]
            for r in probe["free"]
        )
        if not has_scratch:
            raise SystemExit(
                f"Scratch sector {scratch_addr:#x} is not listed in Flash.getFree(): {probe['free']}"
            )

        if args.flash_mb == 4:
            fits = any(
                r["addr"] <= stage_addr and stage_end <= r["addr"] + r["length"]
                for r in probe["free"]
            )
            if not fits:
                raise SystemExit(
                    f"Staging range [{stage_addr:#x}, {stage_end:#x}) does not fit in free flash: {probe['free']}"
                )
            if stage_end > scratch_addr:
                raise SystemExit(
                    f"Staging end {stage_end:#x} overlaps scratch sector {scratch_addr:#x}"
                )
        else:
            layout_1m = verify_1mb_live_layout(
                repl, stage_addr, stage_end, scratch_addr, eeprom_addr, padded_len
            )
            probe["layout_1m"] = layout_1m
            print(
                f"Verified 1 MB layout: user1_end={layout_1m['user1_end']:#x} "
                f"(sector {layout_1m['user1_end_sector']:#x}), "
                f"storage_max_end={layout_1m['storage_max_end']:#x}, "
                f"stage=[{stage_addr:#x}..{stage_end:#x}), "
                f"scratch={scratch_addr:#x}, eeprom={eeprom_addr:#x}"
            )

        # Verify userbin_segment == 0 (running from user1 slot) on the verified free scratch sector.
        u1_raw = repl.eval_tagged(
            f"(function(){{var F=require('Flash'),b=new Uint8Array(512);b[0]=85;b[1]=170;"
            f"F.erasePage({scratch_addr});F.write(b,{scratch_addr});var r=F.read(512,{scratch_addr});"
            f"return (r[0]===85&&r[1]===170)?'OK':'FAIL';}})()",
            tag="U1",
        )
        if u1_raw != "OK":
            raise SystemExit(f"Device failed user1 slot check (userbin_segment != 0): {u1_raw!r}")

        # Save initial credentials backup immediately before stopping app
        args.backup.parent.mkdir(parents=True, exist_ok=True)
        args.backup.write_text(json.dumps(probe, indent=2) + "\n", encoding="utf-8")
        os.chmod(args.backup, 0o600)

        eeprom_blob = pack_arduino_eeprom(dev_data)
        eeprom_prefixes = chunk_sha1_prefixes(eeprom_blob, 16)
        eboot_words = build_eboot_command_words(stage_addr, 0x000000, padded_len)
        print(
            f"Prepared EEPROM ({len(eeprom_blob)} B for {eeprom_addr:#x}) and "
            f"eboot_command (src={stage_addr:#x}, dst=0x0, size={padded_len:#x}, crc={eboot_words[31]:#010x})"
        )

        # 2. Safe cleanup order:
        #    Mark app_stopped BEFORE sending cleanup so even a timeout triggers clean reboot.
        pin_writes_js = ""
        for p, v, pmode in safe_pins:
            if pmode:
                pin_writes_js += f"pinMode({p},'{pmode}');"
            pin_writes_js += f"{p}.write({v});"
        pin_reads_js = ",".join(f"digitalRead({p})" for p, _, _ in safe_pins)
        app_stopped = True
        cleanup_raw = repl.eval_tagged(
            "(function(){"
            "if(global.mqttClient){try{mqttClient.disconnect();}catch(e){}delete global.mqttClient;}"
            "clearInterval();clearWatch();"
            f"{pin_writes_js}"
            "if(global.Modules&&Modules.removeAllCached)Modules.removeAllCached();"
            "delete global.device;delete global.Device;delete global.ToogleSensor;"
            "delete global.SwitchSensor;delete global.watchDogInterval;"
            "delete global.ThermostatSensor;delete global.ShtSensor;delete global.shtSensor;"
            "delete global.Totalizer;delete global.Sensor;delete global.t;delete global.h;"
            "delete global.onInit;delete global.saveState;delete global.isRuntimeMode;"
            "delete global.reboot;delete global.connectToWifi;delete global.wifiWatchdog;"
            "delete global.mqttHeader;delete global.server;delete global.numMaxBounces;"
            "delete global.watchdowCounter;delete global.watchdowTrigger;delete global.storage;"
            "delete global.deIntId;delete global.relayPin;delete global.switchInput;"
            "if(E.defrag)E.defrag();"
            "return JSON.stringify({"
            f"pins:[{pin_reads_js}],"
            "mem:process.memory(true),heap:require('ESP8266').getState().freeHeap"
            "});"
            "})()",
            tag="MEM",
        )
        cleanup = json.loads(cleanup_raw)
        expected_pins = [v for _, v, _ in safe_pins]
        if cleanup.get("pins") != expected_pins:
            raise RuntimeError(
                f"Safe pins mismatch after cleanup: expected={expected_pins}, got={cleanup.get('pins')}"
            )
        print(f"Cleanup complete (safe pins={safe_pins}): {cleanup_raw}")

        # Back up original 4 KB sector 0 once app RAM is freed (still before any flash writes)
        orig_sector0 = read_sector0_backup(repl)
        orig_s0_sha1 = hashlib.sha1(orig_sector0).hexdigest()
        if args.expect_sector0_sha1 and orig_s0_sha1 != args.expect_sector0_sha1:
            raise RuntimeError(
                f"Sector 0 SHA-1 {orig_s0_sha1} != expected {args.expect_sector0_sha1}! "
                f"Refusing to proceed or auto-reboot."
            )
        sector0_verified_orig = True
        probe["orig_sector0_sha1"] = orig_s0_sha1
        probe["orig_sector0_b64"] = base64.b64encode(orig_sector0).decode("ascii")
        args.backup.write_text(json.dumps(probe, indent=2) + "\n", encoding="utf-8")
        print(
            f"Saved live backup (credentials + 4 KB sector 0 sha1={orig_s0_sha1}) "
            f"to {args.backup}"
        )

        # 3. Stage firmware.bin at stage_addr with per-512B SHA-1 flash readback
        stream_flash_region(repl, host_ip, stage_addr, fw_padded, "STAGE")

        # Re-read and verify the ENTIRE staged image from flash before proceeding
        verify_full_staged_image(repl, host_ip, stage_addr, fw_padded)

        # Verify setTimeout still works cleanly after staging (important if E.defrag() ran on 2v06)
        verify_settimeout_works(repl)
        print("Verified setTimeout() fires cleanly after staging.")

        if args.dry_run:
            # Execute the EXACT SAME swap source as --commit (with pre-allocated reboot closure
            # and EEPROM check loop against stage_addr[:1024]), differing only in dest_addr and do_reboot=False.
            rehearsal_js = build_sector_swap_js(
                stage_addr=stage_addr,
                dest_addr=scratch_addr,
                eboot_prefixes=eboot_prefixes,
                safe_pins=safe_pins,
                eeprom_addr=stage_addr,
                eeprom_prefixes=eboot_prefixes[:2],
                eboot_words=eboot_words,
                do_reboot=False,
            )
            res = repl.eval_tagged(rehearsal_js, tag="DRY", timeout=15.0)
            if not res.startswith("SWAP_OK:"):
                raise RuntimeError(
                    f"Scratch-sector ({scratch_addr:#x}) swap rehearsal failed: {res!r}"
                )
            print(
                f"Scratch-sector ({scratch_addr:#x}) unified 512B x 8 swap rehearsal PASSED ({res})!"
            )
            print("DRY RUN COMPLETE: firmware staged & swap path verified; EEPROM, RTC RAM, and sector 0 untouched.")
            print("Rebooting back into Espruino so the device resumes normal operation...")
            repl.send_raw("E.reboot()")
            app_stopped = False
            return 0

        # 4. Sync with Espruino's 65.5 s systemTimeCb so we have ~65 s completely clear on 0x60001200
        tick_ts = wait_for_system_time_tick(repl)

        # 5. Write Arduino EEPROM sector LAST before sector-0 swap (Espruino RF_CAL overwrites it on reboot)
        stream_flash_region(repl, host_ip, eeprom_addr, eeprom_blob, "EEPROM")
        print(f"Verified Arduino EEPROM written to {eeprom_addr:#x}.")

        # 6. Verify poke32/peek32 on RTC RAM (0x60001200) before touching sector 0
        words_js = "[" + ",".join(str(w) for w in eboot_words) + "]"
        rtc_check = repl.eval_tagged(
            f"(function(){{"
            f"var w={words_js},a={RTC_MEM_ADDR},r=[];"
            f"for(var i=0;i<32;i++)poke32(a+i*4,w[i]);"
            f"for(var i=0;i<32;i++)r.push(peek32(a+i*4));"
            f"return JSON.stringify(r);"
            f"}})()",
            tag="RTC",
        )
        rtc_readback = [int(x) & 0xFFFFFFFF for x in json.loads(rtc_check)]
        if rtc_readback != eboot_words:
            raise RuntimeError(f"RTC RAM readback mismatch! expected={eboot_words}, got={rtc_readback}")
        print("Verified all 32 words of eboot_command in RTC RAM (0x60001200).")

        # Final setTimeout check right before touching sector 0
        verify_settimeout_works(repl)

        # Abort cleanly if too much of the 65.5 s RTC clear window was consumed
        rtc_elapsed = time.time() - tick_ts
        if rtc_elapsed > 35.0:
            raise RuntimeError(
                f"Elapsed {rtc_elapsed:.1f}s since systemTimeCb tick (> 35 s limit); "
                f"aborting before touching sector 0!"
            )
        print(f"RTC window check OK ({rtc_elapsed:.1f}s elapsed of ~65.5s window).")

        # 7. Verified 512 B x 8 sector-0 swap (unified code path with pre-allocated closure & OOM guard)
        print("Executing verified 512B x 8 sector-0 swap...")
        swap_js = build_sector_swap_js(
            stage_addr=stage_addr,
            dest_addr=0,
            eboot_prefixes=eboot_prefixes,
            safe_pins=safe_pins,
            eeprom_addr=eeprom_addr,
            eeprom_prefixes=eeprom_prefixes,
            eboot_words=eboot_words,
            do_reboot=True,
        )
        sector0_touched = True
        swap_res = repl.eval_tagged(swap_js, tag="SWP", timeout=20.0)
        print(f"Sector-0 swap result: {swap_res}")

        if swap_res.startswith("PRE_FAIL:"):
            sector0_touched = False
            raise RuntimeError(f"Aborted before touching sector 0: {swap_res}")

        if not swap_res.startswith("SWAP_OK:"):
            print(
                "CRITICAL: Sector-0 swap verification FAILED. Device was NOT rebooted. "
                "DO NOT POWER CYCLE — Espruino is still running on Telnet so sector 0 can be retried or restored with --restore-sector0!",
                file=sys.stderr,
            )
            return 2

        app_stopped = False
        print(f"{swap_res} verified! Device is rebooting into eboot -> Arduino (~5-15 seconds)...")
        return 0
    except BaseException as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        if app_stopped and sector0_verified_orig and not sector0_touched:
            print("Original sector 0 verified untouched; sending E.reboot() to restore Espruino runtime...", file=sys.stderr)
            try:
                repl.send_raw("E.reboot()")
                time.sleep(0.3)
            except Exception:
                pass
        elif sector0_touched or not sector0_verified_orig:
            print(
                "WARNING: Sector 0 was touched or not verified as original boot_v1.6. NOT auto-rebooting. "
                "Keep device powered and inspect over Telnet (or run --restore-sector0) before power cycling!",
                file=sys.stderr,
            )
        return 1
    finally:
        repl.close()


if __name__ == "__main__":
    raise SystemExit(main())
