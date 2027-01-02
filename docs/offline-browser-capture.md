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
