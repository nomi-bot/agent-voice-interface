"""Offline, muted Chrome duplex acceptance. Run directly with PYTHONPATH=src."""
import asyncio
from array import array
import math
from pathlib import Path
import tempfile

from browser_capture import browser, run
from test_gemini_live_provider import _audio_message, _provider
from test_paired_duplex_qualification import LiveSession


def tone(hz, ms, rate=24000):
    return array("h", (round(8000 * math.sin(2 * math.pi * hz * i / rate))
                       for i in range(rate * ms // 1000))).tobytes()


async def uplink(live):
    while True:
        audio = await live.uplink.get()
        assert audio["mime_type"] == "audio/pcm;rate=16000"
        samples = array("h", audio["data"])
        if len(samples) == 320:
            # 500 Hz at provider ingress, independent of phase and gain.
            x, y = (sum(v * fn(math.pi * i / 16) for i, v in enumerate(samples))
                    for fn in (math.sin, math.cos))
            if math.hypot(x, y) / len(samples) > 100:
                return


class ForcedExit(Exception):
    """Exercise teardown while the browser is still streaming."""


async def check(directory, case):
    live = LiveSession()
    provider = _provider(live)
    async with browser(directory, tone(500, 8000, 16000), provider, "duplex", case) as (driver, transport):
        async def observed(expected):
            line = (await driver.stdout.readline()).decode().strip()
            print(case, line, flush=True)
            assert line.split()[:1] == [expected], (expected, line)

        await uplink(live)
        await live.push(_audio_message(tone(1000, 65 if case == "short" else 1200)))
        if case == "disjoint":
            await observed("disjoint")
            assert not transport.submissions
            raise ForcedExit(driver, live)
        await observed("overlap")
        if case == "late":
            await observed("ended")
        while not live.uplink.empty():
            live.uplink.get_nowait()
        await uplink(live)
        await live.push(_audio_message(b"", interrupted=True))
        if case in ("short", "late"):
            await observed("insufficient")
            assert not transport.submissions
            return
        await observed("quiet")
        await live.push(_audio_message(tone(1000, 240)))
        await observed("guard")
        await live.push(_audio_message(tone(1000, 60), turn_complete=True))
        if case == "stale":
            await live.push(_audio_message(tone(1000, 120)))
        hz = 3000 if case == "wrong" else 2000
        await live.push(_audio_message(tone(hz, 300), turn_complete=True))
        await observed(case)
        assert provider.suppressed_audio_chunks == 2
    assert not transport.submissions


async def main():
    for case in ("disjoint", "short", "late", "stale", "wrong", "next"):
        with tempfile.TemporaryDirectory() as state:
            async with asyncio.timeout(20):
                try:
                    await check(Path(state), case)
                except ForcedExit as exc:
                    driver, live = exc.args
                    assert case == "disjoint" and driver.returncode == 0 and live.closed
                    print("forced cleanup passed", flush=True)
        assert not Path(state).exists()


if __name__ == "__main__":
    run(main)
