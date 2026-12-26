# Local Models

The models for the agents are GGUF builds of 1.6 to 4 bits, served by the [portable llama.cpp build](llama.md) on
ceph; with them, an embedding model, for the board's [search by meaning](../swarm/members.md#the-board-by-meaning); a reranking model, which
orders what a [search of the knowledge base](../sources/knowledge.md#finding) finds; and a vision model that reads the
knowledge base's PDFs and images for [Docling](../sources/knowledge.md#markdown-with-docling). The big models take a GPU of 24 GB
each, one at a time, as each takes most of it; the embedding, reranking and vision models share the GPUs of 8 GB,
which serve nothing else.

Which pcs serve which model is the admin's choice, in `config.yaml`: F9 AI's `hosts`, and the `hosts` of each
model, its first choice first. `f9-ai hosts` and the website's **Compute** page show them as they are now. A pc
serves the model a run asks for, and another once that server has stopped, idle for 10 minutes (`idle_timeout`).
Each model lists its pcs in another order, so runs of different models starting together load on different pcs, and
a pc that loads one model is not started on for another. The context of each is as long as the GPU holds next to it.

| Name | Model | Build | GPU it needs | What it is for |
|---|---|---|---|---|
| `Qwen3.8-27B-72k-2-slots` | Qwen3.8-27B | Unsloth Dynamic 3.1 UD-Q4_K_XL, 17.7 GB, with its MTP head as the draft, 1.4 GB | 24 GB | two agents at once, 72k each |
| `Qwen3.8-27B-144k` | Qwen3.8-27B | the same | 24 GB | one agent with 144k |
| `Qwen4-35B-A3B-96k-2-slots` | Qwen4-35B-A3B | Unsloth UD-IQ4_XS, 20.2 GB on the GPU with its MTP head as the draft, and its engram, 11.5 GB, in RAM | 24 GB, and 20 GB of RAM | the default of `f9-ai run` and of `hire_agent` (`agent.models`): two agents at once, 96k each |
| `Qwen4-35B-A3B-192k` | Qwen4-35B-A3B | the same | 24 GB, and 20 GB of RAM | one agent with 192k |
| `gemma-4-31b-64k` | Gemma 4 31B | Unsloth QAT UD-Q4_K_XL, 17.3 GB | 24 GB | for crews that pick it |
| `gemma-4-26b-a4b-256k` | Gemma 4 26B-A4B | Google QAT Q4_0, 14.4 GB | 24 GB | for crews that pick it, the fastest |
| `nanbeige4.3-33b` | Nanbeige4.3-33B | bartowski IQ4_XS, 18.6 GB | 24 GB | none now: out of the config since 2026-11-13, its block in `config.yaml` commented out, to serve it again |
| `glm-4.7-flash-99k-2-slots` | GLM-4.7-Flash | Unsloth UD-Q4_K_XL, 17.5 GB | 24 GB | for crews that pick it: fast, long contexts |
| `nemotron-3.5-bolt-74b-a9b-128k-2-slots` | Nemotron-3.5-Bolt-74B-A9B | NVIDIA's 24 GB build, IQ2_XXS experts, 22.0 GB | 24 GB | for crews that pick it: two agents at once, 128k each |
| `nemotron-3.5-bolt-74b-a9b-256k` | Nemotron-3.5-Bolt-74B-A9B | the same, with NVIDIA's LiLiCorr draft, 1 GB | 24 GB | one agent with 256k |
| `inkling-2-mini-64k-2-slots` | Inkling 2 Mini | Unsloth UD-IQ4_XS, 15.7 GB, with Unsloth's DSpark draft, 0.5 GB, both in [upstream llama.cpp's layout](llama.md#inkling-2-minis-files) | 24 GB | for crews that pick it: two agents at once, 64k each |
| `inkling-2-mini-192k` | Inkling 2 Mini | the same | 24 GB | one agent with 192k |
| `Muse-Glimmer-1.5-30B-Q4-256k-2-slots` | Muse Glimmer 1.5 30B | Unsloth UD-Q4_K_XL, 15.7 GB, from Meta's 4-bit build, with Unsloth's DFlash-2 draft, 1.9 GB | 24 GB | for crews that pick it: two agents at once, 256k each |
| `Muse-Glimmer-1.5-30B-Q4-256k-3-slots` | Muse Glimmer 1.5 30B | the same | 24 GB | for work with more agents than places, such as a large review: three agents at once, 256k each |
| `Muse-Glimmer-1.5-30B-Q4-1M` | Muse Glimmer 1.5 30B | the same | 24 GB | one agent with 1M |
| `Muse-Glimmer-1.5-30B-Q5-96k-2-slots` | Muse Glimmer 1.5 30B | Unsloth UD-Q5_K_XL, 21.8 GB, from Meta's 16-bit weights, with the same draft and build | 24 GB | for crews that pick it: two agents at once, 96k each |
| `Muse-Glimmer-1.5-30B-Q5-256k` | Muse Glimmer 1.5 30B | the same | 24 GB | one agent with 256k |
| `NemoChonk-Nano-95B-A7B-128k-2-slots` | NemoChonk-Nano-95B-A7B-Preview (Mistral 5 Nano Preview) | Unsloth UD-Q4_K_XL, 53.4 GB: the experts of 23 of its 28 MoE layers in RAM, 38.4 GB, [the most used of them cached on the GPU](#experts-in-ram) | 24 GB, and 44 GB of RAM | for crews that pick it: two agents at once, 128k each |
| `NemoChonk-Nano-95B-A7B-256k` | NemoChonk-Nano-95B-A7B-Preview | the same | 24 GB, and 44 GB of RAM | one agent with 256k |
| `qwen3-embedding-4b` | Qwen3-Embedding-4B | Q5_K_M, 2.9 GB; the first 1024 of its 2560 numbers | 8 GB, the 4090s but those of pc17 and pc18 too for a backlog | no agent: the board's posts and tasks and the knowledge base's passages by meaning |
| `qwen3-reranker-0.6b` | Qwen3-Reranker-0.6B | Q8_0, 0.6 GB, converted by llama.cpp | 8 GB | no agent: the order of what a search of the knowledge base finds |
| `granite-docling-258m` | Granite-Docling-258M | ggml-org F16, 0.5 GB with its vision encoder | 8 GB | no agent: the pages of the knowledge base's PDFs without a TeX source |

The GPUs of 8 GB serve the embedding model, the reranking model and Granite-Docling alone; Qwen3.5-9B, which two of them served, is out
of the config. The embedding model runs on the GPU, where a post takes a fraction of a second, against a second on
the CPU. Each of those GPUs serves one embedding server, of one slot and flash attention in 2.2 GB, which stays up,
since every search and new task of the board needs it at once: it never stops for being idle, and still gives the
GPU up to the jobs of others. A batch, such as the passages of the knowledge base, is shared among the servers that
answer, each its part at once, and a search goes to the least busy, so that it waits for no batch where it need
not; a server that fails gives its part to another. More slots of one server bring nothing: it takes its requests
in turn, and one keeps its GPU busy. On an RTX 2060 SUPER, 64 passages of 600 words took 3.3 s, and a search sent
meanwhile waited for all of them, with one, two or four slots alike, in 2.2, 3.1 and 4.8 GB. A desktop on the same
GPU takes about 1.2 GB of it. Granite-Docling takes 1.0 GB, with its cache in q8_0, so it fits next to the
embedding model (6.6 GB with both busy). The GPUs that serve it share the pages of a PDF, and read their parts at
once. The reranking model takes 1.1 GB beside them, with one slot of 2048 tokens: a search and a passage, each cut
to 1800 characters. It scores the 40 best passages of a search, each up to 1500 characters, in 1.7 s, and stays up
as the embedding model does.

Gemma 4 31B, then Nanbeige4.3-33B, served two of the 24 GB pcs for a while and did worse as agents than Qwen3.8-27B,
which then took all of them. Since each subforum's owner picks the models of its crew, the others came back for the
crews that pick them, with GLM-4.7-Flash, NVIDIA's 24 GB build of Nemotron-3.5-Bolt-74B-A9B, Thinking Machines' Inkling
2 Mini, Qwen4-35B-A3B, Meta's Muse Glimmer 1.5 and Mistral's NemoChonk-Nano-95B-A7B; Nanbeige4.3-33B is out of the
config. Qwen4-35B-A3B, about twice as fast as Qwen3.8-27B, is the default now (`agent.models`): of `f9-ai run` without
`--model`, and of an agent that `hire_agent` starts without a model. The crew the website suggests for a new swarm has
every local model, and its Admin picks among them. Their licenses: Apache 2.0 for the Qwen, Gemma, Nanbeige, Inkling
and Muse Glimmer models, MIT for GLM-4.7-Flash, OpenMDW-1.1 for Nemotron, and Mistral's Mistral 5 Ecosystem Open-Weight
License for NemoChonk, an MIT license that asks a separate license only of a business that sells the model's use as a
service or earns more than a billion dollars a year: commercial use allowed for all.

The name of an entry says the context of an agent on it, and ends in `-2-slots` when its server serves two agents at
once on a GPU, each in a slot of its own with half of the context the GPU holds: `Qwen4-35B-A3B-96k-2-slots` serves two
agents with 96k each, `Qwen4-35B-A3B-192k` one agent with 192k. Qwen3.8-27B, Qwen4-35B-A3B, Nemotron, Inkling, both
builds of Muse Glimmer and NemoChonk each come both ways, as two entries of the same model, so that a crew picks what
its tasks need. On a GPU with less free memory a server gets a smaller context, of its `fallbacks`. Agents spend a third
to half of their time in tools, while their GPU waits: in two slots the other agent uses it meanwhile, so two agents
together do more on one GPU than one does. An agent hands its work off when its slot is nearly full, so a task whose
transcript grows long, such as one that reads many files, gets more done on an entry of one slot.

The Gemma builds are quantization-aware trained (QAT), so they are made for 4-bit use, and they are smaller
than the plain Q4_K_M builds. Nanbeige's IQ4_XS build is made with an importance matrix, close to Q4_K_M in
quality and 2 GB smaller, which leaves more room for its context. Its model card's settings for agents are in
its entry: temperature 1.0 and top-p 0.95, its thinking kept across turns (`preserve_thinking`) and XML tool
calls (`tool_call_format: xml`).

## Measured

Measured with [`f9-ai benchmark`](../start/commands.md#f9-ai-benchmark) on llama.cpp b13512 and pc18's 4090, of 24 GB,
unless noted, and NemoChonk-Nano-95B-A7B on master 80d05b1e. On 80d05b1e every model was measured again, on pc04, pc13
and pc14: each called its tools right, at the speeds below, in less GPU memory than its `vram_mib`. On the build in use,
9835ebd0, only a few were checked: Qwen4-35B-A3B-96k-2-slots, Muse-Glimmer-1.5-30B-Q4-256k-3-slots and both NemoChonk
entries call their tools right, NemoChonk found the codes hidden in its full contexts, and the embedding and reranking
models give the answers they gave before. The speeds are those
of an agent's coding task at its start and with a 30k-token transcript, thinking included, and of two tasks sent at once
to a server of two slots; the GPU memory is the most its server took meanwhile, or with its context filled where the
speed says so. A model's `vram_mib` in `config.yaml` covers its whole context. With a draft, the speed of a single task
varies by up to a fifth from one run to the next, as the share of the drafts accepted depends on what the model writes.

| Model | Context of an agent | GPU memory | Speed |
|---|---|---|---|
| `Qwen3.8-27B-72k-2-slots` | 144k in two slots of 72k; K cache q8_0, V q4_0; MTP drafts three tokens at a time | 23.0 GB | 111 tok/s alone, 99 with a 30k-token transcript, 68% of the drafts accepted; two at once 179 in all |
| `Qwen3.8-27B-144k` | 144k, one slot; the same caches and draft | 23.0 GB | 113 tok/s, 95 with a 30k-token transcript, 64 at 133k; prompts read at 2,800 tok/s, one of 133k at 1,900 |
| `Qwen4-35B-A3B-96k-2-slots` | 192k in two slots of 96k; K cache q8_0, V q4_0; MTP drafts two tokens at a time | 23.0 GB | 207 tok/s alone, 180 with a 30k-token transcript, 162 at 90k, 55% of the drafts accepted; two at once 281 in all |
| `Qwen4-35B-A3B-192k` | 192k, one slot; the same caches and draft | 22.7 GB | 202 tok/s, 193 with a 30k-token transcript, 166 at 177k; prompts read at 7,300 tok/s, one of 177k at 6,100 |
| `gemma-4-31b-64k` | 64k, one slot | 21.4 GB | 44 tok/s, 34 with a 30k-token transcript |
| `gemma-4-26b-a4b-256k` | 256k, one slot | 18.9 GB | 192 tok/s, 146 with a 30k-token transcript |
| `nanbeige4.3-33b` | 54k, one slot | 23.9 GB | 45 tok/s, 28 at 48k of context, on the build of November 2026 |
| `glm-4.7-flash-99k-2-slots` | 198k in two slots of 99k | 23.2 GB | 173 tok/s alone, 101 with a 30k-token transcript; two at once 248 in all |
| `nemotron-3.5-bolt-74b-a9b-128k-2-slots` | 256k in two slots of 128k, without a draft | 22.8 GB | 114 tok/s alone, 105 with a 30k-token transcript; two at once 176 in all |
| `nemotron-3.5-bolt-74b-a9b-256k` | 256k, one slot; LiLiCorr drafts two tokens at a time | 23.9 GB | 180 tok/s, 178 with a 30k-token transcript, 125 at 235k, 78% of the drafts accepted; prompts read at 2,300 tok/s, one of 235k at 1,900 |
| `inkling-2-mini-64k-2-slots` | 128k in two slots of 64k; f16 cache; DSpark drafts three tokens at a time | 20.8 GB | 137 tok/s alone, 138 with a 30k-token transcript, 49% of the drafts accepted; two at once 181 in all |
| `inkling-2-mini-192k` | 192k, one slot; f16 cache; DSpark drafts three tokens at a time | 23.1 GB | 141 tok/s, 132 with a 30k-token transcript, 105 at 177k, 46% of the drafts accepted; prompts read at 2,750 tok/s, one of 177k at 1,400, against 2,200 on Unsloth's build |
| `Muse-Glimmer-1.5-30B-Q4-256k-2-slots` | 512k in two slots of 256k; K and V cache q8_0; DFlash-2 drafts seven tokens at a time | 21.4 GB | 119 tok/s alone, 116 with a 30k-token transcript, 31% of the drafts accepted; two at once 186 in all |
| `Muse-Glimmer-1.5-30B-Q4-256k-3-slots` | 768k in three slots of 256k; the same caches and draft | 23.6 GB | 127 tok/s alone, two at once 151 in all, three 212, and 131 with 220k to 244k read by each |
| `Muse-Glimmer-1.5-30B-Q4-1M` | 1M, one slot; K cache q8_0, V q4_0; the same draft | 23.9 GB | 126 tok/s, 107 with a 30k-token transcript, 30% of the drafts accepted; prompts read at 3,100 tok/s; on b13502, 54 tok/s at 943k, 54 and 50 without the draft, and 1,060 tok/s read on average over 943k |
| `Muse-Glimmer-1.5-30B-Q5-96k-2-slots` | 192k in two slots of 96k; K cache q8_0, V q4_0; the same draft | 23.6 GB | 87 tok/s alone, 89 with a 30k-token transcript, 29% of the drafts accepted; two at once 163 in all; 41 without the draft, on b13502 |
| `Muse-Glimmer-1.5-30B-Q5-256k` | 256k, one slot; the same caches and draft | 23.8 GB | 94 tok/s, 89 with a 30k-token transcript, 29% of the drafts accepted; prompts read at 2,900 tok/s |
| `NemoChonk-Nano-95B-A7B-128k-2-slots` | 256k in two slots of 128k; K and V cache q8_0; experts of 23 layers in RAM, 42 GB | 23.2 GB | 64 tok/s alone, 62 with a 30k-token transcript; two at once 72 in all; prompts read at 1,800 tok/s, on llama.cpp master 80d05b1e; on 9835ebd0 72 alone, 70 with 30k, 80 for two at once |
| `NemoChonk-Nano-95B-A7B-256k` | 256k, one slot; the same | 23.2 GB | 67 tok/s, 64 with a 30k-token transcript, 53 at 235k; prompts read at 1,300 tok/s, one of 235k at 1,100; on 9835ebd0 the same: 52 at 244k, read at 1,120 |
| `qwen3-embedding-4b` (8 GB) | one slot of 4096, batches as large, flash attention | 4.1 GB, 6.1 GB of 8 with the reranker and Granite-Docling (5.4 GB at 8 bits, 6.0 GB for the 8B at 4 bits alone, which leaves the others no room) | 64 passages of 1,900 characters in 10.9 s, the 0.6B before it in 2.0 s; a search in 20 ms |
| `granite-docling-258m` (8 GB) | four slots of 6144: four pages at once | 1.0 GB | four dense pages in 15 s; a paper of 6 pages in 20 s on two GPUs, their start included |

- Each context is the longest a clean GPU holds with room to load. A GPU with less free, such as one next to another
  user's small job or one a desktop shares, gets one of the model's `fallbacks` instead: both entries of Qwen3.8-27B
  128k, 112k or 96k in all, both of Qwen4-35B-A3B 160k or 128k, both of nemotron-3.5-bolt-74b-a9b 192k or 128k,
  nanbeige4.3-33b 48k or 40k, `inkling-2-mini-192k` 160k or 128k, `Muse-Glimmer-1.5-30B-Q4-256k-2-slots` and
  `Muse-Glimmer-1.5-30B-Q4-256k-3-slots` 192k or 128k in each slot, `Muse-Glimmer-1.5-30B-Q4-1M` 768k or 512k, `Muse-Glimmer-1.5-30B-Q5-96k-2-slots` 64k or 48k in each
  slot, `Muse-Glimmer-1.5-30B-Q5-256k` 192k or 128k. A server starts with the largest context the free memory holds,
  and tries the next when it runs out of memory while loading; agents read the context from their server.
  On b13512, `Qwen3.8-27B-144k`, filled to 133k, read it at 1,900 tok/s and found three codes hidden at 10%, 50% and
  90% of it; `Qwen4-35B-A3B-192k` did the same at 177k, read at 6,100 tok/s, `nemotron-3.5-bolt-74b-a9b-256k` at
  235k, read at 1,900 tok/s, and `inkling-2-mini-192k` at 177k, read at 1,400 tok/s. Nanbeige4.3-33B recalled a fact
  from the first line of 48k, read in 27 s, and on b13502 `Muse-Glimmer-1.5-30B-Q4-1M`, filled to 943k, found the three
  codes, read in 15 minutes, and `Muse-Glimmer-1.5-30B-Q5-256k` at 233k, read in 2 minutes. On master 80d05b1e,
  `NemoChonk-Nano-95B-A7B-256k` found them at 235k, read in 3.6 minutes. NemoChonk's model card gives it 1M, but past
  about 300k it loses the task: in a slot of 512k, asked for the codes at 310k to 475k, it gave wrong ones, or stopped
  thinking and answered nonsense, with a cache of 16 bits as of 8. So it has no entry of more than 256k.
- **One slot** on the servers of every entry whose name does not end in `-2-slots` or `-3-slots`: an agent gets the whole context,
  and a second agent's request waits for the first's.
- **Two slots** on the servers of every `-2-slots` entry, each with the context its name says (`--parallel 2`). Two
  agents generate at once, each slower than one alone, but 1.3 to 1.6 times as much in all, and each slot keeps its own
  agent's transcript cached, so two agents taking turns read nothing again. The slots used to share one pool
  (`--kv-unified`), so that one agent could use all of it while the other's context was small. But when two long
  agents did not fit together, llama.cpp failed every request in progress with "Context size has been exceeded" and
  dropped both caches: in one swarm, 13 tasks lost their agent that way. With fixed slots an agent hands its work off
  at 90% of its own slot instead; in the swarms so far, 7% of the tasks of Qwen3.8-27B grew past 80k.
- **Three slots** on `Muse-Glimmer-1.5-30B-Q4-256k-3-slots`, for work with more agents than places. In agents' turns,
  1,500 tokens read and 500 written after 30k of transcript, three agents did 16.8 turns a minute in all, against 14.9
  of two agents on `Muse-Glimmer-1.5-30B-Q4-256k-2-slots`: 13% more in all, each agent a quarter slower. With only two
  agents at work, its server did 12.0, so that entry is the better one then.
- Every server keeps up to 16 GiB of prompt caches in RAM (`--cache-ram 16384`), Qwen4-35B-A3B's 8 GiB: when an agent's
  turn comes after another agent's, and its slot served the other one, its transcript comes back from RAM instead of
  being read again. With `--slot-prompt-similarity 0.9`, as Inkling's and Muse Glimmer's servers have it, a switch
  between two agents goes through that cache: at llama.cpp's default, 0.10, two agents whose transcripts share a long
  start kept the slot and read 30k to 74k tokens again at each switch. With one slot and the default, 8 GiB, a swarm
  with more agents than slots read a third of its prompts again.
- Each agent, and each conversation of your runner's endpoint, asks llama.cpp for the slot that caches its transcript
  (`id_slot`): the slot that served its last request, while that slot is idle and has served no other request since.
  Left to choose, llama.cpp moves a conversation alone on a server of two slots to the other slot whenever the new
  part of its prompt is more than a tenth of it, as after a long tool result, and reads it all again there: replayed
  on `Muse-Glimmer-1.5-30B-Q4-256k-2-slots`, such a conversation read 80% more than it had to. A lower
  `--slot-prompt-similarity` would keep it on its slot, but then two conversations took each other's slots through
  their common start, and read 4 to 6 times as much. When its slot is busy, or has served another request since, a
  request asks for none: it would wait for that slot, or swap transcripts with the other conversation at every turn.
  llama.cpp chooses then, and the conversation keeps the slot it chose. On a pc whose owner needs its RAM, the caches
  can be off (`server.cache_ram_mib: 0` in its entry of `hosts`): a server there takes about 16 GB less, and reads a
  transcript again when its slot served another agent. On pc13, which gives each user 25 GB of RAM in all, the cached
  files of the model too, they are 4 GiB (`server.cache_ram_mib: 4096`): a server there takes at most 16 GB.
- Muse Glimmer's servers do not run on pc13: there they crash within minutes, with "CUDA error: an illegal memory
  access was encountered", with two slots or three, and without reaching that limit of RAM. On master 9835ebd0 they
  still do, after 27 seconds to 4 minutes of work of three agents, once with "an illegal instruction was encountered",
  and with an 8-bit cache of the draft model as with its own of 16 bits. The other pcs of 24 GB run them without it, so
  the graphics card of pc13 is the likely cause; it is not proven.
- Qwen4-35B-A3B's servers keep its engram in RAM, 10.7 GiB, read whole from ceph at the start (`--load-mode none
  --lazy-mode off`): by default llama.cpp would map the file and read the rows the model needs from ceph as it goes.
  A server holds 12 GB of RAM once loaded and up to 20 GB with its prompt caches (`ram_mib`): it starts on a pc
  that has that much available and the 8 GiB more it keeps for its owner (`server.min_ram_available_mib`), and stops
  when the pc has less than those 8 GiB left.
- Every chat model returns parsed tool calls and its reasoning.
- Loading a model takes 6 to 40 s when the pc has the file in its page cache, and 3 to more than 5
  minutes when it reads it cold from ceph, longer on a busy pc: Qwen4-35B-A3B, 32 GB, took 4.5 minutes.

## Why long contexts fit

Most layers of the Qwen and Gemma models do not keep a cache that grows with the context; all of Nanbeige's do.

- **Qwen3.8-27B** has full attention in only 16 of its 64 layers (`full_attention_interval = 4`), with 4
  key-value heads of 256 dimensions. With the keys at 8 bits and the values at 4, that is about 27 KB per token of
  context, so 144k cost 3.9 GB, next to its draft's 2.2 GB.
- **Qwen4-35B-A3B** attends in 10 of its 40 layers, with 2 key-value heads of 256 dimensions, and runs Gated
  DeltaNet in the others, whose state has a fixed size. Its attention also keeps a compressed cache, a quarter as
  long, in which an indexer picks the 2,048 entries each token attends to. llama.cpp keeps both caches, 10.8 KiB a
  token with the keys at 8 bits and the values at 4, and its MTP head, a layer of its own, a cache of 1.1 KiB a token
  and scratch memory as large as the model's, 0.8 GB at 192k. Next to its 18.8 GiB of weights on the GPU, 192k fit;
  its 1M would take 20 GiB of cache at 16 bits alone. Its engram stays in RAM, see above.
- **Gemma 4 31B** has global attention in 10 of its 60 layers and a 1024-token sliding window in the
  others: about 44 KB per token, plus a fixed amount per slot.
- **Gemma 4 26B-A4B** has global attention in 5 of its 30 layers: about 11 KB per token, so 256k fit in
  18.8 GB.
- **Nanbeige4.3-33B** is a plain Llama: all its 52 layers attend to the whole context, with 8 key-value
  heads of 128 dimensions, about 110 KB per token at 8 bits. Next to its 18.6 GB of weights, 54k fit.
- **GLM-4.7-Flash** caches one compressed latent per layer (multi-head latent attention, as DeepSeek's): 576
  values in each of its 47 layers, about 30 KB per token at 8 bits, so its whole context of 198k fits.
- **Nemotron-3.5-Bolt** is a hybrid: most of its 88 layers are Mamba-2 or experts, with a state of fixed size,
  and only its few attention layers cache the context: 64k more of it took 350 MB more. Its draft is what fills
  the GPU: with any draft, llama.cpp keeps a Mamba state of about 165 MiB for each token drafted, to undo those
  rejected, so it drafts two tokens, in one slot, with `-ub 128`. Three drafted tokens ran out of memory, and two
  slots held only 32k each.
- **Inkling 2 Mini** is a mixture of 128 experts whose middle 12 of 24 layers run three times: 48 layer passes, of
  which 8 attend to the whole context, with 8 key-value heads of 128 dimensions, and the others to a window of 1024
  tokens: 32 KiB per token at 16 bits. Its attention adds a bias by relative position, which llama.cpp's banded
  FlashAttention computes without writing it out, but only with a 16-bit cache in a single stream. With a q8_0 cache,
  the bias of a batch of prompt tokens against the whole context needed 17.7 GB more, and two slots fall back to the
  same path; so a 16-bit cache and batches of 256 tokens (`-ub 256`), as the scratch memory grows with the batch
  times the context, and 64k in each of two slots, or 192k in one. Next to Unsloth's UD-IQ4_XS, 15.7 GB, 192k fit;
  its UD-Q4_K_XL, as close to the 8-bit weights by Unsloth's measure (mean KLD 0.0107 against 0.0109) and 1.9 GB
  larger, left room for 144k. The model takes 1M, but no GPU of 24 GB does: its cache alone would take 34 GB. More
  than 192k fits with some of its experts on the CPU: with those of its last 4 layers, 256k ran at 45 to 58 tok/s and
  read prompts at half the speed, and failed at 165k for lack of scratch; with those of its 12 layers that run once,
  352k ran at 38 to 48 tok/s.
- **Muse Glimmer 1.5** is dense, 30B parameters in 52 layers: 39 attend to a window of 2,048 tokens and every fourth,
  13, to the whole context, without position encoding. Those 13 cache 2 key-value heads of 128 dimensions: 6.9 KiB a
  token with the keys and values at 8 bits, 5.3 KiB with the values at 4, as Meta's own 4-bit build keeps them. Next to
  its 15.7 GB of weights and its draft, 1.9 GB, its whole 1M fits in one slot with the values at 4 bits and batches of
  256 tokens (`-ub 256`), as the scratch grows with the batch times the context: at 512, or with the values at 8 bits,
  it ran out of memory at the start. Two slots hold 256k each at 8 bits, or 384k at 4; with 512k each, two requests at
  once ran out of memory. Unsloth's UD-Q5_K_XL, from the 16-bit weights, is 6 GB larger: next to it, 256k fit in one
  slot, or 96k in each of two, with the values at 4 bits, and it writes a little slower.

## Experts in RAM

NemoChonk-Nano-95B-A7B has 95B parameters, 53.4 GB in Unsloth's UD-Q4_K_XL, far more than a GPU of 24 GB holds. But
each of its 28 MoE layers has 512 experts, of which 10 work on a token: 6.7B parameters, so most of the model sits idle
at any one token. Its servers keep the experts of 23 of those layers in RAM, 38.4 GB, pinned (`-ncmoe 31`,
`--load-mode dio`), and the rest of the model, with the experts of its last 5 MoE layers, on the GPU. llama.cpp's MoE
cache keeps the experts used most on the GPU too: a batch of up to 8 tokens, as when it writes, finds them there, and
the GPU uploads those it misses over PCIe within the same step; a larger batch, as when it reads a prompt, uploads
every expert it uses once. `--moe-cache-fit` sizes the cache from the memory the GPU has free when the server starts,
and picks the batch: a larger one reads prompts faster, but its scratch takes memory from the cache, which keeps
experts in that scratch while the server writes. The CPU only drives the GPU, one core of it.

Where the experts go trades speed against the pc's RAM. With one slot of 128k on pc18:

| Experts in RAM | RAM | Writes | Reads | CPU |
|---|---|---|---|---|
| all 28 layers | 51.7 GB | 79 tok/s, 74 with a 30k-token transcript | 2,300 tok/s | 1 core |
| 24 layers | 43.7 GB | 70, 69 | 1,850 | 1 core |
| 23 layers, as configured | 42.0 GB | 68, 65 | 1,825 | 1 core |
| 21 layers | 38.0 GB | 62, 61 | 1,335 | 1 core |
| 19 layers, computed on the CPU, without the cache | 34.7 GB | 51, 50 | 1,330 | 13 cores |

A server of this model needs its RAM available, and the 8 GiB more that a pc keeps for its owner
(`server.min_ram_available_mib`): with all its experts in RAM about 61 GB, which the pcs of 64 GB have only while
nothing else runs on them; with 23 layers, as configured, 52 GB. So it runs on the 4090 pcs, which have 64 GB, and
needs most of their RAM: when the owner of the pc needs it back, the server stops and its agents go on elsewhere. Not
on pc13, though: it gives each user 25 GB, and a server that needs more hangs there as it loads.

The rest did not pay:

- **Misses computed on the CPU** (`--moe-cache-cpu-share 0.5`): 73 tok/s instead of 62 with 21 layers in RAM, 81
  instead of 79 with all, but on 10 of the CPU's cores, which belong to the pc's owner.
- **Its MTP head as a draft**: 67 tok/s with 3 tokens drafted, 50% of them kept, and 72 with 1, 73% kept, against 79
  without. A check of the drafts needs the experts of all its tokens at once, and the head took GPU memory from the
  cache.
- **Two slots**: two agents at once write 72 tok/s together, only 12% more than one alone, since each token of a step
  needs experts of its own. The two-slot entry still lets one agent write while the other waits on a tool.
- **Unsloth's UD-Q2_K_XL**, 38.3 GB: all its experts fit in 37.4 GB of RAM, and it writes 92 tok/s and reads 2,600.
  But by Unsloth's measure its next token agrees with the 8-bit model's 91% of the time, against 98% for UD-Q4_K_XL.

A longer context takes GPU memory from the cache, 5.4 KiB a token: only 8 of its 40 layers attend, with one key-value
head of 256 dimensions, and the others are recurrent, with a state of fixed size. Its scratch grows with the batch times
the context, so the fit picks smaller batches too. With 256k it writes 65 tok/s and reads 1,300, in batches of 2048; in
tests with 512k it wrote 60 tok/s and read 800, in batches of 1024, and with 1M 47 and 470, in batches of 512, with a
cache of 0.5 GB beside the scratch. Its attention layers pick the 2,048 entries of the context each token attends to (an
indexer), but llama.cpp still attends to all of them with a mask: an open change (llama.cpp's PR #35176) would let it
attend to those 2,048 alone, and read long prompts faster. It is left out until llama.cpp merges it: with it, the 256k
entry missed the three codes of its fill, which it found without it.

## Adding a model

1. Put the GGUF file on ceph, under the layout of its Hugging Face repository.
2. Add an entry under `models` in `config.yaml`, with a free `port` and the `hosts` that may serve it. Its name is
   the model's, then the context of an agent, such as `-256k`, and `-2-slots` when its server serves two agents at
   once (`--parallel 2`), each with that context: `tests/test_config.py` checks it.
3. Measure it with [`f9-ai benchmark NAME`](../start/commands.md#f9-ai-benchmark), next to the models it should
   replace or join: `f9-ai benchmark NEW-128k-2-slots NEW-256k OLD-96k-2-slots OLD-192k`. Set `vram_mib` a little
   above the GPU memory it took. Its tool calls must say `ok`, and with `--full-context` it must find the three codes
   at the end of its context. With `--metrics` in its `args`, `f9-ai check` and the Compute page show how fast it
   generates and reads in use.
