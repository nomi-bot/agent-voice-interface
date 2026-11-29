"""Gemini Live adapter for the ``VoiceProvider`` port.

``/ws/avip`` constructs this class when ``GEMINI_API_KEY`` and
``GEMINI_LIVE_MODEL`` are both set. Otherwise the socket keeps
``MockMediaSink`` and the 16 kHz PCM mirror. The API key stays in the server
environment. This module does not load a dotenv file.

``GEMINI_API_KEY`` and ``GEMINI_LIVE_MODEL`` follow the spike: a missing key
does not call the network, a key without a model fails closed, and
``GOOGLE_API_KEY`` is not a credential. Model ids are not embedded here.
Opt-in resumption checkpoints stay in one provider instance. Audio and keys are not written.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass
import json
import logging
import os
from typing import Any

from avi.core.events import VoiceEvent
from avi.providers.base import TokenUsage, VoiceCapabilities
from avi.providers.gemini_live_spike import (
    INPUT_SAMPLE_RATE_HZ,
    OUTPUT_SAMPLE_RATE_HZ,
    ModelUnconfigured,
    SmokeStatus,
    assert_sdk_pin,
    plan_smoke,
    redact,
)
from avi.providers.resample import StreamingResampler


logger = logging.getLogger(__name__)

AVIP_SAMPLE_RATE_HZ = INPUT_SAMPLE_RATE_HZ
TOOL_NAME = "avi_ack"
# There is no Live RPC named cancel_response. This client content message
# is the interrupt the adapter sends. A credentialed smoke can confirm the
# selected model accepts it; this module does not embed a model id.
CANCEL_SIGNAL = "send_client_content(turns=None, turn_complete=True)"
_TOOL_BEHAVIORS = frozenset({"BLOCKING", "NON_BLOCKING"})
_MAX_UPLINK_CHUNKS = 8
_MAX_UPLINK_CHUNK_BYTES = 32_000
_MAX_AUDIO_EVENTS = 8
_MAX_CONTROL_EVENTS = 32
_MAX_TOOL_RESULT_BYTES = 16_384
_MAX_PENDING_TOOL_CALLS = 16
_TEXT_TURN_MAX = 2_000
_MAX_RESUME_ATTEMPTS = 2
_RESUME_TIMEOUT = 5.
_TRANSIENT_CLOSE_CODES = {1001, 1006, 1012, 1013}


def _transient_disconnect(exc: Exception) -> bool:
    # google-genai 2.34.0 converts receive-side WebSocket close codes to
    # APIError.code; the write path may expose the WebSocket exception itself.
    from websockets.exceptions import ConnectionClosed
    if isinstance(exc, ConnectionClosed):
        return (exc.rcvd.code if exc.rcvd else 1006) in _TRANSIENT_CLOSE_CODES
    return isinstance(exc, (ConnectionResetError, BrokenPipeError, TimeoutError)) or (
        type(exc).__module__ == "google.genai.errors" and getattr(exc, "code", None) in _TRANSIENT_CLOSE_CODES
    )


_END = object()


class ProviderNotConfigured(Exception):
    """The Live credential is absent. No network call was made."""


class ProviderSessionError(Exception):
    """The Live session failed. The message is already redacted."""


@dataclass(frozen=True)
class DuplexReport:
    status: str
    reason: str
    model: str | None = None
    uplink_bytes: int = 0
    downlink_bytes: int = 0
    first_audio_ms: int | None = None
    saw_turn_complete: bool = False
    cancel_signal: str | None = None
    cancel_accepted: bool | None = None


@dataclass(frozen=True)
class ToolBehaviorReport:
    behavior: str
    status: str
    reason: str
    scheduling: str | None = None
    saw_tool_call: bool = False
    audio_before_tool_response: bool = False
    audio_after_tool_response: bool = False
    saw_turn_complete: bool = False


@dataclass(frozen=True)
class ToolHandshakeReport:
    status: str
    reason: str
    model: str | None = None
    behaviors: tuple[ToolBehaviorReport, ...] = ()


class _ChunkQueue:
    def __init__(self, max_chunks: int):
        self._items: deque[bytes] = deque()
        self._max = max_chunks
        self._wake = asyncio.Event()
        self._idle = asyncio.Event()
        self._idle.set()
        self._closed = False
        self.dropped = 0

    def __len__(self) -> int:
        return len(self._items)

    def put(self, item: bytes) -> bool:
        if self._closed:
            raise RuntimeError("provider is closed")
        if len(self._items) >= self._max:
            self.dropped += 1
            return False
        self._items.append(item)
        self._idle.clear()
        self._wake.set()
        return True

    async def get(self) -> bytes | None:
        while not self._items:
            if self._closed:
                return None
            self._wake.clear()
            if self._items or self._closed:
                continue
            await self._wake.wait()
        return self._items.popleft()

    def discard(self) -> None:
        self.dropped += len(self._items)
        self._items.clear()
        self._idle.set()

    def mark_idle_if_empty(self) -> None:
        if not self._items:
            self._idle.set()

    async def wait_idle(self) -> None:
        await self._idle.wait()

    def close(self) -> None:
        self._closed = True
        self._items.clear()
        self._idle.set()
        self._wake.set()


class _EventQueue:
    def __init__(self, max_audio: int, max_control: int):
        self._items: deque[VoiceEvent | object] = deque()
        self._max_audio = max_audio
        self._max_control = max_control
        self._audio = 0
        self._control = 0
        self._wake = asyncio.Event()
        self._closed = False
        self.overflowed = False
        self.dropped_audio = 0
        self.flushed_audio = 0

    def push_audio(self, payload: bytes, response_id: int) -> bool:
        if self._closed or self.overflowed:
            return False
        if self._audio >= self._max_audio:
            self.dropped_audio += 1
            return False
        self._items.append(VoiceEvent(kind="audio", payload=payload, response_id=response_id))
        self._audio += 1
        self._wake.set()
        return True

    def push_control(self, event: VoiceEvent) -> bool:
        if self._closed:
            return False
        if self.overflowed:
            return False
        if self._control >= self._max_control:
            self._overflow()
            return False
        self._items.append(event)
        self._control += 1
        self._wake.set()
        return True

    def clear_audio(self) -> None:
        kept: deque[VoiceEvent | object] = deque()
        control = 0
        for item in self._items:
            if item is _END or not isinstance(item, VoiceEvent) or item.kind != "audio":
                kept.append(item)
                if isinstance(item, VoiceEvent):
                    control += 1
            else:
                self.flushed_audio += 1
        self._items = kept
        self._audio = 0
        self._control = control

    def finish(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._items.append(_END)
        self._wake.set()

    async def get(self) -> VoiceEvent | None:
        while not self._items:
            if self._closed:
                return None
            self._wake.clear()
            if self._items or self._closed:
                continue
            await self._wake.wait()
        item = self._items.popleft()
        if item is _END:
            return None
        if not isinstance(item, VoiceEvent):
            return None
        if item.kind == "audio":
            self._audio -= 1
        else:
            self._control -= 1
        return item

    def _overflow(self) -> None:
        self.overflowed = True
        self._items.clear()
        self._audio = 0
        self._control = 0
        self._items.append(
            VoiceEvent(kind="error", payload={"code": "event_overflow"})
        )
        self._control = 1
        self._wake.set()


def live_connect_config(
    tool_behavior: str, *, enable_delegation_tools: bool = False,
    enable_resumption: bool = False, resume_handle: str | None = None,
):
    """Native-audio Live config. The model id is not included.

    Only opted-in sessions request resumable checkpoints. A reconnect carries
    the checkpoint issued to that same instance and keeps its configuration.
    """

    if tool_behavior not in _TOOL_BEHAVIORS:
        raise ValueError("tool behavior must be BLOCKING or NON_BLOCKING")
    assert_sdk_pin()
    from google.genai import types

    behavior = (
        types.Behavior.BLOCKING
        if tool_behavior == "BLOCKING"
        else types.Behavior.NON_BLOCKING
    )
    declaration = types.FunctionDeclaration(
        name=TOOL_NAME,
        description=(
            "Acknowledge a voice-session request. "
            "No device control and no robot action."
        ),
        parameters=types.Schema(type=types.Type.OBJECT, properties={}),
        behavior=behavior,
    )
    declarations = [declaration]
    if enable_delegation_tools:
        from avi.core.voice_delegation import DELEGATE_TOOL, RESULT_TOOL

        # The Live Developer API rejects additionalProperties. The router validates exact keys.

        declarations.extend([
            types.FunctionDeclaration(
                name=DELEGATE_TOOL,
                description="Submit a user-approved, bounded read-only task. Return its AVI run ID.",
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={"query": types.Schema(type=types.Type.STRING, min_length=1, max_length=4096)},
                    required=["query"],
                ),
                behavior=behavior,
            ),
            types.FunctionDeclaration(
                name=RESULT_TOOL,
                description="Retrieve the retained result of an AVI run for this authenticated caller.",
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={"run_id": types.Schema(type=types.Type.STRING, min_length=1, max_length=128)},
                    required=["run_id"],
                ),
                behavior=behavior,
            ),
        ])
    return types.LiveConnectConfig(
        response_modalities=[types.Modality.AUDIO],
        output_audio_transcription=types.AudioTranscriptionConfig(),
        session_resumption=types.SessionResumptionConfig(handle=resume_handle) if enable_resumption else None,
        tools=[types.Tool(function_declarations=declarations)],
    )


def _reported_tokens(value: object) -> int | None:
    # Preserve exact nonnegative counts across Python and JavaScript JSON clients.
    return value if type(value) is int and 0 <= value < 2**53 else None


class GeminiLiveProvider:
    """Live API session behind ``VoiceProvider``.

    ``send_audio`` accepts 16 kHz mono PCM s16le, the AVIP uplink profile.
    ``events`` yields that same profile: 24 kHz provider output is resampled
    with one ``StreamingResampler`` for the life of the session.     ``cancel_response`` sends ``CANCEL_SIGNAL``. Queued audio is dropped, and
    later chunks from that generation are dropped until ``turn_complete``.
    The resampler tail is discarded at that boundary, before the event. The
    next turn is emitted. This does not cancel an agent run.

    Not safe to share across threads. One ``events`` consumer.
    """

    def __init__(
        self,
        *,
        env: Mapping[str, str] | None = None,
        connector: Callable[[], Awaitable[object]] | None = None,
        tool_behavior: str = "NON_BLOCKING",
        enable_delegation_tools: bool = False,
        output_rate_hz: int = OUTPUT_SAMPLE_RATE_HZ,
        max_uplink_chunks: int = _MAX_UPLINK_CHUNKS,
        max_audio_events: int = _MAX_AUDIO_EVENTS,
        max_control_events: int = _MAX_CONTROL_EVENTS,
    ):
        if tool_behavior not in _TOOL_BEHAVIORS:
            raise ValueError("tool behavior must be BLOCKING or NON_BLOCKING")
        if type(output_rate_hz) is not int or output_rate_hz <= 0:
            raise ValueError("output_rate_hz must be a positive integer")
        self.capabilities = VoiceCapabilities(
            full_duplex=True,
            tool_calls=True,
            response_cancellation=True,
        )
        self.tool_behavior = tool_behavior
        self._enable_delegation_tools = enable_delegation_tools
        self.output_rate_hz = output_rate_hz
        self.model: str | None = None
        self.sent_uplink_bytes = 0
        self.dropped_uplink_chunks = 0
        self.dropped_audio_events = 0
        self.flushed_audio_events = 0
        self.resumption_updates = 0
        self._last_usage: TokenUsage | None = None
        self._env = os.environ if env is None else env
        self._connector = connector
        self._resumption_enabled = self._env.get("AVIP_GEMINI_RESUMPTION") == "1"
        self._resume_handle: str | None = None
        self._recovery: asyncio.Task[bool] | None = None
        self.resume_attempts = 0
        self.resumed_connections = 0
        self._checkpoint_fenced = False
        self._control_writes = 0
        self._uncertain_control_write = False
        self._uplink = _ChunkQueue(max_uplink_chunks)
        self._events = _EventQueue(max_audio_events, max_control_events)
        self._resampler = StreamingResampler(output_rate_hz, AVIP_SAMPLE_RATE_HZ)
        self._source_rate = output_rate_hz
        self._seen_audio = False
        self._response_id = 0
        self._suppress_audio = False
        self._emitted_audio = False
        self.suppressed_audio_chunks = 0
        self._pending_tools: dict[str, str] = {}
        self._generation_complete = False
        self._interaction_status: str | None = None
        self._secret: str | None = None
        self._client: object | None = None
        self._cm: object | None = None
        self._session: object | None = None
        self._reader: asyncio.Task[None] | None = None
        self._sender: asyncio.Task[None] | None = None
        self._state = "idle"
        self._subscribed = False
        self._shutdown_started = False
        self._shutdown_done = asyncio.Event()
        self._lock = asyncio.Lock()

    def __repr__(self) -> str:
        return f"GeminiLiveProvider(state={self._state}, model={self.model})"

    def enable_delegation_tools(self) -> None:
        """Declare the durable tools only on a gateway session that negotiated them."""
        if self._state != "idle":
            raise RuntimeError("tool declarations must precede provider start")
        self._enable_delegation_tools = True

    async def start(self) -> None:
        async with self._lock:
            if self._state != "idle":
                raise RuntimeError("provider already started")
            self._state = "starting"
        try:
            session = await self._connect()
        except (ProviderNotConfigured, ModelUnconfigured):
            self._fail_start()
            raise
        except ProviderSessionError:
            self._fail_start()
            raise
        except Exception as exc:
            message = self._safe(exc)
            self._secret = None
            self._fail_start()
            raise ProviderSessionError(message) from None
        async with self._lock:
            if self._shutdown_started:
                self._session = session
                await self._close_session()
                self._state = "closed"
                self._shutdown_done.set()
                raise ProviderSessionError("provider closed during connect")
            self._session = session
            self._sender = asyncio.create_task(self._send_loop(), name="avi-live-uplink")
            self._reader = asyncio.create_task(self._read_loop(), name="avi-live-downlink")
            self._state = "open"

    async def send_audio(self, pcm: bytes) -> None:
        if type(pcm) is not bytes or len(pcm) == 0 or len(pcm) % 2 != 0:
            raise ValueError("PCM payload must be non-empty even-length bytes")
        if len(pcm) > _MAX_UPLINK_CHUNK_BYTES:
            raise ValueError("PCM payload exceeds the uplink chunk bound")
        if self._state == "recovering":
            self._uplink.dropped += 1
            self.dropped_uplink_chunks = self._uplink.dropped
            return
        if self._state != "open":
            raise RuntimeError("provider is not open")
        self._uplink.put(pcm)
        self.dropped_uplink_chunks = self._uplink.dropped

    def events(self) -> AsyncIterator[VoiceEvent]:
        if self._subscribed:
            raise RuntimeError("events already subscribed")
        self._subscribed = True
        return self._iterate_events()

    async def tool_result(self, call_id: str, result: dict) -> None:
        if type(call_id) is not str or not call_id:
            raise ValueError("call_id must be a non-empty string")
        body = _tool_response_body(result)
        if self._state != "open" or self._session is None:
            raise RuntimeError("provider is not open")
        name = self._pending_tools.pop(call_id, None)
        if name is None:
            raise ValueError("unknown tool call")
        response: dict[str, Any] = {"id": call_id, "name": name, "response": body}
        if self.tool_behavior == "NON_BLOCKING":
            response["scheduling"] = "WHEN_IDLE"
        failure: str | None = None
        self._control_writes += 1
        try:
            await self._session.send_tool_response(function_responses=response)  # type: ignore[attr-defined]
        except asyncio.CancelledError:
            # An outer timeout may abandon this await after the write was
            # accepted. Keep the voice running, but no later checkpoint can
            # establish the disposition of that particular tool response.
            self._uncertain_control_write = True
            raise
        except Exception as exc:
            self._pending_tools[call_id] = name
            failure = await self._fail(exc)
        finally:
            self._control_writes -= 1
        if failure is not None:
            raise ProviderSessionError(failure)

    async def cancel_response_if_current(self, response_id: int) -> None:
        if self._state == "open" and response_id == self._response_id:
            await self.cancel_response()

    async def cancel_response(self) -> None:
        """Interrupt the current generation.

        The Live API has no ``cancel_response`` method. The signal is
        ``CANCEL_SIGNAL``: client content with no turn and ``turn_complete``
        true. Audio already queued is discarded. Chunks that arrive afterward
        belong to the cancelled generation until ``turn_complete``, and they
        are not emitted. The following turn is.
        """

        if self._state != "open" or self._session is None:
            raise RuntimeError("provider is not open")
        # Idle or repeated cancel must not arm a hold. A hold is released
        # only by turn_complete, so an idle cancel would discard the next
        # answer. A second cancel while a hold is already armed must not
        # require a second turn_complete.
        if self._suppress_audio or not self._emitted_audio:
            return
        # The server may have consumed a cancellation even if its write
        # fails. Never resume from a checkpoint preceding that ambiguity.
        self._resume_handle = None
        self._checkpoint_fenced = True
        self._hold_generation()
        self._events.push_control(
            VoiceEvent(
                kind="interrupted",
                payload={"source": "cancel", "signal": CANCEL_SIGNAL},
            )
        )
        failure: str | None = None
        self._control_writes += 1
        try:
            await self._session.send_client_content(turns=None, turn_complete=True)  # type: ignore[attr-defined]
        except asyncio.CancelledError:
            self._uncertain_control_write = True
            raise
        except Exception as exc:
            failure = await self._fail(exc)
        finally:
            self._control_writes -= 1
        if failure is not None:
            raise ProviderSessionError(failure)

    async def close(self) -> None:
        await self._shutdown()

    async def _submit_text(self, text: str) -> None:
        """One completed text turn. Not part of ``VoiceProvider``."""

        if type(text) is not str or not text.strip() or len(text) > _TEXT_TURN_MAX:
            raise ValueError("text turn must be a short non-empty string")
        if self._state != "open" or self._session is None:
            raise RuntimeError("provider is not open")
        await self._session.send_client_content(  # type: ignore[attr-defined]
            turns={"role": "user", "parts": [{"text": text}]},
            turn_complete=True,
        )

    async def _wait_uplink_idle(self) -> None:
        await self._uplink.wait_idle()

    async def _iterate_events(self) -> AsyncIterator[VoiceEvent]:
        while True:
            event = await self._events.get()
            if event is None:
                return
            yield event

    async def _connect(self) -> object:
        if self._connector is not None:
            self._remember_redaction_key()
            return await self._connector()
        plan = plan_smoke(self._env)
        if plan.status == SmokeStatus.SKIPPED:
            raise ProviderNotConfigured("GEMINI_API_KEY is unset")
        assert plan.api_key is not None and plan.model is not None
        self._secret = plan.api_key.value
        self.model = plan.model
        try:
            assert_sdk_pin()
            from google import genai

            client = genai.Client(api_key=self._secret, vertexai=False)
            self._client = client
            return await self._open_socket(None)
        except Exception as exc:
            message = self._safe(exc)
            self._client = None
            self._secret = None
            self.model = None
            raise ProviderSessionError(message) from None

    async def _open_socket(self, handle: str | None) -> object:
        cm = self._client.aio.live.connect(
            model=self.model,
            config=live_connect_config(
                self.tool_behavior, enable_delegation_tools=self._enable_delegation_tools,
                enable_resumption=self._resumption_enabled, resume_handle=handle,
            ),
        )
        session = await cm.__aenter__()
        # The pinned SDK may yield AsyncSession for an unexpected first frame.
        # A replacement needs a positive setup acknowledgement.
        if handle is not None and session.setup_complete is None:
            await cm.__aexit__(None, None, None)
            raise ProviderSessionError("Live resume setup was not acknowledged")
        self._cm = cm
        return session

    async def _resume(self, failed_session: object) -> bool:
        if self._shutdown_started:
            return False
        if self._recovery is not None and not self._recovery.done():
            return await asyncio.shield(self._recovery)
        if failed_session is not self._session:
            return self._state == "open"
        handle, self._resume_handle = self._resume_handle, None
        if not handle or self.resume_attempts >= _MAX_RESUME_ATTEMPTS:
            return False
        self._state = "recovering"
        self._uplink.discard()
        self.dropped_uplink_chunks = self._uplink.dropped
        self._events.clear_audio()
        self._release_generation()
        self._events.push_control(VoiceEvent(kind="interrupted", payload={"source": "provider_reconnect"}))
        restart_sender = asyncio.current_task() is not self._sender
        self._recovery = asyncio.create_task(self._replace_socket(handle, restart_sender=restart_sender))
        return await asyncio.shield(self._recovery)

    async def _replace_socket(self, handle: str, *, restart_sender: bool) -> bool:
        # One replacement at a time. The original client retains the model,
        # credentials and tool declarations selected on initial connection.
        try:
            async with asyncio.timeout(_RESUME_TIMEOUT):
                # The task that detected the loss resumes its own loop. Stop
                # its peer explicitly: closing an SDK socket need not wake a
                # pending receive/write promptly, even when close succeeds.
                await self._cancel_task(self._sender if restart_sender else self._reader)
                if not await self._close_session(keep_client=True):
                    return False
                while self.resume_attempts < _MAX_RESUME_ATTEMPTS and not self._shutdown_started:
                    self.resume_attempts += 1
                    try:
                        self._session = await self._open_socket(handle)
                    except Exception as exc:
                        if self.resume_attempts >= _MAX_RESUME_ATTEMPTS or not _transient_disconnect(exc):
                            return False
                        await asyncio.sleep(.1)
                        continue
                    logger.info("Gemini Live upstream session resumed on the existing voice connection")
                    self.resumed_connections += 1
                    self._state = "open"
                    if restart_sender:
                        self._sender = asyncio.create_task(self._send_loop(), name="avi-live-uplink")
                    else:
                        self._reader = asyncio.create_task(self._read_loop(), name="avi-live-downlink")
                    return True
        except TimeoutError:
            pass
        return False

    async def _send_loop(self) -> None:
        try:
            while True:
                pcm = await self._uplink.get()
                if pcm is None:
                    return
                session = self._session
                if session is None:
                    return
                try:
                    await session.send_realtime_input(  # type: ignore[attr-defined]
                        audio={
                            "data": pcm,
                            "mime_type": f"audio/pcm;rate={INPUT_SAMPLE_RATE_HZ}",
                        }
                    )
                except asyncio.CancelledError:
                    if self._state == "recovering":
                        self._uplink.dropped += 1
                        self.dropped_uplink_chunks = self._uplink.dropped
                    raise
                except Exception as exc:
                    if (self._state == "recovering" or session is not self._session or _transient_disconnect(exc)) and await self._resume(session):
                        self._uplink.dropped += 1
                        self.dropped_uplink_chunks = self._uplink.dropped
                        continue
                    await self._fail(exc)
                    return
                self.sent_uplink_bytes += len(pcm)
                self._uplink.mark_idle_if_empty()
        except asyncio.CancelledError:
            raise

    async def _read_loop(self) -> None:
        while not self._shutdown_started:
            session = self._session
            if session is None:
                if self._recovery is not None and await asyncio.shield(self._recovery):
                    continue
                break
            try:
                saw_message = False
                async for message in session.receive():
                    saw_message = True
                    if session is not self._session or self._state == "recovering":
                        break
                    if getattr(message, "go_away", None) is not None:
                        self._note_resumption(message)
                        if getattr(message, "tool_call", None) is None and await self._resume(session):
                            break
                        self._events.push_control(VoiceEvent(kind="error", payload={"code": "go_away"}))
                        await self._shutdown(reader=True)
                        return
                    if self._handle_message(message) or self._shutdown_started or self._events.overflowed:
                        await self._shutdown(reader=True)
                        return
                if not saw_message and session is self._session and self._state != "recovering":
                    break
            except Exception as exc:
                if (self._state == "recovering" or session is not self._session or _transient_disconnect(exc)) and await self._resume(session):
                    continue
                await self._fail(exc)
                return
        await self._shutdown(reader=True)

    def latest_token_usage(self) -> TokenUsage | None:
        return self._last_usage

    def _handle_message(self, message: object) -> bool:
        usage = getattr(message, "usage_metadata", None)
        if usage is not None:
            self._last_usage = TokenUsage(
                "gemini-live",
                _reported_tokens(getattr(usage, "prompt_token_count", None)),
                _reported_tokens(getattr(usage, "response_token_count", None)),
            )
        self._note_resumption(message)
        cancellation = getattr(message, "tool_call_cancellation", None)
        if cancellation is not None:
            raw_ids = getattr(cancellation, "ids", None) or ()
            ids = tuple(str(item) for item in raw_ids)
            for call_id in ids:
                self._pending_tools.pop(call_id, None)
            self._events.push_control(
                VoiceEvent(
                    kind="error",
                    payload={"code": "tool_call_cancelled", "ids": ids},
                )
            )
        content = getattr(message, "server_content", None)
        interrupted = bool(content is not None and getattr(content, "interrupted", False))
        if not interrupted:
            for pcm, rate in _output_pcm(message):
                if self._emit_pcm(pcm, rate):
                    return True
        else:
            if self._emitted_audio or self._suppress_audio:
                self._hold_generation()
            else:
                self._resampler.end_turn()
            self._events.push_control(
                VoiceEvent(kind="interrupted", payload={"source": "server"})
            )
        tool_call = getattr(message, "tool_call", None)
        if tool_call is not None:
            for call in getattr(tool_call, "function_calls", None) or ():
                self._emit_tool_call(call)
        if content is not None:
            if getattr(content, "generation_complete", False):
                self._generation_complete = True
            status = _enum_value(getattr(content, "interaction_status", None))
            if status is not None:
                self._interaction_status = status
            if getattr(content, "turn_complete", False):
                if not self._pending_tools and not self._control_writes:
                    self._checkpoint_fenced = False
                transcript = getattr(content, "output_transcription", None)
                text = getattr(transcript, "text", None) if transcript is not None else None
                self._release_generation()
                self._events.push_control(
                    VoiceEvent(
                        kind="turn_complete",
                        payload={
                            "reason": _enum_value(
                                getattr(content, "turn_complete_reason", None)
                            ),
                            "generation_complete": self._generation_complete,
                            "interaction_status": self._interaction_status,
                            "transcript_present": bool(text),
                        },
                    )
                )
                self._generation_complete = False
        self.dropped_audio_events = self._events.dropped_audio
        self.flushed_audio_events = self._events.flushed_audio
        return self._events.overflowed

    def _hold_generation(self) -> None:
        """Stop emitting the generation that just ended or was cancelled."""

        self._suppress_audio = True
        self._resampler.end_turn()
        self._events.clear_audio()
        self.flushed_audio_events = self._events.flushed_audio

    def _release_generation(self) -> None:
        """Drop any fractional tail, then accept audio from the next turn."""

        self._resampler.end_turn()
        self._suppress_audio = False
        self._emitted_audio = False
        self._response_id += 1

    def _emit_pcm(self, pcm: bytes, rate: int | None) -> bool:
        """Resample one downlink chunk. Return True when the session must stop."""

        if self._suppress_audio:
            self.suppressed_audio_chunks += 1
            return False
        source = self.output_rate_hz if rate is None else rate
        if self._seen_audio and source != self._source_rate:
            self._events.push_control(
                VoiceEvent(kind="error", payload={"code": "sample_rate_changed"})
            )
            return True
        if not self._seen_audio and source != self._resampler.from_rate:
            self._resampler = StreamingResampler(source, AVIP_SAMPLE_RATE_HZ)
        self._source_rate = source
        self._seen_audio = True
        try:
            converted = self._resampler.push(pcm)
        except ValueError:
            self._events.push_control(
                VoiceEvent(kind="error", payload={"code": "invalid_audio"})
            )
            return True
        if converted:
            self._events.push_audio(converted, self._response_id)
            self._emitted_audio = True
            self.dropped_audio_events = self._events.dropped_audio
        return False

    def _emit_tool_call(self, call: object) -> None:
        call_id = getattr(call, "id", None)
        name = getattr(call, "name", None)
        if type(call_id) is not str or not call_id or type(name) is not str or not name:
            self._events.push_control(
                VoiceEvent(kind="error", payload={"code": "malformed_tool_call"})
            )
            return
        if len(self._pending_tools) >= _MAX_PENDING_TOOL_CALLS:
            self._events.push_control(
                VoiceEvent(kind="error", payload={"code": "tool_call_overflow"})
            )
            return
        self._resume_handle = None
        self._checkpoint_fenced = True
        self._pending_tools[call_id] = name
        self._events.push_control(
            VoiceEvent(
                kind="tool_call",
                payload={"id": call_id, "name": name, "args": _tool_args(call)},
            )
        )

    def _note_resumption(self, message: object) -> None:
        update = getattr(message, "session_resumption_update", None)
        if update is None:
            return
        self._resume_handle = None
        if getattr(update, "resumable", False) is True:
            self.resumption_updates += 1
            handle = getattr(update, "new_handle", None)
            if (self._resumption_enabled and not self._uncertain_control_write
                    and not self._checkpoint_fenced and not self._pending_tools
                    and not self._control_writes and isinstance(handle, str) and 0 < len(handle) <= 8192):
                self._resume_handle = handle

    async def _fail(self, exc: BaseException) -> str:
        """Redact ``exc`` before shutdown clears the key. Return that text."""

        message = self._safe(exc)
        logger.warning("live provider session failed: %s", message)
        if self._shutdown_started:
            return message
        self._events.push_control(
            VoiceEvent(
                kind="error",
                payload={"code": "provider_error", "detail": message},
            )
        )
        await self._shutdown(reader=asyncio.current_task() is self._reader)
        return message

    async def _shutdown(self, *, reader: bool = False) -> None:
        if self._shutdown_started:
            if not reader:
                await self._shutdown_done.wait()
            return
        self._shutdown_started = True
        if self._state == "starting":
            self._shutdown_done.clear()
        self._state = "closing"
        self._uplink.close()
        self._resume_handle = None
        await self._cancel_task(self._recovery)
        self._recovery = None
        await self._cancel_task(self._sender)
        self._sender = None
        if not reader:
            await self._cancel_task(self._reader)
            self._reader = None
        await self._close_session()
        self._events.finish()
        self._state = "closed"
        self._secret = None
        self._shutdown_done.set()

    async def _cancel_task(self, task: asyncio.Task[None] | None) -> None:
        if task is None or task.done():
            return
        if task is asyncio.current_task():
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            if not task.cancelled():
                raise
        except Exception:
            return

    async def _close_session(self, *, keep_client: bool = False) -> bool:
        cm = self._cm
        session = self._session
        try:
            async with asyncio.timeout(_RESUME_TIMEOUT):
                if cm is not None:
                    await cm.__aexit__(None, None, None)  # type: ignore[attr-defined]
                elif session is not None:
                    close = getattr(session, "close", None)
                    if callable(close):
                        await close()
        except Exception:
            if keep_client:
                # Keep both references for terminal cleanup. Starting another
                # transport with an unconfirmed old close could leave two live.
                return False
        self._cm = None
        self._session = None
        if not keep_client:
            self._client = None
        return True

    def _remember_redaction_key(self) -> None:
        try:
            plan = plan_smoke(self._env)
        except ModelUnconfigured:
            return
        if plan.api_key is not None:
            self._secret = plan.api_key.value
            self.model = plan.model

    def _fail_start(self) -> None:
        self._state = "closed"
        self._events.finish()
        self._shutdown_done.set()

    def _safe(self, exc: BaseException) -> str:
        if self._resumption_enabled:
            # SDK exceptions may include a previous checkpoint or request body.
            return "Live provider transport failed"
        return redact(f"{type(exc).__name__}: {exc}", self._secret)


def _tool_response_body(result: object) -> dict[str, Any]:
    if type(result) is not dict:
        raise TypeError("tool result must be a dict")
    if "output" in result or "error" in result:
        body: dict[str, Any] = result
    else:
        body = {"output": result}
    try:
        encoded = json.dumps(body, separators=(",", ":"))
    except TypeError as exc:
        raise TypeError("tool result must be JSON") from exc
    if len(encoded.encode()) > _MAX_TOOL_RESULT_BYTES:
        raise ValueError("tool result exceeds the size bound")
    return body


def _tool_args(call: object) -> dict[str, Any]:
    args = getattr(call, "args", None)
    if type(args) is dict:
        return args
    return {}


def _enum_value(value: object) -> str | None:
    if value is None:
        return None
    raw = getattr(value, "value", value)
    if raw is None:
        return None
    return str(raw)


def _rate_from_mime(mime: object) -> int | None:
    if type(mime) is not str:
        return None
    marker = "rate="
    index = mime.find(marker)
    if index < 0:
        return None
    digits = []
    for character in mime[index + len(marker) :]:
        if character.isdigit():
            digits.append(character)
        else:
            break
    if not digits:
        return None
    return int("".join(digits))


def _output_pcm(message: object) -> list[tuple[bytes, int | None]]:
    content = getattr(message, "server_content", None)
    turn = getattr(content, "model_turn", None) if content is not None else None
    parts = getattr(turn, "parts", None) if turn is not None else None
    found: list[tuple[bytes, int | None]] = []
    for part in parts or ():
        blob = getattr(part, "inline_data", None)
        data = getattr(blob, "data", None) if blob is not None else None
        if type(data) is bytes and data:
            mime = getattr(blob, "mime_type", None) if blob is not None else None
            found.append((data, _rate_from_mime(mime)))
    if found:
        return found
    data = getattr(message, "data", None)
    if type(data) is bytes and data:
        return [(data, None)]
    return []


async def run_duplex_roundtrip(
    env: Mapping[str, str], *, timeout_s: float = 45.0
) -> DuplexReport:
    """Send 16 kHz PCM, elicit one spoken turn, and measure time to first audio.

    Skips when ``GEMINI_API_KEY`` is unset. The spoken turn is text because
    this process has no microphone fixture. Uplink PCM is silence on the same
    session, sent before that turn.     The report stores byte counts and latency,
    not audio, the key, or a resumption handle. After the first audio event it
    sends ``CANCEL_SIGNAL`` so a credentialed run can see that the interrupt
    was accepted. Later audio from that generation is suppressed until
    ``turn_complete``.
    """

    try:
        plan = plan_smoke(env)
    except ModelUnconfigured:
        raise
    if plan.status == SmokeStatus.SKIPPED:
        return DuplexReport(status="skipped", reason=plan.reason)
    provider = GeminiLiveProvider(env=env, tool_behavior="NON_BLOCKING")
    downlink = 0
    first_ms: int | None = None
    saw_turn = False
    reason = "live duplex completed"
    status = "passed"
    cancel_accepted = False
    loop = asyncio.get_running_loop()
    try:
        async with asyncio.timeout(timeout_s):
            await provider.start()
            silence = b"\x00\x00" * (INPUT_SAMPLE_RATE_HZ // 10)
            await provider.send_audio(silence)
            await provider._wait_uplink_idle()
            started = loop.time()
            await provider._submit_text(
                "Reply with one short spoken word: hello. Do not call any function."
            )
            async for event in provider.events():
                if event.kind == "audio" and type(event.payload) is bytes:
                    if first_ms is None:
                        first_ms = int((loop.time() - started) * 1000)
                    downlink += len(event.payload)
                    if not cancel_accepted:
                        await provider.cancel_response()
                        cancel_accepted = True
                elif event.kind == "interrupted":
                    continue
                elif event.kind == "turn_complete":
                    saw_turn = True
                    break
                elif event.kind == "error":
                    status = "failed"
                    reason = _event_reason(event)
                    break
                elif event.kind == "tool_call":
                    status = "failed"
                    reason = "unexpected tool call"
                    break
    except Exception as exc:
        status = "failed"
        reason = redact(f"{type(exc).__name__}: {exc}", provider._secret)
    finally:
        await provider.close()
    if status == "passed" and not cancel_accepted:
        status = "failed"
        reason = "cancel signal was not sent"
    elif status == "passed" and (not saw_turn or downlink <= 0):
        status = "failed"
        reason = "duplex turn ended without downlink audio"
    return DuplexReport(
        status=status,
        reason=reason,
        model=plan.model,
        uplink_bytes=provider.sent_uplink_bytes,
        downlink_bytes=downlink,
        first_audio_ms=first_ms,
        saw_turn_complete=saw_turn,
        cancel_signal=CANCEL_SIGNAL,
        cancel_accepted=cancel_accepted,
    )


async def run_tool_handshake(
    env: Mapping[str, str], *, timeout_s: float = 45.0
) -> ToolHandshakeReport:
    """Call ``avi_ack`` once under BLOCKING and once under NON_BLOCKING.

    Each attempt sets ``FunctionDeclaration.behavior`` explicitly, waits to see
    whether audio arrives before ``tool_result``, then sends
    ``send_tool_response``. NON_BLOCKING responses set the SDK scheduling field
    to ``WHEN_IDLE``. BLOCKING responses omit it. The report does not include
    tool arguments, audio, keys, or resumption handles.
    """

    try:
        plan = plan_smoke(env)
    except ModelUnconfigured:
        raise
    if plan.status == SmokeStatus.SKIPPED:
        return ToolHandshakeReport(status="skipped", reason=plan.reason)
    reports = []
    for behavior in ("NON_BLOCKING", "BLOCKING"):
        reports.append(await _one_tool_behavior(env, behavior, timeout_s))
    failed = [item for item in reports if item.status != "passed"]
    if failed:
        return ToolHandshakeReport(
            status="failed",
            reason=failed[0].reason,
            model=plan.model,
            behaviors=tuple(reports),
        )
    return ToolHandshakeReport(
        status="passed",
        reason="tool handshake completed for BLOCKING and NON_BLOCKING",
        model=plan.model,
        behaviors=tuple(reports),
    )


async def _one_tool_behavior(
    env: Mapping[str, str], behavior: str, timeout_s: float
) -> ToolBehaviorReport:
    scheduling = "WHEN_IDLE" if behavior == "NON_BLOCKING" else None
    provider = GeminiLiveProvider(env=env, tool_behavior=behavior)
    saw_tool = False
    audio_before = False
    audio_after = False
    saw_turn = False
    responded = False
    status = "passed"
    reason = "tool handshake completed"
    call_id = ""
    inbox: asyncio.Queue[VoiceEvent | None] = asyncio.Queue()

    async def _pump() -> None:
        async for event in provider.events():
            await inbox.put(event)
        await inbox.put(None)

    pump: asyncio.Task[None] | None = None
    try:
        async with asyncio.timeout(timeout_s):
            await provider.start()
            pump = asyncio.create_task(_pump(), name="avi-live-tool-smoke")
            await provider._submit_text(
                "Call the function avi_ack exactly once, with empty arguments. "
                "After the function result, say one short spoken word."
            )
            while not saw_tool:
                event = await inbox.get()
                if event is None:
                    status = "failed"
                    reason = "stream ended before the tool call"
                    break
                if event.kind == "tool_call" and isinstance(event.payload, dict):
                    saw_tool = True
                    raw_id = event.payload.get("id")
                    call_id = raw_id if type(raw_id) is str else ""
                elif event.kind == "audio":
                    audio_before = True
                elif event.kind == "error":
                    status = "failed"
                    reason = _event_reason(event)
                    break
                elif event.kind == "turn_complete":
                    status = "failed"
                    reason = "turn completed before the tool call"
                    break
            if status == "passed":
                try:
                    while True:
                        event = await asyncio.wait_for(inbox.get(), timeout=1.5)
                        if event is None:
                            status = "failed"
                            reason = "stream ended before the tool response"
                            break
                        if event.kind == "audio":
                            audio_before = True
                        elif event.kind == "turn_complete":
                            saw_turn = True
                            break
                        elif event.kind == "error":
                            status = "failed"
                            reason = _event_reason(event)
                            break
                except TimeoutError:
                    pass
            if status == "passed" and saw_tool:
                if not call_id:
                    status = "failed"
                    reason = "tool call had no id"
                else:
                    await provider.tool_result(call_id, {"ok": True})
                    responded = True
                    if not saw_turn:
                        while True:
                            event = await inbox.get()
                            if event is None:
                                break
                            if event.kind == "audio":
                                audio_after = True
                            elif event.kind == "turn_complete":
                                saw_turn = True
                                break
                            elif event.kind == "error":
                                status = "failed"
                                reason = _event_reason(event)
                                break
                    else:
                        try:
                            event = await asyncio.wait_for(inbox.get(), timeout=2.0)
                        except TimeoutError:
                            event = None
                        if event is not None and event.kind == "audio":
                            audio_after = True
                        elif event is not None and event.kind == "error":
                            status = "failed"
                            reason = _event_reason(event)
    except Exception as exc:
        status = "failed"
        reason = redact(f"{type(exc).__name__}: {exc}", provider._secret)
    finally:
        await provider.close()
        if pump is not None:
            try:
                await pump
            except Exception:
                pass
    if status == "passed" and not saw_tool:
        status = "failed"
        reason = "no tool call"
    if status == "passed" and not responded and not saw_turn:
        status = "failed"
        reason = "tool response was not sent"
    if status == "passed" and not saw_turn:
        status = "failed"
        reason = "no turn_complete after the tool response"
    return ToolBehaviorReport(
        behavior=behavior,
        status=status,
        reason=reason,
        scheduling=scheduling,
        saw_tool_call=saw_tool,
        audio_before_tool_response=audio_before,
        audio_after_tool_response=audio_after,
        saw_turn_complete=saw_turn,
    )


def _event_reason(event: VoiceEvent) -> str:
    payload = event.payload if isinstance(event.payload, dict) else {}
    code = payload.get("code", event.kind)
    detail = payload.get("detail")
    if type(detail) is str and detail:
        return f"{code}: {detail}"
    return str(code)
