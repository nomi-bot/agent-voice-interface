// Real workspace assets with a synthetic, authenticated gateway. No audio devices.
const assert = require("node:assert/strict");
const path = require("node:path");
const {chromium} = require("playwright");

(async () => {
  const browser = await chromium.launch({channel: "chrome"});
  try {
    const origin = "http://127.0.0.1:8000";
    const grant = "a".repeat(43);
    const assets = path.resolve(__dirname, "../clients/browser");
    const page = await browser.newPage({viewport: {width: 390, height: 844}});
    page.setDefaultTimeout(5000);
    const requests = [];
    const errors = [];
    page.on("pageerror", error => errors.push(error.message));
    await page.route("**/*", route => {
      const url = new URL(route.request().url());
      if (url.origin !== origin) return route.abort();
      if (url.pathname === "/health") return route.fulfill({json: {
        status: "ok", agent: "durable", voice: "live", trusted_text: true, agent_label: "Hermes",
      }});
      if (url.pathname === "/voice/pair") return route.fulfill({json: {token: grant, expires_in: 900}});
      if (url.pathname === "/voice/unpair") return route.fulfill({status: 204});
      if (!url.pathname.startsWith("/voice")) return route.abort();
      return route.fulfill({path: path.join(assets, url.pathname === "/voice" ? "voice.html" : path.basename(url.pathname))});
    });
    let state = "none";
    await page.routeWebSocket(origin.replace("http:", "ws:") + "/ws/avip", socket => {
      const send = frame => socket.send(JSON.stringify({protocol: "avip/1", ...frame}));
      socket.onMessage(data => {
        if (typeof data !== "string") return;
        const frame = JSON.parse(data);
        requests.push(frame.type);
        if (frame.type === "session.start") send({type: "session.ready", request_id: frame.request_id,
          session_id: "s" + "0".repeat(32), capabilities: frame.capabilities});
        else if (frame.type === "agent.run.authenticate") send({type: "agent.run.authenticated"});
        else if (frame.type === "agent.run.evidence") send({type: "agent.run.evidence", state,
          private_diagnostic: "NEVER_SHOW", run_id: "PRIVATE_RUN"});
        else if (frame.type === "agent.run.recent") send({type: "agent.run.recent",
          runs: [{run_id: "run-1", state: "completed"}]});
        else if (frame.type === "agent.run.result") send({type: "agent.run.result",
          status: {run_id: "run-1", state: "completed", dispatch: "accepted", cursor: 1,
            reconciliation_pending: false, expired: false, failure_code: null},
          result: "Example result", retained: true});
      });
    });
    await page.goto(origin + "/voice#pair=" + grant);
    await page.click('.navigation a[href="#agents"]');
    const button = page.locator("#run-evidence");
    const status = page.locator("#evidence-status");
    await button.waitFor({state: "visible"});
    for (const [value, expected] of [
      ["none", "No evidence available yet."],
      ["sent", "Completed result send returned from the local SDK."],
      ["audio", "Adapter observed model audio after the completed result send returned."],
      ["unavailable", "Evidence is unavailable or incomplete."],
    ]) {
      state = value;
      await button.click();
      await page.waitForFunction(expected => document.querySelector("#evidence-status").textContent === expected, expected);
      assert.equal(await status.textContent(), expected);
    }
    assert.equal(await page.locator("#run-output").textContent(), "");
    assert.doesNotMatch(await page.locator("#agents").innerText(), /NEVER_SHOW|PRIVATE_RUN/);
    await page.click("#run-recent");
    await page.waitForSelector('#run-list option[value="run-1"]', {state: "attached"});
    await page.selectOption("#run-list", "run-1");
    await page.click("#run-result");
    await page.getByText("Example result", {exact: true}).waitFor();
    assert.ok(requests.every(type => ["session.start", "agent.run.authenticate", "agent.run.evidence",
      "agent.run.recent", "agent.run.result"].includes(type)));
    assert.equal(requests.filter(type => type === "agent.run.evidence").length, 4);
    assert.equal(await page.evaluate(() => document.body.scrollWidth <= innerWidth), true);
    assert.deepEqual(errors, []);
    await page.click('.navigation a[href="#session"]');
    await page.click("#unpair");
    assert.equal(await page.locator("#evidence-panel").isHidden(), true);
    console.log("Workspace evidence controls passed with synthetic gateway frames");
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
