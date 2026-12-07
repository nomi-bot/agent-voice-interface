from dataclasses import dataclass
from typing import Any, Literal


@dataclass(frozen=True)
class VoiceEvent:
    kind: Literal["audio", "interrupted", "tool_call", "turn_complete", "error"]
    payload: bytes | dict[str, Any] | None = None
    turn_id: str | None = None
    response_id: str | int | None = None
