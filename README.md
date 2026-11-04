# f9-swarm

`f9-swarm` runs locally served LLMs as tool-using agents. You give an agent a task, and it reads and
edits files, optionally runs shell commands, and returns a final report. It is growing into a swarm of such
agents working toward one goal, described in [`F9_SWARM.md`](F9_SWARM.md), with the cost plan in
[`COST_PLAN.md`](COST_PLAN.md).

The model servers run on the F9 GPU pcs and start only when someone needs them. `f9-swarm` picks a pc
whose server is ready or whose GPU has room, starts the server there if needed, and reaches it through an
ssh tunnel. A server stops by itself when nobody uses it, or when a colleague starts using the GPU.

The harness is not tied to one model. Every model is an entry in `config.yaml`: a local one is any GGUF
model served by llama.cpp with tool calling, and a Claude model runs as a headless Claude Code session.
Today the local models are Qwen3.8-27B, Gemma 4 31B, Gemma 4 26B-A4B and Qwen3-Embedding-0.6B.

```text
this machine                                 GPU pc (f9pc12 to f9pc18)
f9-swarm  -- ssh: probe, start ------->   remote.py supervisor, in screen, one per model
             -- ssh tunnel: chat -------->   llama-server on 127.0.0.1, one port per model
tools run here, on local files               binary and models read from /ceph
```

**Using it from Claude Code?** Point Claude at
[`instructions/f9_swarm.md`](instructions/f9_swarm.md). On ceph that file is at
`/ceph/grid/home/atlas/jang/local_llm/instructions/f9_swarm.md`.

## Shared install

Everyone runs the same checkout on ceph, with a venv built from the system Python:

```bash
/ceph/grid/home/atlas/jang/local_llm/bin/f9-swarm hosts
```

You need a Kerberos ticket (`klist`). No other setup is needed. Your run transcripts and tunnel state go
to `~/.local/state/f9-swarm`.

## Usage

```bash
f9-swarm run "What does src/foo.py do?"                         # mode read (default)
f9-swarm run -m write -C ~/proj "Add docstrings to utils.py"    # may create and edit files in ~/proj
f9-swarm run -m full  -C ~/proj -f task.md                      # may also run bash
f9-swarm run -m none "Explain X vs Y"                           # plain chat, no tools
f9-swarm run --resume 20261104-1058 "Follow-up instruction"     # continue a run (id prefix is enough)
f9-swarm run --model gemma-26b "Summarise README.md"            # another model from the config
f9-swarm run --model haiku -C ~/proj "Review the diff"          # a Claude model, as a Claude Code session
f9-swarm runs                                                   # your recent runs
f9-swarm hosts                                                  # state of every GPU pc, one line each
f9-swarm check                                                  # full report: GPU use, who uses it, who is logged in
f9-swarm monitor                                                # live web page of the hosts and your runs
f9-swarm server start pc18 | server stop pc18                   # start the servers of a pc, or stop yours
f9-swarm server start pc18 --model qwen-embed                   # only the server of one model
```

| mode    | tools                                                                              |
|---------|------------------------------------------------------------------------------------|
| `none`  | none                                                                               |
| `read`  | `read_file`, `list_dir`, `glob`, `grep`, `outline`, `find_module`, read-only `git`  |
| `write` | + `write_file`, `edit_file`, only inside the `-C` directory unless `--allow-outside` |
| `full`  | + `bash` (runs in the working directory, light command guard)                       |

* `outline` lists a Python file's classes, functions and methods with line ranges, or a Markdown file's
  headings, so the model reads only the part it needs.
* `find_module` finds where a Python module is installed, and its version, without importing it. It uses
  `tools.python`, else `$VIRTUAL_ENV`, else `.venv` in the working directory, else `python3`.
* `git` runs read-only subcommands (`status`, `diff`, `log`, `show`, `blame`, `grep`, ...) in the working
  directory, so reviews in `read` mode can see diffs and history.

Other flags of `run`: `--model NAME` picks the model (default `agent.model` in the config), `--host NAME` pins a run
to one pc, `--effort low|medium|high` sets the reasoning effort (default `medium`, from the config),
`--json` prints a machine-readable result, `-v` streams the model output to stderr and `-q` keeps stderr
quiet. Exit codes: `0` done, `1` error, `2` turn limit reached (a report is still printed), `130`
interrupted.

## Monitor

`f9-swarm monitor` serves a live page on `127.0.0.1` and prints its URL. The page shows every GPU pc
(server, GPU memory and load, who uses the GPU, who is logged in) and your runs (status, host, a progress bar of
turns against the turn limit, last tool call). Click a run to follow its timeline: the task, each model
turn with its reasoning and tool
calls, the tool outputs and the final report. A run whose process died shows as `lost`, and
`#run=ID` in the URL links straight to one run. The URL carries a secret token, because other users of
the same machine can reach `127.0.0.1` too. From another machine, forward the port with the `ssh -L`
command that the monitor prints.

## Configuration

Everything is set in [`config.yaml`](config.yaml): the GPU hosts, the server binary, the models, the idle
timeout, what counts as a busy GPU, the agent defaults, the tool limits, the Claude Code sessions and the
state directory. Each host can override any key of the `server` section. Command line flags override the
`agent` section. Use another file with `--config PATH` or `$F9_SWARM_CONFIG`.

Each entry under `models` is one model:

* A local model (`backend: local`, the default) has a `file`, the `hosts` that may serve it, best first, its
  own `port`, the server `args` and the GPU memory its server takes (`vram_mib`, 0 for a server that needs
  the GPU to itself). Two servers share a GPU when both fit, like the scribe model and the embedding model
  on pc18. `template_kwargs` go to the chat template with every request, such as `reasoning_effort` for
  Qwen or `enable_thinking` for Gemma, and `kind: embedding` marks an embedding model.
* A Claude model (`backend: claude`) has the model `id` and its prices, in dollars per million tokens, for
  the cost meter. It runs as a headless Claude Code session on your login, so it needs no API key.
* `family` groups models with the same blind spots, so that the swarm never lets one review the other.

To add a GPU pc, add a `name` and `ssh` entry under `hosts` and add the pc to the `hosts` of its models. The
pc needs `screen`, `python3` and `nvidia-smi`, and must see the binary and model paths.

## How it works

1. `f9-swarm` probes all hosts at once over ssh with `remote.py probe`. Each probe reports, for every
   model server of the pc, whether it answers, which model it serves and how many clients are connected,
   and for the GPU the memory in use and who uses it.
2. It ranks the hosts that list the run's model: an idle server first, then a server with a free slot next
   to someone else's request, then one that is starting, then a GPU with room, and last a server whose
   slots are all taken.
   Your own runs choose one at a time, under a lock in the state directory, and count your runs already
   placed on a pc as taking a slot there. So several runs started at once spread over the free slots:
   one per idle server first, then a second one per server. A resumed run prefers the pc it ran on, whose server still caches its prompt.
3. On a pc whose GPU has room it copies `remote.py` to `/tmp/f9-swarm-$USER` there and starts
   `remote.py supervise` in a detached `screen` session named after the port. The supervisor runs the
   server and stops it after `idle_timeout` seconds without a connected client, or when someone else's
   job starts using the GPU while the server is idle. The swarm's own servers, any process of the
   configured binary, do not count as someone else's job.
4. The tunnel runs from a free local port to the server port on the pc, and stays open for later runs.
5. The agent loop streams the model's replies, runs the tools it calls and saves the transcript after
   every turn. When the connection drops, for example because the server stopped during a long tool
   call, it starts the server again and continues.

All users share one server per model and pc, because the port of a model is fixed. A server is used only
when it serves the expected model, by its alias or by the name of its file. A server started by hand, like
the one on f9pc12 that also serves the `@f9service review` bot, is used but never stopped.

A run on a Claude model starts `claude -p` in the working directory, with the Claude Code tools of the run's
mode (`Read`, `Glob`, `Grep`, then `Edit` and `Write`, then `Bash`), no settings files, no MCP servers and
no permission prompts. The session is recorded in the run transcript like a local run, with its cost.
`claude.budget_usd` caps what one session may spend.

## Things to know

* Each server handles two requests at a time (`--parallel 2`), from one user or two, so two people share
  one GPU. A new run takes a free slot on a running server before it starts a server on another pc, and
  a third request waits. The 131k context is split, so each slot, and so each run, has 65,536 tokens.
  `f9-swarm` reads that size from the server and trims a run's history at 75 % of it.
  Measured on pc13: one request alone generates 46 tokens/s, two at once about 42 tokens/s each,
  1.8 times the throughput of one.
* It generates about 45 tokens/s. A small fix-and-test task takes 15 to 60 s at the default effort.
  Loading the model from ceph on a pc that has not cached it takes about 3 minutes.
* Past `compact_at` (75 %) of a slot's context, old tool outputs and reasoning are trimmed.
* `glob` and `grep` refuse to search a directory above the working directory, such as `/`, and stop after
  `search_timeout` seconds. A search of the whole filesystem walks `/afs`, `/cvmfs` and `/ceph` and never ends.
* The bash guard is a speed bump, not a sandbox: `full` mode can do anything your user can.
* Check the agent's work: read the diff and rerun the tests.

## Development

```bash
uv sync
uv run ruff check . && uv run ruff format --check . && uv run mypy src tests && uv run pytest
```

See `CLAUDE.md` for the coding guidelines.
