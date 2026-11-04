# local-agents

`local-agent` runs a locally served LLM as a tool-using sub-agent. You give it a task, and it reads and
edits files, optionally runs shell commands, and returns a final report. It was built so that Claude Code
can hand work off to a local model, and it works just as well run by hand.

The model server runs on the F9 GPU pcs and starts only when someone needs it. `local-agent` picks a pc
whose server is ready or whose GPU is free, starts the server there if needed, and reaches it through an
ssh tunnel. The server stops by itself when nobody uses it, or when a colleague starts using the GPU.

The harness is not tied to one model. It talks to any OpenAI-compatible chat server with tool calling.
Today that is Qwen3.8-27B (Q4 GGUF) served by llama.cpp.

```text
this machine                                 GPU pc (f9pc12 to f9pc18)
local-agent  -- ssh: probe, start ------->   remote.py supervisor, in screen
             -- ssh tunnel: chat -------->   llama-server on 127.0.0.1:8080
tools run here, on local files               binary and model read from /ceph
```

**Using it from Claude Code?** Point Claude at
[`instructions/local_agents.md`](instructions/local_agents.md). On ceph that file is at
`/ceph/grid/home/atlas/jang/local_llm/instructions/local_agents.md`.

## Shared install

Everyone runs the same checkout on ceph, with a venv built from the system Python:

```bash
/ceph/grid/home/atlas/jang/local_llm/bin/local-agent --hosts
```

You need a Kerberos ticket (`klist`). No other setup is needed. Your run transcripts and tunnel state go
to `~/.local/state/local-agents`.

## Usage

```bash
local-agent "What does src/foo.py do?"                          # mode read (default)
local-agent -m write -C ~/proj "Add docstrings to utils.py"     # may create and edit files in ~/proj
local-agent -m full  -C ~/proj -f task.md                       # may also run bash
local-agent -m none "Explain X vs Y"                            # plain chat, no tools
local-agent --resume 20261104-1058 "Follow-up instruction"      # continue a run (id prefix is enough)
local-agent --list                                              # your recent runs
local-agent --hosts                                             # state of every GPU pc, one line each
local-agent --check                                             # full report: GPU use, who uses it, who is logged in
local-agent --monitor                                           # live web page of the hosts and your runs
local-agent --start pc13 | --stop pc13                          # start a server, or stop yours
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

Other flags: `--host NAME` pins a run to one pc, `--effort low|medium|high` sets the reasoning effort
(default `medium`, from the config),
`--json` prints a machine-readable result, `-v` streams the model output to stderr and `-q` keeps stderr
quiet. Exit codes: `0` done, `1` error, `2` turn limit reached (a report is still printed), `130`
interrupted.

## Monitor

`local-agent --monitor` serves a live page on `127.0.0.1` and prints its URL. The page shows every GPU pc
(server, GPU memory and load, who uses the GPU, who is logged in) and your runs (status, host, a progress bar of
turns against the turn limit, last tool call). Click a run to follow its timeline: the task, each model
turn with its reasoning and tool
calls, the tool outputs and the final report. A run whose process died shows as `lost`, and
`#run=ID` in the URL links straight to one run. The URL carries a secret token, because other users of
the same machine can reach `127.0.0.1` too. From another machine, forward the port with the `ssh -L`
command that the monitor prints.

## Configuration

Everything is set in [`config.yaml`](config.yaml): the GPU hosts, the server binary, model and command
line, the idle timeout, what counts as a busy GPU, the agent defaults, the tool limits and the state
directory. Each host can override any key of the `server` section. Command line flags override the
`agent` section. Use another file with `--config PATH` or `$LOCAL_AGENT_CONFIG`.

To add a GPU pc, add a `name` and `ssh` entry under `hosts`. The pc needs `screen`, `python3` and
`nvidia-smi`, and must see the binary and model paths.

## How it works

1. `local-agent` probes all hosts at once over ssh with `remote.py probe`. Each probe reports whether
   the server answers, how many clients are connected, the GPU memory in use and who uses it.
2. It ranks the hosts: an idle server first, then a server with a free slot next to someone else's
   request, then one that is starting, then a free GPU, and last a server whose slots are all taken.
   Your own runs choose one at a time, under a lock in the state directory, and count your runs already
   placed on a pc as taking a slot there. So several runs started at once spread over the free slots:
   one per idle server first, then a second one per server. A resumed run prefers the pc it ran on, whose server still caches its prompt.
3. On a pc with a free GPU it copies `remote.py` to `/tmp/local-agents-$USER` there and starts
   `remote.py supervise` in a detached `screen` session. The supervisor runs the server and stops it
   after `idle_timeout` seconds without a connected client, or when another process starts using the
   GPU while the server is idle.
4. The tunnel runs from a free local port to the server port on the pc, and stays open for later runs.
5. The agent loop streams the model's replies, runs the tools it calls and saves the transcript after
   every turn. When the connection drops, for example because the server stopped during a long tool
   call, it starts the server again and continues.

All users share one server per pc, because the server port is fixed. A server started by hand, like the
one on f9pc12 that also serves the `@f9service review` bot, is used but never stopped.

## Things to know

* Each server handles two requests at a time (`--parallel 2`), from one user or two, so two people share
  one GPU. A new run takes a free slot on a running server before it starts a server on another pc, and
  a third request waits. The 131k context is split, so each slot, and so each run, has 65,536 tokens.
  `local-agent` reads that size from the server and trims a run's history at 75 % of it.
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
