# f9-ai

F9 AI runs locally served LLMs as tool-using agents, gives the group's
models, knowledge base and code base to everyone's own tools, and runs swarms of agents that work toward one goal
under a Claude Admin: the design of a swarm is in `docs/swarm/design.md`, the cost plan in
`docs/swarm/cost-plan.md`. `f9-ai` picks a GPU pc for a model from `config.yaml`, starts its server there on
demand, reaches it through an ssh tunnel, runs the tools the model calls on the local machine and returns
the model's final report. A Claude model runs instead as a headless Claude Code session. A server stops by
itself when idle or when someone else needs the GPU. `check` and the Compute page of F9 AI's website
show the hosts, and `runs` the runs. Other people's assistants use it through `instructions/f9_ai.md`. Which models
run, and which role each plays, is configuration, not design: nothing in the code may depend on a model.

These guidelines trade speed for caution. For a trivial task, use judgment. Every rule is a
default, not a goal.

## Setup

Run everything through `uv` from the repo root: `uv sync` once, then `uv run f9-ai ...`.
Usage, commands and the design are in `docs/` (built with Zensical, see `docs/develop/docs.md`),
every setting is in `config.yaml`, with the roles of a swarm's agents. The specialists the Admin may hire are in
`specialists.yaml` and the agents' skills in `skills.yaml`, which a new subforum keeps a copy of. A subforum opens
on F9 AI's website, with a headless Admin the hub wakes; or its owner's Claude Code opens it, once they confirm
it in a dialog, picks its crew and plays the Admin, with the `swarm` tool of `f9-ai mcp`. A subforum's crew and each user's pledge are on F9 AI's board, set on its website (and the
pledge by `f9-ai login`), never in files.

- The shared install is this checkout on `/ceph/grid/home/atlas/jang/local_llm/f9-ai`, and
  everyone runs `/ceph/grid/home/atlas/jang/local_llm/bin/f9-ai`. A change here is live for all
  users at once, so run the checks before saving. The shared venv runs on uv's own Python 3.14 in
  `/ceph/grid/home/atlas/jang/local_llm/python`, never a system Python, so that `f9-ai` runs in the el9
  containers too. After a dependency change, rebuild it with
  `uv sync --python /ceph/grid/home/atlas/jang/local_llm/python/cpython-3.14-linux-x86_64-gnu/bin/python3.14 --group docs`.
- ssh to the GPU pcs needs a valid Kerberos ticket (`klist`). `uv run f9-ai hosts` shows the
  state of every pc.
- The GPU pcs are colleagues' workstations. Live tests start servers of up to 23 GB there: keep them
  short, and stop your servers with `server stop` afterwards. Runs on a Claude model cost money, keep their
  tests to a single small task.
- Run transcripts are in `~/.local/state/f9-ai/runs/<id>.json`. Read them to see what the model
  actually did. The supervisor log is `/tmp/f9-ai-$USER/server-<port>.log` on each pc, one per model.

## 1. Think before coding

**Do not assume. Do not hide confusion. Surface the tradeoffs.**

- Read enough of the surrounding module and its tests to understand what the change touches.
  Read more as the risk grows.
- State your assumptions. If the request has several readings or something is unclear, name
  exactly what and ask. Do not pick one silently.
- If a simpler approach exists, say so and push back.
- Model behaviour fails silently: a report that claims the tests passed, an edit applied twice, a tool
  output cut by truncation or elided by compaction. Check the transcript and the files, do not trust
  the report.

## 2. Simplicity first

**The minimum code that solves the problem. Nothing speculative.**

- No features, flags or "flexibility" nobody asked for.
- No helper with one caller, no base class with one subclass, no unused parameters.
- No error handling for cases that cannot happen.
- If 200 lines could be 50, rewrite it. Would a senior engineer call it overcomplicated?
- Simple must not mean slow. A slowdown needs a reason and a benchmark.

## 3. Surgical changes

**Touch only what you must. Clean up only your own mess.**

- Every changed line traces to the request.
- Do not "improve" adjacent code, comments or formatting. Do not refactor what is not broken.
- Match the existing style, even where you would write it differently.
- Remove the imports, variables and functions your change orphaned. Pre-existing dead code:
  mention it, do not delete it.
- Commit or push only when the author asks.

## 4. Goal-driven execution

**Turn the task into a check, then loop until it passes.**

- Fix a bug: write a test that reproduces it, then make it pass.
- Add validation: write tests for the invalid inputs, then make them pass.
- Refactor: the same tests pass before and after.
- Speed up: benchmark before and after, report both numbers.

For multi-step work, state a short plan first:

```text
1. <step> -> verify: <check>
2. <step> -> verify: <check>
```

A strong check lets you work alone. "Make it work" needs constant clarification.

## Style

- Each component has its own folder in `f9_ai/`: `agents/`, `compute/`, `swarm/`, `board_graph/`, `web/` and `cli/`.
  There is no `src/`.
- Prefer OOP for stateful components: keep state and the logic that uses it in one class
  (`Host`, `Tunnel`, `ModelClient`, `Tools`, `Agent`, `RunStore`, `Hub`, `Board`, `Crew`). Stateless helpers
  stay plain functions. Split classes across files rather than piling them into one.
- Keep it model-agnostic: no model names in code, prompts or identifiers. Server-specific extras
  (llama.cpp `timings`, `meta.n_ctx`, `chat_template_kwargs`) are optional, never required.
- Annotate every function. Use `list[int]` and `X | None`, never `List` or `Optional`.
- Absolute imports only. `from __future__ import annotations` only for a forward reference.
- Log with `from f9_ai.log import logger` and f-strings: `logger.info(f"...")`. Output meant
  for the user goes through `sys.stdout.write`, never `print`.
- Explicit `for` loops once a comprehension needs arithmetic, nesting or a condition. No clever
  one-liners like `next(iter(x.values()))`.
- Every setting lives in `config.yaml` (the crew's models, specialists and skills in their own files), as a dataclass next to the code that uses it (`ServerConfig`,
  `AgentConfig`, `ToolsConfig`). `__post_init__` casts and validates the YAML values, and unknown keys
  are an error. A new setting gets a default in the dataclass, a commented line in `config.yaml` and a
  row in `docs/start/config.md`. CLI flags are parsed in `cli.py` and override the `agent` section.
- The pages of the website are self-contained, with no external scripts, fonts or styles. The daemon binds
  to 127.0.0.1 and checks the token on every request, because transcripts contain users' code.
- `remote.py` runs on the GPU pcs with their system `python3`: standard library only, no imports from
  the package. It is also the only code that runs there, so keep it small.
- Runtime checks are `if` plus `raise`, never `assert`. Signal a failure by raising, not by
  returning `None`. A result that can legitimately be missing returns `X | None`.
- Inside a tool, raise `ToolError`. `Tools.call` turns it into `Error: ...` text for the model, so one
  bad tool call never stops a run.
- Error messages are short and concise: one sentence that names the bad value and what was wrong.
- No `try`/`except` unless you can handle the error right there. A broad `except Exception` only
  where one failure must not stop the run, such as tool dispatch or saving the transcript.
- Numpy-style docstrings, one line in imperative mood with single backticks. A `Parameters` block
  only when the signature is not enough. No semicolons or em dashes.
- Comments are short and say why.
- Python files are plain ASCII: write `->`, not arrows.
- One module, one job.

## Before saying done

- Tests cover the edges that bite: paths outside the working directory or through a symlink, broken
  symlinks, CRLF files, an empty or cut-off model reply, the turn limit, a resumed run.
- New tests go in `tests/`. Agent-loop tests use a fake model (`FakeModel` in `tests/test_agent.py`)
  and need no server.
- Document in `docs/` what a user can see: new or changed behaviour, commands, options and config
  keys (`docs/start/commands.md`, `docs/start/config.md`). Keep `README.md` to the quick start. When the
  command line or the behaviour other assistants rely on changes, update `instructions/f9_ai.md` too.
  Say what it does, why it is needed and how to use it, in short, plain sentences for a first-time
  reader. Internal changes need no docs unless they make existing docs wrong.

Check in proportion to the change:

- Python: `uv run ruff check .`, `uv run ruff format --check .`, `uv run mypy f9_ai tests` and the
  relevant `uv run pytest` pass. Run the narrowest tests first, then widen.
- The agent loop, the model client, the tunnel or the host handling: also a live run, for example
  `hosts` and a small fix-and-test task in a scratch directory with `run -m full`. Changes
  to `remote.py` need a real start on a pc with a free GPU (`server start`, then `server stop`). This needs a
  Kerberos ticket.
- Docs: `uv sync --group docs && uv run zensical build` builds without warnings, and reread the pages.
- Never claim a pass you did not see. If a check could not run (no ticket, server down or busy), say
  why.

Reread the diff as a stranger, then end with a short report:

- What changed, and why.
- What ran, and the result.
- What is unverified or risky.
- What you left out on purpose.
