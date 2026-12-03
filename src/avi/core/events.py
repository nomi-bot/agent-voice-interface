from dataclasses import dataclass
from typing import Any, Literal

from avi.agents.base import RunStatus

TurnState = Literal["idle", "user_speaking", "responding"]
TurnArbitrationPolicy = Literal["wait_for_turn_complete", "interrupt", "client_only"]


@dataclass(frozen=True)
class VoiceEvent:
    kind: Literal["audio", "interrupted", "tool_call", "turn_complete", "error"]
    payload: bytes | dict[str, Any] | None = None
    turn_id: str | None = None
    response_id: str | int | None = None


@dataclass(frozen=True)
class AgentNotification:
    """Asynchronous agent run update ready for client delivery or voice injection."""

    run_id: str
    status: RunStatus
    summary: str | None = None
    cursor: int | None = None
