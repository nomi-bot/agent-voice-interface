"""Loopback gateway for the browser pairing isolation regression."""

from contextlib import asynccontextmanager
import os
from pathlib import Path
import sys

import uvicorn

from avi.agents.simulated_device import SimulatedDeviceBackend
from avi.local_gateway import open_runtime
from avi.main import app
from avi.pairing import Pairing


directory = Path(sys.argv[1])
lifetime = int(sys.argv[2])
default_lifespan = app.router.lifespan_context


class CountingBackend(SimulatedDeviceBackend):
    async def submit(self, owner, *, kind, arguments, correlation_id):
        with (directory / "submissions").open("a") as log:
            log.write(f"{correlation_id}\n")
        return await super().submit(owner, kind=kind, arguments=arguments, correlation_id=correlation_id)

    async def close(self):
        pass


@asynccontextmanager
async def lifespan(application):
    async with default_lifespan(application), open_runtime(
        directory, backend=CountingBackend(battery_percent=37, connected=False),
        owner="fixture", scope="simulator", queries=["device.status"], read_only=False,
        grant_seconds=lifetime,
    ) as runtime:
        application.state.durable_runtime = runtime
        if "--manual-only" not in sys.argv:
            application.state.pairing = Pairing(directory, runtime.credentials, lifetime)
        yield


if __name__ == "__main__":
    for name in ("GEMINI_API_KEY", "GEMINI_LIVE_MODEL", "AVI_LLAMA_REALTIME_URL"):
        os.environ.pop(name, None)
    os.environ["AVIP_MOCK_MEDIA"] = "1"
    app.router.lifespan_context = lifespan
    uvicorn.run(app, host="127.0.0.1", port=8000, access_log=False, proxy_headers=False)
