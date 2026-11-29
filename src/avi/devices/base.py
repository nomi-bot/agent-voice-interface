"""Gateway-side DeviceAction port (ADR-006, ADR-010).

Audio capture/playback (microphone, speaker, play_audio, stop_playback) belongs
in Client SDKs, not on the gateway. This port represents typed action requests
and status queries dispatched to a client-side bridge, which independently
validates allowlists, permissions and safety. Physical actuation is excluded in v0.1.
"""

from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

ActionStatus = Literal[
    "accepted", "running", "completed", "rejected", "cancelled", "failed"
]


@dataclass(frozen=True)
class DeviceActionCapabilities:
    simulated_actions: bool = False
    status: bool = False
    cancellation: bool = False
    allowed_actions: tuple[str, ...] = ()


@dataclass(frozen=True)
class DeviceActionRequest:
    action_id: str
    action_type: str
    parameters: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DeviceActionResult:
    action_id: str
    status: ActionStatus
    detail: str | None = None


class DeviceActionAdapter(Protocol):
    capabilities: DeviceActionCapabilities

    async def request_action(self, request: DeviceActionRequest) -> DeviceActionResult: ...
    async def action_status(self, action_id: str) -> DeviceActionResult: ...
    async def cancel_action(self, action_id: str) -> DeviceActionResult: ...
    async def close(self) -> None: ...
