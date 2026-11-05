# Local Models

Three models are configured, and each pc serves one of them, so a model has its pc's whole GPU, and its
context is as long as the GPU holds. All are Apache 2.0, in 4-bit GGUF builds, served by the
[portable llama.cpp build](llama.md) on ceph.

| Name | Model | Build | Pcs | Role in the swarm |
|---|---|---|---|---|
| `qwen-27b` | Qwen3.8-27B | Unsloth UD-Q4_K_XL, 17.9 GB | pc12, pc13, pc14, pc16 | workers |
| `nanbeige-33b` | Nanbeige4.3-33B | bartowski IQ4_XS, 18.6 GB | pc17, pc18 | reviewers, Inspector, staff |
| `qwen-9b` | Qwen3.5-9B | Unsloth IQ4_XS, 5.2 GB | pc10, pc11 | scribe, quick tasks |

pc10 and pc11 have an RTX 2060 SUPER with 8 GB; on pc11 the desktop takes about 1.2 GB of it.

Nanbeige4.3-33B replaced Gemma 4 31B, which did poorly as an agent. Its IQ4_XS build is made with an
importance matrix, close to Q4_K_M in quality and 2 GB smaller, which leaves more room for its context. Its
model card's settings for agents are in its entry: temperature 1.0 and top-p 0.95, its thinking kept across
turns (`preserve_thinking`) and XML tool calls (`tool_call_format: xml`).

## Measured

Measured on the GPUs of the pcs, RTX 4090s unless noted, with 400-token answers.

| Model | Context of an agent | GPU memory | Speed |
|---|---|---|---|
| `qwen-27b` | 160k | 23.8 GB | 46 tok/s, 32 at 140k of context |
| `nanbeige-33b` | 54k | 23.9 GB | 28 tok/s at 48k of context |
| `qwen-9b` (2060) | 88k | 6.5 GB | 66 tok/s |

- Each context is the longest a clean GPU holds with room to load. A GPU with less free, such as pc13 next to
  another user's small job or pc11 with its desktop, gets one of the model's `fallbacks` instead: qwen-27b
  128k or 96k, nanbeige-33b 48k or 40k, qwen-9b 64k. A server starts with the largest context the free memory
  holds, and tries the next when it runs out of memory while loading; agents read the context from their
  server. Qwen3.8-27B at 160k read a 140k-token prompt in 79 s, its memory unchanged, and recalled a fact from
  its first line; Nanbeige4.3-33B did the same with 48k in 27 s.
- Every server has one slot (`--parallel 1`), so an agent gets the server's whole context, and a second
  request waits for the first. With several slots a server ran more agents at once (Qwen 144 tok/s in all
  with 4 slots of 32k), but each had too little context for real work.
- Every server keeps up to 16 GiB of prompt caches in RAM (`--cache-ram 16384`): when an agent's turn
  comes after another agent's on the one slot, its transcript comes back from RAM instead of being read again.
  With the default, 8 GiB, a swarm with more agents than slots read a third of its prompts again.
- Every chat model returns parsed tool calls and its reasoning.
- Loading a model takes 6 to 40 s when the pc has the file in its page cache, and 3 to more than 5
  minutes when it reads it cold from ceph, longer on a busy pc.

## Why long contexts fit

Most layers of the Qwen models do not keep a cache that grows with the context; all of Nanbeige's do.

- **Qwen3.8-27B** has full attention in only 16 of its 64 layers (`full_attention_interval = 4`), with 4
  key-value heads of 256 dimensions. At 8 bits that is about 35 KB per token of context, so 160k tokens
  cost 5.6 GB.
- **Nanbeige4.3-33B** is a plain Llama: all its 52 layers attend to the whole context, with 8 key-value
  heads of 128 dimensions, about 110 KB per token at 8 bits. Next to its 18.6 GB of weights, 54k fit.
- **Qwen3.5-9B** has full attention in 8 of its 32 layers, with 4 key-value heads of 256 dimensions:
  about 17 KB per token at 8 bits, so 88k cost 1.5 GB.

## Adding a model

1. Put the GGUF file on ceph, under the layout of its Hugging Face repository.
2. Add an entry under `models` in `config.yaml`, with a free `port` and the `hosts` that may serve it.
3. Start it once (`f9-swarm server start PC --model NAME`) and read the memory it takes from
   `f9-swarm check`. Set `vram_mib` a little above it.
4. Check that its chat template handles tools: run a small task with `--model NAME -v`.
