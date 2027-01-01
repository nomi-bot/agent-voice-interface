"""Offline English duplex qualification through AVI's paired ASGI routes."""

import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx

from avi.agents.hermes import HermesAgentAdapter
from avi.agents.hermes_durable import HermesDurableBackend
from avi.agents.hermes_http import HermesHttpTransport
from avi.core.voice_delegation import DELEGATE_TOOL, RESULT_TOOL
from avi.core.durable_auth import RunPermission
from avi.local_gateway import open_runtime
from avi.main import app
from avi.pairing import Pairing, create_code
from avi.protocols.media import Direction, unpack_frame
from avi.telemetry import VoiceTelemetry
from avip_client.playback import PlaybackBuffer
from test_avip_live_mount import _start, _uplink
from test_avip_websocket import connection, reply, send, send_frame
from test_gemini_live_provider import FakeSession, _audio_message, _pcm, _provider


ORIGIN = "http://127.0.0.1:8000"
HERMES = "http://127.0.0.1:18642"
QUERY = "What color is the sky in the phrase 'a blue sky'? Answer in one word."
RESULT = "Blue"
HANDLE = "run_" + "a" * 32


class HermesFixture:
    def __init__(self):
        self.posts = []
        self.polls = 0
        self.terminal_enabled = False
        self.completion = None

    def respond(self, request):
        match request.method, request.url.path:
            case "GET", "/v1/toolsets":
                return httpx.Response(200, json={
                    "platform": "api_server", "object": "list",
                    "data": [{"name": "terminal", "enabled": self.terminal_enabled}],
                })
            case "POST", "/v1/runs":
                self.posts.append((request.headers.get("idempotency-key"), json.loads(request.content)))
                return httpx.Response(202, json={"run_id": HANDLE, "status": "started"})
            case "GET", path if path == f"/v1/runs/{HANDLE}":
                self.polls += 1
                if self.completion is not None and not self.completion.is_set():
                    return httpx.Response(200, json={
                        "object": "hermes.run", "run_id": HANDLE, "status": "running",
                    })
                return httpx.Response(200, json={
                    "object": "hermes.run", "run_id": HANDLE,
                    "status": "completed", "output": RESULT,
                })
            case _:
                raise AssertionError("Unexpected Hermes operation")


class LiveSession(FakeSession):
    """Only the remote model is scripted. AVI still runs its native provider."""

    def __init__(self):
        super().__init__()
        self.uplink = asyncio.Queue()
        self.responses = asyncio.Queue()

    async def send_realtime_input(self, *, audio):
        await self.uplink.put(audio)

    async def send_tool_response(self, *, function_responses):
        await self.responses.put(function_responses)

    async def call(self, identifier, name, **args):
        call = SimpleNamespace(id=identifier, name=name, args=args)
        await self.push(SimpleNamespace(tool_call=SimpleNamespace(function_calls=[call])))


class PairedDuplexQualification(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch.dict(os.environ, {
            "GEMINI_API_KEY": "offline-fixture", "GEMINI_LIVE_MODEL": "fixture-model",
            "AVI_LLAMA_REALTIME_URL": "", "AVIP_LIVE_ELICIT": "", "AVIP_MOCK_MEDIA": "",
        }))
        self.timing = VoiceTelemetry(
            client="headless", path="provider", scenario="paired-duplex-simulated",
        )
        self.intervals = {}
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        profile = directory / "config.yaml"
        profile.write_text("platform_toolsets: {api_server: []}")
        self.hermes = HermesFixture()
        transport = HermesHttpTransport(
            HERMES, "offline-fixture", transport=httpx.MockTransport(self.hermes.respond),
            text_profile=profile,
        )
        runtime = await self.enterAsyncContext(open_runtime(
            directory, backend=HermesDurableBackend(HermesAgentAdapter(transport)),
            owner="fixture", scope="offline", queries=[], read_only=False, grant_seconds=120,
        ))
        self.runtime = runtime
        await self.enterAsyncContext(app.router.lifespan_context(app))
        self.enterContext(patch.object(app.state, "durable_runtime", runtime, create=True))
        pairing = Pairing(directory, runtime.credentials, 120)
        self.enterContext(patch.object(app.state, "pairing", pairing, create=True))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
            self.assertEqual((await client.get("/voice")).status_code, 200)
            paired = await client.post("/voice/pair", headers={
                "Origin": ORIGIN, "X-AVI-Pair": create_code(directory),
            })
            self.assertEqual(paired.status_code, 200)
            self.grant = paired.json()["token"]

    @asynccontextmanager
    async def socket(self, *, lookup=None, send_hook=None):
        live = LiveSession()
        provider = _provider(live)
        with patch("avi.providers.gemini_live.GeminiLiveProvider", return_value=provider):
            async with connection(origin=ORIGIN, send_hook=send_hook) as (incoming, outgoing):
                self.assertEqual((await outgoing.get())["type"], "websocket.accept")
                start = _start()
                capabilities = {"durable_runs": True}
                if lookup is None:
                    capabilities.update(audio_input=True, audio_output=True, response_cancel=True,
                                        playback_truncation_notice=True, voice_path_report=True)
                else:
                    start["device_id"] = "browser-run-lookup"
                    if lookup == "recent":
                        capabilities["durable_run_discovery"] = True
                start["capabilities"] = capabilities
                if lookup is None:
                    started = self.timing.now()
                await send(incoming, start)
                ready = await reply(outgoing)
                if lookup is None:
                    self.intervals["startToReady"] = self.timing.now() - started
                self.assertEqual(ready["type"], "session.ready")
                self.assertTrue(ready["capabilities"]["durable_runs"])
                if lookup is None:
                    self.assertEqual(ready["voice_path"], "provider")
                    self.assertTrue(ready["capabilities"]["audio_input"])
                    self.assertTrue(ready["capabilities"]["audio_output"])
                    config = provider.connect_config()
                    self.assertEqual(config.response_modalities, ["AUDIO"])
                    self.assertEqual({f.name for f in config.tools[0].function_declarations},
                                     {DELEGATE_TOOL, RESULT_TOOL})
                await send(incoming, {"protocol": "avip/1", "type": "agent.run.authenticate",
                                      "token": self.grant})
                self.assertEqual((await reply(outgoing))["type"], "agent.run.authenticated")
                yield incoming, outgoing, live, provider

    async def downlink(self, outgoing, marker):
        frame = unpack_frame((await outgoing.get())["bytes"])
        self.assertEqual(frame.direction, Direction.AUDIO_DOWNLINK)
        self.assertTrue(frame.payload == _pcm(marker, 320), "Unexpected playback frame")
        return frame.payload

    async def interrupt(self, incoming, outgoing, live):
        speaker = PlaybackBuffer()
        opening = _pcm(10, 320)
        opening_sent = self.timing.now()
        await send_frame(incoming, data=_uplink(opening))
        self.assertTrue((await live.uplink.get())["data"] == opening, "Missing opening audio")
        await live.push(_audio_message(_pcm(11, 480)))
        self.assertTrue(speaker.enqueue(await self.downlink(outgoing, 11)))
        self.intervals["openingUplinkToFirstEnqueue"] = self.timing.now() - opening_sent
        # Uplink must reach Live while the previous generation is still queued.
        pcm = _pcm(22, 320)
        barge_in = self.timing.now()
        await send_frame(incoming, data=_uplink(pcm, sequence=1, timestamp=20_000))
        audio = await live.uplink.get()
        self.assertEqual(audio["mime_type"], "audio/pcm;rate=16000")
        self.assertTrue(audio["data"] == pcm, "Uplink changed during playback")
        await live.push(_audio_message(_pcm(33, 480), interrupted=True))
        self.assertTrue(speaker.apply(await reply(outgoing)))
        self.intervals["bargeInUplinkToFlush"] = self.timing.now() - barge_in
        self.assertEqual(speaker.flushed, 1)
        self.assertFalse(speaker.queued)
        await live.push(_audio_message(_pcm(33, 480), turn_complete=True))
        return speaker

    async def test_english_barge_in_delegate_once_and_reconnect(self):
        report = await self.qualify()
        if os.getenv("AVI_PAIRED_TIMINGS") == "1":
            print(json.dumps(report, sort_keys=True))

    async def test_pending_run_survives_voice_disconnect_and_control_reconnect(self):
        # The fixture will not report completion until this barrier is released.
        self.hermes.completion = asyncio.Event()
        async with asyncio.timeout(8):
            async with self.socket() as (incoming, outgoing, live, _):
                # Scripted pre-result marker represents an acknowledgment, not speech.
                await live.push(_audio_message(_pcm(55, 480), turn_complete=True))
                await self.downlink(outgoing, 55)
                await live.call("ask-pending", DELEGATE_TOOL, query=QUERY)
                receipt = await live.responses.get()
                run_id = receipt["response"]["output"]["run_id"]
                self.assertEqual(len(self.hermes.posts), 1)
                # Barge in while the accepted task is still running.
                await self.interrupt(incoming, outgoing, live)
                # Explicitly poll the fake executor before disconnecting.
                await self.runtime.runs.recover(startup=False)
                self.assertGreater(self.hermes.polls, 0)
                await send(incoming, {"protocol": "avip/1", "type": "agent.run.status", "run_id": run_id})
                pending = await reply(outgoing)
                self.assertEqual(pending["state"], "running")
                self.assertEqual(pending["dispatch"], "accepted")

            # A new control socket uses the same fixture grant; the voice session ended.
            async with self.socket(lookup="recent") as (incoming, outgoing, _, _):
                await send(incoming, {"protocol": "avip/1", "type": "agent.run.recent"})
                self.assertEqual((await reply(outgoing))["runs"], [{"run_id": run_id, "state": "running"}])
                await send(incoming, {"protocol": "avip/1", "type": "agent.run.result", "run_id": run_id})
                pending_result = await reply(outgoing)
                self.assertEqual(pending_result["status"]["state"], "running")
                self.assertIsNone(pending_result["result"])
                self.assertEqual(len(self.hermes.posts), 1)
                self.hermes.completion.set()
                await self.runtime.runs.recover(startup=False)
                await send(incoming, {"protocol": "avip/1", "type": "agent.run.result", "run_id": run_id})
                result = await reply(outgoing)
                self.assertEqual(result["status"]["run_id"], run_id)
                self.assertEqual(result["status"]["state"], "completed")
                self.assertEqual(result["result"], RESULT)
                self.assertTrue(result["retained"])

            # A new voice session receives a staged marker after recovery. This
            # does not claim that the original provider session was resumed.
            async with self.socket() as (_, outgoing, live, _):
                await live.push(_audio_message(_pcm(44, 480), turn_complete=True))
                await self.downlink(outgoing, 44)
            self.assertEqual(self.hermes.posts, [(run_id, {"input": QUERY})])

    async def test_paired_workspace_recovers_redacted_synthetic_evidence(self):
        request = {"protocol": "avip/1", "type": "agent.run.evidence"}
        other_grant = self.runtime.credentials.issue(
            "fixture", set(RunPermission), trusted_text=True,
        )
        async with asyncio.timeout(5), self.socket() as (incoming, outgoing, live, provider):
            await send(incoming, request)
            self.assertEqual((await reply(outgoing))["state"], "none")
            await live.call("synthetic-submit", DELEGATE_TOOL, query=QUERY)
            receipt = await live.responses.get()
            run_id = receipt["response"]["output"]["run_id"]
            await live.call("synthetic-read", RESULT_TOOL, run_id=run_id)
            await live.responses.get()
            await send(incoming, request)
            self.assertEqual((await reply(outgoing))["state"], "sent")
            await live.push(_audio_message(_pcm(44, 480), turn_complete=True))
            await self.downlink(outgoing, 44)
            await send(incoming, request)
            response = await reply(outgoing)
            self.assertEqual(response, {"protocol": "avip/1", "type": "agent.run.evidence", "state": "audio"})
            for private in (QUERY, RESULT, run_id, "synthetic-read", self.grant):
                self.assertNotIn(private, json.dumps(response))

            original_grant = self.grant
            self.grant = other_grant
            async with self.socket(lookup="result") as (other_in, other_out, _, _):
                await send(other_in, request)
                self.assertEqual((await reply(other_out))["state"], "none")
            self.grant = self.runtime.credentials.issue(
                "fixture", set(RunPermission), trusted_text=False,
            )
            async with self.socket(lookup="result") as (other_in, other_out, _, _):
                await send(other_in, request)
                self.assertEqual((await reply(other_out))["code"], "access_denied")
            self.grant = self.runtime.credentials.issue(
                "fixture", {RunPermission.STATUS}, trusted_text=True,
            )
            async with self.socket(lookup="result") as (other_in, other_out, _, _):
                await send(other_in, request)
                self.assertEqual((await reply(other_out))["code"], "access_denied")
            self.grant = original_grant

        async with self.socket(lookup="result") as (reconnected_in, reconnected_out, _, _):
            await send(reconnected_in, request)
            self.assertEqual((await reply(reconnected_out))["state"], "audio")
            self.runtime.credentials.revoke(self.grant)
            await send(reconnected_in, request)
            self.assertEqual((await reply(reconnected_out))["code"], "access_denied")
        self.assertEqual(len(self.hermes.posts), 1)
        async with connection(origin=ORIGIN) as (incoming, outgoing):
            await outgoing.get()
            start = _start()
            start["capabilities"] = {"durable_runs": True}
            await send(incoming, start)
            await reply(outgoing)
            await send(incoming, request)
            self.assertEqual((await reply(outgoing))["code"], "access_denied")
            await send(incoming, {"protocol": "avip/1", "type": "agent.run.authenticate", "token": self.grant})
            self.assertEqual((await reply(outgoing))["code"], "access_denied")

    async def qualify(self, *, send_hook=None):
        async with asyncio.timeout(8):
            async with self.socket(send_hook=send_hook) as (incoming, outgoing, live, provider):
                speaker = await self.interrupt(incoming, outgoing, live)
                delegated = self.timing.now()
                await live.call("ask", DELEGATE_TOOL, query=QUERY)
                receipt = await live.responses.get()
                self.intervals["hermesDelegateToReceipt"] = self.timing.now() - delegated
                self.assertEqual((receipt["id"], receipt["name"]), ("ask", DELEGATE_TOOL))
                run_id = receipt["response"]["output"]["run_id"]
                self.assertNotEqual(run_id, HANDLE)
                requested = self.timing.now()
                await live.call("read", RESULT_TOOL, run_id=run_id)
                response = await live.responses.get()
                self.intervals["hermesReadToResult"] = self.timing.now() - requested
                self.assertEqual((response["id"], response["name"]), ("read", RESULT_TOOL))
                result = response["response"]["output"]
                self.assertEqual(result, {"status": "completed", "run_id": run_id, "result": RESULT})
                self.assertGreater(self.hermes.polls, 0)
                # Retry after completion, outside the in-flight deduplication window.
                await live.call("ask", DELEGATE_TOOL, query=QUERY)
                await live.call("reread", RESULT_TOOL, run_id=run_id)
                replay = await live.responses.get()
                self.assertEqual(replay["id"], "reread")
                self.assertEqual(replay["response"]["output"], result)
                # Model returns a distinct synthetic marker only after the verified result.
                result_audio = self.timing.now()
                await live.push(_audio_message(_pcm(44, 480), turn_complete=True))
                self.assertTrue(speaker.enqueue(await self.downlink(outgoing, 44)))
                self.intervals["resultAudioPushToEnqueue"] = self.timing.now() - result_audio
                self.assertEqual(speaker.generation, 1)
                self.assertTrue(speaker.queued == [_pcm(44, 320)], "Stale playback after flush")
                evidence = provider.delegation_evidence()
                self.assertFalse(evidence["truncated"])
                trace = evidence["events"]
                replies = [row for row in trace if row["event"] == "send_started"]
                self.assertEqual([row["reply"] for row in replies], ["admission", "completed", "completed"])
                self.assertEqual({row["run"] for row in replies}, {1})
                replay_returned = trace.index({"event": "send_returned", "send": replies[-1]["send"]})
                audio_indices = [i for i, row in enumerate(trace) if row["event"] == "model_audio"]
                self.assertEqual(len(audio_indices), 2)
                self.assertGreater(audio_indices[-1], replay_returned)
                self.assertIn({"event": "suppressed_audio"}, trace)

            async with self.socket(lookup="recent") as (incoming, outgoing, _, _):
                await send(incoming, {"protocol": "avip/1", "type": "agent.run.recent"})
                self.assertEqual((await reply(outgoing))["runs"],
                                 [{"run_id": run_id, "state": "completed"}])
            async with self.socket(lookup="result") as (incoming, outgoing, _, _):
                await send(incoming, {"protocol": "avip/1", "type": "agent.run.result", "run_id": run_id})
                saved = await reply(outgoing)
                self.assertEqual(saved["type"], "agent.run.result")
                self.assertEqual(saved["status"]["run_id"], run_id)
                self.assertTrue(saved["retained"])
                self.assertEqual(saved["result"], result["result"])
            self.assertEqual(self.hermes.posts, [(run_id, {"input": QUERY})])
            return {
                "scenario": self.timing.scenario,
                "intervalsMs": self.intervals,
                "flushedFrames": speaker.flushed,
            }

    async def test_paused_clock_isolates_tool_wait_and_new_playback(self):
        # Advance only at observable boundaries. No sleeps or wall-clock tolerances.
        elapsed = 0
        frame_delays = iter((17, 23))
        original_response = LiveSession.send_tool_response

        async def on_send(event):
            nonlocal elapsed
            if "bytes" in event:
                elapsed += next(frame_delays)
            elif "text" in event:
                kind = json.loads(event["text"])["type"]
                elapsed += {
                    "session.ready": 9, "agent.run.authenticated": 100, "response.interrupted": 4,
                }.get(kind, 0)

        async def delayed_response(session, *, function_responses):
            nonlocal elapsed
            elapsed += {"ask": 30_000, "read": 12_000, "reread": 500}[function_responses["id"]]
            await original_response(session, function_responses=function_responses)

        with (
            patch.object(self.timing, "now", lambda: elapsed),
            patch.object(LiveSession, "send_tool_response", delayed_response),
        ):
            report = await self.qualify(send_hook=on_send)
        self.assertEqual(report, {
            "scenario": "paired-duplex-simulated",
            "intervalsMs": {
                "startToReady": 9,
                "openingUplinkToFirstEnqueue": 17,
                "bargeInUplinkToFlush": 4,
                "hermesDelegateToReceipt": 30_000,
                "hermesReadToResult": 12_000,
                "resultAudioPushToEnqueue": 23,
            },
            "flushedFrames": 1,
        })
        self.assertEqual(elapsed, 42_653)  # Authentication and reread are excluded.

    async def test_healthy_voice_cannot_dispatch_with_an_unsafe_hermes_profile(self):
        async with asyncio.timeout(5), self.socket() as (_, _, live, _):
            self.hermes.terminal_enabled = True
            await live.call("unsafe", DELEGATE_TOOL, query=QUERY)
            response = await live.responses.get()
            self.assertEqual(response["response"], {"error": {"code": "approval_denied"}})
            self.assertEqual(self.hermes.posts, [])


class PreflightTests(unittest.TestCase):
    def test_configuration_is_reported_independently_of_backend_reachability(self):
        def respond(request):
            if request.url.host != "127.0.0.1" or "authorization" in request.headers:
                self.fail("Only anonymous loopback probes are allowed")
            if request.url.port == 8000:
                return httpx.Response(200, json={
                    "status": "ok", "voice": "live", "provider": "Google Gemini 4 Live",
                    "agent": "durable", "agent_label": "Hermes", "trusted_text": True,
                })
            raise httpx.ConnectError("private diagnostic")

        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            self.assertEqual(preflight(client), {
                "gemini_mount": True, "paired_hermes_mount": True, "hermes_auth_challenge": False,
            })

    def test_other_provider_and_mock_agent_fail_even_if_backend_answers(self):
        def respond(request):
            if request.url.path == "/v1/toolsets":
                return httpx.Response(401)
            return httpx.Response(200, json={"status": "ok", "voice": "live", "agent": "mock"})

        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            self.assertEqual(preflight(client), {
                "gemini_mount": False, "paired_hermes_mount": False, "hermes_auth_challenge": True,
            })


def preflight(client):
    """Return only fixed labels and booleans. Never echo server content or errors."""
    health = {}
    try:
        response = client.get(ORIGIN + "/health")
        if response.status_code == 200:
            body = response.json()
            if isinstance(body, dict) and body.get("status") == "ok":
                health = body
    except (httpx.HTTPError, ValueError):
        pass

    try:
        with client.stream("GET", HERMES + "/v1/toolsets") as response:
            challenged = response.status_code in (401, 403)
    except httpx.HTTPError:
        challenged = False

    provider = health.get("provider")
    return {
        "gemini_mount": (
            health.get("voice") == "live" and isinstance(provider, str)
            and provider.startswith("Google Gemini ") and provider.endswith(" Live")
        ),
        "paired_hermes_mount": (
            health.get("agent") == "durable" and health.get("agent_label") == "Hermes"
            and health.get("trusted_text") is True
        ),
        "hermes_auth_challenge": challenged,
    }


@unittest.skipUnless(os.getenv("AVI_PAIRED_PREFLIGHT") == "1", "loopback preflight requires opt-in")
class LocalPreflight(unittest.TestCase):
    def test_mounts_and_loopback_only(self):
        with httpx.Client(trust_env=False, follow_redirects=False, timeout=2) as client:
            checks = preflight(client)
        for name, passed in checks.items():
            with self.subTest(check=name):
                self.assertTrue(passed, name)
