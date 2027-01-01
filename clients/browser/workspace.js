import {AvipBrowserClient} from "./avip-client.js";
import {BrowserVoice, developmentGatewayOrigin, secureContext, VOICE_METRICS} from "./voice.js";
import {createRunPanel} from "./run-panel.js";

const byId = (id) => document.getElementById(id);
const start = byId("start");
const end = byId("end");
const microphone = byId("microphone");
const speaker = byId("stop-playback");
const interrupt = byId("cancel-response");
const stage = byId("status-panel");
const canvas = byId("signal-canvas");
const context = canvas.getContext("2d");
const reduceMotion = matchMedia("(prefers-reduced-motion: reduce)");
const views = Array.from(document.querySelectorAll("[data-view]"));
const navigation = Array.from(document.querySelectorAll(".navigation a"));
const secure = secureContext(location);
const allowed = secure.ok && developmentGatewayOrigin(location);
const localTasks = location.origin === "http://127.0.0.1:8000";
const socketUrl = `ws://${location.host}/ws/avip`;
const deviceId = `browser-${globalThis.crypto?.randomUUID?.() ?? Date.now()}`;
let pairedGrant = null;
let pairExpiresAt = 0;
let pairMessage = "";
const trusted = byId("trusted-enabled");
const runs = createRunPanel({
  socketUrl, onVoiceOptionChanged: renderSession, paired: () => pairedGrant,
  onPairLost: () => forgetPair("Pairing lost."),
});

async function pairFromLauncher() {
  if (!location.hash.startsWith("#pair=")) return;
  const code = location.hash.slice(6);
  history.replaceState(null, "", location.pathname);
  if (!localTasks || !/^[A-Za-z0-9_-]{43}$/.test(code)) return;
  try {
    // The gateway issues the grant before its response reaches this tab.
    const requestedAt = Date.now();
    const response = await fetch("/voice/pair", {
      method: "POST", headers: {"X-AVI-Pair": code}, signal: AbortSignal.timeout(5000),
    });
    if (!response.ok) throw new Error("Pairing refused");
    const {token, expires_in} = await response.json();
    pairExpiresAt = requestedAt + expires_in * 1000;
    if (!Number.isFinite(pairExpiresAt) || Date.now() >= pairExpiresAt) {
      pairMessage = "Pairing expired.";
      return;
    }
    pairedGrant = token;
    setTimeout(() => {
      if (pairedGrant) forgetPair("Pairing expired.");
    }, pairExpiresAt - Date.now());
  } catch {
    pairMessage = "Pairing failed.";
  }
}

function forgetPair(message) {
  pairedGrant = null;
  if (setup?.usingPair) setup.grant = null;
  pairMessage = message;
  taskAuthorized = false;
  runs.clearAccess();
  renderGateway();
}

byId("unpair").addEventListener("click", async () => {
  if (!pairedGrant) return;
  const token = pairedGrant;
  forgetPair("Disconnected locally. Waiting for the gateway.");
  try {
    const response = await fetch("/voice/unpair", {
      method: "POST", headers: {"X-AVI-Pair": token}, signal: AbortSignal.timeout(5000),
    });
    if (response.status !== 204) throw new Error("Disconnect unconfirmed");
    pairMessage = "Disconnected.";
  } catch {
    pairMessage = "Disconnected locally. Could not confirm revocation with the gateway.";
  }
  renderGateway();
});
trusted.addEventListener("change", renderSession);
const timeLabel = new Intl.DateTimeFormat(undefined, {hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23"});
const meter = {input: 0, output: 0};
const signal = Array.from({length: 63}, () => ({input: 0, output: 0}));
const capabilityLabels = {
  audio_input: "Audio input",
  audio_output: "Audio output",
  camera: "Camera",
  display: "Display",
  robot_actions: "Simulated actions",
};
const voiceModes = {
  live: {name: "Live voice", description: "The gateway’s configured voice provider handles browser audio."},
  mock: {name: "Audio loopback", description: "The gateway returns microphone audio to your speaker."},
  not_configured: {name: "Voice unconfigured", description: "Set up a voice provider or enable the audio loopback."},
};

let activeView;
let health = null;
let healthChecked = false;
let checkingGateway = false;
let checkingDevices = false;
let renderedDevices;
let voice = null;
let setup = null;
let ending = false;
let connecting = false;
let finished = false;
let notice = null;
let startedAt = null;
let elapsed = 0;
let taskAuthorized = false;
let lastResponse = null;

function updateText(node, text) {
  if (node.textContent !== text) node.textContent = text;
}

function pill(id, text, tone = "neutral") {
  const node = byId(id);
  node.dataset.tone = tone;
  updateText(node.lastElementChild, text);
}

function changeView(focusHeading = false) {
  const hash = location.hash.slice(1);
  const selected = views.find((view) => view.id === hash) ?? views[0];
  activeView = selected.id;
  for (const view of views) view.hidden = view !== selected;
  for (const link of navigation) {
    if (link.hash === `#${activeView}`) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  updateText(byId("view-name"), navigation.find((link) => link.hash === `#${activeView}`).textContent.trim());
  if (focusHeading) {
    window.scrollTo(0, 0);
    selected.querySelector("h1").focus({preventScroll: true});
  }
  renderSession();
  if (activeView === "devices") void refreshDevices();
  if (activeView === "diagnostics") renderDiagnostics();
}

function addEvent(text, tone = "neutral") {
  const list = byId("activity-list");
  if (list.firstElementChild?.firstElementChild.textContent === text) return;
  const item = document.createElement("li");
  const label = document.createElement("span");
  const time = document.createElement("time");
  const now = new Date();
  label.textContent = text;
  time.dateTime = now.toISOString();
  time.textContent = timeLabel.format(now);
  item.dataset.tone = tone;
  item.append(label, time);
  list.prepend(item);
  while (list.childElementCount > 24) list.lastElementChild.remove();
  list.hidden = false;
  byId("activity-empty").hidden = true;
}

function setNotice(title, detail, source = "session") {
  notice = {title, detail, source};
  addEvent(title, "warning");
}

function rememberDuration() {
  if (startedAt === null) return;
  elapsed = performance.now() - startedAt;
  startedAt = null;
}

function showStatus() {
  const live = voice?.running;
  const path = voice?.client?.voicePath;
  if (ending) return ["connecting", "Ending session", "Releasing the microphone and closing the connection."];
  if (notice) return ["attention", notice.title, notice.detail];
  if (setup && !live) {
    return connecting
      ? ["connecting", "Connecting", "Opening the voice channel on the local gateway."]
      : ["connecting", "Allow microphone access", "Respond to the browser’s permission prompt to continue."];
  }
  if (live) {
    if (!voice.captureLive) return ["attention", "Microphone disconnected", "End the session and reconnect to use your microphone."];
    if (path !== "mock-mirror" &&
        (voice.activeResponseId !== null || (!voice.playbackHalted && voice.speaker?.depthFrames() > 0))) {
      return ["speaking", "Agent responding", voice.microphoneMuted ? "Your microphone is muted." : "You can speak while the agent responds."];
    }
    if (voice.microphoneMuted) return ["live", "Microphone muted", "Unmute the microphone to speak."];
    if (path === "mock-mirror") return ["live", "Loopback active", "The gateway sends your microphone audio back to this browser."];
    return ["live", "Listening", "Your microphone is connected to the voice provider."];
  }
  if (!allowed) {
    return ["attention", "Open the local gateway", "Use http://127.0.0.1:8000/voice or http://localhost:8000/voice."];
  }
  if (!health) return healthChecked
    ? ["attention", "Gateway unavailable", "Start the AVI gateway on port 8000 to reconnect."]
    : ["idle", "Checking gateway", "Looking for a voice path on this gateway."];
  if (health.voice === "not_configured") {
    return ["attention", "Set up a voice path", "Configure a voice provider or see Diagnostics to enable audio loopback."];
  }
  if (finished) return ["idle", "Session ended", "Start another session whenever you’re ready."];
  if (health.voice === "mock") return ["idle", "Ready for an audio check", "Use headphones to hear your microphone through the gateway."];
  return ["idle", "Ready to connect", "Start a session to enable your microphone."];
}

function routeValue(id, text, active) {
  const node = byId(id);
  node.dataset.tone = active ? "good" : "neutral";
  updateText(node, text);
}

function renderClock() {
  const totalSeconds = Math.floor((startedAt === null ? elapsed : performance.now() - startedAt) / 1000);
  const minutes = String(Math.floor(totalSeconds / 60)).padStart(2, "0");
  const seconds = String(totalSeconds % 60).padStart(2, "0");
  updateText(byId("session-time"), `${minutes}:${seconds}`);
}

function renderVoiceStatus() {
  const [state, title, detail] = showStatus();
  if (stage.dataset.state !== state) stage.dataset.state = state;
  updateText(byId("state-label"), title);
  updateText(byId("status"), detail);
  renderClock();
}

function renderSession() {
  const live = Boolean(voice?.running);
  const canUseMicrophone = live && voice.captureLive && !ending;
  const canUseSpeaker = live && !ending;
  const showEnd = Boolean(setup) || ending || live;
  const endFocused = document.activeElement === end;
  start.hidden = showEnd;
  start.disabled = showEnd || !allowed || !health || health.voice === "not_configured";
  end.hidden = !showEnd;
  end.disabled = !showEnd || ending;
  updateText(end.querySelector("span"), setup && !live ? "Cancel setup" : "End session");
  microphone.disabled = !canUseMicrophone;
  microphone.setAttribute("aria-pressed", String(canUseMicrophone && voice.microphoneMuted));
  speaker.disabled = !canUseSpeaker;
  speaker.setAttribute("aria-pressed", String(canUseSpeaker && voice.playbackHalted));
  interrupt.hidden = !live || !voice.client?.responseCancel;
  interrupt.disabled = interrupt.hidden || ending || voice.activeResponseId === null;
  byId("live-session-link").hidden = activeView === "session" || !showEnd;

  renderVoiceStatus();
  routeValue("route-input", canUseMicrophone ? (voice.microphoneMuted ? "Muted" : "Enabled") : live ? "Unavailable" : "Standby",
    canUseMicrophone && !voice.microphoneMuted);
  routeValue("route-output", canUseSpeaker ? (voice.playbackHalted ? "Muted" : "Enabled") : "Standby",
    canUseSpeaker && !voice.playbackHalted);
  trusted.disabled = showEnd;
  byId("unpair").disabled = showEnd;
  updateText(byId("trusted-status"), trusted.checked
    ? "Task availability unknown. Text requests skip confirmation. External tools are off."
    : "Voice only. New tasks are off.");
  routeValue("route-tasks", live && taskAuthorized ? "Authorized" : runs.voiceRequested ? "Next session" : "Off",
    live && taskAuthorized);
  if (live && !voice.captureLive) pill("browser-device-state", "Microphone unavailable", "warning");
  else pill("browser-device-state", live ? "Connected" : setup ? "Connecting" : "Standby", live ? "good" : "neutral");
  if (endFocused && end.hidden && activeView === "session") start.focus();
}

function paintSignal() {
  const width = canvas.clientWidth;
  const height = canvas.clientHeight;
  if (!context || !width || !height) return;
  const scale = Math.min(window.devicePixelRatio || 1, 2);
  if (canvas.width !== Math.round(width * scale) || canvas.height !== Math.round(height * scale)) {
    canvas.width = Math.round(width * scale);
    canvas.height = Math.round(height * scale);
  }
  context.setTransform(scale, 0, 0, scale, 0, 0);
  context.clearRect(0, 0, width, height);
  context.lineCap = "round";
  const midline = height / 2;
  const inset = width * 0.075;
  const step = (width - inset * 2) / (signal.length - 1);

  context.strokeStyle = "#6a8ac04d";
  context.lineWidth = 1;
  context.beginPath();
  context.moveTo(0, midline);
  context.lineTo(width, midline);
  context.stroke();

  const showLevels = voice?.running && !reduceMotion.matches;
  signal.forEach(({input, output}, index) => {
    const center = (signal.length - 1) / 2;
    const offset = (index - center) / center;
    const idleHeight = Math.exp(-8 * offset * offset) * (0.10 + 0.36 * Math.cos(offset * 13) ** 2);
    const level = showLevels ? Math.sqrt(Math.max(input, output)) * 0.75 : idleHeight;
    const length = 2.5 + level * height;
    const x = inset + index * step;
    context.strokeStyle = showLevels && output > input ? "#93ded8" : "#8ab4ff";
    context.globalAlpha = showLevels ? 0.35 + level * 0.65 : 0.38 + (1 - Math.abs(offset)) * 0.57;
    context.lineWidth = Math.max(1.3, Math.min(step * 0.42, 3));
    context.beginPath();
    context.moveTo(x, midline - length / 2);
    context.lineTo(x, midline + length / 2);
    context.stroke();
  });
  context.globalAlpha = 1;
}

function drawLevels() {
  signal.shift();
  signal.push({...meter});
  for (const direction of ["input", "output"]) {
    byId(`${direction}-level`).style.transform = `scaleX(${Math.sqrt(meter[direction])})`;
    meter[direction] = 0;
  }
  paintSignal();
}

function resetLevels() {
  meter.input = 0;
  meter.output = 0;
  signal.fill({input: 0, output: 0});
  drawLevels();
}

function renderDiagnostics() {
  const stats = voice?.stats;
  for (const [id, key] of Object.entries({
    uplink: "uplinkFrames", downlink: "downlinkFrames", played: "playbackFrames",
    "capture-drops": "captureDrops", "transmit-drops": "transmitDrops", "playback-drops": "playbackDrops",
  })) updateText(byId(id), String(stats?.[key] ?? 0));

  updateText(byId("diagnostic-session"), voice?.telemetry.sessionId ?? "—");
  const base = voice?.metrics["capture-start"];
  const values = byId("metrics").querySelectorAll("dd");
  VOICE_METRICS.forEach((name, index) => {
    const value = voice?.metrics[name];
    updateText(values[index], base == null || value == null ? "—" : `${(value - base).toFixed(1)} ms`);
  });
  if (byId("telemetry-details").open) {
    const report = voice?.telemetry.report();
    updateText(byId("telemetry-report"), report ? JSON.stringify(report, null, 2) : "Start a session to collect telemetry.");
  }
}

async function getJson(path) {
  const response = await fetch(path, {cache: "no-store", signal: AbortSignal.timeout(3500)});
  if (!response.ok) throw new Error("gateway_unavailable");
  return response.json();
}

function renderGateway() {
  const agent = health?.agent_label || "Agent";
  updateText(byId("paired-agent"), `${agent} paired`);
  byId("trusted-bar").hidden = !pairedGrant;
  updateText(byId("session-heading"), health?.provider || "Voice session");
  const pairingGuidance = pairMessage || (localTasks && health?.trusted_text && !pairedGrant)
    ? `${pairMessage || "This tab is unpaired. Pairing does not carry over to a reload or new tab."} Open the desktop launcher for paired voice tasks. Each pairing has its own task history.`
    : "";
  let intro = "Connect to AVI using this browser’s microphone and speaker.";
  if (pairingGuidance) {
    intro = pairingGuidance;
    if (health?.provider) intro += " Google processes voice.";
  } else if (health?.provider && pairedGrant) {
    intro = "Google processes voice and delegated results. Your microphone starts when you connect.";
  } else if (health?.provider) {
    intro = `${agent} is unpaired. Google processes voice. Open AVI Gemini.command to pair.`;
  }
  updateText(byId("session-intro"), intro);
  const mode = health?.voice;
  const configured = health?.agent === "durable";
  const useLocalTasks = configured && localTasks;
  const path = voiceModes[mode]?.name ?? (healthChecked ? "Gateway unavailable" : "Checking voice path");
  byId("session-path").dataset.mode = mode ?? "";
  updateText(byId("session-path"), path);
  updateText(byId("diagnostic-path"), path);
  updateText(byId("diagnostic-origin"), location.origin);
  updateText(byId("diagnostic-help"), !allowed ? "Open this workspace on the local gateway’s supported origin." :
    health?.voice_reason === "invalid_local_voice_url" ? "Check the local voice endpoint in the gateway configuration." :
    health?.voice_reason === "model_unconfigured" ? "Select a model in the gateway configuration to use live voice." : "");

  pill("gateway-state", health ? "Gateway online" : healthChecked ? "Gateway unavailable" : "Checking gateway",
    health ? "good" : healthChecked ? "warning" : "neutral");
  pill("agent-voice-state", voiceModes[mode]?.name ?? (healthChecked ? "Unavailable" : "Checking"),
    mode === "live" ? "good" : mode === "not_configured" ? "warning" : "neutral");
  updateText(byId("agent-voice-description"), voiceModes[mode]?.description ??
    (healthChecked ? "Connect to the local gateway to see voice configuration." : "Checking the gateway’s voice configuration."));
  let taskState = health ? "Unavailable" : healthChecked ? "Offline" : "Checking";
  let taskHelp = configured ? "Open 127.0.0.1:8000 to use local task grants." :
    health ? "Start a gateway with a durable task runtime to recover runs." : "Connect to the local gateway to check task availability.";
  if (useLocalTasks) {
    taskState = pairedGrant ? "Paired" : health.trusted_text ? "Unpaired" : "Grant required";
    taskHelp = pairedGrant ? "Find or read tasks from this pairing, including earlier voice sessions in this tab." :
      "Use a local grant to look up the runs it authorizes.";
  }
  if (pairingGuidance) {
    taskHelp = `${pairingGuidance} To check a task from an earlier pairing, use Agents in the original tab if it is still paired.`;
    if (useLocalTasks) taskHelp += " Use a separate local grant to retrieve only the runs it authorizes.";
  }
  pill("agent-tasks-state", taskState, taskState === "Paired" ? "good" : "neutral");
  updateText(byId("agent-tasks-description"), taskHelp);
  updateText(byId("session-agent-summary"), mode === "live"
    ? (configured ? "Live voice and durable tasks" : "Configured voice provider")
    : configured ? "Durable task runs" : "Voice and task runtimes");
  runs.configure(useLocalTasks, useLocalTasks && mode === "live");
  renderSession();
}

async function refreshGateway() {
  if (!allowed || checkingGateway) return;
  checkingGateway = true;
  try {
    const snapshot = await getJson("/health");
    health = snapshot.status === "ok" && Object.hasOwn(voiceModes, snapshot.voice) ? snapshot : null;
  } catch {
    health = null;
  } finally {
    checkingGateway = false;
    healthChecked = true;
    renderGateway();
  }
}

function renderDevices(devices, failure) {
  const key = JSON.stringify({devices, failure});
  if (key === renderedDevices) return;
  renderedDevices = key;
  const list = byId("device-list");
  const message = byId("device-message");
  const count = byId("device-count");
  message.dataset.tone = failure ? "warning" : "neutral";
  message.hidden = devices.length > 0;
  updateText(message, failure || "Connect a robot or another AVIP client to see it here.");
  count.hidden = Boolean(failure);
  updateText(count, String(devices.length));
  list.hidden = !devices.length;
  list.replaceChildren();
  for (const device of devices) {
    const row = document.createElement("li");
    const title = document.createElement("strong");
    title.className = "device-id";
    title.textContent = device.device_id;
    const capabilities = document.createElement("div");
    capabilities.className = "capability-list";
    const names = Object.entries(capabilityLabels)
      .filter(([name]) => device.capabilities[name] === true)
      .map(([, label]) => label);
    for (const label of names.length ? names : ["No device capabilities negotiated"]) {
      const chip = document.createElement("span");
      chip.className = "label-chip";
      chip.textContent = label;
      capabilities.append(chip);
    }
    row.append(title, capabilities);
    list.append(row);
  }
}

async function refreshDevices() {
  if (checkingDevices) return;
  if (!allowed) {
    renderDevices([], "Open the local gateway to view connected devices.");
    return;
  }
  checkingDevices = true;
  try {
    const {devices} = await getJson("/voice/devices");
    renderDevices(devices.filter((device) => device.device_id !== deviceId), "");
  } catch {
    renderDevices([], "The device list could not load. Check the gateway and try Refresh.");
  } finally {
    checkingDevices = false;
  }
}

function onStatus(name) {
  switch (name) {
    case "requesting-permission":
      addEvent("Microphone permission requested");
      break;
    case "connecting":
      connecting = true;
      addEvent("Opening gateway connection");
      break;
    case "live":
      startedAt = performance.now();
      addEvent("Voice channel connected");
      if (taskAuthorized) addEvent("Agent tasks authorized");
      break;
    case "permission-denied":
      setNotice("Microphone access denied", "Allow microphone access for this page, then start the session again.");
      break;
    case "device-ended":
      setNotice("Microphone disconnected", voice.running
        ? "End the session and reconnect to use your microphone."
        : "Connect a microphone and start the session again.");
      break;
    case "capture-failed":
    case "insecure-origin":
      setNotice("Microphone unavailable", "Check microphone access and your browser’s audio input.");
      break;
    case "audio-unavailable":
      setNotice("Voice path unavailable", "Check the gateway’s voice configuration in Diagnostics.");
      break;
    case "disconnected":
    case "uplink-stalled":
      rememberDuration();
      if (!setup && !ending) {
        setNotice("Session disconnected", "Check the gateway connection, then start a new session.");
        void refreshGateway();
      }
      resetLevels();
      break;
    case "avip-error":
      addEvent("Gateway reported a media error", "warning");
      break;
    case "playback-overflow":
      if (!notice && voice.client?.responseCancel) {
        setNotice("Reply audio was cut short", "The gateway filled its audio buffer. Ask for a shorter reply.", "overflow");
      } else {
        addEvent("Reply audio was cut short", "warning");
      }
      break;
    case "playback-failed":
      setNotice("Speaker unavailable", "Check your browser’s audio output.", "speaker");
      break;
    case "playback-stopped":
      addEvent("Speaker muted");
      break;
    case "playback-resumed":
      if (notice?.source === "speaker") notice = null;
      addEvent("Speaker unmuted");
      break;
    case "playback-interrupted":
      if (notice?.source === "overflow") notice = null;
      addEvent("Playback interrupted");
      break;
    case "ended":
      rememberDuration();
      finished = true;
      notice = null;
      addEvent("Session ended");
      resetLevels();
      break;
  }
  renderSession();
}

async function startSession() {
  if (start.disabled) return;
  let attempt;
  try {
    attempt = {
      usingPair: Boolean(pairedGrant && trusted.checked),
      grant: pairedGrant ? (trusted.checked ? pairedGrant : null) : runs.takeVoiceGrant(),
    };
  } catch {
    setNotice("Local grant needed", "Enter the local grant under Agents to enable tasks for this session.");
    renderSession();
    return;
  }

  if (attempt.usingPair) attempt.evidenceGeneration = runs.beginEvidenceSession();
  byId("activity-list").replaceChildren();
  byId("activity-list").hidden = true;
  byId("activity-empty").hidden = false;
  notice = null;
  setup = attempt;
  connecting = false;
  finished = false;
  elapsed = 0;
  lastResponse = null;
  taskAuthorized = false;

  const session = new BrowserVoice({
    onStatus(name) {
      if (voice === session) onStatus(name);
    },
    onStats() {
      if (voice !== session || session.activeResponseId === lastResponse) return;
      lastResponse = session.activeResponseId;
      if (lastResponse !== null) {
        if (notice?.source === "overflow") notice = null;
        addEvent("Agent response started");
      }
      renderSession();
    },
    onMetric(name) {
      if (voice !== session) return;
      if (name === "first-uplink") addEvent("First microphone audio sent");
      if (name === "first-downlink") addEvent("First gateway audio received");
    },
    onLevel(direction, level) {
      if (voice !== session) return;
      meter[direction] = Math.max(meter[direction], level);
      if (direction === "output" && level > 0 && notice?.source === "speaker") notice = null;
    },
  });
  voice = session;
  resetLevels();
  const focusEnd = document.activeElement === start;
  renderSession();
  if (focusEnd) end.focus();

  try {
    await session.start({
      connect: async (lease) => {
        const tasksRequested = attempt.usingPair || Boolean(attempt.grant);
        const client = new AvipBrowserClient({
          url: socketUrl,
          requestId: `voice-${crypto.randomUUID()}`,
          deviceId,
          capabilities: {
            audio_input: true,
            audio_output: true,
            response_cancel: true,
            ordered_response_audio: true,
            response_generation: true,
            playback_truncation_notice: true,
            voice_path_report: true,
            robot_actions: false,
            ...(tasksRequested ? {durable_runs: true} : {}),
          },
        });
        lease.adopt(client);
        await client.connect();
        const ready = await client.start();
        if (tasksRequested) {
          // A successful reply describes the gateway at authentication time.
          // Timers may be suspended, and a parallel lookup can lose pairing.
          const checkAttempt = () => {
            if (setup !== attempt || voice !== session || ending) throw new Error("session_closed");
            if (!attempt.usingPair) return;
            if (pairedGrant && Date.now() >= pairExpiresAt) forgetPair("Pairing expired.");
            if (!pairedGrant) throw new Error("pairing_lost");
          };
          try {
            checkAttempt();
            const authorization = client.authenticateRun(attempt.grant);
            attempt.grant = null;
            await authorization;
            checkAttempt();
          } catch {
            const error = new Error("task_authorization_failed");
            error.code = "task_authorization_failed";
            throw error;
          }
          taskAuthorized = true;
        }
        return {client, ready};
      },
    });
  } catch (error) {
    if (voice !== session || ending || finished) return;
    if (error?.message === "ordered_response_audio_required") {
      setNotice("Gateway update required", "This gateway cannot confirm reply order and playback generation. Update AVI and reconnect.");
    } else if (error?.code === "task_authorization_failed") {
      if (attempt.usingPair) {
        if (pairedGrant) forgetPair("Pairing lost.");
        setNotice("Task authorization failed", "Select Start session for voice only, or reopen the desktop launcher to pair again.");
      } else {
        runs.clearAccess();
        setNotice("Task authorization failed", "Enter a current local grant in Agents and start the session again.");
      }
    } else if (!notice) {
      setNotice("Voice session could not open", "Check the gateway and microphone, then start the session again.");
    }
  } finally {
    attempt.grant = null;
    if (attempt.usingPair) runs.finishEvidenceSession(attempt.evidenceGeneration);
    if (voice === session) {
      if (setup === attempt) setup = null;
      renderSession();
    }
  }
}

async function endSession() {
  if (end.disabled || !voice) return;
  const session = voice;
  ending = true;
  if (setup) setup.grant = null;
  runs.clearCredential();
  renderSession();
  try {
    await session.stop();
  } catch {
    rememberDuration();
    resetLevels();
    setNotice("Audio cleanup needs attention", "Reload this page before starting another session.");
  } finally {
    ending = false;
    setup = null;
    taskAuthorized = false;
    renderSession();
  }
}

microphone.addEventListener("click", () => {
  if (microphone.disabled) return;
  voice.setMicrophoneMuted(!voice.microphoneMuted);
  if (voice.microphoneMuted) meter.input = 0;
  addEvent(voice.microphoneMuted ? "Microphone muted" : "Microphone unmuted");
  renderSession();
});
speaker.addEventListener("click", () => {
  if (speaker.disabled) return;
  if (voice.playbackHalted) voice.resumePlayback();
  else {
    meter.output = 0;
    voice.stopPlayback();
  }
  renderSession();
});
interrupt.addEventListener("click", () => {
  if (interrupt.disabled) return;
  try {
    voice.cancelResponse();
    addEvent("Interrupt requested");
  } catch {
    addEvent("Interrupt could not be sent", "warning");
  }
  renderSession();
});
start.addEventListener("click", () => void startSession());
end.addEventListener("click", () => void endSession());
byId("refresh-devices").addEventListener("click", () => void refreshDevices());
byId("telemetry-details").addEventListener("toggle", renderDiagnostics);
document.querySelector(".skip-link").addEventListener("click", (event) => {
  event.preventDefault();
  byId("main-content").focus();
});
window.addEventListener("hashchange", () => changeView(true));
window.addEventListener("pagehide", () => {
  runs.clearAccess();
  if (setup || voice?.running) void endSession();
});
document.addEventListener("visibilitychange", () => {
  if (document.hidden) return;
  void refreshGateway();
  if (activeView === "devices") void refreshDevices();
});

const metrics = byId("metrics");
for (const name of VOICE_METRICS) {
  const row = document.createElement("div");
  const term = document.createElement("dt");
  const value = document.createElement("dd");
  term.textContent = name;
  value.textContent = "—";
  row.append(term, value);
  metrics.append(row);
}

await pairFromLauncher();
if (allowed) updateText(byId("gateway-address"), location.host);
else healthChecked = true;
changeView();
renderGateway();
void refreshGateway();
new ResizeObserver(paintSignal).observe(canvas);
window.setInterval(() => {
  if (document.hidden || activeView !== "session" || !voice?.running) return;
  drawLevels();
  renderVoiceStatus();
}, 90);
window.setInterval(() => {
  if (!document.hidden && activeView === "diagnostics") renderDiagnostics();
}, 500);
window.setInterval(() => {
  if (document.hidden) return;
  void refreshGateway();
  if (activeView === "devices") void refreshDevices();
}, 5000);
