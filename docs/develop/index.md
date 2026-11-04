# Development Guide

## Setup

```bash
git clone ssh://git@gitlab.cern.ch:7999/ijs-f9-ljubljana/f9-swarm.git
cd f9-swarm
uv sync
```

Run everything through `uv` from the root of the checkout: `uv run f9-swarm ...`, `uv run pytest`.

## Checks

```bash
uv run ruff check . && uv run ruff format --check . && uv run mypy src tests && uv run pytest
```

Changes to the agent loop, the model client, the tunnel or the host handling also need a live run, such as
`uv run f9-swarm hosts` and a small fix-and-test task in a scratch directory with `run -m full`. Changes
to `remote.py` need a real start on a pc with a free GPU (`server start`, then `server stop`).

!!! warning "The GPU pcs are colleagues' workstations"
    Live tests start servers of up to 23 GB there. Keep them short, and stop your servers afterwards.
    The server on f9pc12 also serves the `@f9service review` bot: never stop or restart it without asking.

## Layout

| Path | What it is |
|---|---|
| `src/f9_swarm/cli.py` | the `f9-swarm` command |
| `src/f9_swarm/config.py` | loads and checks `config.yaml` |
| `src/f9_swarm/hosts.py` | the GPU pcs, their model servers, and placement |
| `src/f9_swarm/remote.py` | the supervisor that runs on the pcs, standard library only |
| `src/f9_swarm/tunnel.py` | the ssh tunnels to the servers |
| `src/f9_swarm/model.py` | the streaming chat client of a local server |
| `src/f9_swarm/agent.py` | the agent loop |
| `src/f9_swarm/tools.py` | the tools of the local agents |
| `src/f9_swarm/claude.py` | runs on Claude models, as headless Claude Code sessions |
| `src/f9_swarm/runs.py` | run transcripts |
| `src/f9_swarm/monitor.py`, `monitor.html` | the live web page |
| `instructions/f9_swarm.md` | the instructions for AI assistants |
| `docs/` | this documentation |

## Conventions

The full guidelines are in `CLAUDE.md`. In short:

- Model-agnostic: no model names in code, prompts or identifiers. Models are configuration.
- Every setting lives in `config.yaml`, as a dataclass next to the code that uses it, validated in
  `__post_init__`. Unknown keys are an error.
- Stateful parts are classes, stateless helpers plain functions. One module, one job.
- Every function is annotated, docstrings are numpy style.
- `remote.py` runs on the pcs with their system `python3`: standard library only.
- Tests use fakes, so they need no server: `FakeModel` for the agent loop, `tests/fake_server.py` for the
  supervisor and `tests/fake_claude.py` for Claude Code.
- Commit or push only when the author asks.
