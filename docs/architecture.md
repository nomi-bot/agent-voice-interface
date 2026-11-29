# Current skeleton architecture

This page describes executable behavior. See the [target architecture](architecture/overview.md)
and [canonical roadmap](roadmap/milestones.md) for planned changes.

Browser / future robot → TransportAdapter → VoiceOrchestrator →
VoiceProvider and AgentAdapter. DeviceActionAdapter defines typed gateway-side
device action requests; audio capture/playback stays in Client SDKs.

The control plane uses Python asyncio and FastAPI. Current executable scope is a
local JSON WebSocket with session-owned mock tasks, plus `/ws/avip` for the AVIP
handshake and mock PCM frames. `VoiceProvider` is implemented by
`GeminiLiveProvider`, and the AVIP path does not call it. DeviceActionAdapter remains
a contract only. The Gemini Live compatibility spike is
[ADR-011](adr/011-gemini-live-compatibility.md); the adapter notes are in
[the provider record](providers/gemini-live.md). The orchestrator contains no
Hermes-specific logic. Agent submission returns a run immediately; status,
cancellation, response cancellation, and async context injection are
capability-gated. Future adapters must never block the event loop.

`/ws` is the legacy control plane described below. `/ws/avip` runs one session
driver for every device label: `session.start` to `session.ready`, then JSON
control text and, when audio input was negotiated, binary frames through
`unpack_frame`. A mock sink drains accepted uplink PCM for that socket; it is
not a voice provider. The id, the sink task, and the media queue are dropped
when the socket closes.
That path does not construct an agent adapter or submit runs. `active_sessions`
counts accepted sockets on both paths in this process. It is not a durable
session table. The normative close codes and error envelopes are in the
[AVIP draft](protocols/avip-v1.md).

Local WebSocket security checks `Origin` against loopback origins whenever present
(blocking foreign browser origins). Headless local clients without an `Origin` header
fail closed unless an explicit `LOCAL_CLIENT_TOKEN` is configured and matched via
`Authorization: Bearer <token>`. This remains local defense in depth, not remote auth.

`ControlSession` owns a receiver, an operations worker (`submit`/`status`), a
dedicated cancellation worker (`cancel_task`/`cancel_response`), and a writer in
an asyncio task group. Bounded operation/reply queues keep adapter latency and
transport backpressure from accumulating unbounded work. The receiver handles
`ping` and `stop_playback` directly; they can overtake agent replies, and
cancellations do not wait behind slow submissions. Disconnect, idle expiry and
send failure cancel the sibling tasks before closing the session-owned agent
(`close_agent_on_exit=True`, reserved to flip once durable run ownership replaces
legacy session-owned cleanup). Operation, send and cleanup deadlines are distinct;
an operation timeout returns an error without being reported as an idle timeout.
Async adapters must propagate cancellation and clean up their own resources,
including any remote submission whose result is unknown after a timeout. Python
cannot forcibly stop a coroutine that suppresses cancellation or blocks the event loop.

Stopping playback, cancelling a model response, and cancelling an agent run are
separate operations. A provider interruption should flush client playback without
implicitly cancelling a run. Target durable agent runs should outlive individual voice sessions;
the mock deliberately cancels session-owned work on disconnect to avoid orphan tasks.
Durable runs require explicit ownership, storage and reconnection policy. All
[M2 exit gates](roadmap/milestones.md#m2-exit-gates) must pass before that behavior
can replace the current session-owned policy.

`avi.core.lifecycle` is the VoiceSession, VoiceResponse and AgentRun contract.
Illegal edges fail closed. Playback stop, response interrupt, response failure,
run cancellation and run failure are different operations, and closing a
VoiceSession does not cancel an AgentRun. `/ws/avip` records connecting, active
and closed on that machine. It does not enter reconnecting and does not create
a response or a run. The legacy `/ws` mock is unchanged.

## Protocol (initial control plane)

Client JSON objects: submit(request), status(run_id), cancel_task(run_id), ping,
stop_playback, cancel_response. Server types: ready, run, pong, stop_playback,
unsupported, error. `/ws` still has no binary audio path and no microphone
implementation. AVIP media framing lives in `avi.protocols.media`. The legacy
control session does not call it. `/ws/avip` does, for binary messages after a
ready session with audio input negotiated. An AVIP `session.start` sent to
`/ws` is an unknown legacy message. It does not open an AVIP session.
Malformed messages produce a generic error; runs cannot be accessed across sessions.

## Observability plan

Only active session counting is implemented (process-local app state). Before
performance claims, instrument monotonic timestamps for first response audio,
gateway ingress/egress, interruption-to-playback-stop acknowledgements, delegation
and task completion. Client and server clocks must not be subtracted without
clock alignment. Track queue depth, underruns, audio drops, CPU and RSS separately.
CPU/RSS are process measures unless experimentally attributed to sessions.
There are no measured latency benchmarks or full-duplex results yet.
