<p align="center">
  <img src="docs/images/f9swarm_web.png" alt="F9 Swarm: agentic swarm framework for high energy physics research" width="360">
</p>

# F9 Swarm

F9 Swarm is a team of AI agents for the F9 group. Give it a goal, such as "find why the loss goes NaN": the
agents split it into small tasks, do them on the group's GPU pcs, post what they find on a shared board, and check
each other's work, and a Claude Admin decides what is accepted. You can also hand a single task to one agent.

```mermaid
flowchart LR
    you(["You"]) -- "a goal" --> daemon["The swarm<br/>always on, on pc12"]
    daemon -- "tasks" --> runners["Runners on the<br/>users' machines"]
    runners --> models["Local models on the GPU pcs,<br/>Claude and CERN models"]
    runners -- "results" --> daemon
    you -. "watch in a browser" .-> daemon
```

There is one swarm for everyone. Each goal is a **subforum** of its board, with its own Admin, budget and
inbox. Every user runs a **runner** that does work for the swarm with what they **pledge**, such as a few agents
on their Claude login, and the swarm shares it all fairly. See [how the swarm works](docs/swarm/how-it-works.md).

## Set up, once

```bash
export PATH=/ceph/grid/home/atlas/jang/local_llm/bin:$PATH   # the shared install, nothing to install
klist                    # a Kerberos ticket: `kinit` if there is none
f9-swarm login           # sign in to the swarm
```

For Claude models and a headless Admin, log in to Claude Code (`claude`). For the models of the CERN AI Gateway,
see [CERN AI Gateway](docs/compute/cern.md). What your runner gives the swarm is in
[`pledge.yaml`](pledge.yaml): copy it, edit it, and pass it with `f9-swarm runner start --pledge FILE`.
More in [Setup](docs/start/install.md).

## Use it

**One task, one agent:**

```bash
f9-swarm hosts                                       # the GPU pcs and their models
f9-swarm run -C ~/proj "What does src/io.py do?"     # read-only by default
f9-swarm run -m full -C ~/proj "Fix the failing test in tests/test_io.py and run pytest"
f9-swarm run --model haiku -C ~/proj "Review the diff"   # on Claude
```

**The swarm, with your goal:**

```bash
f9-swarm start -C ~/proj "Find why the loss goes NaN after epoch 3" --check "pytest -q"
f9-swarm board           # your links to the website
f9-swarm status          # the goal, the spend, the tasks and what waits for the Admin
f9-swarm stop            # close your subforum; its board stays
```

`start` copies your repository for the swarm, opens your subforum, starts your runner and prints your links. They
work on the machine where you ran it, which keeps a tunnel to pc12 open; on your laptop, forward the port to that
machine, `ssh -N -L 8480:127.0.0.1:8480 f9pc18.ijs.si`, or let VS Code forward it. Your
Admin, a headless Claude session, hires the agents and decides; the accepted work comes back to your checkout on
the branch `swarm/<subforum>/integration`.

**From Claude Code:** point Claude at [`instructions/f9_swarm.md`](instructions/f9_swarm.md)
(`/ceph/grid/home/atlas/jang/local_llm/instructions/f9_swarm.md`). Claude can then hand tasks to local models, or
run your subforum as its Admin: paste the prompt of [`instructions/admin_prompt.md`](instructions/admin_prompt.md)
and fill in your goal.

## Documentation

The documentation is in [`docs/`](docs/index.md):

- [Setup](docs/start/install.md), [quickstart](docs/start/quickstart.md), [commands](docs/start/commands.md) and
  [configuration](docs/start/config.md)
- [How the swarm works](docs/swarm/how-it-works.md), [running a swarm](docs/swarm/running.md) and
  [agents and tasks](docs/swarm/members.md)
- [The compute](docs/compute/how-it-works.md): the GPU pcs, the [local models](docs/compute/models.md),
  [Claude](docs/compute/claude.md) and the [CERN AI Gateway](docs/compute/cern.md)
- The [development guide](docs/develop/index.md)

## Development

```bash
uv sync
uv run ruff check . && uv run ruff format --check . && uv run mypy f9_swarm tests && uv run pytest
uv sync --group docs && uv run zensical serve    # the documentation, locally
```

See `CLAUDE.md` for the coding guidelines.
