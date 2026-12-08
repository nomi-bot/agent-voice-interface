// Run lookup uses a dedicated AVIP socket so it never competes with a voice reader.
import {AvipBrowserClient} from "./avip-client.js";

const GRANT = /^[A-Za-z0-9_-]{43}$/;
const RUN_ID = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/;
const ACTIVE_RUN_STATES = new Set(["submitted", "queued", "running"]);

function label(value) {
  const text = value.replaceAll("_", " ");
  return text.charAt(0).toUpperCase() + text.slice(1);
}

function paragraph(text) {
  const node = document.createElement("p");
  node.textContent = text;
  return node;
}

function renderResult(result) {
  const heading = document.createElement("h3");
  heading.textContent = label(result.state);
  let message = result.result;
  if (message === null) {
    if (ACTIVE_RUN_STATES.has(result.state)) message = "This run is still in progress.";
    else if (result.retained) message = "This run ended without a result.";
    else message = "There is no retained result for this run.";
  }
  return [heading, paragraph(message)];
}

export function createRunPanel({socketUrl, onVoiceOptionChanged, paired = () => null}) {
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
  let busy = false;

  function message(text, warning = false) {
    status.hidden = !text;
    status.textContent = text;
    status.dataset.tone = warning ? "warning" : "neutral";
  }

  function resetOutput() {
    output.hidden = true;
    output.replaceChildren();
    message("");
  }

  function clearRecentRuns() {
    runList.replaceChildren();
    recentField.hidden = true;
  }

  function showReplay(response) {
    if (response.snapshot) {
      output.append(...renderResult(response.snapshot));
    } else if (response.events.length) {
      const list = document.createElement("ol");
      for (const event of response.events) {
        const item = document.createElement("li");
        const summary = [label(event.kind), event.payload?.text, event.payload?.result, event.payload?.code];
        item.textContent = summary.filter((part) => typeof part === "string" && part.length).join(" · ");
        list.append(item);
      }
      output.append(list);
    }
    output.hidden = !output.hasChildNodes();
    cursorInput.value = String(response.cursor);
    message(response.events.length ? "Run updates loaded." : response.snapshot ? "Run snapshot loaded." : "No new updates.");
  }

  function clearCredential() {
    input.value = "";
    choice.checked = false;
  }

  function takeGrant() {
    const grant = input.value.trim();
    input.value = "";
    return GRANT.test(grant) ? grant : null;
  }

  async function lookup(operation) {
    if (panel.hidden || busy) return;
    resetOutput();
    const id = runId.value.trim();
    const cursor = cursorInput.valueAsNumber;
    let grant = paired() || takeGrant();
    if (operation !== "recent" && !RUN_ID.test(id)) {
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
    busy = true;
    const controls = [recent, result, attach, runList, runId, cursorInput];
    for (const control of controls) control.disabled = true;
    message("Connecting to the task runtime…");
    let client;
    try {
      client = new AvipBrowserClient({
        url: socketUrl,
        requestId: `lookup-${crypto.randomUUID()}`,
        deviceId: "browser-run-lookup",
        capabilities: {durable_runs: true, ...(operation === "recent" ? {durable_run_discovery: true} : {})},
      });
      await client.connect();
      await client.start();
      await client.authenticateRun(grant);
      grant = null;
      if (operation === "recent") {
        const runs = await client.recentRuns();
        runList.replaceChildren(
          new Option("Choose a run", ""),
          ...runs.map((run) => new Option(`${label(run.state)} · ${run.run_id}`, run.run_id)),
        );
        recentField.hidden = !runs.length;
        message(runs.length ? (paired() ? "Choose a run to read it." : "Choose a run and enter your grant again to read it.")
          : "No recent runs for this grant.");
      } else if (operation === "attach") {
        showReplay(await client.readRun(id, cursor));
      } else {
        const outcome = await client.readRun(id);
        output.append(...renderResult(outcome));
        output.hidden = false;
        message(outcome.result === null ? "Run status loaded." : "Run result loaded.");
      }
    } catch {
      clearRecentRuns();
      message("The gateway could not read this run. Check the grant, run ID, and cursor.", true);
    } finally {
      grant = null;
      client?.close();
      for (const control of controls) control.disabled = false;
      busy = false;
    }
  }

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    void lookup("result");
  });
  recent.addEventListener("click", () => void lookup("recent"));
  attach.addEventListener("click", () => void lookup("attach"));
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
        clearCredential();
        clearRecentRuns();
        resetOutput();
      }
      if (!canDelegate) choice.checked = false;
      panel.hidden = !available;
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
  };
}
