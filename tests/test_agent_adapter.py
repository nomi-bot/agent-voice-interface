import asyncio
import unittest

from avi.agents.mock import MockAgentAdapter
from avi.devices.base import (
    DeviceActionCapabilities,
    DeviceActionRequest,
    DeviceActionResult,
)


class AgentTests(unittest.IsolatedAsyncioTestCase):
    async def test_completion(self):
        agent = MockAgentAdapter(delay=0)
        run = await agent.submit("hello")
        await asyncio.sleep(0.01)
        self.assertEqual((await agent.status(run.id)).result, "Mock completed: hello")
        await agent.close()

    async def test_cancel_and_cleanup(self):
        agent = MockAgentAdapter(delay=60)
        run = await agent.submit("long task")
        await agent.close()
        self.assertEqual((await agent.status(run.id)).status, "cancelled")
        self.assertTrue(all(task.done() for task in agent._tasks.values()))

    async def test_validation_and_limit(self):
        agent = MockAgentAdapter(delay=60, max_runs=1)
        with self.assertRaises(ValueError):
            await agent.submit(" ")
        await agent.submit("first")
        with self.assertRaises(ValueError):
            await agent.submit("second")
        await agent.close()

    async def test_failed_execution_updates_run_status(self):
        agent = MockAgentAdapter(delay=0)
        original_sleep = asyncio.sleep

        async def broken_sleep(_delay):
            raise RuntimeError("boom")

        asyncio.sleep = broken_sleep
        try:
            run = await agent.submit("fail me")
            await original_sleep(0.01)
            status = await agent.status(run.id)
            self.assertEqual(status.status, "failed")
            self.assertEqual(status.result, "boom")
        finally:
            asyncio.sleep = original_sleep
            await agent.close()

    async def test_close_cancels_multiple_runs_concurrently(self):
        agent = MockAgentAdapter(delay=60, max_runs=8)
        runs = [await agent.submit(f"task-{i}") for i in range(6)]
        await agent.close()
        for run in runs:
            self.assertEqual((await agent.status(run.id)).status, "cancelled")

    def test_device_action_contracts_are_typed_and_safe_by_default(self):
        caps = DeviceActionCapabilities()
        self.assertFalse(caps.simulated_actions)
        self.assertEqual(caps.allowed_actions, ())
        req = DeviceActionRequest(action_id="act-1", action_type="nod")
        res = DeviceActionResult(action_id=req.action_id, status="rejected", detail="not allowed")
        self.assertEqual(res.status, "rejected")
