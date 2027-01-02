// Read the two inputs of the shipped capture processor on the same render clock.
exports.install = async page => {
  await page.addInitScript(() => {
    // Worklet module requests bypass Playwright page routing in installed Chrome.
    const add = Worklet.prototype.addModule;
    Worklet.prototype.addModule = async function(url, options) {
      if (url !== "/voice/capture-worklet.js") return add.call(this, url, options);
      const response = await fetch(url);
      const source = await response.text() + `
        const capture = AvipCaptureProcessor.prototype.process;
        AvipCaptureProcessor.prototype.process = function(inputs, ...args) {
          this.port.postMessage({frame: currentFrame, size: args[0][0][0].length,
            mic: inputs[0]?.[0], mix: inputs[1]?.[0]});
          return capture.call(this, inputs, ...args);
        };`;
      const blob = URL.createObjectURL(new Blob([source], {type: "text/javascript"}));
      try { await add.call(this, blob, options); }
      finally { URL.revokeObjectURL(blob); }
    };
    window.probe = {rows: [], cuts: []};
    let clock;
    window.WebSocket = class extends WebSocket {
      constructor(...args) {
        super(...args);
        this.addEventListener("message", ({data}) => {
          if (typeof data !== "string") return;
          const msg = JSON.parse(data);
          if (msg.type === "response.interrupted" && msg.protocol === "avip/1")
            probe.cuts.push({generation: msg.generation, at: clock.currentTime});
        });
      }
    };
    window.AudioWorkletNode = class extends AudioWorkletNode {
      constructor(ctx, name, options) {
        super(ctx, name, options);
        if (name !== "avip-capture") return;
        clock = ctx;
        const rate = ctx.sampleRate;
        const mic = [], mix = [];
        function amplitude(samples, hz) {
          let x = 0, y = 0;
          for (let i = 0; i < samples.length; i++) {
            const angle = 2 * Math.PI * hz * i / rate;
            x += samples[i] * Math.sin(angle);
            y += samples[i] * Math.cos(angle);
          }
          return 2 * Math.hypot(x, y) / samples.length;
        }
        let end;
        this.port.addEventListener("message", ({data}) => {
          if (data.frame === undefined) return;
          if (end !== undefined && end !== data.frame) throw Error("render gap");
          end = data.frame + data.size;
          for (let i = 0; i < data.size; i++) {
            mic.push(data.mic?.[i] ?? 0);
            mix.push(data.mix?.[i] ?? 0);
            if (mix.length === rate / 50) {
              probe.rows.push({at: (data.frame + i + 1) / rate,
                input: amplitude(mic, 500), old: amplitude(mix, 1000),
                next: amplitude(mix, 2000), wrong: amplitude(mix, 3000),
                peak: Math.max(...mix.map(Math.abs))});
              mic.length = mix.length = 0;
            }
          }
        });
      }
    };
  });
};

exports.observe = async page => {
  const assert = require("node:assert/strict");
  const wait = fn => page.waitForFunction(fn, null, {polling: 10});
  await wait(() => probe.rows.length >= 3 &&
    probe.rows.slice(-3).every(r => r.input > .005 && r.old > .06));
  console.log("overlap", JSON.stringify(await page.evaluate(() => probe.rows.at(-1))));
  await wait(() => probe.rows.at(-1).at > probe.cuts[0]?.at + .12);
  const cut = await page.evaluate(() => probe.cuts[0]);
  assert.equal(cut.generation, 0);
  const before = await page.evaluate(() => probe.rows);
  assert(before.some(r => r.old > .06 && r.input > .005 &&
    r.at <= cut.at && r.at > cut.at - .04), "no overlap at interruption");
  assert(before.filter(r => r.at >= cut.at + .06).every(r => r.peak < .001));
  console.log("quiet", cut.at);
  await wait(() => probe.rows.at(-1).at > probe.cuts[0].at + .52);
  console.log("guard");
  await wait(() => probe.rows.some(r => (r.next > .06 || r.wrong > .06)
    && probe.rows.at(-1).at > r.at + .9));
  const {rows, cuts} = await page.evaluate(() => probe);
  assert.equal(cuts.length, 1);
  const tail = rows.filter(r => r.at >= cut.at + .06);
  assert(tail.every(r => r.old < .01), "old marker resumed");
  assert(tail.filter(r => r.at <= cut.at + .52).every(r => r.peak < .001), "not quiet");
  assert(tail.slice(-10).every(r => r.peak < .001), "missing quiet tail");
  const count = key => tail.filter(r => r[key] > .06).length;
  const next = count("next"), wrong = count("wrong");
  assert(next >= 8 && !wrong || wrong >= 8 && !next);
  console.log(next ? "next" : "wrong", {next, wrong, end: tail.at(-1).at});
};
