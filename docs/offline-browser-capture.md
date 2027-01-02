# Offline English browser capture on macOS

Run on each Mac from the checkout root in an unrestricted terminal or an
approved outside-sandbox execution. Never launch Chrome inside the restricted
Codex sandbox. Use installed Python 3.12+ with project and dev dependencies,
Node 22 with Playwright (routeWebSocket support), installed Chrome and the
local Samantha voice. Set NODE_PATH to the installed node_modules directory
if needed. Nothing is installed. Leave 127.0.0.1:8000 free for the gateway's
allowed browser origin. A bind failure stops the run.

```sh
PYTHONPATH=src:tests python -m unittest test_browser_capture
PYTHONPATH=src python tests/browser_capture.py
```

Use the Python entry point only. It writes “Please check the device status.”
with macOS say directly to a temporary WAV. Missing, malformed or silent
source audio fails before launch. The reader requires exactly two bytes
per declared mono frame, including the final partial 20 ms block. There is no microphone or cloud fallback.
Each case uses a fresh Playwright headless Chrome profile, --mute-audio,
--use-fake-device-for-media-stream and
--use-file-for-fake-audio-capture=/absolute/path/fixture.wav%noloop.
Microphone permission applies only to http://127.0.0.1:8000. Page requests
stay on that origin and only its /ws/avip socket is forwarded. No personal
profile, speaker test or provider downlink is involved.

## What this adds

- voice-check.mjs and voice-soak.mjs exercise logic with simulated inputs.
  browser-run-panel.cjs uses a simulated socket. Browser pairing isolation
  tests cover grants. None verifies the English file at provider ingress.
- test_voice_gateway_delegation.py exercises scripted ASGI calls. This run
  reuses its DelegatingProvider through real Uvicorn and the shipped /voice
  workspace. It requires getUserMedia and avip-capture worklet messages,
  disables ScriptProcessor fallback and measures decoded AVIP uplink PCM.
- The silent control must deliver quiet frames (peak 20 ms RMS below 10
  PCM units) and zero submissions. English must match the source including
  one second of leading silence and half a second of trailing silence.
  The best cosine similarity of 20 ms RMS contours over ±500 ms must reach
  0.85 within ±300 ms. At that offset, compare each source block above 5%
  of peak RMS using its autocorrelation at sample lags 1 through 48. The
  mean cosine similarity must reach 0.70. This compares short-term spectral
  shape while tolerating gain differences and small phase shifts. It cannot
  identify words or guarantee sample identity.
- A separate Chrome run plays a 1 kHz square wave through the fake input
  with the English RMS in each block. It must pass the contour gate, fail
  the waveform gate and produce zero submissions. All cases use the same
  dispatch decision before checking the expected outcome.
- First-to-last provider arrival time must be within 500 ms of file duration.
  At every frame subtract cumulative PCM duration from elapsed monotonic
  time. The range of these differences must stay below 200 ms. This allows
  ordinary scheduling jitter and catches long stalls even after catch-up.
  It measures pacing at the fake provider, excluding startup latency.
- A match triggers one scripted tool call with the known query. A temporary
  grant, durable run service and Hermes adapter must produce exactly one
  matching FakeHermesTransport submission. Fixture-only mount settings select
  the patched provider. No API credentials or real Hermes service are needed.

A pass covers synthesized English capture and synthetic dispatch only.
Live English comprehension, real Hermes execution, full duplex, interruption
and physical microphone and speaker acceptance remain separate. Arrival
timing measures neither playout nor audibility. An interruption test needs
evidence of active playback overlap, which a fixed sleep cannot establish.

## Muted duplex render check

From the same environment with the Gemini Python dependencies already installed,
run `PYTHONPATH=src python tests/browser_duplex.py` outside the restricted
sandbox. This separate scenario needs no speech voice. It shares the launcher,
loopback gateway, temporary grant and fake Hermes transport above. It uses
the paired test's local LiveSession connector with AVI's provider adapter.
No tools are requested and Hermes submissions must stay at zero.

In the disposable page only, the driver fetches the shipped worklet module
and loads it with an appended observer via a temporary blob URL. The observer
copies both inputs before calling the original process method unchanged.
Input 1 receives the same post-gain signal connected to the destination.
This measures rendered WebAudio samples before Chrome's mute, including
silence. It cannot verify hardware output, audibility, acoustic echo handling,
speech understanding or a model's decision to interrupt.

- A generated 500 Hz WAV goes through getUserMedia and AVIP. After detecting
  it at fake Live ingress, send 1.2 s of 1 kHz output. Require three consecutive
  20 ms render windows with both markers (phase-independent amplitudes above
  0.005 and 0.06). Discard pending uplink and require another ingress match
  before scripting server interruption. Require overlap within 40 ms before
  the single generation-zero interruption on the browser audio clock.
- Check quiet windows ending 60–520 ms after interruption (peak below 0.001).
  Inject delayed old audio after initial silence and again on the same turn's
  turn_complete. Require two suppressed chunks. The provider boundary here
  is ordered turn_complete, with no invented provider turn identifier.
- In a fresh profile per case, require at least eight windows above 0.06
  of the specified next marker and none of the competing marker. First
  challenge the detector with 3 kHz instead of 2 kHz, then require 2 kHz.
  Missing output times out. Check 1 kHz amplitude stays below 0.01 from
  the quiet check through 900 ms after new output begins, including a final
  200 ms of silence. This is a bounded observation.
