"""An in-memory device snapshot for offline durable-run simulations."""

from dataclasses import dataclass

from avi.core.durable_runs import DispatchError
from avi.core.durable_store import JsonValue, Observation
from avi.core.lifecycle import AgentRunState
from avi.core.voice_delegation import READ_ONLY


@dataclass(frozen=True)
class SimulatedDeviceBackend:
    battery_percent: int
    connected: bool
    cancellation = False

    def __post_init__(self) -> None:
        if type(self.battery_percent) is not int or not 0 <= self.battery_percent <= 100:
            raise ValueError("Expected an integer battery percentage from 0 to 100")
        if type(self.connected) is not bool:
            raise ValueError("Expected a boolean connection state")

    async def submit(
        self, owner: str, *, kind: str, arguments: dict[str, JsonValue], correlation_id: str,
    ) -> Observation:
        if kind != READ_ONLY or arguments != {"query": "device.status"}:
            raise DispatchError("unsupported")
        state = "connected" if self.connected else "disconnected"
        return Observation(
            correlation_id, AgentRunState.COMPLETED,
            result=f"Simulated device: battery {self.battery_percent}%, {state}.",
        )

    async def reconcile(
        self, owner: str, *, correlation_id: str, handle: str | None,
    ) -> None:
        # Only the run store retains results. Never invent a lost observation.
        return None

    async def cancel(self, owner: str, handle: str) -> None:
        raise DispatchError("unsupported")
