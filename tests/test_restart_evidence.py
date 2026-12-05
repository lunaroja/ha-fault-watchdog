"""Exercise the restart classifier with synthetic Supervisor evidence."""

from datetime import datetime
import importlib.util
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location(
    "restart_evidence", Path(__file__).parents[1] / "custom_components/fault_watchdog/restart_evidence.py"
)
evidence = importlib.util.module_from_spec(spec)
spec.loader.exec_module(evidence)
parse = datetime.fromisoformat


def line(minute, logger, message):
    return f"2026-11-30 23:{minute}:34.012-08:00 INFO (MainThread) [{logger}] {message}"


class RestartEvidenceTest(unittest.TestCase):
    def classify(self, *lines, request=None, host=None, shutdown=None):
        return evidence.classify(
            "\n".join(lines), parse("2026-11-30T23:17:29-08:00"), host,
            "2026.11.3", request, ready_at=parse("2026-11-30T23:17:32-08:00"),
            shutdown_at=shutdown,
        )

    def test_restarts_are_separate_from_the_time_service_returns(self):
        report = self.classify(
            line("13", evidence.SECURITY, "/core/restart access from terminal"),
            line("14", evidence.DOCKER, "Restarting homeassistant"),
        )
        self.assertEqual(report["cause"], "requested")
        self.assertEqual(report["restart_at"], "2026-11-30T23:13:34.012000-08:00")
        self.assertEqual(report["ready_at"], "2026-11-30T23:17:32-08:00")
        self.assertNotIn("terminal", report["reason"])

    def test_matches_current_request_and_consumes_no_unrelated_cause(self):
        request = {"requested_at": "2026-11-30T23:12:00-08:00", "reason": "Install test configuration"}
        docker = line("13", evidence.DOCKER, "Restarting homeassistant")
        self.assertEqual(self.classify(docker, request=request)["reason"], request["reason"])
        command = line("13", evidence.SECURITY, "/core/restart access from another_client")
        self.assertEqual(self.classify(command, docker, request=request)["cause"], "requested")
        self.assertEqual(self.classify(line("16", evidence.DOCKER, "Restarting homeassistant"), request=request)["cause"], "unknown")
        self.assertEqual(self.classify(request=request)["cause"], "unknown")

    def test_uses_graceful_shutdown_time_and_does_not_reuse_a_stale_marker(self):
        recent = parse("2026-11-30T23:13:30-08:00")
        stale = parse("2026-11-29T23:13:30-08:00")
        self.assertEqual(self.classify(shutdown=recent)["restart_at"], recent.isoformat())
        self.assertIsNone(self.classify(shutdown=stale)["restart_at"])

    def test_matches_only_the_expected_supervisor_caller(self):
        request = {
            "requested_at": "2026-11-30T23:12:00-08:00",
            "reason": "Activate the new config",
            "supervisor_caller": "terminal",
        }
        terminal = line("13", evidence.SECURITY, "/core/restart access from terminal")
        different = line("13", evidence.SECURITY, "/core/restart access from another_client")
        self.assertEqual(self.classify(terminal, request=request)["cause"], "planned")
        self.assertEqual(self.classify(different, request=request)["cause"], "requested")

    def test_core_update_watchdog_and_host_boot(self):
        for message, cause in [
            ("Updating Home Assistant to version 2026.11.3", "core_update"),
            ("Watchdog found Home Assistant exited with code 3, restarting...", "watchdog"),
        ]:
            with self.subTest(cause=cause):
                self.assertEqual(self.classify(line("13", evidence.CORE, message))["cause"], cause)
        host = parse("2026-11-30T23:14:00-08:00")
        self.assertEqual(self.classify(host=host)["cause"], "host_boot")
        os_update = line("13", "supervisor.os.manager", "Rebooting into new boot slot now")
        self.assertEqual(self.classify(os_update, host=host)["cause"], "os_update")

    def test_excludes_failed_version_and_previous_boot_window(self):
        ready = line("14", evidence.CORE, "Detect a running Home Assistant instance")
        earlier = line("13", evidence.CORE, "Watchdog found Home Assistant unhealthy, restarting...")
        newer = line("15", evidence.CORE, "Updating Home Assistant to version 2026.11.4")
        future = line("18", evidence.SECURITY, "/core/restart access from terminal")
        report = self.classify(ready, future, earlier, newer)
        self.assertEqual(report["cause"], "unknown")
        self.assertIsNone(report["restart_at"])

    def test_does_not_copy_arbitrary_log_text(self):
        report = self.classify(line("13", evidence.CORE, "Unknown detail: sensitive value"))
        self.assertEqual(report["reason"], "Cause unknown.")


if __name__ == "__main__":
    unittest.main()
