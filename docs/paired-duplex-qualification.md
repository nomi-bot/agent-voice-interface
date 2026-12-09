# English duplex qualification with paired Hermes

## Offline by default

Use Python 3.12 or 3.13 from the repository root.

```sh
python -m pip install -e '.[dev,gemini-live,hermes]'
python -m unittest discover -s tests -p 'test_paired_duplex_qualification.py' -v
```

Expect five passes and one skipped loopback preflight. The test uses temporary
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
- Redelivery of the same provider call after completion must leave exactly
  one Hermes POST keyed by the AVI run ID. Two new control sockets reuse
  the tab grant for **Find my runs** and **Read result**. Both must identify
  the original run, with the same retained answer. A fresh spoken request
  or a new pairing has a different identity.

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

Google receives microphone audio and delegated results. Use an isolated,
tool-free Hermes profile and a fresh paired tab. Keep keys, grants, run IDs,
pairing links, audio and transcripts out of the report.

1. Enable **Trusted text** and choose **Start session**. Observe readiness,
   then listen for the first audible reply to this English request,
   “Count slowly from one to ten.” While hearing the count, interrupt with
   “Stop counting. Ask Hermes what color the sky is in the phrase ‘a blue
   sky’. Read its one-word answer aloud.” Keep the mic open throughout.
2. Note when the count stops and whether it resumes unexpectedly. Track
   the wait for Hermes separately from the first reply. Listen for
   “Blue” in English. Check the backend dispatch count for this trial.
   Require one accepted task and a completed answer matching what was heard.
3. End the session. In the same tab, use **Find my runs** and **Read result**.
   Compare the run identity and answer locally. Verify the count stays at
   one. Reloading or pairing again creates a different authorization context.
4. Record the commit, platform, provider and executor availability separately,
   observed playback overlap, interruption, dispatch count, spoken match and
   reconnect match. Mark each missing observation unverified. Claim a live
   pass only when all steps were observed. Disconnect the paired tab.
