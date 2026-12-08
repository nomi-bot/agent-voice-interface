"""AVIP voice adapter for the local llama.cpp Realtime conversation endpoint."""

from __future__ import annotations

import asyncio
from array import array
import base64
from collections import deque
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from inspect import signature
import json
from sys import byteorder
from urllib.parse import urlsplit

from websockets.asyncio.client import ClientConnection, connect

from avi.core.events import VoiceEvent
from avi.core.voice_delegation import DELEGATE_TOOL, RESULT_TOOL
from avi.protocols.media import SAMPLE_RATE_HZ as _RATE
from avi.providers.base import VoiceCapabilities
from avi.providers.resample import StreamingResampler


_PREROLL = _RATE // 5
_START = _RATE * 60 // 1000
_END = _RATE // 2
_MAX_TURN = 25 * _RATE
_MIN_RMS = 350
_MAX_PENDING_TOOLS = 8
_INSTRUCTIONS = (
    "Respond with function calls, and interleaved text and audio. "
    "Speak in the user's language. Call the listed tool for a delegated task. "
    "Copy the exact query the user supplies. When the user asks for a task result, "
    "use its run ID. For the last task, copy the ID from the previous delegation "
    "tool result. Speak the returned result or status accurately. "
    "Read run IDs aloud only if asked.\n\nList of tools:"
)


def valid_realtime_url(value: str) -> bool:
    try:
        url = urlsplit(value)
        return (
            not any(char.isspace() for char in value)
            and url.scheme in {"ws", "wss"}
            and bool(url.hostname)
            and (url.port is None or url.port > 0)
            and url.username is None
            and url.password is None
            and url.path == "/v1/realtime"
            and not url.query
            and not url.fragment
        )
    except ValueError:
        return False


def _tool(name: str, description: str, argument: str, limit: int) -> dict:
    return {
        "type": "function", "name": name, "description": description,
        "parameters": {
            "type": "object", "additionalProperties": False, "required": [argument],
            "properties": {argument: {"type": "string", "minLength": 1, "maxLength": limit}},
        },
    }


def _voiced(pcm: bytes) -> bool:
    samples = array("h")
    samples.frombytes(pcm)
    if byteorder != "little":
        samples.byteswap()
    return sum(sample * sample for sample in samples) >= len(samples) * _MIN_RMS**2


@dataclass
class _Response:
    sequence: int
    upstream_id: str | None = None
    cancelled: bool = False
    calls: dict[str, dict] = field(default_factory=dict)


class LlamaRealtimeProvider:
    """Stream mono PCM and route structured calls through AVI's tool journal."""

    capabilities = VoiceCapabilities(tool_calls=True, response_cancellation=True)

    def __init__(self, url: str):
        if not valid_realtime_url(url):
            raise ValueError("Invalid llama.cpp Realtime URL")
        self._url = url
        self._socket: ClientConnection | None = None
        self._lock = asyncio.Lock()
        self._resampler = StreamingResampler(24_000, _RATE)
        self._delegation = False
        self._sequence = 0
        self._response: _Response | None = None
        self._pending: dict[str, str | None] = {}
        self._preroll: deque[bytes] = deque()
        self._preroll_samples = 0
        self._onset = 0
        self._utterance_samples = 0
        self._silence = 0
        self._turn_ended = False
        self._queued_audio: deque[bytes] = deque()

    def enable_delegation_tools(self) -> None:
        if self._socket is not None:
            raise RuntimeError("Configure llama.cpp tools before starting the session")
        self._delegation = True

    async def start(self) -> None:
        if self._socket is not None:
            raise RuntimeError("llama.cpp session already started")
        url = urlsplit(self._url)
        # Older websockets clients connect directly and have no proxy option.
        direct = {"proxy": None} if "proxy" in signature(connect).parameters else {}
        self._socket = await connect(
            self._url, host=url.hostname, port=url.port or (443 if url.scheme == "wss" else 80),
            **direct, open_timeout=5, close_timeout=1,
            max_size=262_144, max_queue=8,
        )
        try:
            async with asyncio.timeout(5):
                created = await self._recv()
                if created["type"] != "session.created":
                    raise ValueError("llama.cpp did not create a Realtime session")
                output = created["session"]["audio"]["output"]["format"]
                rate = output["rate"]
                if output.get("type", "audio/pcm") != "audio/pcm" or not 8_000 <= rate <= 48_000:
                    raise ValueError("Unsupported llama.cpp audio output format")
                self._resampler = StreamingResampler(rate, _RATE)
                tools = []
                if self._delegation:
                    tools = [
                        _tool(DELEGATE_TOOL, "Submit an approved read-only query to Hermes.",
                              "query", 4096),
                        _tool(RESULT_TOOL, "Read the retained Hermes result for this AVI run ID.",
                              "run_id", 128),
                    ]
                session = {
                    "instructions": _INSTRUCTIONS,
                    "audio": {"input": {"format": {"type": "audio/pcm", "rate": _RATE}}},
                    "tools": tools,
                    "max_output_tokens": 256,
                }
                if not tools:
                    session["output_modalities"] = ["text", "audio"]
                await self._send("session.update", session=session)
                if (await self._recv())["type"] != "session.updated":
                    raise ValueError("llama.cpp did not accept the session configuration")
        except BaseException:
            await self.close()
            raise

    async def send_audio(self, pcm: bytes) -> bool:
        if not pcm or len(pcm) % 2 or len(pcm) > _PREROLL * 2:
            raise ValueError("Expected a bounded PCM16 audio chunk")
        length = len(pcm) // 2
        voiced = _voiced(pcm)
        interrupt_playback = False
        async with self._lock:
            if self._turn_ended:
                return False
            if not self._utterance_samples:
                self._preroll.append(pcm)
                self._preroll_samples += length
                while self._preroll_samples > _PREROLL:
                    self._preroll_samples -= len(self._preroll.popleft()) // 2
                self._onset = self._onset + length if voiced else 0
                if self._onset < _START:
                    return False
                self._utterance_samples = self._preroll_samples
                self._queued_audio.extend(self._preroll)
                self._preroll.clear()
                self._preroll_samples = self._onset = 0
                # Generation can finish several seconds before playback.
                interrupt_playback = self._response is None
                await self._cancel_locked()
            else:
                self._queued_audio.append(pcm)
                self._utterance_samples += length
                self._silence = 0 if voiced else self._silence + length
            self._turn_ended = self._silence >= _END or self._utterance_samples >= _MAX_TURN
            await self._flush_audio()
        return interrupt_playback

    async def _flush_audio(self) -> None:
        if self._response is not None or self._pending:
            return
        while self._queued_audio:
            pcm = self._queued_audio.popleft()
            await self._send("input_audio_buffer.append", audio=base64.b64encode(pcm).decode("ascii"))
        if self._turn_ended:
            self._utterance_samples = self._silence = 0
            self._turn_ended = False
            # llama.cpp ends the current audio item as part of response.create.
            await self._create_response()

    async def _create_response(self, **options: object) -> None:
        self._sequence += 1
        self._response = _Response(self._sequence)
        await self._send("response.create", response=options)

    async def _submit_text(self, text: str) -> None:
        async with self._lock:
            if self._response or self._pending or self._utterance_samples:
                raise RuntimeError("llama.cpp already has an active turn")
            await self._send("conversation.item.create", item={
                "type": "message", "role": "user",
                "content": [{"type": "input_text", "text": text}],
            })
            await self._create_response()

    async def inject_context(self, text: str, *, interrupt: bool = False) -> None:
        raise NotImplementedError("llama.cpp does not support asynchronous context injection")

    async def cancel_response(self) -> None:
        async with self._lock:
            await self._cancel_locked()

    async def cancel_response_if_current(self, response_id: int) -> None:
        async with self._lock:
            if self._response and self._response.sequence == response_id:
                await self._cancel_locked()

    async def _cancel_locked(self) -> None:
        if self._response is not None and not self._response.cancelled:
            self._response.cancelled = True
            self._resampler.reset()
            await self._send("response.cancel")

    async def tool_result(self, call_id: str, result: dict) -> None:
        async with self._lock:
            if call_id not in self._pending or self._pending[call_id] is not None:
                raise ValueError("Unknown or already answered llama.cpp tool call")
            self._pending[call_id] = json.dumps(result, ensure_ascii=False, allow_nan=False)
            if any(output is None for output in self._pending.values()):
                return
            for pending_id, output in self._pending.items():
                await self._send("conversation.item.create", item={
                    "type": "function_call_output", "call_id": pending_id, "output": output,
                })
            self._pending.clear()
            await self._create_response(tool_choice="none", output_modalities=["text", "audio"])

    async def events(self) -> AsyncIterator[VoiceEvent]:
        try:
            while self._socket is not None:
                message = await self._recv()
                async with self._lock:
                    events = await self._handle(message)
                for event in events:
                    yield event
        except (asyncio.CancelledError, GeneratorExit):
            raise
        except Exception:
            yield VoiceEvent("error", {"code": "llama_realtime_stream_failed"})

    async def _handle(self, message: dict) -> list[VoiceEvent]:
        kind = message.get("type")
        if kind == "error":
            raise RuntimeError("llama.cpp protocol error")
        response = self._response
        if response is None:
            return []
        if kind == "response.created":
            response.upstream_id = message["response"]["id"]
        elif kind == "response.done":
            return await self._finish_response(response, message["response"])
        elif message.get("response_id") == response.upstream_id and not response.cancelled:
            if kind == "response.output_audio.delta":
                pcm = self._resampler.push(base64.b64decode(message["delta"], validate=True))
                return [VoiceEvent("audio", pcm, response_id=response.sequence)] if pcm else []
            if kind == "response.output_item.done":
                self._add_call(response, message["item"])
        return []

    def _add_call(self, response: _Response, item: dict) -> None:
        if item.get("type") != "function_call":
            return
        name, call_id = item["name"], item["call_id"]
        arguments = item["arguments"]
        if (
            not self._delegation or name not in {DELEGATE_TOOL, RESULT_TOOL}
            or not isinstance(call_id, str) or not 1 <= len(call_id) <= 128
            or not all("!" <= char <= "~" for char in call_id)
            or not isinstance(arguments, str) or len(arguments) > 8192
            or (call_id not in response.calls and len(response.calls) >= _MAX_PENDING_TOOLS)
        ):
            raise ValueError("Invalid llama.cpp tool call")
        args = json.loads(arguments)
        if not isinstance(args, dict):
            raise ValueError("llama.cpp tool arguments must be an object")
        call = {"id": call_id, "name": name, "args": args}
        if response.calls.setdefault(call_id, call) != call:
            raise ValueError("Conflicting llama.cpp tool call")

    async def _finish_response(self, active: _Response, response: dict) -> list[VoiceEvent]:
        if response["id"] != active.upstream_id:
            return []
        self._response = None
        self._resampler.end_turn()
        status = response["status"]
        if active.cancelled or status == "cancelled":
            await self._flush_audio()
            return [VoiceEvent("interrupted", {"source": "cancel"}, response_id=active.sequence)]
        if status not in {"completed", "incomplete"}:
            raise RuntimeError("llama.cpp did not complete a response")
        for item in response.get("output", []):
            self._add_call(active, item)
        self._pending = dict.fromkeys(active.calls)
        await self._flush_audio()
        return [
            *(VoiceEvent("tool_call", call, response_id=active.sequence) for call in active.calls.values()),
            VoiceEvent("turn_complete", response_id=active.sequence),
        ]

    async def _send(self, kind: str, **fields: object) -> None:
        if self._socket is None:
            raise RuntimeError("llama.cpp session is closed")
        await self._socket.send(json.dumps({"type": kind, **fields}, ensure_ascii=False))

    async def _recv(self) -> dict:
        if self._socket is None:
            raise RuntimeError("llama.cpp session is closed")
        payload = json.loads(await self._socket.recv())
        if not isinstance(payload, dict):
            raise ValueError("Invalid llama.cpp event")
        return payload

    async def close(self) -> None:
        socket, self._socket = self._socket, None
        if socket is not None:
            await socket.close()
