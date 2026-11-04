# local-agents

`local-agent` runs a locally served LLM as a tool-using sub-agent. You give it a task, and it reads and
edits files, optionally runs shell commands, and returns a final report. It was built so that Claude Code
can hand work off to the local model, but it works just as well run by hand.

The harness is not tied to one model. It talks to any OpenAI-compatible chat server with tool calling.
Today that is Qwen3.8-27B (Q4 GGUF) served by llama.cpp on **f9pc12**.

```text
model server (f9pc12, 127.0.0.1:8080)  <--ssh tunnel-->  local-agent  -->  tools run here, on local files
```

* The tools run on the machine where you start `local-agent`, against its filesystem. `/data0` is not
  shared between the pcs.
* The ssh tunnel (`127.0.0.1:18080` to f9pc12:8080) logs in with your Kerberos ticket. It is opened on
  first use and left running for later runs. If it fails, check `klist` and `.state/tunnel.log`.

## Setup

```bash
git clone ssh://git@gitlab.cern.ch:7999/ijs-f9-ljubljana/local-agents.git
cd local-agents
uv sync
uv run local-agent --tunnel status
```

From another directory, run it with `uv run --project /path/to/local-agents local-agent ...`. The tools
work in the current directory unless you pass `-C`.

## Usage

Inside the repo, prefix these with `uv run`, or activate `.venv` first.

```bash
local-agent "What does src/foo.py do?"                          # mode read (default)
local-agent -m write -C ~/proj "Add docstrings to utils.py"     # may create and edit files in ~/proj
local-agent -m full  -C ~/proj -f task.md                       # may also run bash
local-agent -m none "Explain X vs Y"                            # plain chat, no tools
local-agent --resume 20261104-1058 "Follow-up instruction"      # continue a run (id prefix is enough)
local-agent --list                                              # recent runs
local-agent --tunnel status|start|stop
```

| mode    | tools                                                                              |
|---------|------------------------------------------------------------------------------------|
| `none`  | none                                                                               |
| `read`  | `read_file`, `list_dir`, `glob`, `grep`                                            |
| `write` | + `write_file`, `edit_file`, only inside the `-C` directory unless `--allow-outside` |
| `full`  | + `bash` (runs in the working directory, timeout up to 900 s, light command guard)  |

Useful flags:

* `--effort low|medium|high` sets the reasoning effort. The server default is `high`, and `medium` is
  much faster for routine work.
* `--max-steps N` limits the model turns (default 40).
* `--json` prints a machine-readable result on stdout.
* `-v` streams the model output to stderr, and `-q` keeps stderr quiet.
* `--base-url http://127.0.0.1:8080` talks to a server directly, for example on f9pc12 itself.

The final report goes to stdout and progress lines (`[agent] step N ...`) go to stderr. Exit codes: `0`
done, `1` error, `2` step limit reached (a report is still printed), `130` interrupted. Each run is
saved to `.state/runs/<id>.json` with the full transcript, the files changed and the status, and can be
resumed.

Environment variables `LOCAL_AGENT_SSH_HOST`, `LOCAL_AGENT_REMOTE_PORT` and `LOCAL_AGENT_LOCAL_PORT`
point the tunnel at another server.

## Things to know

* The server on f9pc12 handles one request at a time (`--parallel 1`) and is shared with the
  `@f9service review` merge request bot. Concurrent runs wait for each other.
* It generates about 45 tokens/s. A small fix-and-test task takes 15 to 60 s at `--effort medium`.
* The context is 131k tokens. Past about 75 % full, old tool outputs and reasoning are trimmed.
* The bash guard blocks `git push`, `sudo`, `rm -rf /` or `~`, and a few others. It is a speed bump,
  not a sandbox: `full` mode can do anything your user can.
* Check the agent's work: read the diff and rerun the tests. Its report is usually accurate, but it is
  still a small local model.

## Development

```bash
uv run ruff check . && uv run ruff format --check . && uv run mypy src tests && uv run pytest
```

See `CLAUDE.md` for the coding guidelines.
