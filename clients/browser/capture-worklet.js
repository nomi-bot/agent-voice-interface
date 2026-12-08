// AudioWorklet capture for the browser voice page.
// AVIP framing stays on the main thread. Live sessions can also pass the
// actual speaker mix into input 1 on the same audio clock as the microphone.

const MAX_ECHO_DELAY_SECONDS = 0.32;
const MIN_REFERENCE_POWER = 0.000001;
const MIN_COHERENCE_SQUARED = 0.75 ** 2;

class PlaybackEchoFilter {
  constructor(rate) {
    this.microphone = new Float32Array(Math.round(rate / 50));
    this.maxDelay = Math.round(MAX_ECHO_DELAY_SECONDS * rate);
    this.stride = Math.max(1, Math.floor(rate / 4000));
    const capacity = 2 ** Math.ceil(Math.log2(this.maxDelay + this.microphone.length));
    this.reference = new Float32Array(capacity);
    this.mask = capacity - 1;
    this.position = 0;
    this.offset = 0;
    this.lastPlayback = -capacity;
  }

  capture(microphone, playback, emit) {
    for (let i = 0; i < microphone.length; i += 1) {
      const sample = playback?.[i] ?? 0;
      this.reference[this.position & this.mask] = sample;
      if (sample !== 0) this.lastPlayback = this.position;
      this.position += 1;
      this.microphone[this.offset] = microphone[i];
      this.offset += 1;
      if (this.offset === this.microphone.length) {
        this.subtractEcho();
        emit(this.microphone);
        this.offset = 0;
      }
    }
  }

  match(start, minDelay, maxDelay, step) {
    let microphoneEnergy = 0;
    for (let i = 0; i < this.microphone.length; i += step) {
      microphoneEnergy += this.microphone[i] ** 2;
    }
    if (microphoneEnergy === 0) return null;
    const minEnergy = MIN_REFERENCE_POWER * this.microphone.length / step;
    let best = null;
    let bestCoherence = 0;
    for (let delay = minDelay; delay <= maxDelay; delay += step) {
      let referenceEnergy = 0;
      let dot = 0;
      const first = start - delay;
      for (let i = 0; i < this.microphone.length; i += step) {
        const reference = this.reference[(first + i) & this.mask];
        referenceEnergy += reference * reference;
        dot += this.microphone[i] * reference;
      }
      if (referenceEnergy < minEnergy) continue;
      const coherence = dot * dot / (microphoneEnergy * referenceEnergy);
      if (coherence > bestCoherence) {
        bestCoherence = coherence;
        best = {delay, coherence, gain: dot / referenceEnergy};
      }
    }
    return best;
  }

  subtractEcho() {
    const start = this.position - this.microphone.length;
    if (start - this.lastPlayback > this.maxDelay) return;
    // Search at about 4 kHz, then align the strongest match at full resolution.
    const coarse = this.match(start, 0, this.maxDelay, this.stride);
    if (!coarse) return;
    const best = this.match(start, Math.max(0, coarse.delay - this.stride),
      Math.min(this.maxDelay, coarse.delay + this.stride), 1);
    if (!best || best.coherence < MIN_COHERENCE_SQUARED || Math.abs(best.gain) > 2) return;
    // Remove only the component explained by playback. Independent speech stays.
    const first = start - best.delay;
    for (let i = 0; i < this.microphone.length; i += 1) {
      this.microphone[i] -= best.gain * this.reference[(first + i) & this.mask];
    }
  }
}

class AvipCaptureProcessor extends AudioWorkletProcessor {
  constructor({processorOptions} = {}) {
    super();
    this.echo = processorOptions?.playbackReference ? new PlaybackEchoFilter(sampleRate) : null;
    this.emit = (samples) => this.port.postMessage(samples);
  }

  process(inputs) {
    const channel = inputs[0]?.[0];
    if (channel && channel.length) {
      if (this.echo) this.echo.capture(channel, inputs[1]?.[0], this.emit);
      else this.emit(new Float32Array(channel));
    }
    return true;
  }
}

registerProcessor("avip-capture", AvipCaptureProcessor);
