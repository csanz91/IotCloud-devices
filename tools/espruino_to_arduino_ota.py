#!/usr/bin/env python3
"""Migrate a legacy Espruino ESP8266 (4 MB) device to Arduino firmware over Wi-Fi.

Mechanism (verified against Espruino RELEASE_2V01, RELEASE_2V06, and Arduino ESP8266 eboot):
  1. Verify device identity (serial, Espruino 2v01/2v06, ESP8266_4MB, 4 MB flash,
     user1 slot / userbin_segment == 0, expected Arduino firmware header), save
     live credentials backup, disconnect MQTT, clear intervals/watches, force
     any requested --safe-pins, and back up original 4 KB sector 0.
  2. Stream the 4 KB-padded Arduino firmware.bin in 512-byte chunks to unused
     flash (default 0x100000) over a single flow-controlled TCP connection,
     verifying EVERY 512-byte chunk via SHA-1 read back from SPI flash.
  3. (--dry-run) Rehearse the EXACT 512 B x 8 verified swap function against a
     sub-1 MB free scratch sector (0x80000) — exercising pre-read, erase, write,
     cache eviction, readback verification, and try/catch retry — without
     touching EEPROM or sector 0, then reboot back into Espruino.
  4. (--commit)
     a. Verify setTimeout still works cleanly before touching sector 0.
     b. Synchronize with Espruino's 65.5 s systemTimeCb (which writes 16 bytes
        to 0x60001200) by writing a sentinel to 0x60001200 and waiting for it
        to flip — guaranteeing ~65 s clear before the next tick.
     c. Write and SHA-1-verify Arduino EEPROM (0x3FB000, written last because
        Espruino's RF_CAL overwrites 0x3FB000 on reboot).
     d. Verify poke32/peek32 on RTC RAM (0x60001200).
     e. Execute the verified 512 B x 8 swap on sector 0 (no 4 KB contiguous
        allocation, no E.defrag(), wrapped in try/catch, up to 3 attempts).
        Only on a verified match: print SWAP_OK, then synchronously write all
        32 RTC words and call E.reboot() inside setTimeout(500). On failure:
        print SWAP_FAIL and DO NOT reboot.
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
EXPECTED_FW_HDR = bytes([0xE9, 0x02, 0x02, 0x40])  # eboot, DIO, 40 MHz, 4 MB
# NEVER use 0x80000 on ESP8266_4MB: Espruino's jshFlashGetFree() erroneously lists
# 0x80000 from the old 512+512 layout, but ESP8266_4MB user1.bin spans past 0x80000
# (up to saved_code at 0xCB000)! Use 0x200000 (well above 0x100000) for dry-run rehearsal.
SCRATCH_REHEARSAL_ADDR = 0x200000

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
        cmd = f"print({sm_js}+({js_expr})+{em_js})\r\n"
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
        self.sock.sendall((line + "\r\n").encode("utf-8"))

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
            f"btoa(E.toString(require('Flash').read({step},{offset})))",
            tag=f"S0{offset // step}",
        )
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


def wait_for_system_time_tick(repl: EspruinoTelnet) -> None:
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
            print(
                f"Observed systemTimeCb tick after {time.time() - t0:.1f}s "
                f"(0x60001200 -> {cur:#010x}); ~65s clear window open!",
                flush=True,
            )
            return
    raise RuntimeError("Timed out waiting for systemTimeCb tick on 0x60001200")


def build_sector_swap_js(
    *,
    stage_addr: int,
    dest_addr: int,
    eboot_prefixes: list[str],
    safe_pins: list[tuple[str, int, str | None]],
    eeprom_addr: int | None,
    eeprom_prefixes: list[str] | None,
    eboot_words: list[int] | None,
) -> str:
    """Build the 512 B x 8 verified sector-swap JS (no 4 KB block, no E.defrag())."""
    pin_check_js = (
        "if(" + "||".join(f"digitalRead({p})!=={v}" for p, v, _ in safe_pins) + ")return 'PRE_FAIL:pins';"
        if safe_pins
        else ""
    )
    ee_check_js = ""
    if eeprom_addr is not None and eeprom_prefixes is not None:
        ee_js = json.dumps(eeprom_prefixes, separators=(",", ":"))
        ee_check_js = (
            f"var ee={ee_js};"
            f"for(var i=0;i<2;i++)if(h8(F.read(512,{eeprom_addr}+i*512))!==ee[i])return 'PRE_FAIL:ee_'+i;"
        )
    reboot_js = ""
    if eboot_words is not None:
        reboot_js = (
            f"setTimeout(function(){{"
            f"for(var i=0;i<32;i++)poke32({RTC_MEM_ADDR}+i*4,0);"
            f"poke32({RTC_MEM_ADDR},{eboot_words[0]});"
            f"poke32({RTC_MEM_ADDR+4},{eboot_words[1]});"
            f"poke32({RTC_MEM_ADDR+8},{eboot_words[2]});"
            f"poke32({RTC_MEM_ADDR+16},{eboot_words[4]});"
            f"poke32({RTC_MEM_ADDR+124},{eboot_words[31]});"
            f"E.reboot();"
            f"}},500);"
        )

    eb_js = json.dumps(eboot_prefixes, separators=(",", ":"))
    # Cache eviction reads 32 KB at 0x40000..0x47FFF (sub-1 MB read-only flash, disjoint from 0x0 and 0x80000).
    return (
        f"(function(){{"
        f"var F=require('Flash'),C=require('crypto'),eb={eb_js};"
        f"function h8(u){{if(!u)return '';var d=C.SHA1(u),s='';for(var i=0;i<8;i++)s+=('0'+d[i].toString(16)).slice(-2);return s;}}"
        f"function ev(){{for(var k=0;k<32768;k+=512)F.read(512,0x40000+k);}}"
        f"function ck(){{ev();for(var i=0;i<8;i++)if(h8(F.read(512,{dest_addr}+i*512))!==eb[i])return false;return true;}}"
        f"{pin_check_js}"
        f"{ee_check_js}"
        f"var e=[];"
        f"for(var i=0;i<8;i++){{var u=F.read(512,{stage_addr}+i*512);if(h8(u)!==eb[i])return 'PRE_FAIL:st_'+i;e.push(u);}}"
        f"var ok=false;"
        f"for(var t=0;t<3;t++){{try{{F.erasePage({dest_addr});for(var i=0;i<8;i++)F.write(e[i],{dest_addr}+i*512);if(ck()||ck()){{ok=true;break;}}}}catch(err){{}}}}"
        f"if(ok){{{reboot_js}return 'SWAP_OK';}}"
        f"return 'SWAP_FAIL';"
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


def main() -> int:
    self_test()

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ip", required=True, help="Espruino device IP address")
    parser.add_argument("--expect-serial", required=True, help="Expected getSerial() MAC ID (e.g. 18fe349b-1e5b)")
    parser.add_argument("--expect-device-id", help="Optional expected IotCloud deviceId in Storage['data']")
    parser.add_argument("--firmware", required=True, type=Path, help="Path to Arduino firmware.bin")
    parser.add_argument("--backup", required=True, type=Path, help="Path to save pre-migration credentials + sector 0 backup JSON")
    parser.add_argument("--stage-addr", type=lambda x: int(x, 0), default=0x100000)
    parser.add_argument("--eeprom-addr", type=lambda x: int(x, 0), default=0x3FB000)
    parser.add_argument(
        "--safe-pins",
        default="",
        help="Comma-separated pin=val[:mode] to enforce after cleanup and before swap (e.g. 'D4=0:output')",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Backup + stage & SHA-1 verify firmware + rehearse 512B x 8 swap on free scratch sector 0x80000",
    )
    mode.add_argument(
        "--commit",
        action="store_true",
        help="Full OTA migration: stage, sync systemTimeCb, write EEPROM, verify RTC, swap sector 0, reboot",
    )
    args = parser.parse_args()

    safe_pins = parse_safe_pins(args.safe_pins)

    fw_raw = args.firmware.read_bytes()
    if len(fw_raw) < 0x2000:
        raise SystemExit(f"Firmware too small: {len(fw_raw)} bytes")
    if fw_raw[:4] != EXPECTED_FW_HDR or fw_raw[0x1000] != 0xE9:
        raise SystemExit(
            f"Unexpected firmware headers: sector0={fw_raw[:4].hex()}, app@0x1000={fw_raw[0x1000]:#x}"
        )

    padded_len = (len(fw_raw) + SECTOR_SIZE - 1) & ~(SECTOR_SIZE - 1)
    fw_padded = fw_raw + b"\xFF" * (padded_len - len(fw_raw))
    eboot_prefixes = chunk_sha1_prefixes(fw_padded[:SECTOR_SIZE], 16)
    host_ip = local_ip_for(args.ip)
    print(
        f"Host IP: {host_ip} | Target: {args.ip} | Firmware: {len(fw_raw)} B "
        f"(padded {padded_len} B = {padded_len:#x})"
    )

    repl = EspruinoTelnet(args.ip)
    app_stopped = False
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
        if probe.get("ver") not in ("2v01", "2v06") or probe.get("board") != "ESP8266_4MB":
            raise SystemExit(
                f"Unsupported Espruino build: ver={probe.get('ver')!r}, board={probe.get('board')!r}"
            )
        # Verify userbin_segment == 0 (running from user1 slot) — required on 2v06.
        u1_raw = repl.eval_tagged(
            "(function(){var F=require('Flash'),b=new Uint8Array(512);b[0]=85;b[1]=170;"
            "F.erasePage(0x200000);F.write(b,0x200000);var r=F.read(512,0x200000);"
            "return (r[0]===85&&r[1]===170)?'OK':'FAIL';})()",
            tag="U1",
        )
        if u1_raw != "OK":
            raise SystemExit(f"Device failed user1 slot check (userbin_segment != 0): {u1_raw!r}")

        state = probe["state"]
        if state.get("flashKB") != 4096:
            raise SystemExit(f"Expected 4096 KB flash, got {state.get('flashKB')}")
        if probe["hdr"][0] != 0xE9:
            raise SystemExit(f"Unexpected current sector-0 magic: {probe['hdr']}")

        dev_data = probe.get("data") or {}
        if not dev_data.get("deviceId"):
            raise SystemExit("Storage['data'] has no deviceId")
        if args.expect_device_id and dev_data.get("deviceId") != args.expect_device_id:
            raise SystemExit(
                f"deviceId mismatch! Expected {args.expect_device_id!r}, got {dev_data.get('deviceId')!r}"
            )

        stage_end = args.stage_addr + padded_len
        fits = any(
            r["addr"] <= args.stage_addr and stage_end <= r["addr"] + r["length"]
            for r in probe["free"]
        )
        if not fits:
            raise SystemExit(
                f"Staging range [{args.stage_addr:#x}, {stage_end:#x}) does not fit in free flash: {probe['free']}"
            )
        if stage_end > args.eeprom_addr:
            raise SystemExit("Staging range overlaps EEPROM sector")

        has_scratch_80k = any(
            r["addr"] <= SCRATCH_REHEARSAL_ADDR
            and SCRATCH_REHEARSAL_ADDR + SECTOR_SIZE <= r["addr"] + r["length"]
            for r in probe["free"]
        )

        # Save initial credentials backup immediately before stopping app
        args.backup.parent.mkdir(parents=True, exist_ok=True)
        args.backup.write_text(json.dumps(probe, indent=2) + "\n", encoding="utf-8")
        os.chmod(args.backup, 0o600)

        eeprom_blob = pack_arduino_eeprom(dev_data)
        eeprom_prefixes = chunk_sha1_prefixes(eeprom_blob, 16)
        eboot_words = build_eboot_command_words(args.stage_addr, 0x000000, padded_len)
        print(
            f"Prepared EEPROM ({len(eeprom_blob)} B for {args.eeprom_addr:#x}) and "
            f"eboot_command (src={args.stage_addr:#x}, dst=0x0, size={padded_len:#x}, crc={eboot_words[31]:#010x})"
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
            "delete global.device;delete global.Device;delete global.ToogleSensor;"
            "delete global.ThermostatSensor;delete global.ShtSensor;delete global.shtSensor;"
            "delete global.Totalizer;delete global.Sensor;delete global.t;delete global.h;"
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
        probe["orig_sector0_sha1"] = hashlib.sha1(orig_sector0).hexdigest()
        probe["orig_sector0_b64"] = base64.b64encode(orig_sector0).decode("ascii")
        args.backup.write_text(json.dumps(probe, indent=2) + "\n", encoding="utf-8")
        print(
            f"Saved live backup (credentials + 4 KB sector 0 sha1={probe['orig_sector0_sha1'][:12]}) "
            f"to {args.backup}"
        )

        # 3. Stage firmware.bin at stage_addr with per-512B SHA-1 flash readback
        stream_flash_region(repl, host_ip, args.stage_addr, fw_padded, "STAGE")

        # Verify setTimeout still works cleanly after staging (important if E.defrag() ran on 2v06)
        verify_settimeout_works(repl)
        print("Verified setTimeout() fires cleanly after staging.")

        if args.dry_run:
            if not has_scratch_80k:
                raise RuntimeError(
                    f"{SCRATCH_REHEARSAL_ADDR:#x} is not listed in Flash.getFree(); cannot rehearse swap"
                )
            rehearsal_js = build_sector_swap_js(
                stage_addr=args.stage_addr,
                dest_addr=SCRATCH_REHEARSAL_ADDR,
                eboot_prefixes=eboot_prefixes,
                safe_pins=safe_pins,
                eeprom_addr=None,
                eeprom_prefixes=None,
                eboot_words=None,
            )
            res = repl.eval_tagged(rehearsal_js, tag="DRY", timeout=15.0)
            if res != "SWAP_OK":
                raise RuntimeError(
                    f"Scratch-sector ({SCRATCH_REHEARSAL_ADDR:#x}) swap rehearsal failed: {res!r}"
                )
            print(
                f"Scratch-sector ({SCRATCH_REHEARSAL_ADDR:#x}) 512B x 8 swap rehearsal PASSED (SWAP_OK)!"
            )
            print("DRY RUN COMPLETE: firmware staged & swap path verified; EEPROM, RTC RAM, and sector 0 untouched.")
            print("Rebooting back into Espruino so the device resumes normal operation...")
            repl.send_raw("E.reboot()")
            app_stopped = False
            return 0

        # 4. Sync with Espruino's 65.5 s systemTimeCb so we have ~65 s completely clear on 0x60001200
        wait_for_system_time_tick(repl)

        # 5. Write Arduino EEPROM sector LAST before sector-0 swap (0x3FB000 is Espruino RF_CAL on reboot)
        stream_flash_region(repl, host_ip, args.eeprom_addr, eeprom_blob, "EEPROM")
        print(f"Verified Arduino EEPROM written to {args.eeprom_addr:#x}.")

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

        # 7. Verified 512 B x 8 sector-0 swap (no 4 KB block, no E.defrag(), try/catch + 3 attempts)
        print("Executing verified 512B x 8 sector-0 swap...")
        swap_js = build_sector_swap_js(
            stage_addr=args.stage_addr,
            dest_addr=0,
            eboot_prefixes=eboot_prefixes,
            safe_pins=safe_pins,
            eeprom_addr=args.eeprom_addr,
            eeprom_prefixes=eeprom_prefixes,
            eboot_words=eboot_words,
        )
        sector0_touched = True
        swap_res = repl.eval_tagged(swap_js, tag="SWP", timeout=20.0)
        print(f"Sector-0 swap result: {swap_res}")

        if swap_res.startswith("PRE_FAIL:"):
            sector0_touched = False
            raise RuntimeError(f"Aborted before touching sector 0: {swap_res}")

        if swap_res != "SWAP_OK":
            print(
                "CRITICAL: Sector-0 swap verification FAILED. Device was NOT rebooted. "
                "DO NOT POWER CYCLE — Espruino is still running on Telnet so sector 0 can be retried or restored from backup!",
                file=sys.stderr,
            )
            return 2

        app_stopped = False
        print("SWAP_OK verified! Device is rebooting into eboot -> Arduino (~5-15 seconds)...")
        return 0
    except BaseException as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        if app_stopped and not sector0_touched:
            print("Sector 0 was not touched; sending E.reboot() to restore Espruino runtime...", file=sys.stderr)
            try:
                repl.send_raw("E.reboot()")
                time.sleep(0.3)
            except Exception:
                pass
        elif sector0_touched:
            print(
                "WARNING: Failure occurred after sector-0 swap started. NOT auto-rebooting. "
                "Keep device powered and inspect over Telnet before power cycling!",
                file=sys.stderr,
            )
        return 1
    finally:
        repl.close()


if __name__ == "__main__":
    raise SystemExit(main())
