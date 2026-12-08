import asyncio
import base64
import json
import os
import unittest
from unittest.mock import patch

from websockets.asyncio.server import serve

from avi.core.avip_session import AvipSession
from avi.core.session import SessionLimits
from avi.core.voice_delegation import DELEGATE_TOOL
from avi.protocols.avip import Capabilities
from avi.protocols.media import unpack_frame
from avi.providers.mount import attach_voice, resolve_voice_mount
from test_avip_live_mount import Gate, VirtualClock, _start, _uplink


URL = "ws://127.0.0.1:8080/v1/realtime"
VOICE = (1100).to_bytes(2, "little", signed=True) * 320
SILENCE = bytes(len(VOICE))


class MountTests(unittest.TestCase):
    def test_explicit_local_provider_wins_without_gemini_credentials(self):
        env = {"AVI_LLAMA_REALTIME_URL": URL}
        with patch.dict(os.environ, env, clear=True):
            mount = attach_voice(Capabilities())

        self.assertEqual(mount.mount.mode, "live")
        self.assertEqual(mount.telemetry_scenario, "llama-realtime")
        self.assertFalse(mount.provider.capabilities.full_duplex)

    def test_invalid_local_endpoint_does_not_fall_back_to_cloud(self):
        env = {
            "AVI_LLAMA_REALTIME_URL": "ws://127.0.0.1:8080/other",
            "GEMINI_API_KEY": "test",
            "GEMINI_LIVE_MODEL": "test",
        }
        self.assertEqual(resolve_voice_mount(env).mode, "not_configured")


class WireTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.upstream = asyncio.Queue()
        self.sent = asyncio.Queue()

        async def handler(socket):
            self.upstream.put_nowait(socket)
            await self.emit(socket, "session.created", session={
                "audio": {"input": {"format": {"rate": 16000}},
                          "output": {"format": {"rate": 24000}}},
            })
            async for data in socket:
                message = json.loads(data)
                self.sent.put_nowait(message)
                if message["type"] == "session.update":
                    await self.emit(socket, "session.updated", session=message["session"])

        self.server = await self.enterAsyncContext(serve(handler, "127.0.0.1", 0))
        port = self.server.sockets[0].getsockname()[1]
        mount = attach_voice(Capabilities(), {"AVI_LLAMA_REALTIME_URL": f"ws://127.0.0.1:{port}/v1/realtime"})
        self.assertIsNotNone(mount.provider, "local configuration must mount an AVI provider")
        self.provider = mount.provider
        self.addAsyncCleanup(self.provider.close)
        self.provider.enable_delegation_tools()
        await self.provider.start()
        self.socket = await self.upstream.get()
        self.config = await self.next_sent("session.update")
        self.events = self.provider.events()
        self.addAsyncCleanup(self.events.aclose)

    @staticmethod
    async def emit(socket, event_type, **fields):
        await socket.send(json.dumps({"type": event_type, **fields}))

    async def next_sent(self, event_type):
        event = await asyncio.wait_for(self.sent.get(), 2)
        self.assertEqual(event["type"], event_type)
        return event

    async def event(self, kind):
        event = await asyncio.wait_for(anext(self.events), 2)
        self.assertEqual(event.kind, kind)
        return event

    async def speak(self, voice=VOICE):
        for chunk in [voice] * 6 + [SILENCE] * 27:
            await self.provider.send_audio(chunk)
        while True:
            event = await asyncio.wait_for(self.sent.get(), 2)
            if event["type"] == "response.create":
                return
            self.assertEqual(event["type"], "input_audio_buffer.append")

    async def begin_output(self, response_id):
        await self.emit(self.socket, "response.created", response={"id": response_id})
        await self.emit(self.socket, "response.output_audio.delta", response_id=response_id,
                        delta=base64.b64encode(VOICE * 3).decode())
        return await self.event("audio")

    async def test_voice_only_session_requests_spoken_output(self):
        port = self.server.sockets[0].getsockname()[1]
        mount = attach_voice(Capabilities(), {"AVI_LLAMA_REALTIME_URL": f"ws://127.0.0.1:{port}/v1/realtime"})
        self.addAsyncCleanup(mount.provider.close)
        await mount.provider.start()
        session = (await self.next_sent("session.update"))["session"]
        self.assertEqual(session.get("output_modalities"), ["text", "audio"])
        self.assertEqual(session["tools"], [])

    async def test_turn_detection_and_24khz_output_resampling(self):
        for _ in range(30):
            await self.provider.send_audio(SILENCE)
        self.assertTrue(self.sent.empty())
        await self.speak()
        audio = await self.begin_output("response-1")
        self.assertAlmostEqual(len(audio.payload), 2 * len(VOICE), delta=4)
        self.assertIsInstance(audio.response_id, int)
        await self.emit(self.socket, "response.done", response={"id": "response-1", "status": "completed"})
        await self.event("turn_complete")

    async def test_quiet_followup_after_a_completed_reply(self):
        await self.speak()
        await self.begin_output("first")
        await self.emit(self.socket, "response.done", response={"id": "first", "status": "completed"})
        await self.event("turn_complete")

        quiet = (400).to_bytes(2, "little", signed=True) * 320
        await self.speak(quiet)
        self.assertEqual((await self.begin_output("second")).response_id, 2)

    async def test_tool_result_starts_one_spoken_continuation(self):
        tools = self.config["session"]["tools"]
        self.assertIn(DELEGATE_TOOL, {tool["name"] for tool in tools})
        await self.speak()
        await self.emit(self.socket, "response.created", response={"id": "response-1"})
        await self.emit(self.socket, "response.output_item.done", response_id="response-1",
                        item={"type": "function_call", "call_id": "call-1", "name": DELEGATE_TOOL,
                              "arguments": '{"query":"Return 42."}'})
        await self.emit(self.socket, "response.done", response={"id": "response-1", "status": "completed"})
        event = await self.event("tool_call")
        self.assertEqual(event.payload, {"id": "call-1", "name": DELEGATE_TOOL, "args": {"query": "Return 42."}})
        await self.provider.tool_result("call-1", {"output": {"result": "42"}})
        result = await self.next_sent("conversation.item.create")
        self.assertEqual(result["item"]["call_id"], "call-1")
        self.assertEqual(json.loads(result["item"]["output"]), {"output": {"result": "42"}})
        self.assertEqual((await self.next_sent("response.create"))["response"]["tool_choice"], "none")

    async def test_cancellation_discards_late_audio_and_retains_next_turn(self):
        await self.speak()
        audio = await self.begin_output("response-1")
        await self.provider.cancel_response_if_current(audio.response_id + 1)
        self.assertTrue(self.sent.empty())
        await self.provider.cancel_response_if_current(audio.response_id)
        await self.next_sent("response.cancel")
        await self.emit(self.socket, "response.output_audio.delta", response_id="response-1",
                        delta=base64.b64encode(VOICE).decode())
        await self.emit(self.socket, "response.done", response={"id": "response-1", "status": "cancelled"})
        await self.event("interrupted")
        await self.speak()
        next_audio = await self.begin_output("response-2")
        self.assertGreater(next_audio.response_id, audio.response_id)

    async def test_new_speech_interrupts_audio_queued_after_generation_ends(self):
        port = self.server.sockets[0].getsockname()[1]
        mount = attach_voice(Capabilities(audio_input=True, audio_output=True),
                             {"AVI_LLAMA_REALTIME_URL": f"ws://127.0.0.1:{port}/v1/realtime"})
        clock = VirtualClock()
        clock.advancing.clear()
        transport = Gate()
        session = AvipSession(transport, SessionLimits(), mount.capabilities, provider=mount.provider,
                              monotonic=clock.monotonic, sleeper=clock.sleep)
        task = asyncio.create_task(session.run())
        sequence = 0

        async def send_speech(chunks):
            nonlocal sequence
            for pcm in chunks:
                await transport.inbox.put(("binary", _uplink(pcm, sequence, sequence * 20_000)))
                sequence += 1

        async def await_control(kind):
            async with asyncio.timeout(1):
                while True:
                    event = await transport.next_item()
                    if isinstance(event, dict):
                        self.assertEqual(event["type"], kind)
                        return event

        async def await_request():
            async with asyncio.timeout(1):
                while (message := await self.sent.get())["type"] != "response.create":
                    self.assertEqual(message["type"], "input_audio_buffer.append")

        try:
            start = _start()
            start["capabilities"]["response_cancel"] = True
            await transport.inbox.put(("text", start))
            await await_control("session.ready")
            socket = await self.upstream.get()
            await self.next_sent("session.update")
            await send_speech([VOICE] * 6 + [SILENCE] * 27)
            await await_request()
            await self.emit(socket, "response.created", response={"id": "first"})
            await self.emit(socket, "response.output_audio.delta", response_id="first",
                            delta=base64.b64encode(VOICE * 150).decode())
            await self.emit(socket, "response.done", response={"id": "first", "status": "completed"})
            await await_control("response.started")
            await await_control("response.ended")

            await send_speech([VOICE] * 3)
            await await_control("response.interrupted")
            await send_speech([VOICE] * 3 + [SILENCE] * 27)
            await await_request()
            await self.emit(socket, "response.created", response={"id": "second"})
            await self.emit(socket, "response.output_audio.delta", response_id="second",
                            delta=base64.b64encode(SILENCE * 3).decode())
            await await_control("response.started")
            clock.advancing.set()
            frame = unpack_frame(await asyncio.wait_for(transport.next_item(), 1))
            self.assertEqual(frame.payload, SILENCE)
        finally:
            await transport.inbox.put(None)
            await task
