"""Drive the product AVIP route in process with a scripted voice peer."""

from dataclasses import replace
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from avi.agents.simulated_device import SimulatedDeviceBackend
from avi.core.durable_auth import LoopbackCredentials, RunPermission
from avi.core.durable_runs import DispatchError, DurableRunService
from avi.core.durable_runtime import DurableRuntime
from avi.core.durable_store import SQLiteRunStore
from avi.core.legacy_cutover import LegacyCutover
from avi.core.voice_delegation import DELEGATE_TOOL, RESULT_TOOL
from avi.core.voice_tool_journal import VoiceToolJournal
from avi.main import AVIP_CAPABILITIES, app
from avi.providers.mount import attach_voice
from avip_client.messages import session_start
from test_avip_websocket import connection, reply, send, send_frame
from test_voice_gateway_delegation import DelegatingProvider


class SimulatedDeviceTests(unittest.IsolatedAsyncioTestCase):
    async def test_status_round_trip(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        credentials = LoopbackCredentials()
        token = credentials.issue("sim", [RunPermission.SUBMIT, RunPermission.RESULT])
        store = SQLiteRunStore(root / "runs.sqlite")
        cutover = LegacyCutover(store)
        cutover.begin()
        await cutover.enable_durable()
        runs = DurableRunService(
            store, credentials, SimulatedDeviceBackend(battery_percent=37, connected=False),
            backend_scope="device-sim", admissions_open=True, legacy_cutover=cutover,
        )
        submit = self.enterContext(patch.object(
            SimulatedDeviceBackend, "submit", autospec=True,
            side_effect=SimulatedDeviceBackend.submit,
        ))
        runtime = DurableRuntime(
            credentials, runs, VoiceToolJournal(root / "calls.sqlite"), cutover,
            frozenset({"device.status"}),
        )
        provider = DelegatingProvider()
        voice = attach_voice(AVIP_CAPABILITIES, {"AVIP_MOCK_MEDIA": "1"})
        await self.enterAsyncContext(app.router.lifespan_context(app))
        self.enterContext(patch.object(app.state, "durable_runtime", runtime, create=True))
        self.enterContext(patch("avi.main.attach_voice", return_value=replace(voice, provider=provider)))
        async with connection() as (incoming, outgoing):
            self.assertEqual((await outgoing.get())["type"], "websocket.accept")
            await send_frame(incoming, text=session_start(
                request_id="start", device_id="headless-sim",
                capabilities={"audio_input": True, "audio_output": True, "durable_runs": True},
            ))
            ready = await reply(outgoing)
            self.assertEqual(ready["type"], "session.ready")
            self.assertFalse(ready["capabilities"]["robot_actions"])
            self.assertTrue(provider.delegation_enabled)
            args = {"query": "device.status"}
            denied = await provider.invoke("early", DELEGATE_TOOL, args)
            self.assertEqual(denied, {"error": {"code": "access_denied"}})
            await send(incoming, {"protocol": "avip/1", "type": "agent.run.authenticate", "token": token})
            self.assertEqual((await reply(outgoing))["type"], "agent.run.authenticated")
            receipt = await provider.invoke("submit", DELEGATE_TOOL, args)
            self.assertEqual(receipt["output"]["status"], "completed")
            run_id = receipt["output"]["run_id"]
            result = await provider.invoke("read", RESULT_TOOL, {"run_id": run_id})
            expected = "Simulated device: battery 37%, disconnected."
            self.assertEqual(result["output"]["result"], expected)
            await send(incoming, {"protocol": "avip/1", "type": "agent.run.result", "run_id": run_id})
            retained = await reply(outgoing)
            self.assertEqual(retained["result"], expected)
            self.assertEqual(retained["status"]["run_id"], run_id)

        # A new control connection must authenticate again and read the stored
        # result without submitting another device operation.
        async with connection() as (incoming, outgoing):
            self.assertEqual((await outgoing.get())["type"], "websocket.accept")
            await send_frame(incoming, text=session_start(
                request_id="reconnect", device_id="headless-sim",
                capabilities={"durable_runs": True},
            ))
            self.assertEqual((await reply(outgoing))["type"], "session.ready")
            request = {"protocol": "avip/1", "type": "agent.run.result", "run_id": run_id}
            await send(incoming, request)
            self.assertEqual((await reply(outgoing))["code"], "access_denied")
            await send(incoming, {"protocol": "avip/1", "type": "agent.run.authenticate", "token": token})
            self.assertEqual((await reply(outgoing))["type"], "agent.run.authenticated")
            await send(incoming, request)
            retained = await reply(outgoing)
            self.assertEqual(retained["status"]["run_id"], run_id)
            self.assertEqual(retained["status"]["state"], "completed")
            self.assertEqual(retained["result"], expected)
            self.assertTrue(retained["retained"])
        await runs.recover(startup=False)
        self.assertEqual(submit.call_count, 1)
        self.assertEqual(submit.call_args.kwargs["correlation_id"], run_id)
        with sqlite3.connect(root / "runs.sqlite") as db:
            self.assertEqual(db.execute("SELECT run_id, result FROM durable_runs").fetchall(), [(run_id, expected)])

    async def test_only_exact_status_is_supported_even_with_broader_gateway_approval(self):
        backend = SimulatedDeviceBackend(battery_percent=100, connected=True)
        for kind, args in (
            ("write", {"query": "device.status"}),
            ("read_only", {"query": "device.move"}),
            ("read_only", {"query": "device.status", "command": "other"}),
        ):
            with self.subTest(kind=kind, args=args), self.assertRaises(DispatchError) as caught:
                await backend.submit("sim", kind=kind, arguments=args, correlation_id="id")
            self.assertEqual(caught.exception.outcome, "unsupported")
        status = await backend.submit(
            "sim", kind="read_only", arguments={"query": "device.status"}, correlation_id="id",
        )
        self.assertEqual(status.result, "Simulated device: battery 100%, connected.")
        self.assertFalse(backend.cancellation)
        with self.assertRaises(DispatchError):
            await backend.cancel("sim", status.handle)
        self.assertIsNone(await backend.reconcile("sim", correlation_id="id", handle=None))

    def test_invalid_simulated_readings(self):
        for battery, connected in ((-1, True), (101, False), (True, False), (50, "yes")):
            with self.subTest(battery=battery, connected=connected), self.assertRaises(ValueError):
                SimulatedDeviceBackend(battery_percent=battery, connected=connected)
