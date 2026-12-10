"""Local-only development gateway.

``/ws/avip`` mounts the configured voice provider when credentials are
complete. Otherwise ``AVIP_MOCK_MEDIA=1`` keeps the PCM mirror. A missing
model does not guess one. The provider key stays in the process environment.
"""
import hmac
import os
from collections.abc import Mapping
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, WebSocket
from fastapi.responses import FileResponse, JSONResponse, Response

from avi.agents.mock import MockAgentAdapter
from avi.core.avip_session import AvipSession
from avi.core.session import ControlSession, SessionLimits
from avi.core.durable_auth import AccessDenied
from avi.core.durable_controls import DurableControls
from avi.core.delegation_view import DelegationViews
from avi.core.durable_store import AdmissionsClosed, RunConflict
from avi.core.lifecycle import VoiceSessionState
from avi.core.voice_delegation import VoiceToolSession
from avi.protocols.avip import Capabilities
from avi.providers.mount import attach_voice, resolve_voice_mount
from avi.transports.websocket import WebSocketTransport


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.active_sessions = 0
    app.state.avip_sessions = set()
    app.state.delegation_views = DelegationViews()
    yield


app = FastAPI(title="AVI development gateway", lifespan=lifespan)
ALLOWED_ORIGINS = {"http://localhost:8000", "http://127.0.0.1:8000"}
# Optional opt-in token for non-browser local clients (e.g. Python SDK/simulator).
# Remains None by default so missing-Origin requests fail closed under ADR-005.
LOCAL_CLIENT_TOKEN: str | None = os.environ.get("LOCAL_CLIENT_TOKEN")
SESSION_LIMITS = SessionLimits()


def _authorize_local_websocket(websocket: WebSocket) -> bool:
    """Defense in depth for local development; this is not remote authentication.

    Browser requests carry an Origin header and must match ALLOWED_ORIGINS.
    Headless local clients without an Origin header are accepted only when an
    explicit LOCAL_CLIENT_TOKEN is configured and matched via Bearer auth.
    """
    origin = websocket.headers.get("origin")
    if origin is not None:
        return origin in ALLOWED_ORIGINS
    if not LOCAL_CLIENT_TOKEN:
        return False
    auth = websocket.headers.get("authorization", "")
    prefix = "Bearer "
    if not auth.startswith(prefix):
        return False
    return hmac.compare_digest(auth[len(prefix):], LOCAL_CLIENT_TOKEN)


# Development demo only. Not a general file server. Names below are the only
# files the route reads. A wheel install carries them in ``avi/_browser``.
# A source checkout uses ``clients/browser`` when that package directory is
# absent. The packaged directory wins when both are complete.
_VOICE_ASSETS = {
    "workspace.css": "text/css",
    "workspace.js": "text/javascript",
    "run-panel.js": "text/javascript",
    "avip-client.js": "text/javascript",
    "pcm.js": "text/javascript",
    "voice.js": "text/javascript",
    "telemetry.js": "text/javascript",
    "capture-worklet.js": "text/javascript",
}
_VOICE_FILES = ("voice.html", *_VOICE_ASSETS)
_VOICE_HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
_DEVICE_CAPABILITIES = ("audio_input", "audio_output", "camera", "display", "robot_actions")


def _directory_has_voice_files(directory: Path) -> bool:
    return all((directory / name).is_file() for name in _VOICE_FILES)


def resolve_browser_dir(packaged: Path, source: Path) -> Path:
    """Pick the voice-asset directory. Packaged files win when complete."""
    if _directory_has_voice_files(packaged):
        return packaged
    if _directory_has_voice_files(source):
        return source
    raise FileNotFoundError("browser voice assets are not installed")


def _browser_dir() -> Path:
    packaged = Path(__file__).resolve().parent / "_browser"
    source = Path(__file__).resolve().parents[2] / "clients" / "browser"
    return resolve_browser_dir(packaged, source)


def _browser_file(name: str) -> Path:
    root = _browser_dir()
    path = (root / name).resolve()
    if path.parent != root.resolve() or not path.is_file():
        raise HTTPException(status_code=404)
    return path


def development_capabilities(environ: Mapping[str, str] | None = None) -> Capabilities:
    """Return the audio features this process can honestly advertise.

    A configured voice provider and ``AVIP_MOCK_MEDIA=1`` both advertise audio
    input and output. An explicit local endpoint takes precedence over Gemini.
    """
    return resolve_voice_mount(environ).capabilities


# Tests patch this to drive a partial capability set. It applies only when
# the resolved mode is not configured. Mock and Live ignore it and use
# ``resolve_voice_mount`` instead, so an import-time snapshot cannot hide a
# later credential or force Live during a mock-media test.
AVIP_CAPABILITIES = Capabilities()


@app.get("/health")
async def health(request: Request):
    """Report the voice path this process will mount. No key and no model id."""
    mount = resolve_voice_mount()
    details = {}
    if getattr(request.app.state, "pairing", None):
        details.update(trusted_text=True, agent_label="Hermes")
        if mount.mode == "live" and not os.getenv("AVI_LLAMA_REALTIME_URL", "").strip():
            details["provider"] = "Google Gemini Live"
            version = os.getenv("GEMINI_LIVE_MODEL", "").split("-")
            if len(version) == 3 and version[0] == "gemini" and version[2] == "live" and version[1].isdigit():
                details["provider"] = f"Google Gemini {version[1]} Live"
    return {
        "status": "ok",
        "voice": mount.mode,
        "voice_reason": mount.reason,
        "agent": "durable" if getattr(request.app.state, "durable_runtime", None) else "mock",
        **details,
    }


def _pairing(request: Request):
    pairing = getattr(request.app.state, "pairing", None)
    if (not pairing or request.headers.get("host") != "127.0.0.1:8000"
            or request.headers.get("origin") != "http://127.0.0.1:8000"
            or request.headers.get("sec-fetch-site", "same-origin") != "same-origin"):
        raise HTTPException(403)
    return pairing, request.headers.get("x-avi-pair", "")


@app.post("/voice/pair")
async def pair_browser(request: Request):
    pairing, code = _pairing(request)
    try:
        token = pairing.redeem(code)
    except AccessDenied:
        raise HTTPException(403) from None
    return JSONResponse({"token": token, "expires_in": pairing.lifetime}, headers=_VOICE_HEADERS)


@app.post("/voice/unpair")
async def unpair_browser(request: Request):
    pairing, token = _pairing(request)
    try:
        if not pairing.credentials.trusted_text(pairing.credentials.authenticate(token)):
            raise AccessDenied()
        pairing.credentials.revoke(token)
    except AccessDenied:
        raise HTTPException(403) from None
    return Response(status_code=204)


@app.get("/voice")
async def voice_workspace():
    """Serve the local AVIP workspace without provider credentials."""
    return FileResponse(
        _browser_file("voice.html"),
        media_type="text/html; charset=utf-8",
        headers=_VOICE_HEADERS,
    )


@app.get("/voice/devices")
async def voice_devices(request: Request):
    """Report negotiated device capabilities on this gateway process."""
    host_origin = f"http://{request.headers.get('host', '')}"
    if (host_origin not in ALLOWED_ORIGINS
            or request.headers.get("origin", host_origin) != host_origin
            or request.headers.get("sec-fetch-site") == "cross-site"):
        raise HTTPException(status_code=403)

    devices = []
    for session in getattr(request.app.state, "avip_sessions", ()):
        if session.voice_session.state is not VoiceSessionState.ACTIVE:
            continue
        requested = session.requested_capabilities
        negotiated = session.negotiated
        device_id = session.voice_session.device_id
        # A task-only lookup socket does not represent a connected device.
        if device_id is None or negotiated is None or requested is None:
            continue
        if requested.durable_runs and not any(getattr(requested, name) for name in _DEVICE_CAPABILITIES):
            continue
        devices.append({
            "device_id": device_id,
            "capabilities": {name: getattr(negotiated, name) for name in _DEVICE_CAPABILITIES},
        })
    devices.sort(key=lambda device: device["device_id"])
    return JSONResponse({"devices": devices}, headers=_VOICE_HEADERS)


@app.get("/voice/{asset}")
async def voice_asset(asset: str):
    media_type = _VOICE_ASSETS.get(asset)
    if media_type is None:
        raise HTTPException(status_code=404)
    return FileResponse(
        _browser_file(asset),
        media_type=f"{media_type}; charset=utf-8",
        headers=_VOICE_HEADERS,
    )


@app.websocket("/ws")
async def session(websocket: WebSocket):
    if not _authorize_local_websocket(websocket):
        await websocket.close(code=1008)
        return
    await websocket.accept()
    agent = MockAgentAdapter()
    runtime = getattr(websocket.app.state, "durable_runtime", None)
    if runtime is not None:
        agent = runtime.cutover.track(agent)
    transport = WebSocketTransport(websocket)
    app.state.active_sessions += 1
    try:
        await ControlSession(agent, transport, SESSION_LIMITS).run(
            {"type": "ready", "agent": "mock", "voice": False}
        )
    finally:
        app.state.active_sessions -= 1


@app.websocket("/ws/avip")
async def avip_session(websocket: WebSocket):
    # Durable grants are scoped to a socket after local transport admission.
    if not _authorize_local_websocket(websocket):
        await websocket.close(code=1008)
        return
    await websocket.accept()
    app.state.active_sessions += 1
    try:
        voice = attach_voice(AVIP_CAPABILITIES)
        runtime = getattr(websocket.app.state, "durable_runtime", None)
        controls = None
        voice_tools_factory = None
        if runtime is not None:
            controls = DurableControls(
                runtime.runs, runtime.credentials, approve_query=runtime.approve_query,
                evidence=websocket.app.state.delegation_views,
            )

            approve_voice = (runtime.approve_voice if getattr(websocket.app.state, "pairing", None)
                             else runtime.approve_query)

            def voice_tools_factory(session_id, connection, provider):
                return VoiceToolSession(
                    session_id=session_id, connection=connection, provider=provider,
                    runs=runtime.runs, approve_query=approve_voice, journal=runtime.journal,
                    run_conflict=RunConflict, admissions_closed=AdmissionsClosed,
                    authorize_reply=runtime.credentials.require,
                    result_wait_seconds=getattr(provider, "result_wait_seconds", 0),
                )

        session = AvipSession(
            WebSocketTransport(websocket),
            SESSION_LIMITS,
            voice.capabilities,
            provider=voice.provider,
            telemetry_path=voice.telemetry_path,
            telemetry_scenario=voice.telemetry_scenario,
            elicit=voice.elicit,
            downlink_backlog_bytes=voice.downlink_backlog_bytes,
            durable_controls=controls,
            voice_tools_factory=voice_tools_factory,
            delegation_views=websocket.app.state.delegation_views,
        )
        sessions = getattr(websocket.app.state, "avip_sessions", None)
        if sessions is not None:
            sessions.add(session)
        try:
            await session.run()
        finally:
            if sessions is not None:
                sessions.discard(session)
    finally:
        app.state.active_sessions -= 1
