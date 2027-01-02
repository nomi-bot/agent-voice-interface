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


async def check(directory, correct):
    live = LiveSession()
    provider = _provider(live)
    async with browser(directory, tone(500, 8000, 16000), provider, "duplex") as (driver, transport):
        async def observed(expected):
            line = (await driver.stdout.readline()).decode().strip()
            print(line, flush=True)
            assert line.split()[:1] == [expected], (expected, line)

        await uplink(live)
        await live.push(_audio_message(tone(1000, 1200)))
        await observed("overlap")
        while not live.uplink.empty():
            live.uplink.get_nowait()
        await uplink(live)
        await live.push(_audio_message(b"", interrupted=True))
        await observed("quiet")
        await live.push(_audio_message(tone(1000, 240)))
        await observed("guard")
        await live.push(_audio_message(tone(1000, 60), turn_complete=True))
        await live.push(_audio_message(tone(2000 if correct else 3000, 300), turn_complete=True))
        await observed("next" if correct else "wrong")
        assert provider.suppressed_audio_chunks == 2
    assert not transport.submissions


async def main():
    for correct in (False, True):
        with tempfile.TemporaryDirectory() as state:
            async with asyncio.timeout(20):
                await check(Path(state), correct)


if __name__ == "__main__":
    run(main)
