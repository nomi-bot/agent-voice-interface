// Node 22, Playwright and installed Chrome: node tests/browser-pairing.cjs
const assert = require("node:assert/strict");
const path = require("node:path");
const {test} = require("node:test");
const {chromium} = require("playwright");

async function openPairedPage(t, {ttl, onReady, onAuth, onUnpair} = {}) {
  const browser = await chromium.launch({channel: "chrome", args: ["--use-fake-device-for-media-stream"]});
  t.after(() => browser.close());
  const page = await browser.newPage({permissions: ["microphone"], viewport: {width: 390, height: 844}});
  page.setDefaultTimeout(5000);
  const origin = "http://127.0.0.1:8000";
  const grant = "x".repeat(43);
  if (ttl !== undefined) await page.clock.install();
  await page.route("**/*", route => {
    const url = new URL(route.request().url());
    if (url.origin !== origin) return route.abort();
    if (url.pathname === "/health") return route.fulfill({json: {
      status: "ok", voice: "live", agent: "durable", agent_label: "Hermes", trusted_text: true,
    }});
    if (url.pathname === "/voice/pair") return route.fulfill({json: {token: grant, expires_in: ttl ?? 120}});
    if (url.pathname === "/voice/unpair") return onUnpair(route);
    if (!url.pathname.startsWith("/voice")) return route.abort();
    const file = url.pathname === "/voice" ? "voice.html" : path.basename(url.pathname);
    return route.fulfill({path: path.resolve(__dirname, "../clients/browser", file)});
  });
  const messages = [];
  const starts = [];
  await page.routeWebSocket("ws://127.0.0.1:8000/ws/avip", socket => {
    let voice = false;
    socket.onMessage(data => {
      if (typeof data !== "string") return;
      const frame = JSON.parse(data);
      messages.push(frame.type);
      if (frame.type === "session.start") {
        voice = Boolean(frame.capabilities.audio_input);
        if (voice) starts.push(Boolean(frame.capabilities.durable_runs));
      }
      if (frame.type === "agent.run.authenticate" && onAuth) return onAuth(socket, voice);
      const reply = frame.type === "session.start"
        ? {type: "session.ready", request_id: frame.request_id, session_id: "fixture",
          capabilities: frame.capabilities, voice_path: "provider"}
        : {type: "error", code: "access_denied"};
      const send = () => socket.send(JSON.stringify({protocol: "avip/1", ...reply}));
      if (frame.type === "session.start" && frame.capabilities.durable_runs && onReady) onReady(send);
      else send();
    });
  });

  await page.goto(origin + "/voice#pair=" + grant);
  await page.locator("#gateway-state").filter({hasText: "Gateway online"}).waitFor();
  return {page, messages, starts};
}

test("lost launcher pairing offers a voice-only retry without resending the grant", async (t) => {
  const {page, messages} = await openPairedPage(t);
  const paired = await page.locator("#trusted-bar").innerText();
  await page.click("#start");
  await page.locator("#state-label").filter({hasText: "Task authorization failed"}).waitFor();
  assert.match(await page.innerText("#status"), /voice only/i);
  assert.match(await page.innerText("#session-intro"), /desktop launcher/i);
  assert.match(paired, /Hermes paired/);
  assert.match(paired, /availability unknown/i);
  assert.equal(await page.isVisible("#trusted-bar"), false);
  await page.click("#start");
  await page.locator("#state-label").filter({hasText: "Listening"}).waitFor();
  assert.equal(await page.innerText("#route-tasks"), "Off");
  assert.deepEqual(messages, ["session.start", "agent.run.authenticate", "session.start"]);
  await page.click("#end");
});

function acknowledge(socket) {
  socket.send(JSON.stringify({protocol: "avip/1", type: "agent.run.authenticated"}));
}

async function retryVoiceOnly({page, messages, starts}) {
  assert.equal(await page.innerText("#route-tasks"), "Off");
  assert.equal(await page.isVisible("#trusted-bar"), false);
  assert.doesNotMatch(await page.innerText("#activity-list"), /tasks authorized/i);
  const before = messages.length;
  await page.click("#start");
  await page.locator("#state-label").filter({hasText: "Listening"}).waitFor();
  assert.equal(await page.innerText("#route-tasks"), "Off");
  assert.equal(starts.at(-1), false);
  assert.deepEqual(messages.slice(before), ["session.start"]);
  assert.ok(!messages.includes("agent.run.submit"));
  await page.click("#end");
}

test("expiry during negotiation prevents sending the grant", {timeout: 15000}, async t => {
  const pending = Promise.withResolvers();
  const fixture = await openPairedPage(t, {ttl: 3, onReady: pending.resolve});
  await fixture.page.click("#start");
  const ready = await pending.promise;
  await fixture.page.clock.fastForward(3100);
  ready();
  await fixture.page.locator("#state-label").filter({hasText: "Task authorization failed"}).waitFor();
  assert.deepEqual(fixture.messages, ["session.start"]);
  await retryVoiceOnly(fixture);
});

for (const loss of ["expiry", "lookup denial", "expiry before the timer fires"]) {
  test("late voice authentication cannot restore pairing after " + loss, {timeout: 15000}, async t => {
    const pending = Promise.withResolvers();
    const fixture = await openPairedPage(t, {
      ttl: 3,
      onAuth(socket, voice) {
        if (voice) pending.resolve(socket);
        else socket.send(JSON.stringify({protocol: "avip/1", type: "error", code: "access_denied"}));
      },
    });
    const {page} = fixture;
    await page.click("#start");
    const socket = await pending.promise;
    if (loss === "lookup denial") {
      await page.click('.navigation a[href="#agents"]');
      await page.click("#run-recent");
      await page.locator("#run-status").filter({hasText: "Access denied"}).waitFor();
      await page.click('.navigation a[href="#session"]');
    } else if (loss === "expiry") {
      await page.clock.fastForward(3100);
    } else {
      await page.clock.setSystemTime(new Date(Date.now() + 5000));
    }
    acknowledge(socket);
    await page.locator("#state-label").filter({hasText: /Task authorization failed|Listening/}).waitFor();
    assert.equal(await page.innerText("#state-label"), "Task authorization failed");
    assert.match(await page.innerText("#session-intro"), loss === "lookup denial" ? /Pairing lost/ : /Pairing expired/);
    await retryVoiceOnly(fixture);
  });
}

test("a cancelled setup cannot authorize a new voice-only connection", {timeout: 15000}, async t => {
  const pending = Promise.withResolvers();
  const fixture = await openPairedPage(t, {onAuth: socket => pending.resolve(socket)});
  const {page, starts, messages} = fixture;
  await page.click("#start");
  const socket = await pending.promise;
  await page.click("#end");
  await page.uncheck("#trusted-enabled");
  await page.click("#start");
  await page.locator("#state-label").filter({hasText: "Listening"}).waitFor();
  acknowledge(socket);
  assert.equal(await page.innerText("#route-tasks"), "Off");
  assert.deepEqual(starts, [true, false]);
  assert.deepEqual(messages, ["session.start", "agent.run.authenticate", "session.start"]);
  await page.click("#end");
});

for (const status of [204, 403, 503]) {
  test(`disconnect clears local access and reports gateway outcome (${status})`, {timeout: 15000}, async t => {
    const pending = Promise.withResolvers();
    const fixture = await openPairedPage(t, {onUnpair: pending.resolve});
    const {page} = fixture;
    await page.click("#unpair");
    const route = await pending.promise;
    assert.equal(await page.isVisible("#trusted-bar"), false);
    await route.fulfill({status});
    const expected = status === 204 ? /^Disconnected\./ : /could not confirm/i;
    await page.locator("#session-intro").filter({hasText: expected}).waitFor();
    await retryVoiceOnly(fixture);
  });
}
