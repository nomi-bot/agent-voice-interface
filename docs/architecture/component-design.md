# Component boundaries
Status: Proposed implementation decomposition.

- **Client SDKs:** audio capture/playback, AVIP negotiation, jitter buffering, local playback flush on barge-in, acoustic echo cancellation (AEC) or half-duplex/push-to-talk gating, and callbacks. The M0 browser adapter is `clients/browser/avip-client.js`. Capture and playback for that PCM profile are `clients/browser/voice.js` (`GET /voice` on the development gateway). The M0 headless implementation is the `avip_client` package. A TypeScript build is later work.
- **Transport port:** connection setup, framed media, ordered control, event delivery and backpressure. WebSocket first.
- **Gateway core:** session manager, correlation IDs, capability registry, event routing, media routing, turn-taking arbitration for async agent notifications, agent run manager and telemetry. VoiceSession, VoiceResponse and AgentRun transitions are pure machines in `avi.core.lifecycle`. They do not open sockets. Voice telemetry is a local JSON report (`avi.telemetry` and `clients/browser/telemetry.js`). It is not an AVIP message and it does not carry provider credentials.
- **VoiceProvider port:** connect/session, inbound audio, outbound media/events, tool results, capability-gated async context injection (`inject_context`), interruptions/response cancellation and errors. `GeminiLiveProvider` implements that port. The compatibility check is [ADR-011](../adr/011-gemini-live-compatibility.md). The adapter notes are in [the provider record](../providers/gemini-live.md). The AVIP gateway opens the configured Live provider when both its key and model are set.
- **AgentAdapter port:** submit, status, result, optional cancel and progress. First real adapter: Hermes after source/API verification.
- **DeviceAction port (`DeviceActionAdapter`):** typed action request/status/cancel only (no audio I/O or direct motor control). Robot-side bridge validates allowlist, operator permissions and safety before dispatch.
- **ROS 2 bridge:** separate optional process/package mapping ROS topics (audio/status) and a mocked, bounded action lifecycle. Physical actuation excluded.

## Echo cancellation, VAD and barge-in boundaries (WebSocket transport)
Because v0.1 uses WebSocket rather than WebRTC ([ADR-008](../adr/008-transport-abstraction.md)), AVI does not inherit WebRTC's built-in AEC or adaptive jitter buffer:
- **Client SDKs** own playback jitter buffering, immediate local speaker buffer flush on `stop_playback` / `response.interrupted`, and acoustic echo control. Browser clients request browser AEC (`echoCancellation: true` in `clients/browser/voice.js`); headless Python / robot clients must provide hardware/software AEC or default to half-duplex / push-to-talk gating so speaker playback does not self-trigger provider barge-in.
- **Gateway core** owns bounded media delivery, dedicated non-blocking cancellation lanes, and turn-taking arbitration for unsolicited agent notifications.
- **VoiceProvider** owns server-side speech/barge-in detection (VAD) when supported by the upstream live model and emits `interrupted` / `turn_complete` events.

Interfaces and module names are provisional pending M0 contract tests. See ADRs for accepted boundaries.
