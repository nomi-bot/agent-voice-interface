"""Consume the pinned Hermes Runs SSE wire format without retaining remote text."""

from collections.abc import AsyncIterator
import json

from avi.core.durable_store import StreamBatch


MAX_BYTES = 256 * 1024
MAX_FRAME = 32 * 1024
MAX_EVENTS = 64
_LABELS = {
    "run.queued": "Task queued",
    "tool.started": "Tool started",
    "tool.completed": "Tool finished",
    "approval.request": "Approval requested",
    "approval.settled": "Approval settled",
    "message.delta": "Response being generated",
}


async def frames(chunks: AsyncIterator[bytes]) -> AsyncIterator[tuple[bytes | None, bytes]]:
    """Read bounded, LF- or CRLF-terminated SSE records, including fragmented writes."""
    buffer = bytearray()
    identifier = None
    data = None
    size = total = 0
    async for chunk in chunks:
        total += len(chunk)
        if total > MAX_BYTES:
            return
        buffer.extend(chunk)
        while (end := buffer.find(b"\n")) >= 0:
            line = bytes(buffer[:end]).removesuffix(b"\r")
            del buffer[:end + 1]
            size += end + 1
            if size > MAX_FRAME:
                return
            if not line:
                if data is not None:
                    yield identifier, data
                size = 0
                identifier = data = None
            elif line.startswith(b":"):
                continue
            elif line.startswith(b"id:") and identifier is None:
                identifier = line[3:].lstrip(b" ")
            elif line.startswith(b"data:") and data is None:
                data = line[5:].lstrip(b" ")
            else:
                # The pinned Runs endpoint emits at most one ID and one JSON data line.
                return
        if size + len(buffer) > MAX_FRAME:
            return


class ProgressReader:
    def __init__(self, handle: str, after: int):
        self.handle = handle
        self.cursor = after
        self.labels: list[str] = []

    def consume(self, identifier: bytes | None, data: bytes) -> bool:
        try:
            item = json.loads(data)
        except (ValueError, RecursionError):
            return False
        if not isinstance(item, dict) or item.get("run_id") != self.handle:
            return False
        name = item.get("event")
        if type(name) is not str:
            return False
        if name == "replay.truncated":
            oldest = item.get("oldest_retained_seq")
            if (identifier is not None or type(oldest) is not int
                    or not self.cursor + 1 < oldest < 2**53
                    or item.get("requested_seq", self.cursor) != self.cursor):
                return False
            self.cursor = oldest - 1
            self.labels.append("Earlier provider progress unavailable")
            return True
        seq = item.get("seq")
        if type(seq) is not int or not 0 <= seq < 2**53 or identifier != str(seq).encode():
            return False
        if seq <= self.cursor:
            return True
        if seq != self.cursor + 1:
            return False
        self.cursor = seq
        label = _LABELS.get(name)
        if name == "message.delta" and not (type(item.get("delta")) is str and item["delta"]):
            label = None
        if label and (not self.labels or self.labels[-1] != label):
            self.labels.append(label)
        return True

    def batch(self) -> StreamBatch:
        return StreamBatch(self.cursor, tuple(self.labels))
