import json
from pathlib import Path
import os
import signal
import subprocess
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(sys.platform.startswith(("linux", "darwin")), "POSIX gateway runner")
class MockSocketSoakTests(unittest.TestCase):
    def test_two_clients_validate_media_across_reconnect(self):
        process = subprocess.Popen(
            [sys.executable, "scripts/mock_socket_soak.py", "--seconds", "1",
             "--clients", "2", "--reconnect-seconds", "0.3"],
            cwd=ROOT, env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            start_new_session=True,
        )
        try:
            stdout, stderr = process.communicate(timeout=25)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.communicate()
            self.fail("mock socket runner timed out; stopped its gateway process group")
        self.assertEqual(process.returncode, 0, stdout + stderr)
        report = json.loads(stdout)
        self.assertTrue(report["passed"])
        self.assertIsNone(report["gateway_error"])
        self.assertEqual(report["unrecoverable_failures"], 0)
        self.assertEqual(len(report["clients"]), 2)
        self.assertEqual(report["dropped_or_unverified_frames"], 0)
        for client in report["clients"]:
            self.assertIsNone(client["error"])
            self.assertGreater(client["connections"], 1)
            self.assertGreater(client["verified_frames"], 1)
            self.assertEqual(client["verified_frames"], client["sent_frames"])
