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
  const id = (await lines.next()).value;
  const output = page.locator("#run-output");
  async function read() {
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
    assert.equal(result, done ? "Amber" : null);
    if (done) assert.equal(retained, true);
    assert.equal(await output.locator("h3").innerText(), done ? "Completed" : "Accepted");
    assert.equal(await output.locator("p").innerText(),
      done ? "Amber" : "Running. Read the result again later.");
    return done;
  }

  async function pending() {
    await page.click("#run-recent");
    await page.locator("#run-list").waitFor();
    assert.deepEqual(await page.locator("#run-list option").allTextContents(),
      ["Choose a run", "Running · " + id]);
    await page.selectOption("#run-list", id);
    assert.equal(await read(), false);
    await page.locator("#run-status").filter({hasText: "Run status loaded."}).waitFor();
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
  for (let attempt = 0; attempt < 30; ++attempt) {
    if (await read()) break;
    await new Promise(resolve => setTimeout(resolve, 150));
  }
  assert.equal(await page.inputValue("#run-id"), id);
  assert.equal(await output.locator("h3").innerText(), "Completed");
  assert.equal(await output.locator("p").innerText(), "Amber");
  await page.click("#run-recent");
  await page.locator("#run-recent:enabled").waitFor();
  assert.deepEqual(await page.locator("#run-list option").allTextContents(),
    ["Choose a run", "Completed · " + id]);
  console.log("recovered");

  const other = await page.context().newPage();
  await pair(other);
  await agents(other);
  await other.click("#run-recent");
  await other.getByText("No recent runs for this grant.", {exact: true}).waitFor();
  await other.fill("#run-id", id);
  await other.click("#run-result");
  await other.locator("#run-status").filter({hasText: "Access denied for this pairing"}).waitFor();
  assert.equal(await other.isVisible("#run-output"), false);
  assert.equal(await other.evaluate(() => window.results.length), 0);
  console.log("denied");
};
