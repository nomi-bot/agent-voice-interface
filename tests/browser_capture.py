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
        speech = wav.readframes(wav.getnframes())
    if not 16000 < len(speech) < 160000 or max(envelope(speech)) < 100:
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


class Capture(DelegatingProvider):
    async def send_audio(self, pcm):
        if not self.audio:
            self.first = time.monotonic()
        await super().send_audio(pcm)
        self.last = time.monotonic()


async def check(directory, reference, silent):
    file = directory / "fixture.wav"
    with wave.open(str(file), "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", ""))
        wav.writeframes(bytes(len(reference)) if silent else reference)
    transport = FakeHermesTransport()
    backend = HermesDurableBackend(HermesAgentAdapter(transport))
    provider = Capture()
    default = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(application):
        async with default(application), open_runtime(
            directory, backend=backend, owner="fixture", scope="offline",
            queries=[QUERY], read_only=False, grant_seconds=60,
        ) as runtime:
            application.state.durable_runtime = runtime
            try:
                yield
            finally:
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
                "node", DRIVER, file, stdin=asyncio.subprocess.PIPE)
            while sum(map(len, provider.audio)) < len(reference):
                if driver.returncode is not None:
                    raise RuntimeError("browser exited before capture")
                await asyncio.sleep(.02)
            received = envelope(b"".join(provider.audio))
            score, lag = match(envelope(reference), received)
            elapsed = provider.last - provider.first
            print(f"{silent=} {elapsed=:.2f}s {score=:.3f} offset={20*lag}ms", flush=True)
            assert abs(elapsed - len(reference)/32000) < .5
            matched = score >= .85 and abs(lag) <= 15
            if matched:
                result = await provider.invoke("capture", DELEGATE_TOOL, {"query": QUERY})
                assert result["output"]["run_id"]
            if silent:
                assert max(received) < 10 and score < .85
            else:
                assert matched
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
    print(f"fake Hermes submissions={len(transport.submissions)}", flush=True)
    assert len(transport.submissions) == int(not silent)
    if not silent:
        assert transport.submissions[0][0].arguments == {"query": QUERY}


async def main():
    with tempfile.TemporaryDirectory() as tmp:
        reference = fixture(Path(tmp))
        for silent in (True, False):
            with tempfile.TemporaryDirectory() as state:
                async with asyncio.timeout(25):
                    await check(Path(state), reference, silent)


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("assertions required")
    with patch.dict(os.environ, {k: os.environ[k] for k in ("HOME", "PATH", "TMPDIR", "NODE_PATH")
                                 if k in os.environ}, clear=True):
        os.environ.update(GEMINI_API_KEY="fixture", GEMINI_LIVE_MODEL="fixture")
        asyncio.run(main())
