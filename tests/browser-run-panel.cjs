// Run with Node 22 and Playwright (Chrome installed): node tests/browser-run-panel.cjs
// Exercise the shipped workspace. Only the gateway and microphone are simulated.
const assert = require("node:assert/strict");
const path = require("node:path");
const {test} = require("node:test");
const {chromium} = require("playwright");

const origin = "http://127.0.0.1:8000";
const assets = path.resolve(__dirname, "../clients/browser");
const grant = "a".repeat(43);
const receipt = {run_id: "run-1", state: "running", dispatch: "accepted", cursor: 4,
  reconciliation_pending: false, expired: false, failure_code: null};
const answer = "<b>Answer</b>\n" + "x".repeat(4000);

test("recover voice tasks through Agents", async (t) => {
  const browser = await chromium.launch({channel: "chrome", args: ["--use-fake-device-for-media-stream"]});
  t.after(() => browser.close());
  const page = await browser.newPage({permissions: ["microphone"], viewport: {width: 390, height: 844}});
  page.setDefaultTimeout(4000);
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  await page.route("**/*", route => {
    const url = new URL(route.request().url());
    if (url.origin !== origin) return route.abort();
    if (url.pathname === "/health") return route.fulfill({json: {status: "ok", agent: "durable", voice: "live"}});
    if (url.pathname === "/voice/pair") return route.fulfill({json: {token: grant, expires_in: 900}});
    if (!url.pathname.startsWith("/voice")) return route.abort();
    const file = url.pathname === "/voice" ? "voice.html" : path.basename(url.pathname);
    return route.fulfill({path: path.join(assets, file)});
  });

  let voiceSocket;
  let voiceStarts = 0;
  let reply;
  let denied = false;
  const requests = [];
  await page.routeWebSocket(origin.replace("http:", "ws:") + "/ws/avip", socket => {
    const send = frame => socket.send(JSON.stringify({protocol: "avip/1", ...frame}));
    socket.onMessage(data => {
      if (typeof data !== "string") return;
      const frame = JSON.parse(data);
      if (frame.type === "session.start") {
        if (frame.capabilities.audio_input) {
          voiceStarts++;
          voiceSocket = socket;
        }
        send({type: "session.ready", request_id: frame.request_id, session_id: "session-1",
          capabilities: frame.capabilities, voice_path: "provider"});
      } else if (frame.type === "agent.run.authenticate") {
        send(denied ? {type: "error", code: "access_denied"} : {type: "agent.run.authenticated"});
      } else if (frame.type.startsWith("agent.run.")) {
        requests.push(frame);
        reply(send, socket);
      }
    });
  });
  await page.goto(origin + "/voice#pair=" + grant);
  const output = page.locator("#run-output");
  const status = page.locator("#run-status");
  async function act(id, respond) {
    reply = respond;
    await page.locator("#run-" + id).evaluate(button => {
      button.click();
      button.click();
    });
    await page.waitForSelector("#run-" + id + ":enabled");
  }
  function result(fields, value = null) {
    return act("result", send => send({type: "agent.run.result", status: {...receipt, ...fields},
      result: value, retained: value !== null || fields.state === "failed"}));
  }
  async function start() {
    const previous = voiceSocket;
    await page.locator("#start:enabled").evaluate(button => {
      button.click();
      button.click();
    });
    await page.getByText("Authorized", {exact: true}).waitFor();
    assert.notEqual(voiceSocket, previous);
  }
  await start();
  await voiceSocket.close();
  await page.getByText("Session disconnected", {exact: true}).first().waitFor();
  await start();
  assert.equal(voiceStarts, 2);
  await page.click('.navigation a[href="#agents"]');
  await act("recent", send => send({type: "agent.run.recent", runs: [receipt]}));
  await page.selectOption("#run-list", "run-1");

  await t.test("accepted run survives a dropped lookup and recovers the complete answer", async () => {
    await result({});
    assert.match(await output.innerText(), /accepted/i);
    await act("result", (_, socket) => socket.close());
    assert.match(await status.innerText(), /confirm/i);
    assert.equal(await page.inputValue("#run-id"), "run-1");
    await result({state: "completed", cursor: 5}, answer);
    assert.equal(await output.locator("p").textContent(), answer);
    assert.equal(await output.locator("b").count(), 0);
    assert.equal(await page.evaluate(() => document.body.scrollWidth <= innerWidth), true);
  });

  await t.test("empty replay preserves the same run and guards double clicks", async () => {
    await result({state: "completed", cursor: 5}, answer);
    await page.fill("#run-cursor", "5");
    const before = requests.length;
    await act("attach", send => send({type: "agent.run.replay", run_id: "run-1", resume_cursor: 5}));
    assert.equal(requests.length, before + 1);
    assert.match(await status.innerText(), /no new updates/i);
    assert.equal(await output.locator("p").textContent(), answer);
  });

  await t.test("snapshot and event updates survive only valid empty replays", async () => {
    await page.fill("#run-cursor", "0");
    await act("attach", send => {
      send({type: "agent.run.snapshot", status: {...receipt, reconciliation_pending: true},
        result: null, retained: false});
      send({type: "agent.run.replay", run_id: "run-1", resume_cursor: 4});
    });
    assert.match(await output.innerText(), /accepted[\s\S]*cannot confirm/i);
    await act("attach", send => {
      send({type: "agent.run.event", kind: "completed", run_id: "run-1", cursor: 5, payload: {result: answer}});
      send({type: "agent.run.replay", run_id: "run-1", resume_cursor: 5});
    });
    const previous = await output.textContent();
    assert.ok(previous.endsWith(answer));
    await act("attach", send => send({type: "agent.run.replay", run_id: "run-1", resume_cursor: 5}));
    assert.equal(await output.textContent(), previous);
    await act("attach", send => send({type: "agent.run.replay", run_id: "run-1", resume_cursor: 6}));
    assert.match(await status.innerText(), /cannot confirm/i);
    assert.equal(await output.textContent(), "");
  });

  await t.test("pending, not dispatched, failed and unsupported outcomes", async () => {
    for (const [fields, expected] of [
      [{dispatch: "uncertain", state: "submitted", reconciliation_pending: true}, /cannot confirm/i],
      [{reconciliation_pending: true}, /accepted[\s\S]*cannot confirm/i],
      [{state: "failed", dispatch: "closed", failure_code: "dispatch_denied"}, /not dispatched/i],
      [{state: "failed", dispatch: "closed", failure_code: "dispatch_unsupported"}, /not dispatched/i],
      [{state: "failed", failure_code: "provider_failed"}, /failed/i],
      [{state: "failed", failure_code: "PRIVATE_DIAGNOSTIC"}, /failed/i],
    ]) {
      await result(fields);
      assert.match(await output.innerText(), expected);
      assert.doesNotMatch(await output.innerText(), /PRIVATE|provider_failed|dispatch_/);
    }
  });

  await t.test("replay only displays public content for recognized events", async () => {
    await page.fill("#run-cursor", "0");
    await act("attach", send => {
      for (const [index, kind] of ["dispatch_uncertain", "PRIVATE_KIND", "failed"].entries()) {
        send({type: "agent.run.event", run_id: "run-1", kind, cursor: index + 1,
          payload: {code: "PRIVATE_CODE", text: "PRIVATE_TEXT", result: "PRIVATE_RESULT"}});
      }
      send({type: "agent.run.replay", run_id: "run-1", resume_cursor: 3});
    });
    assert.doesNotMatch(await output.innerText(), /PRIVATE/i);
    assert.match(await output.innerText(), /cannot confirm/i);
    assert.match(await output.innerText(), /failed/i);
  });

  await t.test("changing runs and losing authorization clear previous data", async () => {
    await result({state: "completed"}, answer);
    await page.fill("#run-id", "run-2");
    assert.equal(await output.textContent(), "");
    await page.fill("#run-id", "run-1");
    await result({state: "completed"}, answer);
    denied = true;
    await act("attach", () => assert.fail("read after denial"));
    assert.equal(await output.textContent(), "");
    assert.equal(await page.inputValue("#run-id"), "");
    assert.equal(await page.locator("#run-list option").count(), 0);
  });
  assert.ok(requests.every(frame => frame.type === "agent.run.recent" ||
    (["agent.run.result", "agent.run.attach"].includes(frame.type) && frame.run_id === "run-1")));
  assert.deepEqual(errors, []);
});
