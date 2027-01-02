"""Pending voice delegation across a browser socket loss."""
import asyncio
from pathlib import Path
import tempfile

from avi.agents.hermes import HermesRun
from avi.core.lifecycle import AgentRunState
from avi.pairing import create_code
from browser_capture import browser, QUERY, run
from browser_duplex import tone, uplink
from test_gemini_live_provider import _provider
from test_paired_duplex_qualification import DELEGATE_TOOL, LiveSession


async def check(directory):
    live = LiveSession()
    async with browser(directory, tone(500, 12000, 16000), _provider(live), "reconnect") as (driver, transport):
        def send(value):
            driver.stdin.write((value + "\n").encode())

        async def expect(phase):
            line = (await driver.stdout.readline()).decode().strip()
            assert line == phase, (phase, line)
            print(phase, flush=True)

        send(create_code(directory))
        await uplink(live)
        await live.call("pending", DELEGATE_TOOL, query=QUERY)
        receipt = await live.responses.get()
        run_id = receipt["response"]["output"]["run_id"]
        task, _, correlation = transport.submissions[0]
        assert task.arguments == {"query": QUERY} and correlation == run_id
        print(run_id, flush=True)
        send(run_id)
        await expect("reconnected-pending")
        assert live.closed and len(transport.submissions) == 1
        transport.report = HermesRun(transport.report.handle, AgentRunState.COMPLETED, result="Amber")
        await expect("recovered")
        send(create_code(directory))
        await expect("denied")
    assert len(transport.submissions) == 1
    print("fake Hermes submissions=1")


async def main():
    with tempfile.TemporaryDirectory() as state:
        async with asyncio.timeout(25):
            await check(Path(state))


if __name__ == "__main__":
    run(main)
