"""Replay verified English fixtures through local AVIP and the real Hermes adapter."""
import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import secrets
import tempfile
import unittest
from unittest.mock import patch
import wave

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

from avi.agents.hermes import HermesAgentAdapter
from avi.agents.hermes_durable import HermesDurableBackend
from avi.agents.hermes_http import HermesHttpTransport
from avi.core.events import VoiceEvent
from avi.core.voice_delegation import DELEGATE_TOOL, RESULT_TOOL
from avi.local_gateway import open_runtime
from avi.main import app
from avi.protocols.avip import Capabilities
from avi.providers.mount import SessionVoice, resolve_voice_mount
from avip_client.framing import NOMINAL_PAYLOAD_BYTES
from avip_client.session import AvipClient
from scripts.generate_spoken_fixtures import choose_engine, mac_voice, synthesize, verify
from test_avip_live_mount import FakeProvider
from test_long_voice_task import loopback_gateway, request


def pcm(path):
    with wave.open(str(path), "rb") as clip:
        return clip.readframes(clip.getnframes())


class FixtureProvider(FakeProvider):
    """Match fixture bytes to a tool event. No speech recognition or model."""

    def __init__(self, expected, name, arguments, answer):
        super().__init__()
        self.expected = expected
        self.name = name
        self.arguments = arguments
        self.answer = answer
        self.received = bytearray()
        self.replied = asyncio.Event()

    def enable_delegation_tools(self):
        pass

    async def send_audio(self, chunk):
        offset = len(self.received)
        if chunk != self.expected[offset:offset + len(chunk)]:
            raise ValueError("unexpected fixture audio")
        self.received.extend(chunk)
        if len(self.received) == len(self.expected):
            await self.emit(VoiceEvent("tool_call", {"id": "fixture-call", "name": self.name, "args": self.arguments}))

    async def tool_result(self, call_id, result):
        await super().tool_result(call_id, result)
        self.replied.set()
        if self.name == RESULT_TOOL and result.get("output", {}).get("result") == "42":
            for offset in range(0, len(self.answer), NOMINAL_PAYLOAD_BYTES):
                await self.emit(VoiceEvent("audio", self.answer[offset:offset + NOMINAL_PAYLOAD_BYTES]))
                await asyncio.sleep(0.020)


class LocalAdmission(unittest.IsolatedAsyncioTestCase):
    async def test_real_upgrade_matrix(self):
        port = await self.enterAsyncContext(loopback_gateway())
        token = secrets.token_urlsafe(32)
        for path in ("/ws", "/ws/avip"):
            url = f"ws://127.0.0.1:{port}{path}"
            for configured, origin, provided, accepted in (
                (None, None, token, False), (token, None, None, False), (token, None, "wrong", False),
                (token, "https://example.invalid", token, False), (token, None, token, True),
                (None, "http://127.0.0.1:8000", None, True),
            ):
                with self.subTest(path=path, origin=origin, accepted=accepted), patch("avi.main.LOCAL_CLIENT_TOKEN", configured):
                    headers = {"Authorization": f"Bearer {provided}"} if provided else {}
                    ws = connect(url, origin=origin, additional_headers=headers)
                    if accepted:
                        async with ws:
                            pass
                    else:
                        with self.assertRaises(InvalidStatus) as rejection:
                            async with ws:
                                self.fail("unexpected upgrade")
                        self.assertEqual(rejection.exception.response.status_code, 403)


@unittest.skipUnless(os.environ.get("AVI_TEST_SPEECH_DIR"), "generate the local English fixtures first")
class PrerecordedHermes(unittest.IsolatedAsyncioTestCase):
    async def test_spoken_command_and_retained_result_across_connections(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        fixtures = Path(os.environ["AVI_TEST_SPEECH_DIR"])
        query = verify(fixtures)["queries"]["query.txt"]
        engine = choose_engine()
        await asyncio.to_thread(synthesize, engine, mac_voice() if engine == "say" else None,
                                "Forty-two.", directory / "answer.wav", directory)
        answer = pcm(directory / "answer.wav")
        self.assertTrue(any(answer))
        token = secrets.token_urlsafe(32)
        self.enterContext(patch("avi.main.LOCAL_CLIENT_TOKEN", token))
        self.enterContext(patch.dict(os.environ, {"LOCAL_CLIENT_TOKEN": token}))
        handle = "run_0123456789abcdef0123456789abcdef"
        submissions = []
        reads = []

        def respond(req):
            if req.method == "POST" and req.url.path == "/v1/runs":
                self.assertEqual(json.loads(req.content), {"input": query})
                submissions.append(req.headers["Idempotency-Key"])
                return httpx.Response(202, json={"run_id": handle, "status": "started", "replayed": False})
            if req.method == "GET" and req.url.path == f"/v1/runs/{handle}":
                reads.append(handle)
                return httpx.Response(200, json={"object": "hermes.run", "run_id": handle, "status": "completed", "output": "42"})
            if req.method == "GET" and req.url.path == f"/v1/runs/{handle}/events":
                return httpx.Response(200, content=b"", headers={"content-type": "text/event-stream"})
            self.fail("unexpected Hermes operation")

        transport = HermesHttpTransport("http://127.0.0.1:1", "fixture", transport=httpx.MockTransport(respond))
        runtime = await self.enterAsyncContext(open_runtime(
            directory / "state", backend=HermesDurableBackend(HermesAgentAdapter(transport)),
            owner="fixture-owner", scope="offline", queries=[query], read_only=False, grant_seconds=120,
        ))
        self.enterContext(patch.object(app.state, "durable_runtime", runtime, create=True))
        port = await self.enterAsyncContext(loopback_gateway())
        url = f"ws://127.0.0.1:{port}/ws/avip"
        grant = (directory / "state" / "client.grant").read_text().strip()

        @asynccontextmanager
        async def play_fixture(filename, tool, arguments):
            data = pcm(fixtures / filename)
            data += bytes(-len(data) % NOMINAL_PAYLOAD_BYTES)
            provider = FixtureProvider(data, tool, arguments, answer)
            mount = SessionVoice(provider, Capabilities(audio_input=True, audio_output=True),
                                 "provider", "scripted-fixture", resolve_voice_mount({}))
            caps = {"audio_input": True, "audio_output": True, "durable_runs": True}
            with patch("avi.main.attach_voice", return_value=mount):
                async with AvipClient(url, request_id="replay", device_id="fixture", capabilities=caps) as client:
                    ready = await client.start()
                    self.assertEqual((await request(client, "authenticate", token=grant))["type"], "agent.run.authenticated")
                    for offset in range(0, len(data), NOMINAL_PAYLOAD_BYTES):
                        await client.send_uplink(data[offset:offset + NOMINAL_PAYLOAD_BYTES])
                        await asyncio.sleep(0.020)
                    await asyncio.wait_for(provider.replied.wait(), 5)
                    self.assertEqual(provider.received, data)
                    yield client, ready["session_id"], provider.tool_results[0][1]["output"]

        async with asyncio.timeout(60):
            async with play_fixture("command.wav", DELEGATE_TOOL, {"query": query}) as (client, first, output):
                run = output["run_id"]
            await runtime.runs.recover(startup=False)
            async with play_fixture("followup.wav", RESULT_TOOL, {"run_id": run}) as (client, second, output):
                self.assertNotEqual(first, second)
                self.assertEqual((output["run_id"], output["result"]), (run, "42"))
                audio = bytearray()
                while len(audio) < len(answer):
                    audio.extend((await client.recv()).payload)
                self.assertEqual(audio, answer)
                self.assertEqual((await request(client, "result", run_id=run))["result"], "42")
        self.assertEqual(submissions, [run])
        self.assertTrue(reads)
