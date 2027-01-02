// Private driver for browser_capture.py. Playwright launch uses a temporary profile.
const {chromium} = require("playwright");
const fs = require("node:fs");
const path = require("node:path");
const assert = require("node:assert/strict");
const origin = "http://127.0.0.1:8000";

async function run() {
  const file = fs.realpathSync(process.argv[2]);
  assert(path.isAbsolute(file) && !file.includes("%") && fs.statSync(file).size > 44);
  const browser = await chromium.launch({
    channel: "chrome", headless: true,
    args: ["--mute-audio", "--no-proxy-server", "--disable-background-networking",
      "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
      "--use-fake-device-for-media-stream", "--use-file-for-fake-audio-capture=" + file + "%noloop"],
  });
  try {
    const context = await browser.newContext({serviceWorkers: "block"});
    await context.grantPermissions(["microphone"], {origin});
    await context.route("**/*", route =>
      new URL(route.request().url()).origin === origin ? route.continue() : route.abort());
    let voice;
    await context.routeWebSocket(/.*/, socket => {
      if (socket.url() === "ws://127.0.0.1:8000/ws/avip") {
        const server = socket.connectToServer();
        voice ??= {socket, server};
      }
      else socket.close();
    });
    const page = await context.newPage();
    page.setDefaultTimeout(5000);
    const errors = [];
    page.on("pageerror", error => errors.push(error.message));
    await page.addInitScript(() => {
      // Fail closed if capture falls back to ScriptProcessor.
      AudioContext.prototype.createScriptProcessor = undefined;
      window.blocks = 0;
      window.AudioWorkletNode = class extends AudioWorkletNode {
        constructor(ctx, name, options) {
          super(ctx, name, options);
          if (name === "avip-capture") this.port.addEventListener("message", event => {
            if (event.data instanceof Float32Array) window.blocks++;
          });
        }
      };
    });
    if (process.argv[3] === "reconnect") {
      await require("./browser-reconnect.cjs")(page, origin, () => voice);
      assert.deepEqual(errors, []);
      return;
    }
    const duplex = process.argv[3] === "duplex";
    if (duplex) await require("./browser-duplex.cjs").install(page);
    await page.goto(origin + "/voice");
    await page.waitForSelector("#start:enabled");
    await page.evaluate(token => {
      document.querySelector("#run-grant").value = token;
      document.querySelector("#voice-tasks").checked = true;
    }, fs.readFileSync(path.join(path.dirname(file), "client.grant"), "utf8").trim());
    await page.click("#start");
    await page.waitForFunction(() => window.blocks > 5);
    if (duplex) await require("./browser-duplex.cjs").observe(page);
    for await (const chunk of process.stdin) break;
    await page.click("#end");
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
}
run().catch(error => { console.error(error); process.exitCode = 1; });
