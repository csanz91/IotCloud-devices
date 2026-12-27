from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from madrid_ota import (
    Project, RolloutError, Update, audit_library, has_active_request, health_check, make_plan, rollout,
    set_version, wait_for_batch,
)


class HealthCheckTests(unittest.TestCase):
    def setUp(self):
        self.project = Project(Path("platformio.ini"), "esp32dev", "v1.0.1", True)
        self.update = Update("device", "test", self.project, "v1.0.1", False)
        self.row = {
            "model": "test", "target_version": "v1.0.1", "version": "v1.0.1",
            "version_at": 105, "session": 104,
            "ota_code": 200, "ota_message": "New image confirmed", "ota_at": 165,
            "health": [
                {"time": 405, "uptime_s": 301, "connects": 1, "rssi": -50, "free_heap": 40000},
                {"time": 105, "uptime_s": 1, "connects": 1, "rssi": -50, "free_heap": 40000},
            ],
        }

    def healthy(self):
        return health_check(self.update, self.row, now=420, started=100)[0]

    def test_accepts_fresh_version_confirmation_and_two_health_samples(self):
        self.assertTrue(self.healthy())

    def test_pre_reboot_success_does_not_count_as_esp32_confirmation(self):
        self.row["ota_message"] = "Update finished successfully. Restarting..."
        self.assertFalse(self.healthy())

    def test_ignores_version_from_previous_session(self):
        self.row["version_at"] = 103
        self.assertFalse(self.healthy())

    def test_requires_two_reports_from_the_same_session(self):
        self.row["session"] = 106
        self.row["version_at"] = 107
        self.assertFalse(self.healthy())

    def test_rejects_a_reboot_between_health_reports(self):
        self.row["health"][0]["uptime_s"] = 3
        self.assertFalse(self.healthy())

    def test_raises_on_fresh_rollback(self):
        self.row.update(ota_code=500, ota_message="rolling back")
        with self.assertRaisesRegex(RolloutError, "OTA 500"):
            self.healthy()

    def test_raises_if_someone_changes_the_device_target(self):
        self.row["target_version"] = "v1.0.2"
        with self.assertRaisesRegex(RolloutError, "target changed"):
            self.healthy()

    def test_active_request_clears_on_a_terminal_failure(self):
        self.row["version"] = "v1.0.0"
        self.assertTrue(has_active_request(self.row))
        self.row["ota_code"] = 500
        self.assertFalse(has_active_request(self.row))

    def test_failed_device_prevents_dispatch_to_the_next_device(self):
        next_update = Update("next", "test", self.project, "v1.0.1", False)
        baseline = dict(self.row, version="v1.0.0", target_version="v1.0.0", library_version="1.3.0")
        failed = dict(self.row, version="v1.0.0", ota_code=500, ota_message="rolling back")
        snapshots = [(100, {"device": baseline}), (420, {"device": failed})]
        with (
            patch("madrid_ota.snapshot", side_effect=snapshots),
            patch("madrid_ota.subprocess.run") as run,
            patch("builtins.print"),
        ):
            with self.assertRaisesRegex(RolloutError, "OTA 500"):
                rollout("server", "location", [self.update, next_update], {"test": Path("image.bin")}, False, 10)
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0][-3:], ["test", "v1.0.1", "device"])

    def test_failure_keeps_verifying_devices_already_sent_in_the_batch(self):
        other = Update("other", "test", self.project, "v1.0.1", False)
        next_batch = Update("next_batch", "test", self.project, "v1.0.1", False)
        failed = dict(self.row, ota_code=500, ota_message="rolling back")
        rows = {"device": failed, "other": self.row}
        with (
            patch("madrid_ota.dispatch", return_value=100) as dispatch,
            patch("madrid_ota.snapshot", return_value=(420, rows)),
            patch("builtins.print") as output,
        ):
            with self.assertRaisesRegex(RolloutError, "OTA 500"):
                rollout(
                    "server", "location", [self.update, other, next_batch], {"test": Path("image.bin")},
                    False, 10, batch_size=2,
                )
        self.assertEqual(dispatch.call_count, 2)
        self.assertIn("test [other]: v1.0.1 online", output.call_args.args[0])

    def test_read_only_check_resumes_after_transport_failure(self):
        responses = [subprocess.CalledProcessError(255, "ssh"), (420, {"device": self.row})]
        with (
            patch("madrid_ota.snapshot", side_effect=responses),
            patch("madrid_ota.time.sleep") as sleep,
            patch("builtins.print"),
        ):
            self.assertEqual(wait_for_batch("server", "location", [(self.update, 100)], 30), [])
        sleep.assert_called_once()


class LibraryAuditTests(unittest.TestCase):
    def test_library_audit_requires_the_running_session_for_each_manifest_device(self):
        row = {"display_name": "Plug", "library_version": "1.3.0", "library_version_at": 100}
        rows = {
            "online": dict(row, session=99),
            "offline": dict(row, session=None),
            "reconnected": dict(row, session=101),
        }
        with patch("madrid_ota.snapshot", return_value=(110, rows)), patch("builtins.print"):
            with self.assertRaisesRegex(RolloutError, "confirmed on 1/3"):
                audit_library("server", "location", list(rows), "1.3.0")


class VersionEditTests(unittest.TestCase):
    def test_preserves_other_environments_comments_and_line_endings(self):
        original = b"[env:first]\r\nversion = v1.0.1 ; comment\r\n[env:second]\r\nversion = v1.0.0\r\n"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "platformio.ini"
            path.write_bytes(original)
            set_version(Project(path, "first", "v1.0.1", False), "v1.0.2")
            self.assertEqual(path.read_bytes(), original.replace(b"v1.0.1", b"v1.0.2"))


class LegacyVersionTests(unittest.TestCase):
    def plan(self, running, bump=False):
        model = "RGB_RAINBOW"
        row = {
            "model": model, "display_name": "Yeah!", "version": running, "session": 104,
            "library_version": "1.3.0", "target_version": None, "release": None, "health": [],
        }
        project = Project(Path("platformio.ini"), "nodemcuv2", "v1.8", False)
        with patch("builtins.print"):
            return make_plan(
                {"devices": {"lamp": model}}, {"lamp": row}, {model: project},
                ["lamp"], bump=bump, verify=False, apply=False,
            )

    def test_already_running_the_configured_short_version(self):
        self.assertEqual(self.plan("v1.8"), [])

    def test_first_patch_from_a_short_version(self):
        self.assertEqual(self.plan("v1.8", bump=True)[0].version, "v1.8.1")

    def test_short_versions_are_accepted_for_reporting_only(self):
        with self.assertRaisesRegex(RolloutError, "three-component release version"):
            self.plan("v1.7")
