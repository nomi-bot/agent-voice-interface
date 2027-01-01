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

async function startGateway(directory, lifetime, cleanup, {manualOnly = false} = {}) {
  const args = ["tests/fixtures/browser-pairing-gateway.py", directory, String(lifetime)];
  if (manualOnly) args.push("--manual-only");
  const gateway = spawn(python, args, {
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

async function assertUnpaired(page, reason) {
  assert.equal(new URL(page.url()).hash, "#agents");
  const view = page.locator("#agents");
  await view.waitFor({state: "visible"});
  const guidance = view.locator("#agent-tasks-description").filter({hasText: reason});
  await guidance.waitFor({state: "visible"});
  const text = await guidance.innerText();
  assert.match(text, /desktop launcher.*paired voice tasks/i);
  assert.match(text, /each pairing has its own task history/i);
  assert.match(text, /separate local grant.*only the runs it authorizes/i);
  assert.match(text, /original tab if it is still paired/i);
  assert.doesNotMatch(text, /task (?:failed|was lost|was rerun)/i);
  await view.locator("#agent-tasks-state").filter({hasText: /^Unpaired$/}).waitFor({state: "visible"});
  assert.equal(await page.isVisible("#session-intro"), false);
  assert.equal(await view.locator("#grant-field").isVisible(), true);
  assert.equal(await view.locator("#run-output").isVisible(), false);
}

async function readWithLocalGrant(page, directory, runId) {
  const grant = fs.readFileSync(path.join(directory, "client.grant"), "utf8").trim();
  await page.fill("#run-id", runId);
  await page.fill("#run-grant", grant);
  await page.click("#run-result");
}

async function checkWorkspace(t, viewport) {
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
  const context = await browser.newContext({serviceWorkers: "block", viewport});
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
  await unpaired.goto(origin + "/voice#agents");
  await assertUnpaired(unpaired, "This tab is unpaired.");
  const localGrant = fs.readFileSync(path.join(directory, "client.grant"), "utf8").trim();
  const localRun = await operate(unpaired, localGrant, {
    type: "agent.run.submit", request_id: "fixture-local-read-only", kind: "read_only",
    arguments: {query: "device.status"},
  });
  assert.equal(localRun.state, "completed");
  await readWithLocalGrant(unpaired, directory, localRun.run_id);
  await unpaired.locator("#run-output").filter({hasText: "Simulated device: battery 37%, disconnected."}).waitFor();
  await unpaired.locator("#agent-tasks-state").filter({hasText: /^Unpaired$/}).waitFor();
  assert.equal(await unpaired.isVisible("#grant-field"), true);
  assert.equal(await unpaired.isVisible("#evidence-panel"), false);
  assert.equal(await unpaired.inputValue("#run-grant"), "");
  await readWithLocalGrant(unpaired, directory, run.run_id);
  await unpaired.locator("#run-status").filter({hasText: "Access denied"}).waitFor();
  assert.equal(await unpaired.isVisible("#run-output"), false);
  await a.locator("#agent-tasks-state").filter({hasText: /^Paired$/}).waitFor({state: "visible"});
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
    const denial = b.locator("#run-status").filter({hasText: "Access denied"});
    await denial.waitFor({state: "visible"});
    denials.push(await denial.innerText());
    assert.equal(await b.isVisible("#run-output"), false);
    assert.equal(await b.locator("#grant-field").isHidden(), true);
  }
  assert.equal((await operate(a, tokenA, resultRequest)).result, "Simulated device: battery 37%, disconnected.");

  let pairPosts = 0;
  a.on("request", request => { if (request.url() === origin + "/voice/pair") pairPosts++; });
  await a.reload();
  await assertUnpaired(a, "Pairing does not carry over to a reload or new tab.");
  assert.equal(pairPosts, 0);
  assert.deepEqual((await context.storageState()).origins, []);
  assert.deepEqual(await a.evaluate(() => Object.keys(sessionStorage)), []);

  await stop();
  const stopAfterExpiry = await startGateway(directory, 5, cleanup);
  await b.click("#run-recent");
  await b.locator("#run-status").filter({hasText: "Access denied"}).waitFor();
  await assertUnpaired(b, "Pairing lost.");
  const c = await context.newPage();
  const tokenC = await pair(c, directory);
  assert.deepEqual(await operate(c, tokenC, resultRequest), {error: "access_denied"});
  await agents(c);
  await c.fill("#run-id", run.run_id);
  await assertUnpaired(c, "Pairing expired.");
  assert.equal(await c.inputValue("#run-id"), "");
  assert.equal(await c.isVisible("#evidence-panel"), false);
  assert.deepEqual(await operate(c, tokenC, resultRequest), {error: "invalid_run_authentication"});

  await stopAfterExpiry();
  await startGateway(directory, 120, cleanup, {manualOnly: true});
  const manualOnly = await context.newPage();
  await manualOnly.goto(origin + "/voice#agents");
  await manualOnly.locator("#agent-tasks-state").filter({hasText: /^Grant required$/}).waitFor();
  const manualHelp = manualOnly.locator("#agent-tasks-description");
  await manualHelp.filter({hasText: "Use a local grant to look up the runs it authorizes."}).waitFor();
  await readWithLocalGrant(manualOnly, directory, localRun.run_id);
  await manualOnly.locator("#run-output").filter({hasText: "Simulated device: battery 37%, disconnected."}).waitFor();
  assert.equal(await manualOnly.isVisible("#evidence-panel"), false);

  assert.equal(fs.readFileSync(path.join(directory, "submissions"), "utf8"),
    `${run.run_id}\n${localRun.run_id}\n`);
  for (const denial of denials) {
    assert.match(denial, /original tab if it is still paired/i);
    assert.match(denial, /check the earlier task before submitting it again/i);
  }
}

for (const viewport of [{width: 390, height: 844}, {width: 1366, height: 768}]) {
  test(`Agents pairing isolation at ${viewport.width}x${viewport.height}`, {timeout: 45000},
    t => checkWorkspace(t, viewport));
}
