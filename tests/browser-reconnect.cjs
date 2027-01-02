const assert = require("node:assert/strict");
const {createInterface} = require("node:readline");

module.exports = async (page, origin, voice) => {
  const lines = createInterface({input: process.stdin})[Symbol.asyncIterator]();
  async function pair(tab) {
    // Observe incoming result frames only. Never record authentication material.
    await tab.addInitScript(() => {
      window.results = [];
      window.WebSocket = class extends WebSocket {
        constructor(...args) {
          super(...args);
          this.addEventListener("message", ({data}) => {
            if (typeof data !== "string") return;
            const reply = JSON.parse(data);
            if (reply.type === "agent.run.result") window.results.push(reply);
          });
        }
      };
    });
    await tab.goto(origin + "/voice#pair=" + (await lines.next()).value);
    await tab.locator("#trusted-bar").waitFor();
  }
  const agents = tab => tab.click('.navigation a[href="#agents"]');
  await pair(page);
  await page.click("#start");
  await page.waitForFunction(() => window.blocks > 5);
  const ids = [(await lines.next()).value, (await lines.next()).value];
  assert.notEqual(...ids);
  const output = page.locator("#run-output");
  async function read(id, expired = false) {
    const count = await page.evaluate(() => window.results.length);
    await page.click("#run-result");
    await page.locator("#run-result:enabled").waitFor();
    await output.waitFor();
    const replies = await page.evaluate(n => window.results.slice(n), count);
    assert.equal(replies.length, 1);
    const {status, result, retained} = replies[0];
    assert.equal(status.run_id, id);
    assert.equal(status.dispatch, "accepted");
    const done = status.state === "completed";
    assert.equal(status.state, done ? "completed" : "running");
    const matching = id === ids[0] && !expired;
    assert.equal(result, done && matching ? "Amber" : null);
    if (done) assert.equal(retained, !expired);
    const [title, detail] = !done ? ["Accepted", "Running. Read the result again later."]
      : expired ? ["Ended · Result unavailable", "There is no retained result for this run."]
      : matching ? ["Completed", "Amber"]
      : ["Ended · No result", "This run ended without a result."];
    await output.locator("h3").waitFor();
    assert.equal(await output.locator("h3").innerText(), title);
    assert.equal(await output.locator("p").innerText(), detail);
    if (done) console.error(id, status.state, retained, result, title);
    return done;
  }

  async function recent(state) {
    await page.click("#run-recent");
    await page.locator("#run-recent:enabled").waitFor();
    await page.locator("#run-list").waitFor();
    assert.deepEqual((await page.locator("#run-list option").allTextContents()).sort(),
      ["Choose a run", ...ids.map(id => state + " · " + id)].sort());
  }

  async function pending() {
    await recent("Running");
    for (const id of ids) {
      await page.selectOption("#run-list", id);
      assert.equal(await read(id), false);
      await page.locator("#run-status").filter({hasText: "Run status loaded."}).waitFor();
    }
  }
  await agents(page);
  await pending();
  await page.click('.navigation a[href="#session"]');
  const {socket, server} = voice();
  await Promise.all([socket.close(), server.close()]);
  await page.getByText("Session disconnected", {exact: true}).first().waitFor();
  await agents(page);
  await pending();
  console.log("reconnected-pending");
  for (const id of ids) {
    await page.selectOption("#run-list", id);
    let done = false;
    for (let attempt = 0; attempt < 30; ++attempt) {
      done = await read(id);
      if (done) break;
      await new Promise(resolve => setTimeout(resolve, 150));
    }
    assert(done);
  }
  await recent("Completed");
  console.log("recovered");

  const other = await page.context().newPage();
  await pair(other);
  await agents(other);
  await other.click("#run-recent");
  await other.getByText("No recent runs for this grant.", {exact: true}).waitFor();
  for (const id of ids) {
    await other.fill("#run-id", id);
    await other.click("#run-result");
    await other.locator("#run-result:enabled").waitFor();
    await other.locator("#run-status").filter({hasText: "Access denied for this pairing"}).waitFor();
    assert.equal(await other.isVisible("#run-output"), false);
  }
  assert.equal(await other.evaluate(() => window.results.length), 0);
  console.log("denied");
  assert.equal((await lines.next()).value, "expired");
  await page.fill("#run-id", ids[0]);
  assert(await read(ids[0], true));
  console.log("unavailable");
};
