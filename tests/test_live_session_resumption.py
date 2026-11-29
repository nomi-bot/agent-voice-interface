"""Offline Gemini connection renewal with the production provider event loop."""
import asyncio
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

from avi.providers.gemini_live import GeminiLiveProvider, live_connect_config
from test_gemini_live_provider import FakeSession, _Message, _audio_message, _pcm


def update(handle, resumable=True, *, away=False):
    return _Message(session_resumption_update=NS(new_handle=handle, resumable=resumable),
                    go_away=NS() if away else None)


async def until(predicate):
    async with asyncio.timeout(1):
        while not predicate():
            await asyncio.sleep(.001)


class ResumeTests(unittest.IsolatedAsyncioTestCase):
    async def provider(self):
        initial = FakeSession()
        provider = GeminiLiveProvider(env={"AVIP_GEMINI_RESUMPTION": "1"}, connector=AsyncMock(return_value=initial))
        await provider.start()
        self.addAsyncCleanup(provider.close)
        return provider, initial

    async def test_goaway_replaces_same_context_and_drops_gap_audio(self):
        provider, old = await self.provider()
        new = FakeSession()
        entered, release = asyncio.Event(), asyncio.Event()
        async def connect(handle):
            self.assertEqual(handle, "latest-secret")
            entered.set()
            await release.wait()
            return new
        with patch.object(provider, "_open_socket", connect):
            await old.push(update("old-secret"))
            await old.push(update("latest-secret", away=True))
            await asyncio.wait_for(entered.wait(), 1)
            await provider.send_audio(_pcm(9, 320))
            release.set()
            await until(lambda: provider.resumed_connections == 1)
            await provider.send_audio(_pcm(3, 320))
            await provider._wait_uplink_idle()
            self.assertEqual([a["data"] for a in new.audio], [_pcm(3, 320)])
            self.assertTrue(old.closed)
            self.assertEqual(provider.dropped_uplink_chunks, 1)
            await new.push(_audio_message(_pcm(1, 480), turn_complete=True))
            events = provider.events()
            self.assertEqual((await anext(events)).kind, "interrupted")
            self.assertEqual((await anext(events)).kind, "audio")
            self.assertEqual((await anext(events)).kind, "turn_complete")
            self.assertEqual(provider._state, "open")
            self.assertIsNone(provider._resume_handle)

    async def test_transient_send_break_never_replays_the_uncertain_frame(self):
        provider, old = await self.provider()
        new = FakeSession()
        with patch.object(provider, "_open_socket", AsyncMock(return_value=new)) as connect:
            await old.push(update("checkpoint"))
            await until(lambda: provider.resumption_updates == 1)
            old.fail_audio = ConnectionResetError()
            await provider.send_audio(_pcm(13, 320))
            await until(lambda: provider.resumed_connections == 1)
            await provider.send_audio(_pcm(2, 320))
            await until(lambda: len(new.audio) == 1)
            self.assertEqual(new.audio[0]["data"], _pcm(2, 320))
            connect.assert_awaited_once_with("checkpoint")

    async def test_live_sdk_disconnect_code_preserves_only_the_original_provider(self):
        try:
            from google.genai.errors import APIError
        except ImportError:
            self.skipTest("optional Live SDK")
        class ClosedSession(FakeSession):
            async def _receive(self):
                yield update("private-checkpoint")
                raise APIError(1006, {"message": "abnormal socket close"}, None)
        old = ClosedSession()
        first = GeminiLiveProvider(env={"AVIP_GEMINI_RESUMPTION": "1"}, connector=AsyncMock(return_value=old))
        self.addAsyncCleanup(first.close)
        second, _ = await self.provider()
        with patch.object(first, "_open_socket", AsyncMock(return_value=FakeSession())) as replace:
            await first.start()
            await until(lambda: first.resumed_connections == 1)
            replace.assert_awaited_once_with("private-checkpoint")
        self.assertIsNone(second._resume_handle)
        self.assertEqual(second.resume_attempts, 0)

    async def test_inflight_or_revoked_checkpoint_cannot_open_a_new_connection(self):
        for mode in ["revoked", "tool", "no-checkpoint"]:
            with self.subTest(mode=mode):
                provider, old = await self.provider()
                if mode != "no-checkpoint":
                    await old.push(update("formerly-safe"))
                if mode == "revoked":
                    await old.push(update(None, False))
                if mode == "tool":
                    await old.push(_Message(tool_call=NS(function_calls=[NS(id="call", name="avi_ack", args={})])))
                    await old.push(update("ambiguous-tool-checkpoint"))
                with patch.object(provider, "_open_socket", AsyncMock()) as reconnect:
                    await old.push(_Message(go_away=NS()))
                    await until(lambda: provider._state == "closed")
                    reconnect.assert_not_awaited()
                    self.assertIsNone(provider._resume_handle)

    async def test_failed_resume_has_bounded_attempts_and_redacted_fallback(self):
        provider, old = await self.provider()
        with patch.object(provider, "_open_socket", AsyncMock(side_effect=ConnectionResetError("secret-checkpoint"))) as replace:
            await old.push(update("secret-checkpoint", away=True))
            events = [event async for event in provider.events()]
            self.assertEqual(replace.await_count, 2)
            self.assertEqual(provider.resumed_connections, 0)
            self.assertEqual(events[-1].payload["code"], "go_away")
            self.assertNotIn("secret-checkpoint", repr(events))
            self.assertIsNone(provider._resume_handle)

    async def test_close_cancels_an_inflight_resume_without_resurrecting_the_session(self):
        provider, old = await self.provider()
        entered = asyncio.Event()
        async def wait_forever(handle):
            entered.set()
            await asyncio.Future()
        with patch.object(provider, "_open_socket", wait_forever):
            await old.push(update("checkpoint", away=True))
            await asyncio.wait_for(entered.wait(), 1)
            await asyncio.wait_for(provider.close(), 1)
        self.assertEqual(provider._state, "closed")
        self.assertTrue(old.closed)
        self.assertIsNone(provider._resume_handle)
        self.assertEqual(provider.resumed_connections, 0)

    def test_pinned_sdk_request_configuration(self):
        try:
            from google.genai import types
        except ImportError:
            self.skipTest("optional Live SDK")
        for name in ("resumable", "new_handle"):
            self.assertIn(name, types.LiveServerSessionResumptionUpdate.model_fields)
        config = live_connect_config("BLOCKING", enable_resumption=True, resume_handle="checkpoint")
        self.assertEqual(config.session_resumption.handle, "checkpoint")
        self.assertIsNone(config.session_resumption.transparent)
        self.assertIsNone(live_connect_config("BLOCKING").session_resumption)

    async def test_same_avip_handshake_and_following_audio_despite_stuck_old_sender(self):
        from avi.core.avip_session import AvipSession
        from avi.core.session import SessionLimits
        from avi.protocols.avip import Capabilities
        from test_avip_live_mount import Gate, _start, _uplink

        old, new = FakeSession(), FakeSession()
        old.block_send = asyncio.Event()
        provider = GeminiLiveProvider(env={"AVIP_GEMINI_RESUMPTION": "1"}, connector=AsyncMock(return_value=old))
        gate = Gate()
        driver = AvipSession(gate, SessionLimits(), Capabilities(audio_input=True, audio_output=True), provider=provider)
        with patch.object(provider, "_open_socket", AsyncMock(return_value=new)):
            running = asyncio.create_task(driver.run())
            try:
                await gate.inbox.put(("text", _start()))
                ready = await asyncio.wait_for(gate.next_item(), 1)
                self.assertEqual(ready["type"], "session.ready")
                await until(lambda: provider._state == "open")
                await gate.inbox.put(("binary", _uplink(_pcm(1, 320))))
                await until(lambda: not gate.inbox.qsize())
                await old.push(update("private-checkpoint", away=True))
                await until(lambda: provider.resumed_connections == 1)
                await gate.inbox.put(("binary", _uplink(_pcm(2, 320), sequence=1, timestamp=20000)))
                await until(lambda: bool(new.audio))
                self.assertEqual(new.audio[0]["data"], _pcm(2, 320))
                await new.push(_audio_message(_pcm(3, 480), turn_complete=True))
                await until(lambda: any(isinstance(x, bytes) for x in gate.sent))
                self.assertEqual(driver.session_id, ready["session_id"])
                self.assertEqual(sum(isinstance(x, dict) and x["type"] == "session.ready" for x in gate.sent), 1)
                self.assertNotIn("private-checkpoint", repr(gate.sent))
                self.assertIsNone(gate.closed)
            finally:
                await gate.inbox.put(None)
                await asyncio.wait_for(running, 1)

    async def test_real_pinned_sdk_performs_both_setup_handshakes_on_loopback(self):
        import json
        import os
        try:
            from google.genai import live
        except ImportError:
            self.skipTest("optional Live SDK")
        from websockets.asyncio.client import connect
        from websockets.asyncio.server import serve

        setups = []
        payload = []
        async def local_peer(ws):
            setup = json.loads(await ws.recv())["setup"]
            setups.append(setup)
            await ws.send(json.dumps({"setupComplete": {"sessionId": "synthetic"}}))
            if len(setups) == 1:
                await ws.send(json.dumps({"sessionResumptionUpdate": {"resumable": True, "newHandle": "opaque"}}))
                await ws.send(json.dumps({"goAway": {"timeLeft": "4s"}}))
            else:
                payload.append(json.loads(await ws.recv()))
            await ws.wait_closed()

        env = {"AVIP_GEMINI_RESUMPTION": "1", "GEMINI_API_KEY": "synthetic", "GEMINI_LIVE_MODEL": "local-test"}
        provider = GeminiLiveProvider(env=env)
        async with serve(local_peer, "127.0.0.1", 0) as server:
            url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/local"
            # Redirect only the SDK dial in this test; preserve its serializers,
            # real socket, setupComplete processing, AsyncSession and teardown.
            # genai also constructs HTTP clients. Keep ambient proxy and
            # provider settings outside this local synthetic contract test.
            with patch.dict(os.environ, {"NO_PROXY": "127.0.0.1"}, clear=True), \
                    patch.object(live, "ws_connect", lambda *a, **kw: connect(url)):
                try:
                    await provider.start()
                    await until(lambda: provider.resumed_connections == 1)
                    await provider.send_audio(_pcm(1, 320))
                    await until(lambda: bool(payload))
                    self.assertEqual(setups[0]["sessionResumption"], {})
                    self.assertEqual(setups[1]["sessionResumption"], {"handle": "opaque"})
                    self.assertEqual(setups[0]["model"], setups[1]["model"])
                    self.assertEqual(setups[0]["tools"], setups[1]["tools"])
                    self.assertEqual(payload[0]["realtime_input"]["audio"]["mime_type"], "audio/pcm;rate=16000")
                finally:
                    await provider.close()

    async def test_completed_tool_turn_requires_fresh_checkpoint_and_is_never_resent(self):
        provider, old = await self.provider()
        await old.push(update("pre-tool"))
        await old.push(_Message(tool_call=NS(function_calls=[NS(id="bounded-task", name="avi_ack", args={})])))
        events = provider.events()
        self.assertEqual((await anext(events)).kind, "tool_call")
        await provider.tool_result("bounded-task", {"ok": True})
        await old.push(update("before-turn-end"))
        await old.push(_audio_message(_pcm(1, 480), turn_complete=True))
        self.assertEqual((await anext(events)).kind, "audio")
        self.assertEqual((await anext(events)).kind, "turn_complete")
        self.assertIsNone(provider._resume_handle)
        new = FakeSession()
        with patch.object(provider, "_open_socket", AsyncMock(return_value=new)) as reconnect:
            await old.push(update("fresh-after-tool", away=True))
            await until(lambda: provider.resumed_connections == 1)
            reconnect.assert_awaited_once_with("fresh-after-tool")
            self.assertEqual(len(old.tools), 1)
            self.assertEqual(new.tools, [])

    async def test_uncertain_cancel_write_disallows_recovery_to_the_pre_cancel_checkpoint(self):
        from avi.providers.gemini_live import ProviderSessionError
        provider, old = await self.provider()
        await old.push(update("before-cancel"))
        await old.push(_audio_message(_pcm(1, 480)))
        self.assertEqual((await anext(provider.events())).kind, "audio")
        entered, release = asyncio.Event(), asyncio.Event()
        async def stall(**kwargs):
            entered.set()
            await release.wait()
            raise BrokenPipeError()
        with patch.object(old, "send_client_content", stall), patch.object(provider, "_open_socket", AsyncMock()) as reconnect:
            cancel = asyncio.create_task(provider.cancel_response())
            try:
                await asyncio.wait_for(entered.wait(), 1)
                await old.push(update("during-cancel", away=True))
                await until(lambda: provider._state == "closed")
                reconnect.assert_not_awaited()
            finally:
                release.set()
                with self.assertRaises(ProviderSessionError):
                    await cancel

    async def test_failed_old_teardown_never_dials_a_replacement(self):
        provider, old = await self.provider()
        await old.push(update("previous"))
        await until(lambda: provider.resumption_updates == 1)
        old.fail_audio = ConnectionResetError()
        # First close fails without waking receive; terminal cleanup retries.
        close = AsyncMock(side_effect=[OSError("failed old close"), None])
        with patch.object(old, "close", close), patch.object(provider, "_open_socket", AsyncMock()) as reconnect:
            await provider.send_audio(_pcm(1, 320))
            await until(lambda: provider._state == "closed")
            reconnect.assert_not_awaited()
            self.assertEqual(provider.resumed_connections, 0)
            self.assertEqual(close.await_count, 2)
            self.assertIsNone(provider._session)

    async def test_old_receive_that_ignores_successful_close_cannot_starve_new_reader(self):
        provider, old = await self.provider()
        await old.push(update("previous"))
        await until(lambda: provider.resumption_updates == 1)
        old.fail_audio = ConnectionResetError()
        new = FakeSession()
        with patch.object(old, "close", AsyncMock()), patch.object(provider, "_open_socket", AsyncMock(return_value=new)):
            await provider.send_audio(_pcm(1, 320))
            await until(lambda: provider.resumed_connections == 1)
            await new.push(_audio_message(_pcm(2, 480), turn_complete=True))
            events = provider.events()
            self.assertEqual((await asyncio.wait_for(anext(events), 1)).kind, "interrupted")
            self.assertEqual((await asyncio.wait_for(anext(events), 1)).kind, "audio")
            self.assertEqual((await asyncio.wait_for(anext(events), 1)).kind, "turn_complete")

    async def test_abandoned_control_writes_remain_ineligible_after_an_unrelated_completed_turn(self):
        for operation in ("tool", "cancel"):
            with self.subTest(operation=operation):
                provider, old = await self.provider()
                await old.push(update("previous"))
                events = provider.events()
                entered = asyncio.Event()
                async def hanging_write(**kwargs):
                    entered.set()
                    await asyncio.Future()
                if operation == "tool":
                    await old.push(_Message(tool_call=NS(function_calls=[NS(id="call", name="avi_ack", args={})])))
                    self.assertEqual((await anext(events)).kind, "tool_call")
                    call = provider.tool_result("call", {"ok": True})
                    method = "send_tool_response"
                else:
                    await old.push(_audio_message(_pcm(1, 480)))
                    self.assertEqual((await anext(events)).kind, "audio")
                    call = provider.cancel_response()
                    method = "send_client_content"
                with patch.object(old, method, hanging_write):
                    task = asyncio.create_task(call)
                    await asyncio.wait_for(entered.wait(), 1)
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                await old.push(_audio_message(_pcm(2, 480), turn_complete=True))
                with patch.object(provider, "_open_socket", AsyncMock()) as reconnect:
                    await old.push(update("later", away=True))
                    await until(lambda: provider._state == "closed")
                    reconnect.assert_not_awaited()
