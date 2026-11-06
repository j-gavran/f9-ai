# Local Models

Two models are configured, and each pc serves one of them, so a model has its pc's whole GPU, and its
context is as long as the GPU holds. All are Apache 2.0, in 4-bit GGUF builds, served by the
[portable llama.cpp build](llama.md) on ceph.

| Name | Model | Build | Pcs | Role in the swarm |
|---|---|---|---|---|
| `qwen-27b` | Qwen3.8-27B | Unsloth UD-Q4_K_XL, 17.9 GB | pc12, pc13, pc14, pc16, pc17, pc18 | workers, reviewers, staff |
| `qwen-9b` | Qwen3.5-9B | Unsloth IQ4_XS, 5.2 GB | pc10, pc11 | scribe, quick tasks |

pc10 and pc11 have an RTX 2060 SUPER with 8 GB; on pc11 the desktop takes about 1.2 GB of it.

pc17 and pc18 served Nanbeige4.3-33B, and Gemma 4 31B before it; both did worse as agents than Qwen3.8-27B,
which now serves on all six 24 GB pcs. A review goes to another agent than the author, of the same model too.

## Measured

Measured on the GPUs of the pcs, RTX 4090s unless noted, with 400-token answers.

| Model | Context of an agent | GPU memory | Speed |
|---|---|---|---|
| `qwen-27b` | 160k, shared by two slots | 24.0 GB | 46 tok/s alone, 42 each and 82 in all with two at once; 32 at 140k of context |
| `qwen-9b` (2060) | 88k, shared by two slots | 6.6 GB | 65 tok/s alone, 54 each and 104 in all with two at once |

- Each context is the longest a clean GPU holds with room to load. A GPU with less free, such as pc13 next to
  another user's small job or pc11 with its desktop, gets one of the model's `fallbacks` instead: qwen-27b
  128k or 96k, qwen-9b 64k. A server starts with the largest context the free memory
  holds, and tries the next when it runs out of memory while loading; agents read the context from their
  server. Qwen3.8-27B at 160k read a 140k-token prompt in 79 s, its memory unchanged, and recalled a fact from
  its first line.
- **Two slots.** The servers of both models have two slots, each with half of the context (`--parallel 2`):
  80k on qwen-27b, 44k on qwen-9b. On qwen-27b, two agents generate at once at 42 tok/s each, 82 in all,
  against 46 for one alone, and each slot keeps its own agent's transcript cached, so two agents taking
  turns read nothing again. A prompt is read at about 2,200 tokens a second, one or two at once.
  The slots used to share one pool (`--kv-unified`), so that one agent could use all of it while the other's
  context was small. But when two long agents did not fit together, llama.cpp failed every request in progress
  with "Context size has been exceeded" and dropped both caches: in one swarm, 13 tasks lost their agent that
  way. With fixed slots an agent hands its work off at 85% of its own slot instead; in the swarms so far, 7% of
  the tasks of qwen-27b grew past 80k.
- Every server keeps up to 16 GiB of prompt caches in RAM (`--cache-ram 16384`): when an agent's turn
  comes after another agent's, and its slot served the other one, its transcript comes back from RAM instead
  of being read again. With one slot and the default, 8 GiB, a swarm with more agents than slots read a third
  of its prompts again.
- Every chat model returns parsed tool calls and its reasoning.
- Loading a model takes 6 to 40 s when the pc has the file in its page cache, and 3 to more than 5
  minutes when it reads it cold from ceph, longer on a busy pc.

## Why long contexts fit

Most layers of the Qwen models do not keep a cache that grows with the context.

- **Qwen3.8-27B** has full attention in only 16 of its 64 layers (`full_attention_interval = 4`), with 4
  key-value heads of 256 dimensions. At 8 bits that is about 35 KB per token of context, so 160k tokens
  cost 5.6 GB.
- **Qwen3.5-9B** has full attention in 8 of its 32 layers, with 4 key-value heads of 256 dimensions:
  about 17 KB per token at 8 bits, so 88k cost 1.5 GB.

## Adding a model

1. Put the GGUF file on ceph, under the layout of its Hugging Face repository.
2. Add an entry under `models` in `config.yaml`, with a free `port` and the `hosts` that may serve it.
3. Start it once (`f9-swarm server start PC --model NAME`) and read the memory it takes from
   `f9-swarm check`. Set `vram_mib` a little above it.
4. Check that its chat template handles tools: run a small task with `--model NAME -v`.
