# Local voice with llama.cpp

AVI can use LFM3-Audio-2B through the llama.cpp Realtime WebSocket. The voice model streams PCM and chooses between a spoken response and a structured tool call. AVI detects the end of each user turn and can cancel an active response when it detects new speech. The model generates its next response after the user's turn ends.

## Start the model and AVI

On the inference host, use a llama.cpp build with LFM3 audio support. The Vulkan build `b13006` was exercised with the Q4_K_M weights and F16 audio projector.

```sh
llama-server --hf-repo LiquidAI/LFM3-Audio-2B-GGUF:Q4_K_M \
  --host 127.0.0.1 --port 8899 --gpu-layers 99 --ctx-size 8192 \
  --parallel 1 --jinja --temp 0
```

For manually downloaded files, supply the model with `--model` and the audio projector with `--mmproj`. When AVI runs on another machine, forward the inference port through SSH.

```sh
ssh -N -L 127.0.0.1:18899:127.0.0.1:8899 inference-host
```

Set `AVI_LLAMA_REALTIME_URL=ws://127.0.0.1:18899/v1/realtime` in the AVI server environment. This selects the local provider ahead of Gemini. For a same-host deployment, use port `8899` directly. Open the usual `/voice` page or connect an existing AVIP client. The gateway converts the model's 24 kHz output to AVIP's 16 kHz playback stream.

## Delegate to Hermes

Use the [local Hermes launcher](../../README.md#run-the-local-hermes-gateway) with the same `AVI_LLAMA_REALTIME_URL`. The local voice provider advertises the two delegation tools on connections that negotiate durable runs. The launcher authenticates the client and checks the exact query against the operator's approved queries before forwarding it to Hermes. Ask for the result of the last task in the same voice conversation to retrieve its retained result and hear it spoken. After reconnecting, supply the AVI run ID or use the browser's run lookup.

Live browser sessions on browsers with AudioWorklet support use the speaker signal as a reference to reduce echo before sending microphone audio. The browser still requests its built-in echo cancellation. The LFM3 adapter detects quieter speech with a fixed PCM energy threshold. Microphone gain and room noise still affect turn detection. New speech can interrupt playback after generation finishes. Test the target microphone and speaker before relying on acoustic interruption or latency.

Structured query extraction can vary by utterance and language. Authorization still requires an exact approved query.

AVI queues up to twelve seconds of PCM when the model generates faster than playback. The browser still receives at most 160 ms ahead of the gateway clock. If the queue fills, the browser can report that the reply audio was cut short.

See the [LFM3 GGUF model card](https://huggingface.co/LiquidAI/LFM3-Audio-2B-GGUF) and [llama.cpp Realtime protocol](https://github.com/ggml-org/llama.cpp/blob/b13006/tools/server/README.md#realtime-conversation).
