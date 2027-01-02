# Gemini Live provider (JEV-23)

`avi.providers.gemini_live.GeminiLiveProvider` implements the existing
`VoiceProvider` port. `/ws/avip` constructs it when `GEMINI_API_KEY` and
`GEMINI_LIVE_MODEL` are both set. Uplink PCM goes to `send_audio`. Downlink
frames are the provider's 16 kHz audio. `turn_complete` and `tool_call` stay
inside the gateway. The gateway routes [authorized tasks](#tools) to Hermes.
`interrupted` becomes one versioned AVIP message,
`response.interrupted`, naming the playback generation to flush. Audio after
that message is the next generation. The gateway buffers up to three seconds
of PCM across provider events and sends nominal 20 ms frames up to 160 ms
ahead of playback. It drops excess audio at capacity and keeps reading
provider control events.
An idle `cancel_response` does not arm a hold: suppression starts only after
this generation has emitted audio, and a second cancel does not wait for a
second `turn_complete`.

`GET /health` reports `voice` as `live`, `mock`, or `not_configured`, plus
`voice_reason` (`configured`, `mock_media`, `model_unconfigured`, or
`credentials_absent`). The body has no key and no model id.

`AVIP_MOCK_MEDIA=1` is the mirror fallback when the key or the model is
missing. It does not override a complete Live configuration: unset
`GEMINI_API_KEY` to force the mirror. A key without a single model token
does not select a model and does not open a socket. `GOOGLE_API_KEY` is
ignored. This repository does not load a dotenv file.

The compatibility spike remains `avi.providers.gemini_live_spike` and
[ADR-011](../adr/011-gemini-live-compatibility.md). This page is the adapter
that follows that spike. It does not add a Hermes contract or any physical
actuation.

## What the port does

`VoiceProvider` and `VoiceEvent.kind` are unchanged:

| Method | Adapter behavior |
| --- | --- |
| `start` | Opens one Developer API Live session when `GEMINI_API_KEY` and `GEMINI_LIVE_MODEL` are both set. `vertexai=False`. No model id is embedded. |
| `send_audio(pcm)` | 16 kHz mono PCM s16le, the AVIP uplink profile. Declared as `audio/pcm;rate=16000`. The method still has no sample-rate argument. |
| `events` | One consumer. `audio` payloads are 16 kHz PCM s16le. |
| `tool_result(call_id, result)` | `send_tool_response` for a call the session has already emitted. |
| `cancel_response` | `send_client_content(turns=None, turn_complete=True)` (`CANCEL_SIGNAL`). There is no Live method with this name. Queued audio is dropped. Later chunks from that generation are dropped until `turn_complete`. The next turn is emitted. This does not cancel an agent run. |
| `close` | Cancels the uplink and downlink tasks and closes the socket. Idempotent. |

`submit_text` exists on the class for the gated smoke. It is not part of
`VoiceProvider`, and the gateway does not call it. The mounted session
forwards microphone PCM only.

Legacy `/ws` still answers `cancel_response` with `unsupported`. Wiring that
control message to this provider is not part of this change.

## Interface diff against the spike

ADR-011 listed signals the port does not name. They are mapped onto the
existing event kinds. Payloads are dicts except `audio`, which is bytes.

| Live signal | `VoiceEvent` |
| --- | --- |
| Downlink PCM | `audio`. 24 kHz input is resampled to 16 kHz. A later chunk at a different rate is `error` / `sample_rate_changed` and the session closes. |
| `server_content.interrupted` | `interrupted` with `{"source": "server"}`. Queued downlink audio is dropped. |
| `cancel_response` | `interrupted` with `{"source": "cancel", "signal": CANCEL_SIGNAL}`. Audio until the next `turn_complete` is not emitted. |
| `function_calls` | One `tool_call` per call: `id`, `name`, `args`. |
| `tool_call_cancellation` | `error` / `tool_call_cancelled` and the ids. Those calls are forgotten. This is not agent-run cancellation. |
| `turn_complete` | `turn_complete`. The payload includes `reason`, `generation_complete`, `interaction_status`, and `transcript_present`. The transcript text is not copied out of the SDK message. |
| `GoAway` | `error` / `go_away`, then the session is closed. |
| Session resumption update | Counted only as `resumption_updates` when `resumable` is true. `new_handle` is never read and never stored. |
| Connect or stream failure | `error` / `provider_error` with a redacted `detail`, or `ProviderSessionError` from `start`. |

`generation_complete` and `interaction_status` are not separate event kinds.
They ride on the next `turn_complete`.

Session resumption is not enabled on the provider config. The spike still
enables it for its own measurement. This adapter closes on `GoAway` instead of
resuming. Automatic renewal is deferred.

## PCM

Live input is 16 kHz. Live output is 24 kHz. AVIP playback is 16 kHz.
`StreamingResampler` keeps the fractional read cursor across chunks. Three
seconds of 24 kHz PCM pushed in 20 ms pieces matches one push and yields
exactly three seconds at 16 kHz. At `turn_complete`, and on interrupt or
cancel, `end_turn` drops the unread tail before the completion event. A
one-sample remainder therefore cannot prefix the next utterance.

The browser helper `resampleS16leToAvip` is still a one-shot conversion.
`S16leResampler` in `clients/browser/pcm.js` is the streaming equivalent for a
client that receives 24 kHz chunks. The voice page still refuses to play 24 kHz
bytes as 16 kHz. The provider emits 16 kHz PCM for the gateway.
The mock mirror does not call either resampler.

Uplink inside the provider is capped at 8 chunks. A full queue drops the newest
chunk and counts `dropped_uplink_chunks`. It does not insert silence. Downlink
events are capped at 8 audio events. A full audio queue drops the newest event.
Control events are capped at 32; overflow closes the session with
`event_overflow`. One uplink chunk may not exceed 32,000 bytes. A tool result
may not exceed 16 KiB of JSON.

## Uplink clock after a dropped frame

Browser capture drops frames when the WebSocket send budget is full, and it
drops the oldest frames when one callback produces more than 8. Those drops do
not advance the AVIP sequence. They do advance the sender media clock by 20 ms
per dropped nominal frame (`noteCaptureGap` / `UplinkClock.note_capture_gap`).
The next frame that is sent keeps the next sequence number and a later
timestamp. Silence is not inserted, because the queue is already full.
`skippedMediaUs` counts that gap. A contiguous sequence is not continuous
speech. The headless client exposes the same clock method. The gateway mirror
clock is unchanged.

## Tools

A voice-only session declares one function, `avi_ack`. It takes an empty
object and does not control a device. `behavior` is set explicitly to
`BLOCKING` or `NON_BLOCKING`. The default is `NON_BLOCKING`, which the 3.8 Live
model page describes as the default and which extended thinking requires.
`BLOCKING` remains available for a caller that selects a synchronous model.
Omitted behavior is not used, because ADR-011 records that the model page and
the tools guide disagree about the default for this handshake.

When the gateway has a durable runtime and the client negotiates
`durable_runs`, Gemini receives two synchronous functions instead. The
gateway checks the connection grant and the exact query allowlist before
`avi_delegate_read_only` submits a task. Its receipt contains an AVI run ID.
Gemini calls `avi_read_run_result` with that ID to get the answer. Each lookup
can wait up to 35 seconds for background reconciliation while audio continues.
A pending status does not guarantee a later spoken update. Task results sent
to Google are limited to 1,024 characters. Use a dedicated read-only profile
and approve only content suitable for this cloud session.

`tool_result` sends `send_tool_response`. For `NON_BLOCKING`, the SDK field
`FunctionResponse.scheduling` is `WHEN_IDLE`. For `BLOCKING`, scheduling is
omitted. The adapter does not send `INTERRUPT`, and it does not send the
`INTERRUPTED` token from the 3.8 model page. That spelling is still unresolved.
The tools guide's placement of `scheduling` inside the response JSON is not
used; the typed SDK field is.

`run_tool_handshake` opens two short sessions, one per behavior, asks for
`avi_ack`, waits 1.5 s to see whether audio arrives before the response, then
sends the tool result. `audio_before_tool_response` is the observation. It is
not a proof that every future call will wait or continue. The report stores
that flag, the configured behavior, and whether `turn_complete` arrived. It
does not store arguments, audio, the key, or a resumption handle.

`run_duplex_roundtrip` sends 100 ms of 16 kHz silence, then one text turn that
asks for a spoken word, and records downlink byte count and milliseconds from
the text send to the first nonempty 16 kHz audio event. A pass requires
these observations in order, before the first turn boundary:

1. Downlink audio triggers one cancel attempt (`cancel_attempted`).
2. The adapter emits its local `interrupted` event with source `cancel` and
   the exact `CANCEL_SIGNAL` after the SDK send returns (`cancel_sent`).
3. A decoded `interrupted` event with source `server` follows that marker
   (`server_interruption_after_send`). `saw_server_interruption` also counts
   earlier server events, which cannot satisfy this step.
4. The provider emits `turn_complete` (`saw_turn_complete`).

A no-op cancel or ordinary completion without a server interruption fails.
A missing send marker means the send is unverified. Event order cannot
establish causality, even on a pass. The server event has no correlated
acknowledgement, so `cancel_accepted` remains `None`. Silence and a text
prompt do not demonstrate spoken barge-in or audible playback cutoff.

Neither function runs unless `GEMINI_API_KEY` is set. A key without
`GEMINI_LIVE_MODEL` fails closed. `GOOGLE_API_KEY` does not authorize a call.

This environment had no `GEMINI_API_KEY`. The live duplex round trip and the
tool handshake were skipped. `BLOCKING` versus `NON_BLOCKING` on the selected
model is therefore still not a measured result. The offline tests cover the
handshake shape with a fake session: the tool call is observed, the response
dict is the one `send_tool_response` would send, and scheduling is present only
for `NON_BLOCKING`.

## Negative cases

- Missing or blank `GEMINI_API_KEY`: `ProviderNotConfigured`, no socket.
- Key set, model missing or not a single token: `ModelUnconfigured`. The value is not echoed.
- Connect failure, `GoAway`, and `close` during connect: tasks are cancelled and `close` is called on the session that was opened.
- Odd, empty, or oversized PCM is rejected.
- `send_audio` before `start`, a second `start`, and a second `events` consumer raise.
- Unknown tool id, a non-dict result, and an oversized result are rejected and not sent.
- Server `interrupted` does not emit the audio that arrived on that message.
- A resumption handle on a `GoAway` message is not retained in the provider or the event.
- Error text is passed through `redact` before shutdown clears the in-memory key. The warning log and `ProviderSessionError` use that text. The raised error is not chained to the original exception, so `__cause__` and `__context__` do not keep the key.

## Browser assets

`GET /voice` reads an allowlist. A wheel built from this repo includes those
files at `avi/_browser/`. A source checkout uses `clients/browser` when the
packaged directory is incomplete. A complete packaged directory wins. The route
still rejects names outside the allowlist. `hatchling` is a dev dependency so
the unit test can build that wheel without a separate download during the test.

## Commands

Offline, from a Python 3.12 environment:

```sh
python -m pip install -e '.[dev,gemini-live]'
python -m unittest discover -s tests -v
```

On this workspace, CPython 3.12.3, that run was **220 tests, 214 passed, 6
skipped**. The skips are `test_live_round_trip_when_configured`,
`test_live_duplex_and_tool_handshake_when_configured`,
`test_provider_path_report_when_the_provider_exists`,
`test_silence_uplink_stays_open`,
`test_configured_gateway_returns_speech`, and
`test_live_interrupt_keeps_the_next_response`, all because `GEMINI_API_KEY`
was unset. The spike module exits 2 in that case.

With a key and a model code from ADR-011, the same discovery runs the live
tests. There is no separate command required. To run only the adapter module's
gated checks:

```sh
python -m unittest tests.test_gemini_live_provider.ProviderContractTests.test_live_duplex_and_tool_handshake_when_configured -v
```

CI is the existing Python checks workflow: Ubuntu and macOS, Python 3.12 and
3.13, `pip install -e '.[dev,gemini-live]'`, then `unittest discover`. This
change does not add a credential to CI. The live tests skip there.

## Latency

No credential was available here, so no Live round trip was timed. The duplex
report's `first_audio_ms` is the only latency field, and it is filled only when
that gated test runs. It is the time from the text turn to the first resampled
audio event on one machine. It is not a cross-host or product SLO.

## Security

- The key stays in the process environment. This repository does not load
  `.env` files. The provider reads `GEMINI_API_KEY` only.
- Reports and `repr` do not include the key, PCM, or a resumption handle.
- Nothing in this adapter writes those values to disk.
- Tool arguments are copied into the in-memory `tool_call` event because
  `tool_result` cannot be built without them. They are not logged.
- Transcript text is not copied into `VoiceEvent`.
- The provider does not call an agent and does not actuate hardware.
- The gateway bind and origin allowlist are unchanged.

## Gateway soak

Nomi can run this after the mount is merged. Headphones on. The page plays
16 kHz AVIP frames. Live output is resampled to that profile, split into
20 ms frames, and paced so the speaker horizon stays under 160 ms. Stop
playback is still local: it does not send `cancel_response`. A provider
interrupt sends `response.interrupted` and the page flushes only that
generation. A GoAway closes the socket instead of renewing the Live session.

```sh
python -m pip install -e '.[dev,gemini-live]'
export GEMINI_API_KEY='your-key'
export GEMINI_LIVE_MODEL='gemini-3.8-live'
unset AVIP_MOCK_MEDIA
python -m uvicorn avi.main:app --host 127.0.0.1 --port 8000 --ws-max-size 16384 --ws-max-queue 16
```

`GEMINI_LIVE_MODEL` has no default. `gemini-3.8-live` is the code measured in
ADR-011; use the operator's pin if it differs. Then:

```sh
curl -sS http://127.0.0.1:8000/health
```

`voice` is `live` and `voice_reason` is `configured`. Open
`http://127.0.0.1:8000/voice` on that same machine, allow the microphone, and
talk. Downlink audio is the provider, not a microphone echo.

Mock mirror, with Live left unconfigured:

```sh
env -u GEMINI_API_KEY -u GEMINI_LIVE_MODEL AVIP_MOCK_MEDIA=1 \
  python -m uvicorn avi.main:app --host 127.0.0.1 --port 8000 --ws-max-size 16384 --ws-max-queue 16
```

Health then reports `voice` `mock`. Unset both the key and `AVIP_MOCK_MEDIA`
and health reports `voice` `not_configured`. A key with no model reports
`voice_reason` `model_unconfigured` and does not call Google.

The credentialed gateway checks skip when `GEMINI_API_KEY` is unset and fail
closed when the model pin is missing. Speech is elicited with the server-side
`AVIP_LIVE_ELICIT` text turn (not an AVIP message). Silence stays a separate
smoke and does not require downlink. The interrupt check cancels the active
generation and requires the next spoken turn.

```sh
PYTHONPATH=tests python -m unittest -v test_avip_live_mount.LiveGatewayTests
```

The browser interruption check does not need a microphone or a key. It is
part of `voice-check.mjs`, which the unit suite already runs:

```sh
node clients/browser/voice-check.mjs
```

The adapter's duplex and tool-handshake test is still:

```sh
python -m unittest tests.test_gemini_live_provider.ProviderContractTests.test_live_duplex_and_tool_handshake_when_configured -v
```

## Deferred

- Automatic session renewal across `GoAway`. The socket closes. The next
  connection is a new Live session.
- Choosing between the SDK scheduling token `INTERRUPT` and the model-page
  token `INTERRUPTED`. Neither is sent.
- A credentialed measurement of `BLOCKING` versus `NON_BLOCKING`, and of
  `first_audio_ms`, on the operator's model.
- Copying transcript text onto an event.
- Connecting legacy `/ws` `cancel_response` to this provider. That socket
  still reports `voice: false`.
- Filling telemetry `cost` from a Live session. The mounted gateway sets
  `path` to `provider` and `scenario` to `gemini-live`. The report still has
  no PCM, key, or resumption handle. The browser page still records the same
  local timing names, plus `skippedMediaUs` for dropped uplink audio.

### Trusted text on a paired browser

Use a dedicated Hermes profile with `platform_toolsets.api_server: []`, no
MCP servers and no ambient capabilities. The gateway checks that configuration
and the authenticated `/v1/toolsets` response at startup and before each
submission. This is a deployment check. The Hermes instance itself must
enforce the tool restrictions, including any profile-specific overrides.
Use the same profile for the config path, loopback API and bearer credential.

With the `gemini-live` and `hermes` extras installed, set `GEMINI_API_KEY`,
`GEMINI_LIVE_MODEL` and `HERMES_API_KEY` in the gateway environment. Unset
local voice overrides. Start a dedicated gateway with its own state directory.

```sh
python -m avi.local_gateway --state-dir ~/.avi-trusted --owner local \
  --hermes-origin http://127.0.0.1:18642 --backend-scope trusted-text-v1 \
  --trusted-text-profile ~/.hermes/profiles/voice/config.yaml --grant-seconds 43200
```

As the owner, launch the paired tab on the gateway machine with
`python -m avi.pairing ~/.avi-trusted`. The launcher writes a private digest
and opens a one-use URL fragment that expires in 90 seconds. The browser
removes the fragment, then exchanges the challenge for a grant scoped to
that pairing's task history. The grant stays in browser memory for up to
12 hours. While the grant is valid, open **Agents** in the same tab and use
**Find my runs** to check a task from a previous voice session.

After a reload, a new tab, grant expiry, or a gateway restart, open the
desktop launcher to pair for new tasks. Each new pairing creates a separate
run owner. Its **Find my runs**, **Read result**, and **Replay updates**
can only access that pairing's runs. A run ID alone grants no access.
If the original tab is still paired, check the earlier task there before
submitting it again. A denied lookup leaves the task's outcome unknown
to this tab. Pairing and lookups never resubmit the task.

**Trusted text** lets the voice model delegate arbitrary text without a prompt.
Google receives audio and authorized task results. Anyone speaking near the
microphone can request text tasks during a paired session. Disable the checkbox
before starting for voice only. End the session and select **Disconnect** to
revoke the grant. Already submitted tasks may still finish. A manually opened
workspace has no automatic delegation. The existing exact-query mode remains
separate and cannot be combined with trusted text.
