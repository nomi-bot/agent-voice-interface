from contextlib import nullcontext, redirect_stdout
import asyncio
import io
import json
from pathlib import Path
import os
import signal
import subprocess
import sys
import unittest
from unittest.mock import AsyncMock, patch

from avip_client.framing import AudioFrame


ROOT = Path(__file__).resolve().parents[1]
POSIX_RUNNER = sys.platform.startswith(("linux", "darwin"))
if POSIX_RUNNER:
    from scripts import mock_socket_soak as soak


@unittest.skipUnless(POSIX_RUNNER, "POSIX gateway runner")
class MockSocketSoakTests(unittest.TestCase):
    def run_cli(self, *args):
        process = subprocess.Popen(
            [sys.executable, "scripts/mock_socket_soak.py", *args],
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
        self.assertTrue(stdout, stderr)
        return process.returncode, json.loads(stdout)

    def test_two_clients_validate_media_across_reconnect(self):
        code, report = self.run_cli("--seconds", "1", "--clients", "2", "--reconnect-seconds", "0.3")
        self.assertEqual(code, 0, report)
        self.assertTrue(report["passed"])
        self.assertEqual(report["qualification_mode"], "reconnect")
        self.assertEqual(report["qualification_status"], "qualified")
        self.assertEqual(report["required_verified_reconnects_per_client"], 1)
        self.assertIsNone(report["gateway_error"])
        self.assertEqual(report["unrecoverable_failures"], 0)
        self.assertEqual(len(report["clients"]), 2)
        self.assertEqual(report["dropped_or_unverified_frames"], 0)
        for client in report["clients"]:
            self.assertIsNone(client["error"])
            self.assertGreater(client["connections"], 1)
            self.assertGreater(client["verified_reconnects"], 0)
            self.assertGreater(client["verified_frames"], 1)
            self.assertEqual(client["verified_frames"], client["sent_frames"])

    def test_short_run_cannot_qualify_reconnects(self):
        code, report = self.run_cli("--seconds", "0.2", "--clients", "2")
        self.assertNotEqual(code, 0, report)
        self.assertFalse(report["passed"])
        self.assertEqual(report["qualification_status"], "insufficient")
        self.assertEqual(report["qualification_mode"], "reconnect")
        self.assertEqual(report["unrecoverable_failures"], 0)
        self.assertEqual(len(report["clients"]), 2)
        for client in report["clients"]:
            self.assertEqual(client["connections"], 1)
            self.assertEqual(client["verified_reconnects"], 0)
            self.assertGreater(client["verified_frames"], 0)


@unittest.skipUnless(POSIX_RUNNER, "POSIX gateway runner")
class ReconnectQualificationTests(unittest.TestCase):
    def report_for(self, counts, *args):
        output = io.StringIO()
        with (
            patch.object(sys, "argv", ["mock_socket_soak.py", "--clients", str(len(counts)), *args]),
            patch.object(soak, "gateway", return_value=nullcontext("unused")),
            patch.object(soak, "exercise", new=AsyncMock(return_value=counts)),
            redirect_stdout(output),
        ):
            code = soak.main()
        return code, json.loads(output.getvalue())

    def test_each_client_must_verify_media_after_reconnect(self):
        first = soak.Counts(connections=3, sent_frames=3, verified_frames=3)
        first.verified_reconnects = 2
        missing = soak.Counts(connections=2, sent_frames=1, verified_frames=1)
        missing.verified_reconnects = 0
        code, report = self.report_for([first, missing])
        self.assertNotEqual(code, 0, report)
        self.assertFalse(report["passed"])
        self.assertEqual(report["qualification_status"], "insufficient")
        self.assertEqual(report["planned_reconnects_completed"], 2)

    def test_transport_only_smoke_explicitly_waives_reconnect(self):
        counts = soak.Counts(connections=1, sent_frames=1, verified_frames=1)
        code, report = self.report_for([counts], "--transport-only")
        self.assertEqual(code, 0, report)
        self.assertTrue(report["passed"])
        self.assertEqual(report["qualification_mode"], "transport-only")
        self.assertEqual(report["qualification_status"], "qualified")
        self.assertEqual(report["required_verified_reconnects_per_client"], 0)

    def test_transport_errors_still_fail(self):
        counts = soak.Counts(connections=1, sent_frames=1, error="ValueError")
        for args in ((), ("--transport-only",)):
            with self.subTest(args=args):
                code, report = self.report_for([counts], *args)
                self.assertNotEqual(code, 0)
                self.assertFalse(report["passed"])
                self.assertEqual(report["qualification_status"], "failed")

    def test_empty_reconnect_handshake_does_not_count(self):
        counts = soak.Counts()

        class Clock:
            now = 0.0

            def time(self):
                return self.now

        clock = Clock()

        class Client:
            def __init__(self, *args, **kwargs):
                self.sequence = 0

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            async def start(self):
                if counts.connections:
                    clock.now = 0.1  # The reconnect handshake consumes the remaining window.
                return {"capabilities": {"audio_input": True, "audio_output": True}}

            async def send_uplink(self, pcm):
                self.pcm = pcm

            async def recv(self):
                frame = AudioFrame(soak.AUDIO_DOWNLINK, self.sequence,
                                   self.sequence * soak.NOMINAL_CHUNK_US, self.pcm)
                self.sequence += 1
                return frame

        async def sleep(delay):
            clock.now += delay

        async def run():
            with (
                patch.object(soak, "AvipClient", Client),
                patch.object(asyncio, "get_running_loop", return_value=clock),
                patch.object(asyncio, "sleep", new=sleep),
                patch.object(asyncio, "timeout", side_effect=lambda _: nullcontext()),
            ):
                await soak.stream("unused", 0, counts, 0.1, 0.04)

        asyncio.run(run())
        self.assertIsNone(counts.error)
        self.assertEqual(counts.connections, 2)
        self.assertEqual(counts.verified_frames, 2)
        self.assertEqual(counts.verified_reconnects, 0)
