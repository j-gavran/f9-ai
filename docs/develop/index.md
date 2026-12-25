# Development Guide

## Setup

```bash
git clone ssh://git@gitlab.cern.ch:7999/ijs-f9-ljubljana/f9-ai.git
cd f9-ai
uv sync
```

Run everything through `uv` from the root of the checkout: `uv run f9-ai ...`, `uv run pytest`.

## Checks

```bash
uv run ruff check . && uv run ruff format --check . && uv run mypy f9_ai tests && uv run pytest
```

Changes to the agent loop, the model client, the tunnel or the host handling also need a live run, such as
`uv run f9-ai hosts` and a small fix-and-test task in a scratch directory with `run -m full`. Changes
to `remote.py` need a real start on a pc with a free GPU (`server start`, then `server stop`).

Changes to the daemon, the pool or the runner have tests that run a daemon and a runner in threads
(`tests/test_daemon.py`); a change that the live swarm should see needs `f9-ai daemon stop` and `start` on
the daemon's machine after the merge.

When the daemon is slow to answer, `kill -USR1 <pid>` on its machine has it write the stack of every thread to
`stacks.txt` in its folder (`daemon.dir`), and it goes on. Its log names each git command that took more than 10
seconds, and each hold of the board's lock, or wait for it, longer than 2 seconds, with the callers.

!!! warning "The GPU pcs are colleagues' workstations"
    Live tests start servers of up to 23 GB there. Keep them short, and stop your servers afterwards.

## F9 AI in code

```mermaid
flowchart LR
    cli["f9-ai<br/>(cli/)"] -- "login, start, act" --> daemon
    subgraph host ["daemon.py on the daemon's machine"]
        daemon["Swarm: HTTP, login socket"] --> hubs["a Hub per subforum<br/>hub.py · crew.py · admin.py · merges.py"]
        hubs --> board[("board.py<br/>one SQLite file")]
        hubs --> pool["pool.py<br/>PoolExecutor"]
    end
    pool -- "jobs" --> runner["runner.py<br/>on a user's machine"]
    runner --> member["member.py · wake.py<br/>agent processes"]
    member -- "API, through the runner" --> daemon
```

The hub decides and the executor runs: a `Hub` holds the logic of one subforum on its scoped part of the board
(`Board.scope`), and hands its processes and probes to an `Executor`. In the daemon that is a
`PoolExecutor`, which sends them to the runners; in most tests, the `LocalExecutor` runs them on the same machine.

## Layout

The package is `f9_ai/` at the root of the checkout, one folder per component.

| Path | What it is |
|---|---|
| `f9_ai/config.py` | loads and checks `config.yaml` and the crew file |
| `f9_ai/log.py` | progress logging |
| `f9_ai/cli/` | the `f9-ai` command: `main.py` parses it and runs single tasks, `swarm.py` has the swarm commands, `daemon.py` those of the daemon, your runner and the sign-in |
| `f9_ai/agents/` | one agent: the loop (`agent.py`), its tools (`tools.py`), the client of a local server (`model.py`), runs on Claude models (`claude.py`), run transcripts (`runs.py`) and the sandbox of another user's task (`sandbox.py`) |
| `f9_ai/compute/` | the GPU pcs and their model servers (`hosts.py`), the supervisor that runs on the pcs (`remote.py`, standard library only) and the ssh tunnels (`tunnel.py`) |
| `f9_ai/swarm/` | the F9 AI daemon (`daemon.py`), its pool of runners (`pool.py`) and a user's runner (`runner.py`), the link to the daemon and the sign-in (`link.py`), a user's subforums (`forums.py`), the hub of a subforum (`hub.py`), the board (`board.py`), the crew of agents (`crew.py`), where the work runs (`executor.py`), the Admin (`admin.py`), the process of one task (`member.py`) and of the Admin's session (`wake.py`), the board tools of an agent (`tools.py`), the Timeline (`timeline.py`), powers, the hub client (`client.py`), the settings of a crew and the skills (`specs.py`), and a subforum's folder (`lifecycle.py`) |
| `f9_ai/review/` | the reviews of merge requests: a review from its start to its comment (`reviews.py`), its settings (`plan.py`), what the agents are told (`prompts.py`), their copies of the repository (`copies.py`), the lines its findings go on (`lines.py`), the lists and reviews on disk (`store.py`), and the service account that posts (`service_account.py`) |
| `f9_ai/web/` | F9 AI's front page (`front.html`) and a subforum's board (`site.html`), with their shared styles (`site.css`) |
| `instructions/f9_ai.md` | the instructions for AI assistants |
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
