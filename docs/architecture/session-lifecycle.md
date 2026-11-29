# Session, response and task lifecycles
Status: **State contracts implemented in `avi.core.lifecycle`.**
Reconnect is a legal session edge, but `/ws/avip` does not enter it.
Live output has session-scoped response IDs. Authenticated AVIP operations use
the durable run service, which persists ownership independently of the socket.

The three machines are synchronous and transport-independent. They share
correlation ids and nothing else. An illegal edge raises `InvalidTransition`
and leaves the machine unchanged: same state, revision, history, reason and
payload. Accepted edges append one history record and increment `revision`
by one. The same calls produce the same history. There is no clock.

Identifiers use the AVIP grammar `[A-Za-z0-9][A-Za-z0-9._:-]{0,127}`. The
lifecycle module does not import the wire parser.

## VoiceSession

`connecting → active → reconnecting / closing → closed.`

| From | To | Operation |
| --- | --- | --- |
| connecting | active | `activate` |
| connecting | closing | `begin_close` |
| active | reconnecting | `lose_transport` |
| active | closing | `begin_close` |
| reconnecting | active | `reattach` |
| reconnecting | closing | `begin_close` |
| closing | closed | `finish_close` |

`closed` has no exit. `activate` requires a session id and is legal only from
`connecting`. `reattach` keeps that id. `lose_transport` keeps it too and does
not cancel a run.

`begin_close` freezes a `SessionCloseReason`: `ended`, `disconnected`,
`failed`, or `abandoned`. That reason is not a response or run outcome.
`cleanup(reason)` is `begin_close` plus `finish_close` from a live state, or
`finish_close` when already closing with the same reason. A second cleanup
with the same reason is a no-op once closed. A different reason is rejected
and does not relabel the session.

`/ws/avip` uses this machine for one socket:

- The session starts in `connecting`.
- `session.ready` is sent, then `activate` moves it to `active`.
- Peer disconnect and idle close 1001 use `cleanup(disconnected)`.
- Protocol and send closes 1002, 1003 and 1013 use `cleanup(failed)`.
- Any other local close code is also `failed`, so a new code is not recorded
  as a clean disconnect.
- A client reconnects by starting a fresh session. A durable run reattach uses
  separate authentication and a run cursor.
- The driver delegates provider media and response cancellation to the Live
  bridge. Its negotiated response IDs identify the currently audible generation.
- Closing the socket releases its sink, media queues and voice provider. The
  durable service retains admitted work and owns reconciliation and expiry.

## VoiceResponse

`requested → streaming → completed / interrupted / failed.`

| From | To | Operation |
| --- | --- | --- |
| requested | streaming | `start_streaming` |
| requested | interrupted | `interrupt` |
| requested | failed | `fail` |
| streaming | completed | `complete` |
| streaming | interrupted | `interrupt` |
| streaming | failed | `fail` |

`completed`, `interrupted` and `failed` have no exits. Completion is legal
only after streaming. Interrupt and failure are both legal before the first
audio, because cancel and provider failure can happen before a stream starts.

`interrupt` is provider-output cancellation. It leaves `failure_code` unset.
`fail` records a failure code and does not pass through `interrupted`.
Neither state can be rewritten into the other. A failure code is a lowercase
token such as `failed`, `timeout` or `provider_error`. It cannot name another
outcome (`cancelled`, `interrupted`, `completed`, and the non-terminal names).

`stop_playback` counts a client audio flush. It is legal in every state,
including a terminal one. It does not change state, revision or history, and
it does not interrupt generation or cancel a run.

`cleanup` is legal only from a terminal state. It marks the response released
and does not change that state. Calling it on `requested` or `streaming`
raises, so cleanup cannot choose interrupt versus failure. A second cleanup
is a no-op.

## AgentRun

`submitted → queued / running → completed / failed / cancelled.`

| From | To | Operation |
| --- | --- | --- |
| submitted | queued | `enqueue` |
| submitted | running | `start` |
| submitted | failed | `fail` |
| submitted | cancelled | `cancel` |
| queued | running | `start` |
| queued | failed | `fail` |
| queued | cancelled | `cancel` |
| running | completed | `complete` |
| running | failed | `fail` |
| running | cancelled | `cancel` |

`completed`, `failed` and `cancelled` have no exits. A direct `start` skips
the queue for an adapter that begins work immediately. `complete` is legal
only from `running`. An optional result string of at most 4096 characters is
payload, not a status.

`cancel` is an explicit owner request. It leaves `failure_code` unset.
`fail` records a failure code and does not pass through `cancelled`.
A cancelled run cannot fail, and a failed run cannot be cancelled.
Repeating `cancel` on an already cancelled run is rejected.

`cleanup` is legal only from a terminal state. A live run must be cancelled
or failed first. Cleanup does not pick one of those, and it does not relabel
the terminal state.

`session_id` on a run is correlation only. It may be omitted. Closing the
voice session that shares that id does not read or write the run.

## Separate operations

Correlate with `session_id`, `turn_id`, `response_id`, `run_id` and
`request_id` where the caller has them. Correlation does not couple transitions.

- `stop_playback` flushes client audio.
- `interrupt` asks a provider to stop the current response when that operation
  exists. The response outcome is `interrupted`.
- `cancel` asks an agent adapter to cancel a run when that adapter supports
  cancellation. The run outcome is `cancelled`.
- `fail` records a terminal failure of a response or a run. It is not cancel.
- Asynchronous `AgentRun` progress/completion updates reach an active voice
  session through capability-gated `VoiceProvider.inject_context(...)` under
  explicit turn-taking arbitration (`wait_for_turn_complete` default, `interrupt`,
  or `client_only`). When a turn is active under `wait_for_turn_complete`,
  notifications are bounded and flushed on transition back to `idle`; if the
  provider does not advertise `context_injection`, updates fall back to
  client-only delivery.

Disconnecting or closing a `VoiceSession` must not cancel an `AgentRun`.
That includes `lose_transport` and `cleanup`.

## Legacy and durable ownership

Default legacy `/ws` tasks belong to the originating session and are cancelled
on disconnect. The opt-in launcher fences legacy admission before opening
durable submissions. Durable runs belong to the authorized owner and can
outlive the original socket. A fresh grant for that owner can read or replay
them within retention. Missing remote evidence leaves reconciliation pending.

See [ADR-009](../adr/009-agent-run-lifecycle.md), the [AVIP negotiated controls](../protocols/avip-v1.md)
and the [durable extension](../protocols/avip-durable-runs-v1.md) for the wire
operations and permission model.

## Voice context on a fresh socket

A reconnect allocates a new AVIP session and a new provider instance. The
client can authenticate again, discover earlier durable runs and read their
results with current permissions. Device labels, previous session IDs and
provider handles cannot restore model conversation history on this route.

### Gate for a future same-process context handover

A provider resume token selects a remote conversation snapshot. It does not
establish which AVI principal may hear it or identify AVI tool calls. The
current driver opens its provider before returning `session.ready`. Durable
authentication happens afterwards. Reusing an old context at this point would
permit provider output before the new grant is checked. The tool journal also
keys deliveries by AVIP session ID and provider call ID. A replayed callback
on a replacement socket would get a new admission request ID.

Implement handover only with these changes together:

1. Move ownership of the provider, tool journal identity and turn correlations
   to a logical conversation that survives an AVIP socket. Bind one output
   transport at a time. Finish or fence writes from the former transport
   before the replacement can receive a frame.
2. Negotiate handover separately and authenticate the new connection **before**
   selecting the conversation or sending its media. Require the same owner and
   authority for any protected content already present in the conversation.
   Fence output if that authority expires or is revoked. Test two claimants
   and a same-owner replacement grant with narrower permissions.
3. Consume one bounded, expiring, process-local reference atomically. Keep the
   provider handle server-side. The provider must identify an eligible current
   checkpoint for the same provider configuration and establish the disposition
   of queued audio and in-flight tool calls. Never retry uncertain submissions
   or replay audio on the assumption the provider missed it.
4. Test an expired or invalid checkpoint, a lost response during admission,
   simultaneous claims, and process restart. On loss of continuity report a
   new voice context and preserve independently authorized access to runs.

The current boundary is exercised by `test_voice_gateway_delegation.py`.
The SDK resumption configuration and provider checkpoint semantics are
described in [ADR-011](../adr/011-gemini-live-compatibility.md).
