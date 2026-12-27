# YAML Configuration

Every setting is in `config.yaml` at the root of the checkout. Use another config with `--config PATH` or
`$F9_AI_CONFIG`. The shared install's config is everyone's. Unknown keys are an error, so a typo does not go
unnoticed. Command line options of `run` override the `agent` section.

Three things are no files: the [crew](#the-crew) of a subforum, which its owner picks on its website; the
[skills](../swarm/admin.md#skills) its Admin gives its agents, which any user adds on the website, under Swarms; and
your [pledge](install.md#4-your-pledge), which `f9-ai login` asks and the website changes.

## `server`

How model servers run on the GPU pcs, shared by every local model. A host can override any key, see
[`hosts`](#hosts).

| Key | Default | Meaning |
|---|---|---|
| `binary` | required | the llama.cpp server, as seen from the pcs |
| `env` | `{}` | extra environment variables for the servers |
| `idle_timeout` | `600` | seconds without a connected client before a server stops; a run placed on it keeps it up while it waits on a long tool call |
| `startup_timeout` | `300` | seconds to wait for a model to load (the shipped config sets 1200: a pc reads ceph over a 1 Gb/s link, so a cold read of the largest model, 57 GB, takes 8 minutes at best, more when the link is busy) |
| `poll_interval` | `10` | seconds between the supervisor's checks |
| `yield_to_others` | `true` | stop an idle server as soon as the jobs of others take more than `others_max_mib` of the GPU |
| `max_gpu_used_mib` | `1000` | memory a GPU may have in use, by the desktop for example, and still count as free for a model with `vram_mib: 0` |
| `others_max_mib` | `500` | memory other users' jobs may take on a GPU, all together, with a server still starting and running next to them; a job whose memory the driver does not report counts as more |
| `python` | `python3` | runs the supervisor on the pc, standard library only |
| `remote_dir` | `/tmp/f9-ai-{user}` | the supervisor script, state and server logs on each pc |
| `cache_ram_mib` | none | the RAM, in MiB, of each llama.cpp server's prompt caches, instead of the `--cache-ram` of the models' args; 0 turns them off, such as on a pc whose owner needs its RAM: set it for that pc under [`hosts`](#hosts). None keeps the models' own |
| `min_ram_available_mib` | `0` | the RAM, in MiB, a pc keeps for its owner: a server of a model with a `ram_mib` stops when the pc has less available, its agents connected or not, and they go on on another pc; it starts only on a pc with the model's `ram_mib` and this much more available. The shipped config keeps 8192. `0` for no check |

## `ssh`

| Key | Default | Meaning |
|---|---|---|
| `options` | `[-o, BatchMode=yes, -o, GSSAPIAuthentication=yes, -o, ConnectTimeout=10]` | options of every ssh call; a command to a GPU pc adds those that send it over your [one connection](../compute/how-it-works.md#servers-and-gpus) to the pc, kept open |

## `models`

One entry per model, by name. The name is what `--model` and the rest of the config refer to.

### Local models

A local model runs in llama.cpp on the pcs it lists, or in a server of its own kind, which its `binary` starts.

| Key | Default | Meaning |
|---|---|---|
| `backend` | `local` | |
| `family` | required | a review goes to an agent on a model of another family than the work's when one is free, else to any agent but the author |
| `file` | required | the model file, as seen from the pcs |
| `port` | required | the port of its server on each pc, bound to `127.0.0.1`; not `daemon.endpoint_port`, which a runner's endpoint holds on its pc |
| `hosts` | required | the pcs that may serve it, best first |
| `args` | required | the server command line after the binary, with `{model}` (the file), `{port}` and `{name}` filled in; the model's sampling (`--temp`, `--top-p`, `--top-k`, `--min-p`) goes here, and `--metrics`, with which the Compute page shows how fast the server works |
| `kind` | `chat` | `chat`, a model for agents; `embedding`, the model of the board's [search by meaning](../swarm/members.md#the-board-by-meaning): the first of this kind embeds, on the GPU (`--embedding` in its args); `rerank`, the model that orders what a [search of the knowledge base](../sources/knowledge.md#finding) finds: the first of this kind (`--rerank` in its args); or `document`, a vision model that reads the pages of PDFs and images for [Docling](../sources/knowledge.md#markdown-with-docling). No agent runs on the last three |
| `vram_mib` | `0` | the GPU memory its server needs free to start, loading included, so that two small servers can share a GPU. `0` means the server needs the GPU to itself |
| `fallbacks` | `[]` | smaller contexts, each `{context, vram_mib}`, for a GPU with less free, such as one shared with a desktop or a small job: a server starts with the largest context the free memory holds, and its supervisor tries the next when it runs out of memory while loading. Needs `-c` in `args` |
| `template_kwargs` | `{}` | sent to the chat template with every request, with `{effort}` filled in, such as `reasoning_effort` for Qwen3.8 or `enable_thinking` for Qwen3.5 |
| `effort` | `null` | the model's reasoning effort, one of `efforts`, for a template that reads one; the shipped config sets it for every model, `null` for those that have none, such as Qwen3.5, whose template only switches thinking on or off |
| `efforts` | `[low, medium, high]` | the efforts its chat template takes, lowest first, by the names it takes them by, such as `[off, low, high, xhigh]` for Qwen4; the Admin, `f9-ai run --effort` and `hire_agent` take one of them. A request without thinking, such as for the handoff notes, goes at the first, with `enable_thinking` false |
| `binary` | the server section's | the program that starts its server, instead of the server section's, such as another build of llama.cpp or the launcher of another engine; `args` follow it |
| `gpu_process` | none | the program its server runs on the GPU, when `binary` starts another one, so that F9 AI takes that process for one of its servers |
| `ram_mib` | `0` | the RAM its server takes, for a server that keeps much of the model or many prompt caches in RAM, as [`f9-ai benchmark`](commands.md#f9-ai-benchmark) measures it: it starts only on a pc that has this much available and `server.min_ram_available_mib` more, and stops when the pc has less than `server.min_ram_available_mib` left. `0` for no check |
| `agents_per_slot` | `1` | the agents that share each slot of its server, taking turns on it: while one runs a tool, another thinks, and the transcript of the one that waits stays in RAM (`--cache-ram`). The pool runs as many agents of the model as its servers' slots times this; a run takes turns on a slot only when no free GPU can start another server |
| `idle_timeout` | the server section's | seconds without a client before its server stops; `0` for never, for a server every user needs at once, such as the board's embedder, which still gives the GPU up to the jobs of others |
| `bulk_hosts` | `[]` | of an embedding model: pcs that serve it too for a backlog, 2048 posts, tasks or passages waiting or more, such as everything embedded anew with another model. Each starts it where its GPU has room, and stops it 5 minutes after the last batch. Not among its `hosts` |
| `dims` | `0` | of an embedding model: how many of the numbers of each vector to keep, the first, for a model trained to be cut so, such as Qwen3-Embedding. `0` keeps them all. Fewer make the vector index smaller and its search faster |

Start each server with `--alias {name}`: a pc's server is used only when it serves the expected model,
by its alias or by the name of its file.

```yaml
models:
  qwen3-embedding-4b:
    kind: embedding
    family: qwen
    file: /ceph/grid/home/atlas/jang/local_llm/Qwen/Qwen3-Embedding-4B-GGUF/Qwen3-Embedding-4B-Q5_K_M.gguf
    port: 8087
    hosts: [gpu-a]
    bulk_hosts: [gpu-b, gpu-c]
    dims: 1024
    vram_mib: 4300
    args: [--model, "{model}", --alias, "{name}", --host, 127.0.0.1, --port, "{port}",
           --embedding, --pooling, last, -ngl, "99", -c, "4096", --parallel, "1",
           -ub, "4096", -b, "4096"]
```

A model of kind `document` needs its vision encoder (`--mmproj`) and, for a model that writes DocTags, `--special`,
so that its server keeps the tags, which are special tokens:

```yaml
models:
  granite-docling-258m:
    kind: document
    family: granite
    file: /ceph/grid/home/atlas/jang/local_llm/ggml-org/granite-docling-258M-GGUF/granite-docling-258M-f16.gguf
    port: 8088
    hosts: [gpu-b, gpu-c]
    vram_mib: 1100
    args: [--model, "{model}", --mmproj,
           /ceph/grid/home/atlas/jang/local_llm/ggml-org/granite-docling-258M-GGUF/mmproj-granite-docling-258M-f16.gguf,
           --alias, "{name}", --host, 127.0.0.1, --port, "{port}", -ngl, "99", -c, "24576", --parallel, "4",
           -fa, "on", --cache-type-k, q8_0, --cache-type-v, q8_0, --special, --temp, "0"]
```

Each of its slots holds a page: its image, about 1150 tokens at `docling.scale` 2, and up to `docling.max_tokens`
of what the model writes, so four slots of 6144 tokens make `-c 24576`.

### Claude models

A Claude model runs as a headless Claude Code session, see [Claude models](../compute/claude.md).

| Key | Default | Meaning |
|---|---|---|
| `backend` | | `claude` |
| `family` | required | one of its own, such as `claude-haiku`, so a review of Haiku's work prefers another Claude model |
| `id` | required | the model id, such as `claude-haiku-5-5` |
| `input_usd`, `output_usd`, `cache_read_usd` | `0` | prices in dollars per million tokens, for the cost meter |
| `effort` | `null` | the model's default reasoning effort: `low`, `medium`, `high`, `xhigh` or `max` |

### CERN models

A model of the CERN AI Gateway, free with your API key, see [CERN AI Gateway](../compute/cern.md).

| Key | Default | Meaning |
|---|---|---|
| `backend` | | `cern` |
| `family` | required | a review goes to an agent on a model of another family than the work's when one is free |
| `id` | required | the gateway's name of the model, as `f9-ai cern check` lists it |
| `context` | required | the tokens of one request an agent keeps to, compacting its transcript before it fills: at most the gateway's |
| `max_tokens` | `8192` | the gateway's most output tokens of one request; a turn also keeps to `agent.max_tokens` |
| `efforts` | `[]` | the efforts the gateway takes for the model, lowest first; `none` turns thinking off. Empty: no levels |
| `effort` | `null` | its default effort, one of `efforts` |
| `request` | `{}` | fields added to every request, with `{effort}` filled in, such as `reasoning_effort: "{effort}"` |
| `template_kwargs` | `{}` | sent to the chat template with every request, such as `enable_thinking: true` for a template that switches thinking on and off |
| `key_file` | `""` | a key of its own, such as another team's: a file in the private folder unless absolute. Empty: the `cern` section's |

A request without thinking, such as the turn after a model's reasoning took a turn's whole output budget twice,
goes at the model's lowest effort, the first of its `efforts`, which is `none` for a model that can stop thinking;
and with `enable_thinking` false when the model has `template_kwargs`.

```yaml
models:
  cern-qwen3.8-27b:
    backend: cern
    family: qwen
    id: qwen3.8-27b-fp16
    context: 98304
    max_tokens: 32768
    efforts: [low, medium, xhigh]
    effort: medium
    request: {reasoning_effort: "{effort}"}
    template_kwargs: {enable_thinking: true}
```

### Which effort a model uses

The first that is set wins:

1. `--effort` of `f9-ai run`;
2. in a swarm, the `effort` of the agent: the one its entry of the [crew](#the-crew) fixes, else the one the
   Admin started it at;
3. the `effort` of the model, such as `models.haiku.effort`.

A local model takes `low`, `medium` or `high`, a Claude model also `xhigh` and `max`, a CERN model those of its
`efforts`; the config refuses an effort that one of the models it applies to does not take.

With none, a local model runs at its template's default and a Claude model at Claude Code's.

```yaml
# config.yaml
models:
  claude-haiku-5.5: {backend: claude, family: claude-haiku, id: claude-haiku-5-5, effort: low}  # low, unless the crew says
```

## `hosts`

The GPU pcs, in the order used when several are equally good for a model that lists them in no
particular order. A pc joins F9 AI when it is named here and in the `hosts` of the models it should serve, and
leaves when it is taken out of both; `f9-ai hosts` shows each pc, its GPU and what it serves now.

```yaml
hosts:
  - name: gpu-a                # the name the models' hosts use
    ssh: gpu-a.example.org
```

| Key | Default | Meaning |
|---|---|---|
| `name` | required | the short name used everywhere else, such as `gpu-a` |
| `ssh` | required | the ssh destination, `host` or `user@host` |
| `server` | `{}` | keys of the `server` section that differ on this pc |

To add a pc, add it here and to the `hosts` of the models it should serve.

## `agent`

The defaults of `run`.

| Key | Default | Meaning |
|---|---|---|
| `models` | `[]` | the local models `run` tries without `--model`, the first with a free slot. Claude models cost money, and CERN models need eduVPN, so `run` uses one only when `--model` names it |
| `mode` | `read` | `none`, `read`, `write` or `full` |
| `max_turns` | `40` | the most model turns of a run |
| `max_tokens` | `32768` | the most output tokens of one turn |
| `compact_at` | `0.75` | when the context is this full, the model writes handoff notes, and the run goes on from them |
| `max_compactions` | `3` | the handoff notes a run may write. A context full again after them ends the run with its report |
| `request_timeout` | `1800` | seconds, a request may queue behind others |

An agent hired with `hire_agent` of `f9-ai mcp` gets its own `max_turns`, `max_compactions` and `compact_at` when its
hirer gives them, sized to its task; else these.

## `tools`

| Key | Default | Meaning |
|---|---|---|
| `max_output_chars` | `30000` | tool output handed back to the model per call: of every tool, the files', the board's, the Admin's and the shared sources'. Claude Code refuses a much longer answer of an MCP server |
| `max_bash_timeout` | `900` | the most seconds a call of `bash` or `run` takes: a command still running then is killed, with every process it started |
| `guard` | `true` | block `git push`, `sudo`, `rm -rf /`, `find /`, `reboot` and similar in `bash`: a command where one stands, never a word of its arguments, such as `-halt-on-error` of pdflatex |
| `search_timeout` | `15` | seconds before `glob` or `grep` stops and returns what it found |
| `python` | `null` | the interpreter of `find_module`; `null` tries `$VIRTUAL_ENV`, then `.venv` in the working directory, then `python3` |
| `skip_dirs` | `.git`, `node_modules`, `.venv`, `build`, ... | directories `glob` and `grep` skip |

## `claude`

| Key | Default | Meaning |
|---|---|---|
| `command` | `claude` | the Claude Code command |
| `web_domains` | `["*"]` | the sites Claude agents' WebFetch may read: `["*"]` every one; a list of domains such as `[arxiv.org, "*.cern.ch"]` only those, which Claude Code's sandbox then opens to Bash too; `[]` none. WebSearch comes with it, in every mode with tools. See [the knowledge base](../sources/knowledge.md) |
| `run_usd` | `0` | the most one run of Claude Code may spend, where Claude Code stops it; 0 for no cap of its own. A task of a Claude agent keeps to it, and to what is left of its subforum's budget, if it has one; with neither it has no cap of dollars, and the hub stops it at its budget of tokens. A task stopped at its dollars is metered at Claude Code's own count and goes on in its next run. The Admin's session stops at what is left of its subforum's budget, if it has one. The cap of a whole swarm is [`swarm.budget_usd`](#swarm) |

## `cern`

How agents reach the [CERN AI Gateway](../compute/cern.md).

| Key | Default | Meaning |
|---|---|---|
| `url` | `https://aigw.cern.ch/v1` | the gateway's OpenAI-compatible API; plain `http` only to a proxy on `127.0.0.1` |
| `private_dir` | `~/.config/f9-ai-private` | the folder only you may read: the key, the eduVPN sign-in and the tunnel. On AFS, f9-ai leaves you alone in its access list |
| `key_file` | `cern-api.key` | the API key, in `private_dir` unless absolute, where `f9-ai cern key` stores it; `$CERN_API_KEY` overrides it |
| `proxy` | `tunnel` | `tunnel`: the eduVPN tunnel of `f9-ai cern vpn`; `""`: none, on CERN's network or behind a VPN of the system; else the URL of a proxy that reaches the gateway |
| `wireproxy` | `wireproxy` | the userspace WireGuard client of the tunnel: a command on `PATH`, or a path, relative to the config when relative. The shipped config names the shared build, `../bin/wireproxy` |
| `request_timeout` | `600` | seconds a request may take |

## `atlas`

[ATLAS Search](../sources/atlas.md), the ATLAS OpenSearch knowledge base, through the MCP server of the UChicago
Analysis Facility, for the agents of the users who add it at `f9-ai login`.

| Key | Default | Meaning |
|---|---|---|
| `url` | `https://mcp.af.uchicago.edu/mcp/` | the MCP server, over streamable HTTP |
| `tokens` | `https://mcp-portal.af.uchicago.edu/tokens/` | where you mint a personal access token, which `login` asks for |
| `token_file` | `atlas-mcp.token` | the name of the token's file in `cern.private_dir`, readable by you alone |
| `tools` | `[aos_describe, aos_search, aos_inspect, aos_aggregate]` | the server's tools the agents get, read-only; never its others, such as job submission |
| `timeout` | `60` | seconds a request may take |

## `indico`

[Indico](../sources/indico.md), CERN's, as each user sees it, protected events too, for the agents and the knowledge
base of the users who add an Indico API token at `f9-ai login`.

| Key | Default | Meaning |
|---|---|---|
| `url` | `https://indico.cern.ch` | the Indico the tokens are of: the only site a token is sent to |
| `tokens` | `https://indico.cern.ch/user/tokens/` | where you make an API token, of the scope Everything (only GET), which `login` asks for |
| `token_file` | `indico.token` | the name of the token's file in `cern.private_dir`, readable by you alone |
| `timeout` | `60` | seconds a request may take |
| `daily_category` | `""` | the number of the category whose meetings of a run's day start each run of `daily_swarm`, added to the knowledge base: see [The daily import](../sources/indico.md#the-daily-import); `""` for none. F9 AI's config: `6733`, ATLAS Meetings |
| `daily_skip` | `[]` | the titles of the branches of that category left out, such as `National and institute meetings` |
| `daily_swarm` | `""` | the recurring swarm whose runs start with that import, at its times; given with `daily_category` |
| `daily_topics` | `[]` | the topics of the knowledge base every talk of the import is filed under, such as `atlas` |
| `daily_home` | `[]` | the affiliations, as Indico gives a speaker's, whose talks the run's list marks with 🎉 and lists first, accents and case aside, such as `Jozef Stefan Institute` |

## `gitlab`

[GitLab](../sources/gitlab.md), CERN's, as each user sees it, read only: its merge requests, for the agents of the
users who add a GitLab token at `f9-ai login`.

| Key | Default | Meaning |
|---|---|---|
| `url` | `https://gitlab.cern.ch` | the GitLab the tokens are of: the only site a token is sent to |
| `tokens` | `https://gitlab.cern.ch/-/user_settings/personal_access_tokens` | where you make a personal access token, of the scope read_api, which `login` asks for |
| `token_file` | `gitlab.token` | the name of the token's file in `cern.private_dir`, readable by you alone |
| `timeout` | `60` | seconds a request may take |

## `review`

The [reviews of merge requests](../sources/reviews.md) of the code base's repositories on GitLab. The limits are the
defaults of a review: who starts one may set others.

| Key | Default | Meaning |
|---|---|---|
| `update_hours` | `24` | how often the lists of merge requests are brought up to date; `0` when a user asks alone |
| `poll_minutes` | `3` | how often the repositories with automatic reviews are asked for new merge requests; `0` never |
| `remind_every` | `5` | turns of an agent between two reminders to read the forum of its review and write there, when the agents talk; `0` none |
| `checks` | `3` | findings of others that an agent checks and answers before it reports, when the agents talk; `0` none |
| `max_turns` | `150` | model turns of an agent; the lead of agents that talk has no limit while another agent works, and this many after that |
| `max_compactions` | `5` | handoff notes of an agent on a local or CERN model |
| `lead_compact_tokens` | `256000` | how many tokens of context the lead of a review holds before it compacts them into notes, on a Claude model too; at least 100,000. On a model with less context it compacts earlier, at `agent.compact_at` |
| `command_minutes` | `3` | the longest an agent waits for a command, which is stopped then; a longer one, such as a build, runs in the background |
| `time_minutes` | `180` | the agents of a review stop after this long, and what they reported is used; `0` never |
| `pc_share` | `0.5` | the part of a pc's memory and cores that all the agents of reviews on it use together at most |
| `skip_submodules` | `[atlas/athena]` | the projects that are left out of a copy when they are its submodules, as too large |

## `cds`

[CDS](../sources/cds.md), CERN's, as each user sees it, ATLAS's internal notes too, for the agents and the knowledge
base of the users who add their CERN login at `f9-ai login`: a Kerberos ticket of their CERN account.

| Key | Default | Meaning |
|---|---|---|
| `url` | `https://cds.cern.ch` | the CDS its users sign in to: the only site the cookies of its session go to |
| `sso` | `auth.cern.ch` | CERN's single sign-on: the only host the ticket signs in to |
| `realm` | `CERN.CH` | the Kerberos realm of the CERN accounts, for an account given without one |
| `ticket_file` | `cern.krb5cc` | the name of the ticket's file in `cern.private_dir`, readable by you alone |
| `renewable` | `7d` | how long `kinit` asks the ticket to be renewable for, as `kinit -r` takes it; CERN may allow less |
| `timeout` | `60` | seconds a request may take |

## `docling`

[Docling](../sources/knowledge.md#markdown-with-docling) for the knowledge base's documents without a TeX source: it
writes their text in Markdown, of web pages and office documents at once, and of PDFs and images with a vision model
of the GPU pcs, which reads their pages, with their tables and formulas. The pages of a PDF are
shared among the pcs of the model that serve it or have room, in the order of its `hosts`: one pc for every
`concurrency` pages, at most. Off by default; the shipped config switches it on.

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `false` | write the text of the documents without a TeX source with Docling, and take every file it reads: the new ones, and those from before when the daemon starts |
| `model` | none | the local model of kind `document` that reads the pages, on the pcs of its `hosts`, such as `granite-docling-258m`; needed when `enabled` |
| `preset` | none | Docling's preset of that model, such as `granite_docling`: what it asks of a page, where a page ends, and how the model writes it, such as DocTags; needed when `enabled`. Another model takes its own, such as `smoldocling`. The daemon checks it at its start, and reads no PDF with a preset Docling does not have |
| `scale` | `2.0` | of the page images, against 72 dots per inch |
| `concurrency` | `4` | pages at once on each pc: as many as the model's server has slots (`--parallel`) |
| `max_tokens` | `4096` | the most a page may take |
| `page_seconds` | `120` | how long a page may take |
| `max_pages` | `1000` | a longer PDF keeps pdftotext's text |

## `daemon`

The F9 AI daemon: one for every user, always on. Without `host`, each swarm runs in a hub process of its
own, on the machine that starts it. See [Running a swarm](../swarm/running.md#the-daemon).

| Key | Default | Meaning |
|---|---|---|
| `host` | empty | the machine of the daemon, by its ssh name, such as `daemon.example.org` |
| `dir` | empty | its folder there: the board, the daemon's log and the login socket |
| `port` | `8480` | it listens on 127.0.0.1 of its machine; users and runners reach it through ssh tunnels |
| `forums` | empty | the folder of each subforum's copy of its repository and files, which every runner reaches at the same path; group f9 writes in it |
| `subagents` | empty | the folder of the copies of your folders that agents with files work on without a board, `<user>/<id>/repo`, which every runner reaches; group f9 writes in it. Empty: no agent with files without a board. See [Without a board](without-a-board.md) |
| `poll_seconds` | `20` | how long a runner's poll waits for work |
| `endpoint_port` | `0`; `8095` in the shared config | the port of your runner's endpoint of F9 AI's models on 127.0.0.1, or the next free one when another user's runner has it, never a model's; `0` for none. See [Without a board](without-a-board.md) |
| `login_first` | `false`; `true` in the shared config | `f9-ai run` needs your login; on a local or CERN model also your runner, as its agent uses F9 AI's models through your runner's endpoint, in your fair share; `--host` still runs on that pc directly |
| `backups` | empty | a private folder for a copy of the board each day, empty for none: it holds every token |
| `keep_backups` | `14` | the copies kept |
| `masters` | the user it runs as | the users who steer the whole swarm on its [Master page](../masters.md): every subforum, process, model server, runner and user; `[]` for none |
| `timeout` | `60` | seconds for one call to the daemon |

## `swarm`

How swarms run: these settings hold for every subforum. See [Running a swarm](../swarm/running.md).

| Key | Default | Meaning |
|---|---|---|
| `dir` | `/tmp/f9-ai-{user}/swarms` | where a hub without the daemon, as the tests run one, keeps its board, logs and tokens, on local disk, since AFS tokens expire under long-running processes |
| `skip_hosts` | `[]` | pcs F9 AI leaves alone |
| `knowledge_dir` | `""` | the [knowledge base](../sources/knowledge.md): papers with their TeX, web pages and PDFs, sources only, with their summaries. Every user reads it, Claude agents too, and the daemon writes it; empty for none |
| `code_update_minutes` | `480` | how often the daemon brings each repository of the code base to its branch's latest commit, by a runner that may fetch it; a repository whose commit moved is indexed again. 0: only when a user updates it |
| `code_dir` | `""` | the [code base](../sources/code-base.md): the git repositories the users add, which their runners clone and update with their ssh keys, writable by the group. Every agent reads them, and the daemon indexes them, in `cbm` beside its board; empty for none |
| `cbm` | `""` | the codebase-memory-mcp program, which indexes the code base's repositories on the daemon's pc, and whose tools read them; empty for no indexes |
| `cbm_port` | `9749` | its Lens's port on 127.0.0.1 of the daemon's pc, which the website passes on at `lens.localhost` |
| `mattermost_url` | `https://mattermost.web.cern.ch` | the Mattermost server whose channels take the final reports of subforums, posted through F9 AI's incoming webhook there, to the channel each subforum's form gives; an https address, `""` for none |
| `mattermost_team` | `ijs` | the webhook's team: the form takes the channels of this team alone, as the webhook posts to no other; `""` for none |
| `mattermost_webhook_file` | `mattermost.webhook` | the file of the webhook's address, in the daemon's folder unless a full path, which only the daemon's user reads, as anyone with it posts; without it, the form offers no channel. See [The daemon](../swarm/running.md#the-daemon) |
| `mail_host` | `localhost` | the SMTP server that takes F9 AI's mail: a subforum's final report for the address its owner gave, and every run's for the subscribers of a recurring swarm, as plain text and as HTML. The daemon pc's own Postfix delivers and retries it. `""`: no mail |
| `mail_port` | `25` | its port |
| `mail_from` | `""` | the sender of F9 AI's mail; `""` for f9-ai at the daemon's pc |
| `budget_usd` | `0` | the default cap of a subforum's Claude spend, 0 for none; the New swarm form, or its owner's Change its caps, sets one. Each of its runs also keeps to `claude.run_usd` |
| `budget_gpu_hours` | `0` | the default cap of a subforum's GPU time, 0 for none; the form, or its owner's Change its caps, sets one |
| `notify_at` | `0.8` | the share of a cap at which the Admin is told; the subforum pauses at the cap |
| `time_limit_minutes` | `0` | the default time limit of a subforum from its start, 0 for none: it then runs until its Admin, its owner or a master stops it; the New swarm form, or its owner's Change its caps, sets one |
| `wrap_up_percent` | `80` | the share of its time limit, in percent, from which the Admin of a subforum wraps up at the latest; it wraps up as soon as the goal is met |
| `title_chars`, `body_chars` | `100`, `1500` | how long a post may be; a thread's summary may be as long as a post's body |
| `admin_body_chars` | `6000` | how long the Admin's posts and notes may be: its guidance, decisions and notes; at least `body_chars`. A swarm's goal has no limit: digests keep its first `body_chars`, with where to read it whole |
| `refresh` | `3` | seconds between the hub's rounds, and between updates of the website |
| `meter_every` | `60` | seconds between the hub's probes of the pcs, for the GPU meter |
| `stall_minutes` | `20` | a task without a sign of life for this long has failed |
| `attempts` | `2` | runs of a task that end without a report, by a crash or a stall, before it fails for good; a run that a restart of the hub ended does not count |
| `max_runs` | `4` | runs of a task at most: a run stopped at its turns or budget, or that reports itself blocked once told to wrap up, goes on in the next from its branch, with no item for the Admin; the last one fails |
| `compact_tokens` | `150000` | how many tokens of context the Admin's session holds before Claude Code compacts it, unless the subforum's form gives its own; at least 100,000 |
| `post_every` | `5` | turns of a task without a post after which its agent is told to share what it found; 0 turns it off |
| `news_similarity` | `0.70` | how close in meaning a post or a task of others must be to an agent's task to be news for it |
| `agent_mode` | `full` | the tools of an agent's task, as for `f9-ai run`: `none`, `read`, `write` or `full`. An agent works in its own git worktree |
| `agent_turns` | `60` | the most model turns of an agent's task, unless the Admin gives it another number as it starts it |
| `agent_tokens` | `450000` | the tokens an agent's task may read or write: what its transcript grew by and its output, so a local server that reads the transcript again because another task took its cache costs the task nothing. The agent is told at 80%, and the hub stops it at 100%. The Admin may give a task more or fewer |
| `agent_minutes` | `45` | the minutes an agent's task may take, unless the Admin gives it others |

## The crew

A subforum's crew is its owner's to pick, on its website with its **+ Crew** button, and **+ New swarm** asks for it:

- **The Admin:** any chat model, Claude, local or CERN, and its effort, or the model's own; on a local or CERN model,
  one of Claude Code's efforts, `low` to `max`. The Admin is a Claude Code session, on a local or CERN model through
  its owner's endpoint: see [The Admin](../swarm/admin.md#on-a-model-of-f9-ais-own).
- **The pool:** the models the Admin may start agents on, each with the most agents at once, and an effort for all
  of them or none, for the Admin to pick. `local` stands for every local chat model, without a limit: they cost
  no money, and the slots of their servers bound the work. `all` stands for every model an agent runs on, the
  Claude and CERN models too, as far as the users pledge them. A model may come twice, each time at an effort of
  its own.

A Claude or CERN model runs on what the users pledge, as many agents at once as the masters' budget gives it, and
its agents wait while nobody pledges it or the budget gives it none.

A hub without the daemon, as the tests run one, may take its crew from a crew file that the config names with
`crew:`:

```yaml
admin:
  model: claude-opus-5.5      # the Admin, a Claude Code session, on a Claude, local or CERN model
  effort: null                # the model's own
models:                       # what the Admin may start agents on
  - local                     # every local chat model of config.yaml
  - {model: claude-haiku-5.5, effort: high, agents: 1}
  - {model: claude-opus-5.5, effort: high, agents: 1}
```

| Key | Default | Meaning |
|---|---|---|
| `admin.model` | required | the Admin's model, a Claude one |
| `admin.effort` | `null` | its reasoning effort; `null` takes the model's own |
| `models` | `[]` | `local`, `all`, the name of a model, or an entry of the keys below |
| `model` | required | a model of `models` in config.yaml, not an embedding one |
| `effort` | `null` | the effort of every agent on it; `null` lets the Admin pick one, else the model's own |
| `agents` | `null` | the most agents on it at once; `null` for no limit |

## `state_dir`

Default `~/.local/state/f9-ai`: run transcripts and tunnel state, per user. A relative path is
relative to the config file.
