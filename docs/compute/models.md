# Local Models

Five models are configured, each on its own pcs. All are Apache 2.0, in 4-bit GGUF builds, served by the
[portable llama.cpp build](llama.md) on ceph.

| Name | Model | Build | Pcs | Role in the swarm |
|---|---|---|---|---|
| `qwen-27b` | Qwen3.8-27B | Unsloth UD-Q4_K_XL, 17.9 GB | pc12, pc13, pc14, pc16 | workers |
| `gemma-31b` | Gemma 4 31B | Unsloth QAT UD-Q4_K_XL, 17.3 GB | pc17 | reviewers, Inspector |
| `gemma-26b` | Gemma 4 26B-A4B | Google QAT Q4_0, 14.4 GB | pc18 | scribe, staff, fast tasks |
| `qwen-9b` | Qwen3.5-9B | Unsloth IQ4_XS, 5.2 GB | pc10, pc11 | a second family on the small cards |
| `gemma-e4b` | Gemma 4 E4B | Google QAT Q4_0, 5.2 GB | pc11, pc10 | quick, routine tasks |

pc10 and pc11 have an RTX 2060 SUPER with 8 GB, enough for one small model at a time. Qwen3.5-9B is the
stronger; it takes 6.0 GB, which still fits pc11 next to the desktop's 1.1 GB. With Gemma 4 E4B, the small
cards serve two families, so local agents there can review each other's work.

The Gemma builds are quantization-aware trained (QAT), so they are made for 4-bit use, and they are
smaller than the plain Q4_K_M builds.

## Measured

Measured on the GPUs of the pcs, RTX 4090s unless noted, with 400-token answers.

| Model | Context of an agent | GPU memory | Speed |
|---|---|---|---|
| `qwen-27b` | 128k | 22.5 GB | 46 tok/s |
| `gemma-31b` | 64k | 22.1 GB | 41 tok/s |
| `gemma-26b` | 256k | 19.0 GB | 179 tok/s |
| `qwen-9b` (2060) | 64k | 6.0 GB | 66 tok/s |
| `gemma-e4b` (2060) | 128k | 4.5 GB | 78 tok/s |

- Every server has one slot (`--parallel 1`), so an agent gets the server's whole context, and a second
  request waits for the first. With several slots a server ran more agents at once (Qwen 144 tok/s in all
  with 4 slots of 32k), but each had too little context for real work.
- Every chat model returns parsed tool calls and its reasoning.
- Loading a model takes 6 to 40 s when the pc has the file in its page cache, and 3 to more than 5
  minutes when it reads it cold from ceph, longer on a busy pc.

## Why long contexts fit

Most layers of these models do not keep a cache that grows with the context.

- **Qwen3.8-27B** has full attention in only 16 of its 64 layers (`full_attention_interval = 4`), with 4
  key-value heads of 256 dimensions. At 8 bits that is about 35 KB per token of context, so 131k tokens
  cost 4.6 GB.
- **Gemma 4 31B** has global attention in 10 of its 60 layers and a 1024-token sliding window in the
  others: about 44 KB per token, plus a fixed amount per slot.
- **Gemma 4 26B-A4B** has global attention in 5 of its 30 layers: about 11 KB per token, so 256k fit in
  19 GB.
- **Qwen3.5-9B** has full attention in 8 of its 32 layers, with 4 key-value heads of 256 dimensions:
  about 17 KB per token at 8 bits, so 64k cost 1.1 GB.
- **Gemma 4 E4B** keeps its own global cache in 4 of its 42 layers, since its last 18 layers share the
  cache of earlier ones: 128k of context take 4.5 GB in all.

## Adding a model

1. Put the GGUF file on ceph, under the layout of its Hugging Face repository.
2. Add an entry under `models` in `config.yaml`, with a free `port` and the `hosts` that may serve it.
3. Start it once (`f9-swarm server start PC --model NAME`) and read the memory it takes from
   `f9-swarm check`. Set `vram_mib` a little above it.
4. Check that its chat template handles tools: run a small task with `--model NAME -v`.
