"""Interrupt after PCM0. Hold cancel(0) for 90 ms across normal end0/start1.
After 12 PCM1 frames a genuine generation-0 interrupt must stop all 13 handles.
"""
import asyncio
import json
from pathlib import Path
import unittest

from websockets.asyncio.server import serve

from avi.core.avip_session import AvipSession
from avi.core.events import VoiceEvent
from avi.core.session import SessionLimits
from avi.protocols.avip import Capabilities
from test_avip_live_mount import Gate
from test_jev30_response_cancel import CancellableVoice


class CrossingTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancel_crosses_normal_completion(self):
        await self._exercise(accepted=False)

    async def test_accepted_cancel_with_delayed_duplicate_flush(self):
        await self._exercise(accepted=True)

    async def _exercise(self, accepted):
        provider, gate = CancellableVoice(), Gate()

        async def bridge(ws):
            await gate.inbox.put(("text", json.loads(await ws.recv())))
            await ws.send(json.dumps(await gate.next_item()))
            await provider.emit(VoiceEvent("audio", bytes(640), response_id=0))
            await ws.send(json.dumps(await gate.next_item()))
            await ws.send(await gate.next_item())
            cancel = json.loads(await ws.recv())
            self.assertEqual(cancel, {"protocol": "avip/1", "type": "response.cancel", "response_id": 0})
            if accepted:
                await gate.inbox.put(("text", cancel))
            else:
                await provider.emit(VoiceEvent("turn_complete", response_id=0))
            ended = await gate.next_item()
            self.assertEqual(ended["type"], "response.ended")
            await ws.send(json.dumps(ended))
            if accepted:
                delayed = await gate.next_item()
                self.assertEqual(delayed["generation"], 0)
            await provider.emit(VoiceEvent("audio", bytes(640 * 12), response_id=1))
            started = await gate.next_item()
            self.assertEqual(started["type"], "response.started")
            self.assertEqual(started["generation"], int(accepted))
            await ws.send(json.dumps(started))
            if not accepted:
                await asyncio.sleep(0.09)
                await gate.inbox.put(("text", cancel))
            for i in range(12):
                await ws.send(await gate.next_item())
                if accepted and i == 0:
                    for _ in range(2):
                        await ws.send(json.dumps(delayed))
            await provider.emit(VoiceEvent("interrupted", response_id=1))
            await ws.send(json.dumps(await gate.next_item()))
            flush = await gate.next_item()
            self.assertEqual(flush["generation"], int(accepted))
            await ws.send(json.dumps(flush))
            await ws.wait_closed()

        session = AvipSession(gate, SessionLimits(), Capabilities(audio_input=True, audio_output=True),
                              provider=provider)
        task = asyncio.create_task(session.run())
        try:
            async with serve(bridge, "127.0.0.1", 0) as server:
                port = server.sockets[0].getsockname()[1]
                proc = await asyncio.create_subprocess_exec(
                    "node", str(Path(__file__).with_name("cancel-crossing.mjs")), f"ws://127.0.0.1:{port}/",
                    str(int(accepted)), stdout=asyncio.subprocess.PIPE)
                output, _ = await asyncio.wait_for(proc.communicate(), 5)
                self.assertEqual(proc.returncode, 0)
                self.assertEqual(provider.cancelled, [0] if accepted else [])
                self.assertEqual(json.loads(output), {"played": 13, "stopped": 13})
        finally:
            await gate.inbox.put(None)
            await asyncio.wait_for(task, 1)
