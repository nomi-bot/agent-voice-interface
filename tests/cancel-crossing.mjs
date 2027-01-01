import {AvipBrowserClient} from "../clients/browser/avip-client.js";
import {BrowserVoice, SpeakerBuffer} from "../clients/browser/voice.js";

const client = new AvipBrowserClient({
  url: process.argv[2], requestId: "crossing", deviceId: "synthetic",
  capabilities: {audio_input: true, audio_output: true, response_cancel: true, ordered_response_audio: true, response_generation: true},
});
const track = {addEventListener() {}, stop() {}};
let stopped = 0;
// Freeze the synthetic audio clock and retain every scheduled handle for inspection.
const speaker = new SpeakerBuffer({now: () => 0, depth: 16, play: () => ({stop() { stopped++; }})});
const voice = new BrowserVoice({
  media: {
    location: () => new URL("http://127.0.0.1:8000/voice"),
    getUserMedia: async () => ({getTracks: () => [track], getAudioTracks: () => [track]}),
  },
  audio: {begin() {}, open: async () => ({speaker}), close: async () => {}},
});
await voice.start({connect: async () => {
  await client.connect();
  return {client, ready: await client.start()};
}});
async function until(condition) {
  const deadline = Date.now() + 2000;
  while (!condition()) {
    if (Date.now() > deadline) throw new Error("missing gateway event");
    await new Promise(resolve => setTimeout(resolve, 1));
  }
}
await until(() => speaker.played === 1);
voice.cancelResponse();
// Inspect before teardown, after the reader has consumed the flush.
await new Promise(resolve => client.socket.addEventListener("message", ({data}) => {
  if (typeof data !== "string") return;
  const event = JSON.parse(data);
  if (event.type === "response.interrupted" && event.generation === Number(process.argv[3])) setImmediate(resolve);
}));
console.log(JSON.stringify({played: speaker.played, stopped}));
await voice.stop();
