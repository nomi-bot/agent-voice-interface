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
    await page.addInitScript(() => {
      const track = {addEventListener(){}, stop(){}, enabled:true};
      const stream = {getAudioTracks:()=>[track],getTracks:()=>[track]};
      Object.defineProperty(navigator, "mediaDevices", {value:{getUserMedia:async()=>stream}});
      const node = ()=>({connect(){},disconnect(){},gain:{value:0}});
      window.AudioContext = class {
        constructor(){this.state="running";this.sampleRate=16000;this.destination=node();this.currentTime=0}
        createMediaStreamSource(){return node()}
        createGain(){return node()}
        createScriptProcessor(){return node()}
        async close(){this.state="closed"}
        async resume(){this.state="running"}
      };
    });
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
    let state = "none"; let voiceSocket = false; let delayEvidence = false; let pendingReply; let denied = false;
    let delayVoiceAuth = false; let pendingVoiceAuth;
    await page.routeWebSocket(origin.replace("http:", "ws:") + "/ws/avip", socket => {
      const send = frame => socket.send(JSON.stringify({protocol: "avip/1", ...frame}));
      socket.onMessage(data => {
        if (typeof data !== "string") return;
        const frame = JSON.parse(data);
        requests.push(frame.type);
        if (frame.type === "session.start") { voiceSocket = Boolean(frame.capabilities.audio_input); send({type: "session.ready", request_id: frame.request_id,
          session_id: "s" + "0".repeat(32), capabilities: frame.capabilities, voice_path:"provider"}); }
        else if (frame.type === "agent.run.authenticate") {
          if (voiceSocket) state = "none";
          if (voiceSocket && delayVoiceAuth) pendingVoiceAuth = () => send({type: "agent.run.authenticated"});
          else send(denied ? {type: "error", code: "access_denied"} : {type: "agent.run.authenticated"});
        }
        else if (frame.type === "agent.run.evidence") {
          const captured = state;
          if (delayEvidence) pendingReply = () => send({type: "agent.run.evidence", state: captured});
          else send({type: "agent.run.evidence", state, private_diagnostic: "NEVER_SHOW", run_id: "PRIVATE_RUN"});
        }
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
    state = "audio";
    await button.focus();
    assert.equal(await page.evaluate(() => document.activeElement.id), "run-evidence");
    await page.keyboard.press("Enter");
    await status.filter({hasText:"Adapter observed model audio"}).waitFor();
    assert.equal(await page.getByRole("status").filter({hasText:"Adapter observed model audio"}).count(),1);
    delayEvidence = true;
    await button.click();
    await page.waitForFunction(() => document.querySelector("#run-evidence").disabled);
    await page.waitForTimeout(100);
    assert.equal(typeof pendingReply, "function");
    delayVoiceAuth = true;
    await page.click('.navigation a[href="#session"]');
    await page.click("#start");
    await page.waitForTimeout(100);
    assert.equal(typeof pendingVoiceAuth, "function");
    await page.click('.navigation a[href="#agents"]');
    assert.equal(await button.isDisabled(), true);
    assert.equal(await status.innerText(), "No evidence checked yet.");
    try { pendingReply(); } catch {}
    await page.waitForTimeout(100);
    assert.equal(await button.isDisabled(), true);
    assert.equal(await status.innerText(), "No evidence checked yet.");
    pendingVoiceAuth();
    await page.click('.navigation a[href="#session"]');
    await page.locator("#state-label").filter({hasText:"Listening"}).waitFor();
    await page.click('.navigation a[href="#agents"]');
    console.log("After new voice session authenticated, displayed:", await status.innerText(), "gateway current state:",state);
    assert.equal(state,"none");
    assert.equal(await status.innerText(), "No evidence checked yet.");
    try { pendingReply(); } catch {}
    await page.waitForTimeout(300);
    assert.equal(await status.innerText(), "No evidence checked yet.");
    delayEvidence = false;
    await button.focus();
    assert.equal(await page.evaluate(() => document.activeElement.id), "run-evidence");
    await page.keyboard.press("Space");
    await page.waitForTimeout(500);
    console.log("Space status",await status.textContent(),"focus",await page.evaluate(()=>document.activeElement.id),"requests",requests.slice(-5));
    await status.filter({hasText:"No evidence available yet."}).waitFor();
    console.log("PASS keyboard Enter and Space update semantic status");
    await page.click('.navigation a[href="#session"]');
    await page.click("#end");
    await page.click('.navigation a[href="#agents"]');
    assert.equal(await status.innerText(), "No evidence available yet.");
    state = "audio";
    await button.click();
    await status.filter({hasText:"Adapter observed model audio"}).waitFor();
    assert.equal(await status.innerText(), "Adapter observed model audio after the completed result send returned.");
    assert.equal(await page.locator("#run-output").textContent(), "");
    assert.doesNotMatch(await page.locator("#agents").innerText(), /NEVER_SHOW|PRIVATE_RUN/);
    await page.click("#run-recent");
    await page.waitForSelector('#run-list option[value="run-1"]', {state: "attached"});
    await page.selectOption("#run-list", "run-1");
    await page.click("#run-result");
    await page.getByText("Example result", {exact: true}).waitFor();
    assert.ok(requests.every(type => ["session.start", "agent.run.authenticate", "agent.run.evidence",
      "agent.run.recent", "agent.run.result"].includes(type)));
    assert.equal(requests.filter(type => type === "agent.run.evidence").length, 8);
    assert.equal(await page.evaluate(() => document.body.scrollWidth <= innerWidth), true);
    assert.deepEqual(errors, []);
    denied = true;
    await button.click();
    await page.waitForFunction(() => document.querySelector("#evidence-panel").hidden);
    assert.equal(await status.textContent(), "No evidence checked yet.");
    denied = false;
    await page.goto(origin + "/voice#pair=" + grant);
    await page.reload();
    await page.click('.navigation a[href="#agents"]');
    await page.locator("#run-evidence").waitFor({state: "visible"});
    await page.click('.navigation a[href="#session"]');
    await page.click("#unpair");
    assert.equal(await page.locator("#evidence-panel").isHidden(), true);
    console.log("Workspace evidence controls passed with synthetic gateway frames");
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
