import asyncio
import json
from pathlib import Path
import tempfile
import unittest

import httpx

from avi.agents.hermes import HermesAgentAdapter
from avi.agents.hermes_durable import HermesDurableBackend
from avi.agents.hermes_http import HermesHttpTransport
from avi.agents.hermes_stream import MAX_FRAME
from avi.core.durable_store import SQLiteRunStore
from avi.local_gateway import open_runtime


HANDLE = "run_" + "a" * 32


def packet(seq, name, *, handle=HANDLE, **details):
    item = {"event": name, "run_id": handle, **details}
    header = b""
    if seq is not None:
        item["seq"] = seq
        header = f"id: {seq}\n".encode()
    return header + b"data: " + json.dumps(item).encode() + b"\n\n"


class Body(httpx.AsyncByteStream):
    def __init__(self, chunks, *, hold=False):
        self.chunks = chunks
        self.hold = hold
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk
        if self.hold:
            await asyncio.Event().wait()

    async def aclose(self):
        self.closed = True


class ProgressTests(unittest.IsolatedAsyncioTestCase):
    def transport(self, handler):
        client = HermesHttpTransport("http://127.0.0.1:9234", "fixture-key",
                                     transport=httpx.MockTransport(handler))
        self.addAsyncCleanup(client.close)
        return client

    async def test_chunked_live_events_resume_and_ignore_private_text(self):
        wire = (
            b": open\n\n"
            + packet(1, "unknown", secret="private")
            + packet(2, "message.delta", delta="private")
            + packet(3, "message.delta", delta="private")
            + packet(4, "tool.started", tool="private", preview="private")
            + packet(5, "tool.completed", tool="private", error=False)
            + packet(6, "run.completed", output="private")
        ).replace(b"\n", b"\r\n")
        body = Body([wire[n:n + 7] for n in range(0, len(wire), 7)], hold=True)

        def events(req):
            self.assertEqual(req.headers["Last-Event-ID"], "0")
            self.assertEqual(req.headers["authorization"], "Bearer fixture-key")
            self.assertEqual(req.url.path, f"/v1/runs/{HANDLE}/events")
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=body)

        transport = self.transport(events)
        # A continuously open remote stream must publish a visible update promptly.
        batch = await asyncio.wait_for(transport.read_progress(HANDLE, 0), timeout=0.75)
        self.assertEqual(batch.cursor, 6)
        self.assertEqual(batch.labels, ("Response being generated", "Tool started", "Tool finished"))
        self.assertTrue(body.closed)

    async def test_untrusted_frames_cannot_advance_cursor_and_explicit_gap_is_visible(self):
        cases = (
            (packet(3, "tool.started"), 1, ()),
            (packet(2, "tool.started", handle="other"), 1, ()),
            (packet(2, "tool.started").replace(b"id: 2", b"id: 3"), 1, ()),
            (b"id: 2\ndata: " + b"x" * MAX_FRAME, 1, ()),
            (packet(None, "replay.truncated", oldest_retained_seq=5, requested_seq=1)
             + packet(5, "approval.request"), 5, ("Earlier provider progress unavailable", "Approval requested")),
            (packet(1, "message.delta", delta="repeated") + packet(2, "message.delta", delta="new"), 2,
             ("Response being generated",)),
        )
        for data, sequence, labels in cases:
            transport = self.transport(lambda req: httpx.Response(
                200, stream=Body([data]), headers={"content-type": "text/event-stream"}))
            batch = await transport.read_progress(HANDLE, 1)
            self.assertEqual((batch.cursor, batch.labels), (sequence, labels))

    async def test_launcher_preserves_replay_across_restart_and_missing_provider_stream(self):
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        state.chmod(0o700)
        private = "one private fixture delta"
        observations = []
        stage = 1
        completed = False

        def http(req):
            if req.method == "POST":
                self.assertEqual(stage, 1)
                return httpx.Response(202, json={"run_id": HANDLE, "status": "started"})
            if req.url.path.endswith("/events"):
                observations.append((stage, req.headers.get("Last-Event-ID")))
                if stage == 1:
                    data = packet(0, "message.delta", delta=private)
                elif stage == 2:
                    data = packet(0, "message.delta", delta=private) + packet(1, "tool.started", tool=private)
                else:
                    return httpx.Response(404)
                return httpx.Response(200, stream=Body([data]), headers={"content-type": "text/event-stream"})
            return httpx.Response(200, json={"object": "hermes.run", "run_id": HANDLE,
                                             "status": "completed" if completed else "running", "output": "done"})

        def start(read_only):
            client = self.transport(http)
            backend = HermesDurableBackend(HermesAgentAdapter(client))
            return open_runtime(state, backend=backend, owner="alice", scope="scope",
                                queries=["approved"], read_only=read_only, grant_seconds=60,
                                read_progress=client.read_progress)

        async def until_event(runtime, auth, run_id, text):
            async with asyncio.timeout(5):
                while True:
                    replay = await runtime.runs.progress(auth, run_id)
                    if any(e.payload.get("text") == text for e in replay.events):
                        return replay
                    await asyncio.sleep(0.05)

        async with start(False) as runtime:
            auth = runtime.credentials.authenticate((state / "client.grant").read_text().strip())
            run = await runtime.runs.submit(auth, "fixture-id", "read_only", {"query": "approved"})
            first = await until_event(runtime, auth, run.run_id, "Response being generated")
            first_cursor = first.resume_cursor
        store = SQLiteRunStore(state / "runs.sqlite3")
        self.assertEqual(store.stream_targets("different-scope", "", 4), ())
        self.assertEqual(store.stream_targets("scope", "", 4)[0].after, 0)

        stage = 2
        async with start(True) as runtime:
            auth = runtime.credentials.authenticate((state / "client.grant").read_text().strip())
            await until_event(runtime, auth, run.run_id, "Tool started")
            self.assertIn((2, "0"), observations)
            stage = 3
            async with asyncio.timeout(5):
                while (3, "1") not in observations:
                    await asyncio.sleep(0.05)
            completed = True
            async with asyncio.timeout(5):
                while (await runtime.runs.result(auth, run.run_id)).result != "done":
                    await asyncio.sleep(0.05)
            replay = await runtime.runs.attach(auth, run.run_id, after_cursor=first_cursor)
            labels = [e.payload["text"] for e in replay.events if e.kind == "progress"]
            self.assertEqual(labels, ["Tool started"])
            self.assertEqual(replay.events[-1].kind, "completed")
        self.assertNotIn(private.encode(), (state / "runs.sqlite3").read_bytes())
