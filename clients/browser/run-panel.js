// Run lookup uses a dedicated AVIP socket so it never competes with a voice reader.
import {AvipBrowserClient} from "./avip-client.js";

const GRANT = /^[A-Za-z0-9_-]{43}$/;
const RUN_ID = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/;
const UNKNOWN = "We cannot confirm the outcome. Check this run again before starting another task.";
const STATES = new Map([
  ["submitted", "Submitted"], ["queued", "Queued"], ["running", "Running"],
  ["completed", "Completed"], ["failed", "Failed"], ["cancelled", "Cancelled"],
]);
const EVENTS = new Map([
  ["dispatching", "Sending task"], ["accepted", "Accepted"],
  ["reconciled", "Status confirmed"], ["dispatch_uncertain", UNKNOWN],
  ["reconciliation_pending", UNKNOWN], ["expired", "Time limit reached"],
  ["expiry_cancel_requested", "Cancellation requested"],
]);
const DISPATCH_FAILURES = new Map([
  ["dispatch_denied", "The agent declined the request."],
  ["dispatch_unsupported", "The agent does not support this task."],
  ["dispatch_failed", "The agent could not accept the request."],
]);

function describeResult(run) {
  const accepted = run.dispatch === "accepted";
  if (run.reconciliationPending || run.dispatch === "uncertain" || run.dispatch === "dispatching") {
    return [accepted ? "Accepted · Checking status" : "Outcome unknown", UNKNOWN];
  }
  if (run.dispatch === "closed" || (!accepted && DISPATCH_FAILURES.has(run.failureCode))) {
    return ["Not dispatched", DISPATCH_FAILURES.get(run.failureCode) ?? "The task was closed before dispatch."];
  }
  if (run.dispatch === "reserved") return ["Not dispatched yet", "The gateway has reserved this task."];
  if (!accepted || !STATES.has(run.state)) return ["Outcome unknown", UNKNOWN];
  if (run.state === "failed") return ["Failed", "The task failed."];
  if (run.state === "cancelled") return ["Cancelled", "The task was cancelled."];
  if (run.state === "completed") {
    if (run.result != null) return ["Completed", run.result];
    return run.retained
      ? ["Ended · No result", "This run ended without a result."]
      : ["Ended · Result unavailable", "There is no retained result for this run."];
  }
  if (run.expired) return ["Accepted · Time limit reached", UNKNOWN];
  return ["Accepted", `${STATES.get(run.state)}. Read the result again later.`];
}

function renderResult(run) {
  const [title, message] = describeResult(run);
  const heading = document.createElement("h3");
  heading.textContent = title;
  const detail = document.createElement("p");
  detail.textContent = message;
  return [heading, detail];
}

function describeEvent({kind, payload}) {
  if (kind === "failed" && DISPATCH_FAILURES.has(payload?.code)) {
    return `Not dispatched · ${DISPATCH_FAILURES.get(payload.code)}`;
  }
  if (kind === "progress") return typeof payload?.text === "string" ? payload.text : "In progress";
  if (kind === "completed" && typeof payload?.result === "string") return `Completed · ${payload.result}`;
  return EVENTS.get(kind) ?? STATES.get(kind) ?? "Unrecognized update";
}

export function createRunPanel({socketUrl, onVoiceOptionChanged, paired = () => null, onPairLost}) {
  const panel = document.getElementById("runs");
  const option = document.getElementById("delegation-option");
  const choice = document.getElementById("voice-tasks");
  const form = document.getElementById("run-form");
  const input = document.getElementById("run-grant");
  const runId = document.getElementById("run-id");
  const cursorInput = document.getElementById("run-cursor");
  const recentField = document.getElementById("recent-field");
  const runList = document.getElementById("run-list");
  const recent = document.getElementById("run-recent");
  const result = document.getElementById("run-result");
  const attach = document.getElementById("run-attach");
  const status = document.getElementById("run-status");
  const output = document.getElementById("run-output");
  const evidencePanel = document.getElementById("evidence-panel");
  const evidenceButton = document.getElementById("run-evidence");
  const evidenceStatus = document.getElementById("evidence-status");
  const evidenceLabels = {
    none: "No evidence available yet.",
    sent: "Completed result send returned from the local SDK.",
    audio: "Adapter observed model audio after the completed result send returned.",
    unavailable: "Evidence is unavailable or incomplete.",
  };
  let activeClient = null;
  let activeOperation = null;
  let evidenceGeneration = 0;
  let evidenceBlocked = false;
  let displayedRun = null;

  function message(text, warning = false) {
    status.hidden = !text;
    status.textContent = text;
    status.dataset.tone = warning ? "warning" : "neutral";
  }

  function resetOutput() {
    displayedRun = null;
    output.hidden = true;
    output.replaceChildren();
    message("");
  }

  function clearRecentRuns() {
    runList.replaceChildren();
    recentField.hidden = true;
  }

  function showReplay(id, response) {
    if (response.snapshot) {
      output.replaceChildren(...renderResult(response.snapshot));
    } else if (response.events.length) {
      const list = document.createElement("ol");
      for (const event of response.events) {
        const item = document.createElement("li");
        item.textContent = describeEvent(event);
        list.append(item);
      }
      output.replaceChildren(list);
    }
    output.hidden = !output.hasChildNodes();
    displayedRun = output.hidden ? null : id;
    cursorInput.value = String(response.cursor);
    message(response.events.length ? "Run updates loaded." : response.snapshot ? "Run snapshot loaded." : "No new updates.");
  }

  function clearCredential() {
    input.value = "";
    choice.checked = false;
  }

  function clearAccess() {
    evidenceGeneration += 1;
    evidenceBlocked = false;
    activeClient?.close();
    activeClient = null;
    activeOperation = null;
    clearCredential();
    clearRecentRuns();
    runId.value = "";
    cursorInput.value = "0";
    resetOutput();
    evidenceStatus.textContent = "No evidence checked yet.";
  }

  function takeGrant() {
    const grant = input.value.trim();
    input.value = "";
    return GRANT.test(grant) ? grant : null;
  }

  async function lookup(operation) {
    if (panel.hidden || activeClient || (operation === "evidence" && evidenceBlocked)) return;
    const id = runId.value.trim();
    if (operation !== "evidence" && (operation !== "attach" || displayedRun !== id)) resetOutput();
    const cursor = cursorInput.valueAsNumber;
    let grant = paired() || takeGrant();
    if (operation !== "recent" && operation !== "evidence" && !RUN_ID.test(id)) {
      message("Enter a valid run ID or choose a recent run.", true);
      runId.focus();
      return;
    }
    if (operation === "attach" && (!Number.isSafeInteger(cursor) || cursor < 0)) {
      message("Enter a whole cursor value of zero or greater.", true);
      cursorInput.focus();
      return;
    }
    if (!grant) {
      message("Enter the local grant issued by this gateway.", true);
      input.focus();
      return;
    }
    if (operation === "recent") clearRecentRuns();
    const usingPair = Boolean(paired());
    const evidenceAtStart = evidenceGeneration;
    const controls = [recent, result, attach, evidenceButton, runList, runId, cursorInput];
    for (const control of controls) control.disabled = true;
    message("Connecting to the task runtime…");
    const client = new AvipBrowserClient({
      url: socketUrl,
      requestId: `lookup-${crypto.randomUUID()}`,
      deviceId: "browser-run-lookup",
      capabilities: {durable_runs: true, ...(operation === "recent" ? {durable_run_discovery: true} : {})},
    });
    activeClient = client;
    activeOperation = operation;
    try {
      await client.connect();
      await client.start();
      await client.authenticateRun(grant);
      grant = null;
      if (operation === "evidence") {
        const state = await client.readDelegationEvidence();
        if (client !== activeClient || evidenceAtStart !== evidenceGeneration) return;
        evidenceStatus.textContent = evidenceLabels[state];
        message("");
      } else if (operation === "recent") {
        const runs = await client.recentRuns();
        if (client !== activeClient) return;
        runList.replaceChildren(
          new Option("Choose a run", ""),
          ...runs.map((run) => new Option(`${STATES.get(run.state) ?? "Unknown"} · ${run.run_id}`, run.run_id)),
        );
        recentField.hidden = !runs.length;
        message(runs.length ? (paired() ? "Choose a run to read it." : "Choose a run and enter your grant again to read it.")
          : "No recent runs for this grant.");
      } else if (operation === "attach") {
        const replay = await client.readRun(id, cursor);
        if (client === activeClient) showReplay(id, replay);
      } else {
        const outcome = await client.readRun(id);
        if (client !== activeClient) return;
        output.replaceChildren(...renderResult(outcome));
        displayedRun = id;
        output.hidden = false;
        message(outcome.result === null ? "Run status loaded." : "Run result loaded.");
      }
    } catch (error) {
      if (client !== activeClient) return;
      if (operation === "evidence" && evidenceAtStart !== evidenceGeneration) return;
      if (error.message === "invalid_run_authentication" || error.message === "access_denied") {
        clearAccess();
        if (usingPair && !client.runAuthenticated) {
          onPairLost?.();
          message("Access denied. The gateway could not validate this tab’s pairing.", true);
        } else if (usingPair && (operation === "result" || operation === "attach")) {
          message("Access denied for this pairing. Check the run ID. If you started the task in a different pairing, use Agents in the original tab if it is still paired. Check the earlier task before submitting it again.", true);
        } else {
          message("Access denied. Check your grant and run ID.", true);
        }
      } else if (operation === "evidence") {
        evidenceStatus.textContent = "Evidence could not be checked.";
        message("Check pairing and try again.", true);
      } else {
        resetOutput();
        message(operation === "recent" ? "Could not load recent runs. Try again." :
          "We cannot confirm the outcome. Check the connection, run ID and cursor, then read the result again.", true);
      }
    } finally {
      grant = null;
      client.close();
      if (activeClient === client) {
        activeClient = null;
        activeOperation = null;
      }
      if (!activeClient) {
        for (const control of controls) control.disabled = false;
        evidenceButton.disabled = evidenceBlocked;
      }
    }
  }

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    void lookup("result");
  });
  recent.addEventListener("click", () => void lookup("recent"));
  attach.addEventListener("click", () => void lookup("attach"));
  evidenceButton.addEventListener("click", () => void lookup("evidence"));
  runList.addEventListener("change", () => {
    runId.value = runList.value;
    cursorInput.value = "0";
    resetOutput();
  });
  runId.addEventListener("input", () => {
    cursorInput.value = "0";
    runList.value = "";
    resetOutput();
  });
  choice.addEventListener("change", onVoiceOptionChanged);

  return {
    configure(available, canDelegate) {
      if (!panel.hidden && !available) {
        clearAccess();
      }
      if (!canDelegate) choice.checked = false;
      panel.hidden = !available;
      evidencePanel.hidden = !available || !paired();
      option.hidden = !canDelegate || Boolean(paired());
      document.getElementById("grant-field").hidden = Boolean(paired());
      document.querySelector(".grant-help").hidden = Boolean(paired());
      document.getElementById("grant-purpose").hidden = Boolean(paired());
    },

    get voiceRequested() {
      return paired() ? document.getElementById("trusted-enabled").checked : !option.hidden && choice.checked;
    },

    takeVoiceGrant() {
      if (option.hidden || !choice.checked) return null;
      const grant = takeGrant();
      if (!grant) throw new Error("Enter the local grant in Agents, then start the session again.");
      choice.checked = false;
      return grant;
    },

    clearCredential,
    clearAccess,
    beginEvidenceSession() {
      evidenceGeneration += 1;
      evidenceBlocked = true;
      evidenceButton.disabled = true;
      evidenceStatus.textContent = "No evidence checked yet.";
      if (activeOperation === "evidence") {
        activeClient?.close();
        message("");
      }
      return evidenceGeneration;
    },
    finishEvidenceSession(generation) {
      if (generation !== evidenceGeneration) return;
      evidenceBlocked = false;
      evidenceButton.disabled = Boolean(activeClient);
    },
  };
}
