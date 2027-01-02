// Read the two inputs of the shipped capture processor on the same render clock.
exports.install = async page => {
  await page.addInitScript(disjoint => {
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
    window.probe = {rows: [], cuts: [], stopped: []};
    // Corroborate the render transition with actual cancellation of unplayed
    // marker PCM. Never count starts or stops as rendered samples.
    const proto = AudioBufferSourceNode.prototype;
    const {start, stop} = proto;
    const starts = new WeakMap();
    proto.start = function(when, ...args) {
      start.call(this, when, ...args);
      starts.set(this, when);
    };
    proto.stop = function(...args) {
      const at = this.context.currentTime;
      stop.apply(this, args);
      const from = starts.get(this);
      if (!args.length && from >= at && this.buffer &&
          amplitude(this.buffer.getChannelData(0), 1000, this.buffer.sampleRate) > .1)
        probe.stopped.push({at, from, to: from + this.buffer.duration});
    };
    function amplitude(samples, hz, rate) {
      let x = 0, y = 0;
      for (let i = 0; i < samples.length; i++) {
        const angle = 2 * Math.PI * hz * i / rate;
        x += samples[i] * Math.sin(angle);
        y += samples[i] * Math.cos(angle);
      }
      return 2 * Math.hypot(x, y) / samples.length;
    }
    probe.frequency = r => r.input > .005 && r.old > .06;
    probe.overlap = r => probe.frequency(r) && r.joint >= .5;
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
        let end;
        this.port.addEventListener("message", ({data}) => {
          if (data.frame === undefined) return;
          if (end !== undefined && end !== data.frame) throw Error("render gap");
          end = data.frame + data.size;
          for (let i = 0; i < data.size; i++) {
            mic.push(data.mic?.[i] ?? 0);
            mix.push(data.mix?.[i] ?? 0);
            if (mix.length === rate / 50) {
              // Negative control only. Mask copies, never the capture graph.
              if (disjoint) {
                mic.fill(0, mic.length / 2);
                mix.fill(0, 0, mix.length / 2);
              }
              const active = mic.filter((v, j) => Math.abs(v) > .005 && Math.abs(mix[j]) > .01);
              probe.rows.push({at: (data.frame + i + 1) / rate,
                joint: active.length / mic.length, input: amplitude(mic, 500, rate), old: amplitude(mix, 1000, rate),
                next: amplitude(mix, 2000, rate), wrong: amplitude(mix, 3000, rate),
                peak: Math.max(...mix.map(Math.abs))});
              mic.length = mix.length = 0;
            }
          }
        });
      }
    };
  }, process.argv[4] === "disjoint");
};

exports.observe = async page => {
  const assert = require("node:assert/strict");
  const wait = fn => page.waitForFunction(fn, null, {polling: 10});
  const scenario = process.argv[4];
  if (scenario === "disjoint") {
    await wait(() => probe.rows.length >= 3 && probe.rows.slice(-3).every(probe.frequency));
    const rejected = await page.evaluate(() => probe.rows.filter(probe.frequency)
      .every(r => !probe.overlap(r) && r.joint === 0));
    assert(rejected);
    console.log("disjoint", JSON.stringify(await page.evaluate(() => probe.rows.at(-1))));
    return;
  }
  if (scenario === "short") {
    await wait(() => probe.rows.some(probe.overlap) &&
      probe.rows.at(-1).at >= probe.rows.find(probe.overlap).at + .039);
  } else {
    await wait(() => probe.rows.length >= 3 && probe.rows.slice(-3).every(probe.overlap));
  }
  console.log("overlap", JSON.stringify(await page.evaluate(() => probe.rows.find(probe.overlap))));
  if (scenario === "late") {
    await wait(() => probe.rows.filter(probe.overlap).length > 40 &&
      probe.rows.slice(-6).every(r => r.peak < .001));
    console.log("ended");
  }
  await wait(() => probe.rows.at(-1).at > probe.cuts[0]?.at + .12);
  const {cut, recent, stopped, before} = await page.evaluate(() => {
    const cut = probe.cuts[0];
    const recent = probe.rows.some(r => probe.overlap(r) &&
      r.at <= cut.at && r.at > cut.at - .04);
    const stopped = probe.stopped.filter(s => s.at >= cut.at && s.at <= cut.at + .04 &&
      s.from >= cut.at + .04).reduce((sum, s) => sum + s.to - s.from, 0);
    return {cut, recent, stopped, before: probe.rows};
  });
  assert.equal(cut.generation, 0);
  if (scenario === "short") assert.equal(stopped, 0);
  if (scenario === "late") assert(!recent);
  if (!recent || stopped < .06 - 1e-6) {
    console.log("insufficient", {recent, stopped});
    return;
  }
  assert(before.filter(r => r.at >= cut.at + .06).every(r => r.peak < .001));
  console.log("quiet", cut.at, {stopped});
  await wait(() => probe.rows.at(-1).at > probe.cuts[0].at + .52);
  console.log("guard");
  await wait(() => probe.rows.some(r => (r.next > .06 || r.wrong > .06)
    && probe.rows.at(-1).at > r.at + .9));
  const {rows, cuts} = await page.evaluate(() => ({rows: probe.rows, cuts: probe.cuts}));
  assert.equal(cuts.length, 1);
  const tail = rows.filter(r => r.at >= cut.at + .06);
  if (tail.some(r => r.old >= .01)) {
    console.log("stale");
    return;
  }
  assert(tail.filter(r => r.at <= cut.at + .52).every(r => r.peak < .001), "not quiet");
  assert(tail.slice(-10).every(r => r.peak < .001), "missing quiet tail");
  const count = key => tail.filter(r => r[key] > .06).length;
  const next = count("next"), wrong = count("wrong");
  assert(next >= 8 && !wrong || wrong >= 8 && !next);
  console.log(next ? "next" : "wrong", {next, wrong, end: tail.at(-1).at});
};
