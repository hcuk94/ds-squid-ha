"""Admission checks for candidate Squid generations (no network or Docker required)."""
import importlib.util
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    "monitor", Path(__file__).resolve().parents[1] / "monitor" / "allowlist-monitor.py"
)
monitor = importlib.util.module_from_spec(spec)
spec.loader.exec_module(monitor)


class ProbeTests(unittest.TestCase):
    def test_no_url_retains_legacy_checks(self):
        with patch.object(monitor, "PROBE_URL", ""), patch.object(monitor, "docker") as docker:
            self.assertTrue(monitor.candidate_probe_passed({"Id": "candidate"}))
            docker.assert_not_called()

    def test_http_response_and_curl_errors(self):
        with patch.object(monitor, "PROBE_URL", "https://health.example.test/status"), patch.object(monitor, "docker") as docker:
            for code, exit_code, accepted in [
                ("204", 0, True), ("200", 0, True), ("301", 0, False),
                ("403", 0, False), ("503", 0, False), ("000", 6, False),
                ("200", 60, False),
            ]:
                docker.return_value = subprocess.CompletedProcess([], exit_code, code)
                with self.subTest(code=code, exit_code=exit_code):
                    self.assertEqual(monitor.candidate_probe_passed({"Id": "candidate"}), accepted)
            args = docker.call_args.args
            self.assertEqual(args[:3], ("exec", "candidate", "curl"))
            self.assertIn("http://127.0.0.1:3128", args)
            self.assertEqual(args[args.index("--noproxy") + 1], "")
            self.assertNotIn("--location", args)
            docker.side_effect = subprocess.TimeoutExpired("docker", 8)
            self.assertFalse(monitor.candidate_probe_passed({"Id": "candidate"}))

    def test_probe_url_validation(self):
        monitor.validate_probe_url("https://health.example.test/status")
        for url in ["http://127.0.0.1", "http://[::1]", "ftp://example.test", "https://user:secret@example.test/", "https://example.test/#fragment"]:
            with self.subTest(url=url), self.assertRaises(RuntimeError):
                monitor.validate_probe_url(url)

    def test_failed_dns_probe_leaves_pair_drained(self):
        candidates = [
            {"Id": name, "_group": "new", "_policy_hash": "digest",
             "_dns_servers": "", "State": {"Running": True}}
            for name in ("one", "two")
        ]
        state = {"active_group": "old"}
        with patch.object(monitor, "policy_hash", side_effect=["digest", "changed"]), \
             patch.object(monitor, "containers", return_value=candidates), \
             patch.object(monitor, "server_stats", return_value={"slot": {}}), \
             patch.object(monitor, "register_container", return_value="slot") as register, \
             patch.object(monitor, "server_check_passed", return_value=True), \
             patch.object(monitor, "candidate_probe_passed", side_effect=[True, False]), \
             patch.object(monitor, "remove_container") as remove, \
             patch.object(monitor.time, "sleep"):
            self.assertIsNone(monitor.wait_until_healthy("new", "digest", "", state, "net", "policy", "haproxy"))
            self.assertEqual(state["active_group"], "old")
            self.assertTrue(all(call.kwargs["default_state"] == "drain" for call in register.call_args_list))
            remove.assert_not_called()

    def test_both_candidates_must_pass(self):
        candidates = [
            {"Id": name, "_group": "new", "_policy_hash": "digest",
             "_dns_servers": "", "State": {"Running": True}}
            for name in ("one", "two")
        ]
        with patch.object(monitor, "policy_hash", return_value="digest"), \
             patch.object(monitor, "containers", return_value=candidates), \
             patch.object(monitor, "server_stats", return_value={"slot": {}}), \
             patch.object(monitor, "register_container", return_value="slot"), \
             patch.object(monitor, "server_check_passed", return_value=True), \
             patch.object(monitor, "candidate_probe_passed", return_value=True) as probe:
            self.assertEqual(monitor.wait_until_healthy("new", "digest", "", {}, "net", "policy", "haproxy"), candidates)
            self.assertEqual(probe.call_count, 2)

    def test_probe_change_does_not_reuse_old_generation(self):
        candidates = [
            {"Id": name, "_group": "old-pending", "_policy_hash": "digest",
             "_dns_servers": "", "_probe_hash": "", "State": {"Running": True}}
            for name in ("one", "two")
        ]
        state = {"active_group": "old", "pending_group": "old-pending", "pending_hash": "digest"}
        with patch.object(monitor, "PROBE_HASH", "new-probe-hash"):
            self.assertNotEqual(
                monitor.choose_candidate_group(candidates, "digest", "", state, False),
                "old-pending",
            )

    def test_recovery_cannot_adopt_failed_candidates(self):
        candidates = [
            {"Id": name, "_group": "new", "_policy_hash": "digest",
             "_dns_servers": "", "State": {"Running": True}}
            for name in ("one", "two")
        ]
        state = {"active_group": "", "active_hash": ""}
        with patch.object(monitor, "PROBE_URL", "https://health.example.test/status"), \
             patch.object(monitor, "candidate_probe_passed", side_effect=[True, False]), \
             patch.object(monitor, "save_state"):
            monitor.discover_active_group(candidates, "digest", "", state)
        self.assertEqual(state["active_group"], "")


if __name__ == "__main__":
    unittest.main()
