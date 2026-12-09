// Node 22, Playwright and installed Chrome: node tests/browser-pairing.cjs
const assert = require("node:assert/strict");
const path = require("node:path");
const {test} = require("node:test");
const {chromium} = require("playwright");

test("lost launcher pairing offers a voice-only retry without resending the grant", async (t) => {
  const browser = await chromium.launch({channel: "chrome", args: ["--use-fake-device-for-media-stream"]});
  t.after(() => browser.close());
  const page = await browser.newPage({permissions: ["microphone"], viewport: {width: 390, height: 844}});
  page.setDefaultTimeout(5000);
  const origin = "http://127.0.0.1:8000";
  const grant = "x".repeat(43);
  await page.route("**/*", route => {
    const url = new URL(route.request().url());
    if (url.origin !== origin) return route.abort();
    if (url.pathname === "/health") return route.fulfill({json: {
      status: "ok", voice: "live", agent: "durable", agent_label: "Hermes", trusted_text: true,
    }});
    if (url.pathname === "/voice/pair") return route.fulfill({json: {token: grant, expires_in: 120}});
    if (!url.pathname.startsWith("/voice")) return route.abort();
    const file = url.pathname === "/voice" ? "voice.html" : path.basename(url.pathname);
    return route.fulfill({path: path.resolve(__dirname, "../clients/browser", file)});
  });
  const messages = [];
  await page.routeWebSocket("ws://127.0.0.1:8000/ws/avip", socket => {
    socket.onMessage(data => {
      if (typeof data !== "string") return;
      const frame = JSON.parse(data);
      messages.push(frame.type);
      const reply = frame.type === "session.start"
        ? {type: "session.ready", request_id: frame.request_id, session_id: "fixture",
          capabilities: frame.capabilities, voice_path: "provider"}
        : {type: "error", code: "access_denied"};
      socket.send(JSON.stringify({protocol: "avip/1", ...reply}));
    });
  });

  await page.goto(origin + "/voice#pair=" + grant);
  await page.locator("#gateway-state").filter({hasText: "Gateway online"}).waitFor();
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
