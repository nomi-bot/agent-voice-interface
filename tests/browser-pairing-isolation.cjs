// Run from the checkout with AVI's Python dependencies, Playwright and Chrome installed.
// AVI_TEST_PYTHON=.venv/bin/python node --test tests/browser-pairing-isolation.cjs
const assert = require("node:assert/strict");
const {execFileSync, spawn} = require("node:child_process");
const {once} = require("node:events");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const {test} = require("node:test");
const {chromium} = require("playwright");

const root = path.resolve(__dirname, "..");
const python = process.env.AVI_TEST_PYTHON || "python3";
const origin = "http://127.0.0.1:8000";
const avip = "ws://127.0.0.1:8000/ws/avip";
const env = {PATH: process.env.PATH, PYTHONPATH: path.join(root, "src"), AVIP_MOCK_MEDIA: "1"};

async function startGateway(directory, lifetime, cleanup) {
  const gateway = spawn(python, ["tests/fixtures/browser-pairing-gateway.py", directory, String(lifetime)], {
    cwd: root, env, stdio: ["ignore", "ignore", "pipe"],
  });
  const exited = once(gateway, "exit");
  const stop = async () => {
    gateway.kill();
    await exited;
  };
  cleanup.push(stop);
  let log = "";
  const ready = new Promise(resolve => gateway.stderr.on("data", chunk => {
    log += chunk;
    if (log.includes(`Uvicorn running on ${origin}`)) resolve();
  }));
  await Promise.race([ready, exited.then(() => { throw new Error(log); })]);
  return stop;
}

async function pair(page, directory) {
  const challenge = execFileSync(python, ["-c",
    "from pathlib import Path; from avi.pairing import create_code; import sys; print(create_code(Path(sys.argv[1])))",
    directory], {cwd: root, env, encoding: "utf8"}).trim();
  const response = page.waitForResponse(response => response.url() === origin + "/voice/pair");
  await page.goto(origin + "/voice#pair=" + challenge);
  await page.locator("#trusted-bar").waitFor();
  const {token} = await (await response).json();
  assert.equal(new URL(page.url()).hash, "");
  return token;
}

async function operate(page, token, request) {
  return page.evaluate(async ({avip, token, request}) => {
    const {AvipBrowserClient} = await import("/voice/avip-client.js");
    const client = new AvipBrowserClient({
      url: avip, requestId: "fixture-start", deviceId: "fixture-browser",
      capabilities: {durable_runs: true},
    });
    try {
      await client.connect();
      await client.start();
      await client.authenticateRun(token);
      client.socket.send(JSON.stringify({protocol: "avip/1", ...request}));
      return await client.nextFrame();
    } catch (error) {
      return {error: error.message};
    } finally {
      client.close();
    }
  }, {avip, token, request});
}

async function agents(page) {
  await page.locator('.navigation a[href="#agents"]').click();
  await page.locator("#runs").waitFor();
}

test("the local workspace keeps stored results within the original pairing", {timeout: 45000}, async t => {
  const directory = fs.mkdtempSync(path.join(os.tmpdir(), "avi-pairing-browser-"));
  const cleanup = [];
  t.after(async () => {
    for (const stop of cleanup.reverse()) await stop();
    fs.rmSync(directory, {recursive: true, force: true});
  });
  const stop = await startGateway(directory, 120, cleanup);
  const browser = await chromium.launch({channel: "chrome", args: [
    "--disable-background-networking", "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
  ]});
  cleanup.push(() => browser.close());
  const context = await browser.newContext({serviceWorkers: "block"});
  context.setDefaultTimeout(10000);
  await context.route("**/*", route => new URL(route.request().url()).origin === origin
    ? route.continue() : route.abort());
  const a = await context.newPage();
  const tokenA = await pair(a, directory);
  const run = await operate(a, tokenA, {
    type: "agent.run.submit", request_id: "fixture-read-only", kind: "read_only",
    arguments: {query: "device.status"},
  });
  assert.equal(run.state, "completed");
  assert.equal(run.dispatch, "accepted");
  const resultRequest = {type: "agent.run.result", run_id: run.run_id};

  await agents(a);
  await a.click("#run-recent");
  await a.selectOption("#run-list", run.run_id);
  await a.click("#run-result");
  await a.locator("#run-output").filter({hasText: "Simulated device: battery 37%, disconnected."}).waitFor();

  const unpaired = await context.newPage();
  await unpaired.goto(origin + "/voice");
  await unpaired.locator("#gateway-state").filter({hasText: "Gateway online"}).waitFor();
  const newTabIntro = await unpaired.innerText("#session-intro");
  assert.equal(await unpaired.isVisible("#trusted-bar"), false);
  const b = await context.newPage();
  const tokenB = await pair(b, directory);
  assert.notEqual(tokenA, tokenB);
  await agents(b);
  await b.click("#run-recent");
  await b.locator("#run-status").filter({hasText: "No recent runs"}).waitFor();
  assert.equal(await b.isVisible("#recent-field"), false);
  const denials = [];
  for (const button of ["#run-result", "#run-attach"]) {
    await b.fill("#run-id", run.run_id);
    await b.click(button);
    denials.push(await b.locator("#run-status").filter({hasText: "Access denied"}).innerText());
    assert.equal(await b.isVisible("#run-output"), false);
    assert.equal(await b.locator("#grant-field").isHidden(), true);
  }
  assert.equal((await operate(a, tokenA, resultRequest)).result, "Simulated device: battery 37%, disconnected.");

  let pairPosts = 0;
  a.on("request", request => { if (request.url() === origin + "/voice/pair") pairPosts++; });
  await a.reload();
  await a.locator("#gateway-state").filter({hasText: "Gateway online"}).waitFor();
  assert.equal(await a.isVisible("#trusted-bar"), false);
  assert.equal(await a.isVisible("#run-output"), false);
  assert.equal(pairPosts, 0);
  const reloadIntro = await a.innerText("#session-intro");
  assert.deepEqual((await context.storageState()).origins, []);
  assert.deepEqual(await a.evaluate(() => Object.keys(sessionStorage)), []);

  await stop();
  await startGateway(directory, 5, cleanup);
  await b.click("#run-recent");
  await b.locator("#run-status").filter({hasText: "Access denied"}).waitFor();
  assert.equal(await b.isVisible("#grant-field"), true);
  const restartIntro = await b.innerText("#session-intro");
  const c = await context.newPage();
  const tokenC = await pair(c, directory);
  assert.deepEqual(await operate(c, tokenC, resultRequest), {error: "access_denied"});
  await c.locator("#session-intro").filter({hasText: "Pairing expired"}).waitFor();
  const expiryIntro = await c.innerText("#session-intro");
  assert.equal(await c.isVisible("#trusted-bar"), false);
  assert.equal(await c.innerText("#route-tasks"), "Off");
  assert.deepEqual(await operate(c, tokenC, resultRequest), {error: "invalid_run_authentication"});

  assert.equal(fs.readFileSync(path.join(directory, "submissions"), "utf8"), run.run_id + "\n");
  for (const text of [newTabIntro, reloadIntro, restartIntro, expiryIntro]) {
    assert.match(text, /desktop launcher.*new tasks/i);
    assert.match(text, /each pairing has its own task history/i);
  }
  for (const denial of denials) {
    assert.match(denial, /original tab if it is still paired/i);
    assert.match(denial, /check the earlier task before submitting it again/i);
  }
});
