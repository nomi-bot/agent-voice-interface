# English duplex qualification with paired Hermes

## Offline by default

Use Python 3.12 or 3.13 from the repository root.

```sh
python -m pip install -e '.[dev,gemini-live,hermes]'
python -m unittest discover -s tests -p 'test_paired_duplex_qualification.py' -v
```

Expect seven passes and one skipped loopback preflight. The test uses temporary
pairing state and SQLite databases. It serves `/voice` in process, redeems
a one-use challenge at `/voice/pair`, and drives the browser's AVIP messages
through `/ws/avip`. No microphone, model account or running server is needed.

- The real Gemini provider receives 16 kHz PCM while previous playback is
  queued. A scripted Live interruption clears the headless playback buffer.
  Delayed old audio must be suppressed. A distinct 24 kHz result marker must
  reach the new playback generation as 16 kHz audio.
- The Live fixture requests one read-only English task. The Hermes HTTP
  fixture exposes a tool-free profile, accepts the task and supplies a
  completed result on polling. AVI must return that result to Live before
  the fixture emits result audio. Enabling a terminal tool must block dispatch.
- A separate test holds the synthetic executor in `running`, disconnects the
  voice socket, and authenticates a new control socket with the same grant.
  The control socket reads the pending run, releases the fixture, and reads
  the completed result. The test requires one Hermes POST and the same run ID.
  It stages PCM markers before and after recovery in separate voice sessions.
  These markers are not speech and do not resume the first voice session.
- The completed-history test redelivers the same provider call after completion
  and uses two new control sockets for **Find my runs** and **Read result**.
  It checks the original run and retained answer with one Hermes POST. A fresh
  spoken request or a new pairing has a different identity.

The English prompt and expected answer are text at the tool boundary.
Synthetic PCM markers prove transport and ordering. Speech understanding,
audibility and interruption latency require a device trial. The Live session
and Hermes HTTP fixtures are independent. A future self-hosted voice adapter
can reuse the executor checks, and a robot client can exercise the same AVIP
media and controls. The path uses native audio throughout, without ASR/TTS.

## Inspect simulated timings

Run the same offline qualification with one JSON line on stdout after the
paired scenario succeeds. The paused-clock regression runs separately and
never prints its injected durations.

```sh
AVI_PAIRED_TIMINGS=1 python -m unittest discover -s tests -p 'test_paired_duplex_qualification.py' -v
```

The `paired-duplex-simulated` report contains only the scenario label,
`flushedFrames` and six `intervalsMs` readings on the headless
[telemetry session clock](voice-telemetry.md#clocks).

| Reading | Start → end |
| --- | --- |
| `startToReady` | Send AVIP session start → receive ready, before grant authentication |
| `openingUplinkToFirstEnqueue` | Send the opening marker → accept the first reply in the playback queue |
| `bargeInUplinkToFlush` | Send overlapping input → apply the matching interruption and empty the queue |
| `hermesDelegateToReceipt` | Issue the delegate tool call → receive its run receipt |
| `hermesReadToResult` | Issue the result tool call → receive the completed answer |
| `resultAudioPushToEnqueue` | Inject the new result audio → accept it in the next playback generation |

These intervals include local scheduling and fixture work. The tool readings
include AVI processing and may include polling. Replay and reconnect have
separate assertions. The paused clock adds 30 s and 12 s at the two tool
responses and checks that neither wait enters the voice readings. The queue
must be empty after the flush and contain only the new marker after playback
resumes. Actual connection setup, speech end, first audible sound and acoustic
cutoff remain unmeasured.

## Optional local preflight

Run only on the gateway Mac with the [paired profile](providers/gemini-live.md#trusted-text-on-a-paired-browser)
already running on the documented ports. This command makes anonymous
loopback GET requests with proxies and redirects disabled.

```sh
AVI_PAIRED_PREFLIGHT=1 python -m unittest discover -s tests -p 'test_paired_duplex_qualification.py' -v
```

| Check | Evidence | Still unverified |
| --- | --- | --- |
| `gemini_mount` | AVI `127.0.0.1:8000/health` reports a live Gemini mount | Google availability, model access and audio |
| `paired_hermes_mount` | AVI reports durable Hermes and trusted text | Actual tab authorization and run completion |
| `hermes_auth_challenge` | `127.0.0.1:18642/v1/toolsets` returns 401 or 403 | Backend identity, authenticated policy and inference |

A failed subtest names the missing signal. A successful preflight leaves
end-to-end status **unverified**. The probes open no model session, redeem
no challenge and submit no task. Preflight provides no timing evidence.

## Separate device trial with live-use authorization

Google receives microphone audio and delegated results. Obtain explicit
authorization for the microphone, voice provider and Hermes inference before
the trial. Keep keys, grants, pairing links, run IDs, code words, audio and
transcripts out of reports.

### Check the trial setup

- Verify the running AVI gateway, its voice provider adapter and the browser
  assets actually loaded from `/voice` come from the same commit. Compare
  served files with that build. [Packaged assets](providers/gemini-live.md#browser-assets)
  can take precedence over checkout files.
- Verify the model and inference provider available to the **Hermes API
  server** handling `/v1/runs` independently of the AVI voice provider.
  A working Hermes CLI or gateway, a healthy AVI mount and an authentication
  challenge cannot establish API inference. Require evidence of actual
  provider execution for the trial run.
- Use an isolated, read-only [Hermes test profile](providers/gemini-live.md#trusted-text-on-a-paired-browser)
  with no tools, MCP, personal context or ambient access. Have Hermes pick
  one fresh, unpredictable, non-sensitive English code word inside that
  profile only after dispatch and return just that word. Keep the speaker
  and voice model blind until the completed result reaches the model.
  Exclude hints, examples and candidate words from prompts, task input,
  history and visible setup.

### Run one English trial

1. Use a fresh paired tab and a **new voice provider session** for each
   attempt, with no resumed context. Enable **Trusted text** and choose
   **Start session**. Once ready, say “Count slowly from one to ten.”
   Keep the microphone open. While the count is audible, interrupt with
   “Stop counting. Ask Hermes for this trial’s code word. Wait for the
   result. You may briefly acknowledge the request, then say the returned word.”
2. Confirm the count stops and stays stopped. Note the first audible reply
   and the interruption delay separately from the Hermes wait. Allow at most
   one brief, honest acknowledgment. Reject repeated acknowledgments, guesses,
   internal tool chatter, or a count that continues or resumes. Check that
   the delegated request contains no proposed answer. Require exactly one
   Hermes dispatch (a single `POST /v1/runs`, accepted). Correlate the AVI run
   receipt with its Hermes run locally.
3. Compare the [adapter's local evidence](#local-adapter-evidence) with the
   Hermes completion and what the listener heard. Require a matched
   `completed` result send to return before the adapter observes answer audio.
   Require the exact returned word to be audible in English after the result.
   Have the listener identify what they heard before viewing the result.
   Record the acknowledgment and answer separately. The adapter trace does not
   identify audio content. Use independent listening or separately validated
   content evidence to identify each utterance.
4. End the voice session. In the same tab with the same grant, reconnect
   through **Find my runs** and **Read result**. Require the same AVI run
   ID, completed status and identical retained word, still exactly one
   dispatch. Avoid reload, re-pairing or a second spoken request. Select
   **Disconnect** after checking. This is a post-completion lookup over a new
   control connection. It does not test recovery while the run is pending or
   resumption of the voice provider session.

### Local adapter evidence

An in-process observer can read `GeminiLiveProvider.delegation_evidence()`
on the session's adapter, including after it closes. The snapshot holds
the first 64 ordered observations and a `truncated` flag. Use a complete
trace for a verdict. AVI keeps the trace in memory. The snapshot contains
fixed labels and session-local numbers only.

The paired workspace's **Agents** view can check a fixed-label summary for
the latest voice session authenticated with that pairing grant. The gateway
retains at most 16 grant-scoped summaries in memory for reconnects. A newer
voice session for the same grant replaces the previous one. A restart or
eviction removes the summary. Revoked or expired grants cannot read it.
The check only reads local observations and does not dispatch a task.
No evidence also covers an empty or evicted trace. The final snapshot is
taken when the socket closes and can miss a send still in progress.
An unavailable or truncated trace cannot establish ordering. The audio
label records when the adapter observed usable PCM. It does not establish
speech generation time, provider consumption, audio content, or audible playback.

| Observation | What the adapter observed |
| --- | --- |
| `send_started` with `admission`, `pending`, `error`, `unmatched` or `no_result` | A reply other than a matched completed answer |
| `send_started` with `completed` | The result lookup returned a nonblank answer for the requested run. The local `run` number groups replies for that run. |
| `send_returned`, `send_failed` or `send_cancelled` | The local SDK call returned, raised or was cancelled. Match it to `send_started` by its `send` number. |
| `model_audio` | The adapter received usable PCM. It records the first chunk in each consecutive span, even if that chunk later gets dropped or flushed. |
| `interrupted`, `suppressed_audio`, `turn_complete` | Interruption observed, stale chunks skipped during the hold, and the turn boundary that releases the hold |

Use the matching `send_returned` to compare local SDK return with local
audio arrival. Audio during the send makes the ordering inconclusive. The
trace cannot establish provider receipt, consumption, generation time or
audibility. The dedicated live trial still needs the exact blind word,
the Hermes run and dispatch checks, and the same result after reconnect.
The delegation prompt asks the voice model to acknowledge the request aloud.
A brief, honest acknowledgment can precede the result. The trace cannot
classify that audio as an acknowledgment, answer, guess, or internal chatter.
It also cannot prove that the model did not generate an answer before the send.
Record client playback and listener observations separately from adapter order.
If the evidence cannot establish the required ordering or content, report the
sequence as unverified.

### Offline protocol review

Walk through these hypothetical traces without opening a session. Each row
assumes the other checks pass. These are manual verdicts, separate from the
automated PCM tests above.

| Observation | Expected verdict |
| --- | --- |
| One brief honest acknowledgment, one dispatch, matched completed result sent before locally observed answer audio, exact word audible afterward, same run and word on later lookup | Pass the sequence check |
| Prompt leaks the word, or the model proposes a guess that Hermes echoes | Fail even if the words match |
| Answer or guess is spoken before result delivery, repeated acknowledgments or internal tool chatter are heard | Fail |
| Count continues or resumes, answer differs, or only text appears | Fail |
| Zero or multiple dispatches, wrong run, or later lookup changes the result or submits again | Fail |
| Result delivery order, dispatch count, build identity or provider execution cannot be established | Unverified |

Report the commit, platform, voice and Hermes API providers, playback
overlap, cutoff, dispatch count, result ordering, audible match and reconnect
match. Report adapter ordering, client playback and listener evidence separately.
Record each missing observation as **unverified**. A controlled
Hermes fixture can exercise voice delivery of a supplied result. The JEV-33
prerecorded cohort evaluates replayed input. Reserve a **live English
full-duplex + Hermes pass** for an observed real-mic trial with actual voice
and Hermes inference and every check satisfied.
