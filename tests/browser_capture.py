"""Offline browser regression. Run with PYTHONPATH=src python tests/browser_capture.py."""
import asyncio
from array import array
from contextlib import asynccontextmanager
import math
import os
from pathlib import Path
import subprocess
import tempfile
import time
from unittest.mock import patch
import wave

import uvicorn

from avi.agents.hermes import HermesAgentAdapter
from avi.agents.hermes_durable import HermesDurableBackend
from avi.core.voice_delegation import DELEGATE_TOOL
from avi.local_gateway import open_runtime
from avi.main import app
from avi.pairing import Pairing
from test_jev27_hermes_adapter import FakeHermesTransport
from test_voice_gateway_delegation import DelegatingProvider

QUERY = "Please check the device status."
HOST = "127.0.0.1"
DRIVER = Path(__file__).with_name("browser-capture.cjs")


def fixture(directory):
    source = directory / "english.wav"
    subprocess.run(["/usr/bin/say", "-v", "Samantha", "-o", source,
                    "--data-format=LEI16@16000", QUERY], check=True, timeout=15)
    return read_speech(source)


def read_speech(source):
    with wave.open(str(source)) as wav:
        if (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) != (16000, 1, 2):
            raise ValueError("expected mono PCM16 at 16 kHz")
        frames = wav.getnframes()
        if not 8000 < frames < 80000:
            raise ValueError("unexpected speech duration")
        speech = wav.readframes(frames)
        if len(speech) != frames * 2:
            raise ValueError("truncated speech data")
    if max(envelope(speech)) < 100:
        raise ValueError("missing or silent English speech")
    return bytes(32000) + speech + bytes(16000)


def envelope(pcm):
    samples = array("h", pcm)
    return [math.sqrt(sum(x*x for x in samples[i:i+320]) / 320)
            for i in range(0, len(samples)-319, 320)]


def match(reference, received):
    # Cosine similarity over the entire 20 ms RMS contour including quiet margins.
    norm = math.hypot(*reference) * math.hypot(*received)
    if not norm:
        return 0, 0
    return max((sum(x * received[i+lag] for i, x in enumerate(reference)
                    if 0 <= i+lag < len(received)) / norm, lag)
               for lag in range(-25, 26))


def matched_tone(reference):
    # 1 kHz square wave with the source RMS in each complete 20 ms block.
    samples = array("h")
    for level in envelope(reference):
        amplitude = min(32767, round(level))
        samples.extend(([amplitude] * 8 + [-amplitude] * 8) * 20)
    return samples.tobytes().ljust(len(reference), b"\0")


def shape(samples):
    # Short-time autocorrelation captures spectral shape without phase alignment.
    values = [math.sumprod(samples[:-k], samples[k:]) for k in range(1, 49)]
    norm = math.hypot(*values) or 1
    return [v / norm for v in values]


def similarity(reference, received, lag):
    source, capture = array("h", reference), array("h", received)
    levels = envelope(reference)
    threshold = max(levels) * .05
    scores = []
    for i, level in enumerate(levels):
        if level <= threshold:
            continue
        a, b = i * 320, (i + lag) * 320
        if b < 0 or b + 320 > len(capture):
            scores.append(0)
        else:
            scores.append(math.sumprod(shape(source[a:a+320]), shape(capture[b:b+320])))
    return sum(scores) / len(scores) if scores else 0


def timing_spread(arrivals, chunks):
    # A constant startup delay cancels. A stall followed by catch-up does not.
    errors = []
    total = 0
    for stamp, chunk in zip(arrivals, chunks, strict=True):
        total += len(chunk)
        errors.append(stamp - arrivals[0] - total / 32000)
    return max(errors) - min(errors)


class Capture(DelegatingProvider):
    def __init__(self):
        super().__init__()
        self.arrivals = []

    async def send_audio(self, pcm):
        self.arrivals.append(time.monotonic())
        await super().send_audio(pcm)


@asynccontextmanager
async def browser(directory, payload, provider, *args, transport=None):
    file = directory / "fixture.wav"
    with wave.open(str(file), "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", ""))
        wav.writeframes(payload)
    if transport is None:
        transport = FakeHermesTransport()
    backend = HermesDurableBackend(HermesAgentAdapter(transport))
    default = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(application):
        async with default(application), open_runtime(
            directory, backend=backend, owner="fixture", scope="offline",
            queries=[QUERY], read_only=False, grant_seconds=60,
        ) as runtime:
            application.state.durable_runtime = runtime
            if args == ("reconnect",):
                application.state.pairing = Pairing(directory, runtime.credentials, 60)
            try:
                yield
            finally:
                if args == ("reconnect",):
                    del application.state.pairing
                del application.state.durable_runtime

    server = uvicorn.Server(uvicorn.Config(app, host=HOST, port=8000, log_level="warning",
                                           proxy_headers=False, timeout_graceful_shutdown=3))
    with patch.object(app.router, "lifespan_context", lifespan), patch(
        "avi.providers.gemini_live.GeminiLiveProvider", return_value=provider
    ):
        task = asyncio.create_task(server.serve())
        driver = None
        try:
            while not server.started:
                if task.done():
                    await task
                    raise RuntimeError("gateway did not start")
                await asyncio.sleep(.02)
            driver = await asyncio.create_subprocess_exec(
                "node", DRIVER, file, *args, stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE if args else None)
            yield driver, transport
        finally:
            try:
                if driver:
                    driver.stdin.close()
                    try:
                        status = await asyncio.wait_for(driver.wait(), 10)
                    except TimeoutError:
                        driver.kill()
                        await driver.wait()
                        raise
                    if status:
                        raise RuntimeError("browser failed")
            finally:
                server.should_exit = True
                await task


async def check(directory, reference, case, payload):
    provider = Capture()
    async with browser(directory, payload, provider) as (driver, transport):
        while sum(map(len, provider.audio)) < len(reference):
            if driver.returncode is not None:
                raise RuntimeError("browser exited before capture")
            await asyncio.sleep(.02)
        pcm = b"".join(provider.audio)
        received = envelope(pcm)
        score, lag = match(envelope(reference), received)
        waveform = similarity(reference, pcm, lag)
        spread = timing_spread(provider.arrivals, provider.audio)
        elapsed = provider.arrivals[-1] - provider.arrivals[0]
        print(f"{case} {elapsed=:.2f}s {score=:.3f} offset={20*lag}ms "
              f"{waveform=:.3f} spread={spread*1000:.1f}ms", flush=True)
        assert abs(elapsed - len(reference)/32000) < .5
        assert spread < .200
        contour = score >= .85 and abs(lag) <= 15
        matched = contour and waveform >= .70
        if matched:
            result = await provider.invoke("capture", DELEGATE_TOOL, {"query": QUERY})
            assert result["output"]["run_id"]
        if case == "silence":
            assert max(received) < 10 and score < .85
        elif case == "tone":
            assert contour and not matched
        else:
            assert matched
    print(f"fake Hermes submissions={len(transport.submissions)}", flush=True)
    assert len(transport.submissions) == int(case == "english")
    if case == "english":
        assert transport.submissions[0][0].arguments == {"query": QUERY}


async def main():
    with tempfile.TemporaryDirectory() as tmp:
        reference = fixture(Path(tmp))
        for case, payload in (("silence", bytes(len(reference))),
                              ("tone", matched_tone(reference)), ("english", reference)):
            with tempfile.TemporaryDirectory() as state:
                async with asyncio.timeout(25):
                    await check(Path(state), reference, case, payload)


def run(scenario):
    if not __debug__:
        raise RuntimeError("assertions required")
    with patch.dict(os.environ, {k: os.environ[k] for k in ("HOME", "PATH", "TMPDIR", "NODE_PATH")
                                 if k in os.environ}, clear=True):
        os.environ.update(GEMINI_API_KEY="fixture", GEMINI_LIVE_MODEL="fixture")
        asyncio.run(scenario())


if __name__ == "__main__":
    run(main)
