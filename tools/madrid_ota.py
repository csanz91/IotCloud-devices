#!/usr/bin/env python3
"""Plan and run a device-scoped Madrid firmware rollout."""

import argparse
from collections import deque
import configparser
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass


TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
DEVICE_ID = re.compile(r"[0-9a-f]{32}")
VERSION_CORE = r"v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
PATCH = r"\.(0|[1-9][0-9]*)"
VERSION = re.compile(VERSION_CORE + PATCH)
REPORTED_VERSION = re.compile(VERSION_CORE + f"(?:{PATCH})?")
POLL_SECONDS = 15
HEALTH_INTERVAL = 300

DATABASE_COMMAND = """cd IotCloud2 && docker compose exec -T db sh -c '
    PGOPTIONS="-c default_transaction_read_only=on -c statement_timeout=10000"
    export PGOPTIONS
    psql -XAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"
'"""

BROKER_COMMAND = r"""set -o pipefail
cd IotCloud2 &&
docker compose exec -T emqx emqx ctl clients list </dev/null |
sed -nE 's/^Client\(([^,]+), .* connected=true, .*connected_at=([0-9]+)\).*$/\1 \2/p'
"""

SNAPSHOT_SQL = """
SELECT json_build_object('time', extract(epoch FROM now()), 'devices', coalesce(json_agg(d), '[]'))
FROM (
    SELECT d.id, d.display_name, d.model, d.version, d.library_version,
           d.target_version, f.version AS release,
           extract(epoch FROM d.firmware_version_reported_at) AS version_at,
           extract(epoch FROM d.library_version_reported_at) AS library_version_at,
           e.code AS ota_code, e.message AS ota_message, e.time AS ota_at,
           h.samples AS health
    FROM iotcloud.devices d
    JOIN iotcloud.locations l ON l.id = d.location_id
    LEFT JOIN iotcloud.firmware_releases f ON f.model = d.model
    LEFT JOIN LATERAL (
        SELECT e.status_code AS code, e.message, extract(epoch FROM e.reported_at) AS time
        FROM iotcloud.device_ota_events e
        WHERE e.device_id = d.id AND e.requested_version = d.target_version
        ORDER BY e.id DESC LIMIT 1
    ) e ON true
    LEFT JOIN LATERAL (
        SELECT json_agg(sample ORDER BY time DESC) AS samples
        FROM (
            SELECT extract(epoch FROM h.time) AS time, h.uptime_s, h.rssi, h.free_heap, h.connects
            FROM iotcloud.device_health h
            WHERE h.device_id = d.id AND h.location_id = d.location_id
              AND h.time > now() - interval '20 minutes'
            ORDER BY h.time DESC LIMIT 2
        ) sample
    ) h ON true
    WHERE l.id = '%s' AND l.location_name = 'Madrid'
) d
"""


class RolloutError(Exception):
    pass


@dataclass(frozen=True)
class Project:
    config: Path
    environment: str
    version: str
    esp32: bool


@dataclass(frozen=True)
class Update:
    device_id: str
    model: str
    project: Project
    version: str
    pending: bool


def version_core(version):
    match = REPORTED_VERSION.fullmatch(version or "")
    if not match:
        raise RolloutError(f"Expected a stable firmware version, got {version!r}")
    major, minor, patch = match.groups()
    return int(major), int(minor), int(patch or 0)


def has_active_request(row):
    target = row["target_version"]
    return bool(
        target
        and version_core(target) > version_core(row["version"])
        and (row["ota_code"] or 0) < 400
    )


def server_alias():
    # Match the server selection used by upload_ota.sh and deploy_ota.sh.
    cmd = '[ ! -f "$1" ] || source "$1"; printf "%s" "${OTA_SERVER_ALIAS:-csm-server}"'
    alias = subprocess.check_output(["bash", "-ec", cmd, "bash", TOOLS / ".env"], text=True)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", alias):
        raise RolloutError("OTA_SERVER_ALIAS must be an SSH host alias")
    return alias


def snapshot(alias, location_id):
    # A long rollout can outlive the user's SSH control socket.
    ssh = ["ssh", "-oBatchMode=yes", "-oConnectTimeout=8", "-oControlPath=none", alias]
    data = json.loads(subprocess.check_output(
        [*ssh, DATABASE_COMMAND], input=SNAPSHOT_SQL % location_id, text=True, timeout=30,
    ))
    client_lines = subprocess.check_output(
        [*ssh, BROKER_COMMAND], stdin=subprocess.DEVNULL, text=True, timeout=30,
    )
    sessions = {}
    for line in client_lines.splitlines():
        device_id, started = line.split()
        sessions[device_id] = int(started) / 1000
    if not sessions:
        raise RolloutError("EMQX returned no connected sessions")
    devices = {row["id"]: row for row in data["devices"]}
    for device_id, row in devices.items():
        row["session"] = sessions.get(device_id)
    return data["time"], devices


def projects():
    result = {}
    for path in sorted(ROOT.glob("IotCloud*/platformio.ini")):
        config = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=(";", "#"))
        config.read(path)
        for env in config.get("platformio", "default_envs", fallback="").replace(",", " ").split():
            settings = config[f"env:{env}"]
            model = settings.get("model_num")
            bases = set(settings.get("extends", "").replace(",", " ").split())
            if model and "ota_template" in bases:
                if model in result:
                    raise RolloutError(f"Multiple default OTA environments define {model}")
                result[model] = Project(
                    path, env, settings["version"], bool(bases & {"esp32_base", "esp32_c3_supermini_base"}),
                )
    return result


def make_plan(manifest, rows, project_map, selected, bump, verify, apply):
    updates = []
    for device_id in selected:
        if device_id not in rows:
            raise RolloutError(f"Manifest device {device_id} is missing from the Madrid registry")
        row = rows[device_id]
        model = manifest["devices"].get(device_id)
        connection = "online" if row["session"] else "offline"
        label = f'{row["display_name"]} [{device_id}] {model or row["model"] or "legacy"}'
        label += f' {row["version"]} ({connection})'
        if not model:
            print(f"{label} — manual: {manifest['manual'][device_id]}")
            continue
        if row["model"] != model:
            raise RolloutError(f"{label}: registry model is {row['model']!r}")
        project = project_map.get(model)
        if not project:
            print(f"{label} — manual: missing default PlatformIO OTA environment")
            continue
        library = row["library_version"]
        if not library or not VERSION.fullmatch(library) or version_core(library) < (1, 3, 0):
            print(f"{label} — manual: device-scoped OTA requires library 1.3.0+ (reports {library or 'none'})")
            continue
        if connection == "offline" and not verify:
            print(f"{label} — deferred until it reconnects")
            continue

        current = version_core(row["version"])
        highest = max([version_core(project.version)] + [
            version_core(version)
            for device in rows.values() if device["model"] == model
            for version in (device["version"], device["target_version"], device["release"])
            if REPORTED_VERSION.fullmatch(version or "")
        ])
        major, minor, patch = highest
        version = f"v{major}.{minor}.{patch + 1}" if bump else project.version
        pending = row["target_version"] == version and (
            current < version_core(version) or (apply and row["release"] != version)
        )
        if verify:
            action = "verify"
        elif version_core(version) < highest:
            print(f"{label} — held: a newer version is already running, targeted, or released")
            continue
        elif not pending and has_active_request(row):
            raise RolloutError(f"{label}: finish checking the existing {row['target_version']} rollout first")
        elif current == version_core(version) and not pending:
            samples = row["health"] or []
            health = f'; latest MQTT uptime {samples[0]["uptime_s"]}s' if samples else '; no recent health sample'
            print(f"{label} — already running {row['version']}{health}")
            continue
        else:
            if not VERSION.fullmatch(version):
                raise RolloutError(f"{label}: OTA requires a three-component release version. Use --bump-patch.")
            action = "monitor existing request" if pending else "deploy"
        print(f"{label} — {action} {version}")
        updates.append(Update(device_id, model, project, version, pending))
    return updates


def set_version(project, version):
    # Keep comments, formatting and the other environments intact.
    with project.config.open(newline="") as config:
        lines = config.readlines()
    section = None
    for i, line in enumerate(lines):
        heading = re.match(r"^\s*\[([^\]]+)\]", line)
        if heading:
            section = heading[1]
        match = re.match(r"^(\s*version\s*=\s*)([^;\s#]+)", line)
        if section == f"env:{project.environment}" and match:
            if match[2] != project.version:
                raise RolloutError(f"{project.config} changed since planning")
            lines[i] = line[:match.start(2)] + version + line[match.end(2):]
            break
    else:
        raise RolloutError(f"No version in {project.config} [{project.environment}]")
    with tempfile.TemporaryDirectory(dir=project.config.parent) as directory:
        staging = Path(directory) / project.config.name
        with staging.open("w", newline="") as config:
            config.writelines(lines)
        shutil.copymode(project.config, staging)
        os.replace(staging, project.config)


def prepare(updates, directory, pio, bump):
    builds = {update.model: update for update in updates if not update.pending}
    if bump:
        for update in builds.values():
            set_version(update.project, update.version)
    images = {}
    for update in builds.values():
        output = directory / f"{update.model}.bin"
        log_path = output.with_suffix(".log")
        print(f"Preparing {update.model} {update.version}", flush=True)
        with log_path.open("w") as log:
            result = subprocess.run(
                [pio, "run", "-d", update.project.config.parent, "-e", update.project.environment,
                 "-t", "prepare_ota"],
                env=dict(
                    os.environ, OTA_PREPARE_OUTPUT=str(output),
                    OTA_PREPARE_MODEL=update.model, OTA_PREPARE_VERSION=update.version,
                ),
                stdout=log, stderr=subprocess.STDOUT,
            )
        with log_path.open(errors="replace") as log:
            if result.returncode:
                print("".join(deque(log, maxlen=60)), end="", flush=True)
                raise RolloutError(f"PlatformIO failed to prepare {update.model} {update.version}")
            sizes = [line.rstrip() for line in log if line.startswith("OTA size:")]
            if sizes:
                print(sizes[-1], flush=True)
        if not output.is_file() or not output.stat().st_size:
            raise RolloutError(f"PlatformIO did not prepare an image for {update.model}")
        images[update.model] = output
    return images


def health_check(update, row, now, started):
    if row["model"] != update.model:
        raise RolloutError("The registry model changed during verification")
    if (started or update.pending) and row["target_version"] != update.version:
        raise RolloutError(f'The target changed to {row["target_version"]!r}')
    if row["target_version"] == update.version and (row["ota_at"] or 0) >= (started or 0):
        already_installed = (
            row["version"] == update.version
            and row["ota_message"] == "The device has already been updated. Ignore update"
        )
        if (row["ota_code"] or 0) >= 400 and not already_installed:
            raise RolloutError(f'OTA {row["ota_code"]}: {row["ota_message"]}')
    session = row["session"]
    if not session or session < (started or 0):
        return False, "waiting for a new MQTT session"
    if row["version"] != update.version or (row["version_at"] or 0) < max(session, started or 0):
        return False, f'waiting for a fresh {update.version} announcement (reports {row["version"]})'
    if update.project.esp32 and (
        row["target_version"] != update.version or row["ota_message"] != "New image confirmed"
        or row["ota_code"] != 200 or (row["ota_at"] or 0) < (started or 0)
    ):
        return False, "waiting for ESP32 image confirmation"
    samples = [sample for sample in (row["health"] or []) if sample["time"] >= session]
    if len(samples) == 2:
        newest, oldest = samples
        if (
            now - newest["time"] < HEALTH_INTERVAL + 60
            and newest["time"] - oldest["time"] >= HEALTH_INTERVAL - 20
            and newest["uptime_s"] - oldest["uptime_s"] >= HEALTH_INTERVAL - 20
            and newest["connects"] == oldest["connects"]
            and newest["free_heap"] and oldest["free_heap"]
        ):
            return True, (f'{update.version} online, uptime {newest["uptime_s"]}s, '
                          f'RSSI {newest["rssi"]} dBm, free heap {newest["free_heap"]} B')
    return False, "waiting for two health samples with rising uptime on one MQTT session"


def wait_for_batch(alias, location_id, sent, timeout):
    deadline = time.monotonic() + timeout
    pending = {update.device_id: (update, started) for update, started in sent}
    previous = {}
    failures = []
    telemetry_unavailable = False
    while pending:
        try:
            now, rows = snapshot(alias, location_id)
        except subprocess.SubprocessError as error:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RolloutError(f"Telemetry unavailable while verifying {', '.join(pending)}: {error}") from error
            if not telemetry_unavailable:
                print("SSH telemetry check failed. Retrying within the verification deadline.", flush=True)
                telemetry_unavailable = True
            time.sleep(min(POLL_SECONDS, remaining))
            continue
        telemetry_unavailable = False
        for device_id, (update, started) in list(pending.items()):
            label = f"{update.model} [{device_id}]"
            try:
                if device_id not in rows:
                    raise RolloutError("Device is no longer registered in Madrid")
                healthy, detail = health_check(update, rows[device_id], now, started)
                if not healthy and time.monotonic() >= deadline:
                    raise RolloutError(f"Timed out: {detail}")
            except RolloutError as error:
                failures.append(f"{label} {update.version}: {error}")
                print(failures[-1], flush=True)
                del pending[device_id]
                continue
            if detail != previous.get(device_id):
                print(f"{label}: {detail}", flush=True)
                previous[device_id] = detail
            if healthy:
                del pending[device_id]
        if pending:
            time.sleep(max(0, min(POLL_SECONDS, deadline - time.monotonic())))
    return failures


def dispatch(alias, location_id, update, image):
    started, rows = snapshot(alias, location_id)
    # Recheck the registry and session after builds, just before publishing.
    row = rows.get(update.device_id)
    if not row or row["model"] != update.model or not row["session"]:
        raise RolloutError("Device is no longer online under its expected Madrid model")
    if version_core(row["library_version"]) < (1, 3, 0):
        raise RolloutError("Device no longer supports device-scoped OTA")
    if version_core(row["version"]) >= version_core(update.version):
        raise RolloutError(f'Running version changed to {row["version"]}. Rerun the plan.')
    if has_active_request(row):
        raise RolloutError(f'A rollout to {row["target_version"]} is already pending. Rerun the plan.')
    subprocess.run([
        "bash", TOOLS / "upload_ota.sh", "--immutable", image,
        update.model, update.version, update.device_id,
    ], env=dict(os.environ, OTA_SSH_DIRECT="1"), check=True, timeout=120)
    return started


def rollout(alias, location_id, updates, images, verify, timeout, batch_size=1):
    # Read-only verification can observe the whole fleet on each poll.
    batch_size = max(1, len(updates)) if verify else batch_size
    for start in range(0, len(updates), batch_size):
        sent = []
        failures = []
        for update in updates[start:start + batch_size]:
            try:
                started = None
                if not (verify or update.pending):
                    started = dispatch(alias, location_id, update, images[update.model])
                sent.append((update, started))
            except (RolloutError, subprocess.SubprocessError) as error:
                failures.append(f"{update.model} [{update.device_id}] {update.version}: {error}")
                break
        failures.extend(wait_for_batch(alias, location_id, sent, timeout))
        if failures:
            raise RolloutError("\n".join(failures))


def audit_library(alias, location_id, selected, version):
    _, rows = snapshot(alias, location_id)
    passed = 0
    for device_id in selected:
        row = rows.get(device_id, {})
        library = row.get("library_version") or "unreported"
        session = row.get("session")
        if not row:
            state = "missing from the Madrid registry"
        elif not session:
            state = "offline"
        elif (row.get("library_version_at") or 0) < session:
            state = "waiting for a library report from the current MQTT session"
        elif library != version:
            state = f"requires library {version}"
        else:
            state = "confirmed"
            passed += 1
        print(f'{row.get("display_name", "Unknown device")} [{device_id}] library {library} — {state}')
    if passed != len(selected):
        raise RolloutError(f"Library {version} confirmed on {passed}/{len(selected)} selected devices")
    print(f"Library {version} confirmed on {passed}/{len(selected)} selected devices")


def plan(alias, manifest, selected, args):
    _, rows = snapshot(alias, manifest["location_id"])
    known = manifest["devices"] | manifest["manual"]
    for row in rows.values():
        if row["id"] not in known and row["model"] and row["library_version"]:
            print(f'{row["display_name"]} [{row["id"]}] — Madrid Arduino device missing from the manifest')
    return make_plan(manifest, rows, projects(), selected, args.bump_patch, args.verify, args.apply)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="build, deploy and verify the planned updates")
    mode.add_argument("--verify", action="store_true", help="wait for the configured versions and verify health")
    mode.add_argument("--audit-library", metavar="VERSION", help="verify the library version in each live MQTT session")
    parser.add_argument("--device", action="append", help="select a manifest device ID (repeatable)")
    parser.add_argument("--bump-patch", action="store_true", help="plan new patch versions and write them on --apply")
    parser.add_argument("--timeout", type=int, default=720, help="maximum wait per device in seconds (default: 720)")
    parser.add_argument("--batch-size", type=int, default=1, help="devices per health-gated deployment batch (default: 1)")
    args = parser.parse_args()
    if args.timeout <= 0 or args.batch_size <= 0:
        parser.error("--timeout and --batch-size must be positive")
    if args.bump_patch and (args.verify or args.audit_library):
        parser.error("--bump-patch is available when planning or applying a release")
    if args.audit_library and not VERSION.fullmatch(args.audit_library):
        parser.error("--audit-library requires a three-component library version")

    manifest = json.loads((TOOLS / "madrid_ota_targets.json").read_text())
    known = manifest["devices"] | manifest["manual"]
    selected = list(dict.fromkeys(args.device or known))
    location_id = manifest["location_id"]
    if not re.fullmatch(r"[0-9a-f]{24}", location_id):
        raise RolloutError("Invalid manifest location ID")
    if any(not DEVICE_ID.fullmatch(device_id) or device_id not in known for device_id in selected):
        parser.error("--device must be an exact ID from madrid_ota_targets.json")
    alias = server_alias()
    if args.audit_library:
        audit_library(alias, location_id, selected, args.audit_library)
        return
    if not args.apply:
        updates = plan(alias, manifest, selected, args)
        if args.verify:
            rollout(alias, location_id, updates, {}, True, args.timeout)
        return

    pio = shutil.which("pio") or Path.home() / ".platformio" / "penv" / "bin" / "pio"
    with (TOOLS / "madrid_ota.local").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RolloutError("Another Madrid rollout is active in this checkout") from error
        updates = plan(alias, manifest, selected, args)
        with tempfile.TemporaryDirectory(prefix="madrid-ota-") as directory:
            images = prepare(updates, Path(directory), pio, args.bump_patch)
            rollout(alias, location_id, updates, images, False, args.timeout, args.batch_size)


if __name__ == "__main__":
    try:
        main()
    except (RolloutError, subprocess.SubprocessError, OSError) as error:
        raise SystemExit(f"Madrid OTA stopped: {error}") from error
