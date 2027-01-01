"""AVIP v1 session handshake.

The pure helpers below do not open sockets. ``/ws/avip`` uses them; the legacy
``/ws`` control protocol does not.
"""

from dataclasses import asdict, dataclass, fields
import re


PROTOCOL = "avip/1"
SESSION_START = "session.start"
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_START_FIELDS = {
    "protocol", "type", "request_id", "session_id", "device_id", "capabilities",
}
_ERROR_CODES = frozenset({
    "invalid_message",
    "unsupported_protocol",
    "unsupported_message_type",
    "session_already_started",
    "invalid_frame",
    "unsupported_codec",
    "frame_too_large",
    "sequence_anomaly",
    "timestamp_regression",
    "queue_full",
    "access_denied",
    "request_conflict",
    "admissions_closed",
    "invalid_cursor",
    "operation_unsupported",
    "operation_failed",
    "outcome_uncertain",
})
_ERROR_FIELDS = frozenset(_START_FIELDS | {
    "magic",
    "version",
    "direction",
    "codec",
    "reserved",
    "sequence",
    "timestamp_us",
    "payload",
    "header",
    "run_id",
    "response_id",
    "kind",
    "arguments",
    "after_cursor",
})


class ProtocolError(ValueError):
    """Stable validation failure without reflecting untrusted message contents."""

    def __init__(self, code: str, field: str | None = None):
        self.code = code
        self.field = field
        super().__init__(code if field is None else f"{code}: {field}")


@dataclass(frozen=True)
class Capabilities:
    """Optional features, disabled unless both peers advertise support.

    Negotiation is not authorization. In v0.1, robot_actions can describe only
    mock/simulated actions; no negotiated bit grants physical actuation.
    """

    audio_input: bool = False
    audio_output: bool = False
    camera: bool = False
    display: bool = False
    robot_actions: bool = False
    voice_path_report: bool = False
    playback_truncation_notice: bool = False
    response_cancel: bool = False
    durable_runs: bool = False
    durable_run_discovery: bool = False
    ordered_response_audio: bool = False
    response_generation: bool = False


_CAPABILITY_NAMES = tuple(field.name for field in fields(Capabilities))


@dataclass(frozen=True)
class SessionStart:
    request_id: str
    device_id: str
    capabilities: Capabilities


def validate_identifier(value: object, field: str) -> str:
    if not isinstance(value, str) or _IDENTIFIER.fullmatch(value) is None:
        raise ProtocolError("invalid_message", field)
    return value


def parse_session_start(message: object) -> SessionStart:
    """Validate an already-decoded JSON handshake into an immutable value.

    Unknown envelope fields fail closed. Unknown optional boolean capabilities
    are ignored, so newer clients cannot enable features on an older gateway.
    Device identifiers are labels, never authenticated identities.
    """
    if not isinstance(message, dict) or set(message) != _START_FIELDS:
        raise ProtocolError("invalid_message")
    if message["protocol"] != PROTOCOL:
        raise ProtocolError("unsupported_protocol", "protocol")
    if message["type"] != SESSION_START:
        raise ProtocolError("unsupported_message_type", "type")
    if message["session_id"] is not None:
        raise ProtocolError("invalid_message", "session_id")
    request_id = validate_identifier(message["request_id"], "request_id")
    device_id = validate_identifier(message["device_id"], "device_id")
    capabilities = message["capabilities"]
    if not isinstance(capabilities, dict) or any(
        not isinstance(name, str) or type(value) is not bool
        for name, value in capabilities.items()
    ):
        raise ProtocolError("invalid_message", "capabilities")
    return SessionStart(
        request_id=request_id,
        device_id=device_id,
        capabilities=Capabilities(**{
            name: capabilities.get(name, False) for name in _CAPABILITY_NAMES
        }),
    )


def is_session_start(message: object) -> bool:
    """Return whether this value is a session-start attempt.

    This checks only ``type``. It does not validate the envelope. A second
    attempt on an open connection is rejected without being applied.
    """
    return isinstance(message, dict) and message.get("type") == SESSION_START


def error_envelope(error: ProtocolError) -> dict:
    """Build a server-authored error envelope.

    ``code`` and ``field`` are copied only from closed allowlists. The list
    covers handshake failures and media-frame failures, including ``queue_full``.
    Exception text and every client-supplied value are omitted.
    ``session_already_started`` is a connection-lifecycle code; the parser does
    not raise it. Unknown codes become ``invalid_message`` with a null field.
    """
    code = error.code if isinstance(error.code, str) and error.code in _ERROR_CODES else None
    field = error.field if isinstance(error.field, str) and error.field in _ERROR_FIELDS else None
    return {
        "protocol": PROTOCOL,
        "type": "error",
        "code": error.code if code is not None else "invalid_message",
        "field": field if code is not None else None,
    }


def negotiate_capabilities(requested: Capabilities, available: Capabilities) -> Capabilities:
    """Select only features requested by the client and supported by the gateway."""
    accepted = {name: getattr(requested, name) and getattr(available, name) for name in _CAPABILITY_NAMES}
    if not (accepted["audio_input"] or accepted["audio_output"]):
        accepted["voice_path_report"] = False
    if not accepted["audio_output"]:
        accepted["response_cancel"] = False
        accepted["playback_truncation_notice"] = False
    if not accepted["response_cancel"]:
        accepted["ordered_response_audio"] = False
    if not accepted["ordered_response_audio"]:
        accepted["response_generation"] = False
    if not accepted["durable_runs"]:
        accepted["durable_run_discovery"] = False
    return Capabilities(**accepted)


def response_interrupted(generation: int) -> dict:
    """Tell the client to flush one playback generation.

    ``protocol`` is the AVIP version. ``generation`` is the generation that
    was playing. Audio sent after this message is the next generation. The
    payload has no PCM and no provider detail.
    """

    if type(generation) is not int or not 0 <= generation <= 1_000_000:
        raise ValueError("generation")
    return {
        "protocol": PROTOCOL,
        "type": "response.interrupted",
        "generation": generation,
    }


def session_ready(start: SessionStart, session_id: str, available: Capabilities) -> dict:
    """Build a correlated reply using an identifier allocated by the gateway.

    This pure contract helper does not create a live session or wire up a provider.
    Callers must advertise actual enabled support, not planned capabilities.
    """
    capabilities = asdict(negotiate_capabilities(start.capabilities, available))
    for extension in ("durable_runs", "durable_run_discovery", "response_cancel",
                      "voice_path_report", "playback_truncation_notice", "ordered_response_audio",
                      "response_generation"):
        if not capabilities[extension]:
            del capabilities[extension]
    return {
        "protocol": PROTOCOL,
        "type": "session.ready",
        "request_id": start.request_id,
        "session_id": validate_identifier(session_id, "session_id"),
        "capabilities": capabilities,
    }
