"""Pending voice delegation across a browser socket loss."""
import asyncio
from pathlib import Path
import tempfile
import time
from unittest.mock import patch

from avi.agents.hermes import HermesRun
from avi.core.durable_store import SQLiteRunStore
from avi.core.lifecycle import AgentRunState
from avi.pairing import create_code
from browser_capture import browser, run
from browser_duplex import tone, uplink
from test_gemini_live_provider import _provider
from test_jev27_hermes_adapter import FakeHermesTransport
from test_paired_duplex_qualification import DELEGATE_TOOL, LiveSession


class TwoRuns(FakeHermesTransport):
    def __init__(self):
        super().__init__()
        self.reports = {}

    async def submit(self, task, context, correlation_id):
        self.submissions.append((task, context, correlation_id))
        handle = f"remote-{len(self.submissions)}"
        self.reports[handle] = HermesRun(handle, AgentRunState.RUNNING)
        return self.reports[handle]

    async def status(self, handle, context):
        return self.reports[handle]


async def check(directory, factory):
    live = LiveSession()
    offset = 0
    store = SQLiteRunStore(directory / "runs.sqlite3", clock=lambda: time.time() + offset)
    factory.return_value = store
    transport = TwoRuns()
    async with browser(directory, tone(500, 12000, 16000), _provider(live),
                       "reconnect", transport=transport) as (driver, _):
        def send(value):
            driver.stdin.write((value + "\n").encode())

        async def expect(phase):
            line = (await driver.stdout.readline()).decode().strip()
            assert line == phase, (phase, line)
            print(phase, flush=True)

        send(create_code(directory))
        await uplink(live)
        ids = []
        for index, query in enumerate(("What color is the status light?", "What is the device color?")):
            await live.call(f"pending-{index}", DELEGATE_TOOL, query=query)
            receipt = await live.responses.get()
            run_id = receipt["response"]["output"]["run_id"]
            task, _, correlation = transport.submissions[index]
            assert task.arguments == {"query": query} and correlation == run_id
            assert run_id not in ids
            ids.append(run_id)
            print(run_id, flush=True)
            send(run_id)
        await expect("reconnected-pending")
        assert live.closed and len(transport.submissions) == 2
        for handle, result in zip(transport.reports, ("Amber", None), strict=True):
            transport.reports[handle] = HermesRun(handle, AgentRunState.COMPLETED, result=result)
        await expect("recovered")
        send(create_code(directory))
        await expect("denied")
        # Advance only the disposable store clock, leaving pairing expiry untouched.
        offset = store.retention.results_ttl + 1
        send("expired")
        await expect("unavailable")
    assert [entry[2] for entry in transport.submissions] == ids
    print("fake Hermes submissions=1 per ID")


async def main():
    with tempfile.TemporaryDirectory() as state:
        async with asyncio.timeout(25):
            with patch("avi.local_gateway.SQLiteRunStore") as factory:
                await check(Path(state), factory)


if __name__ == "__main__":
    run(main)
