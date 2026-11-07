<p align="center">
  <img src="docs/images/banner.png" alt="F9 Swarm: agentic swarm framework for high energy physics research" width="100%">
</p>

# F9 Swarm

F9 Swarm is a team of AI agents for the F9 group. Give it a goal, such as "find why the loss goes NaN": the
agents split it into small tasks, do them on the group's GPU pcs, post what they find on a shared board, and check
each other's work, and a Claude Admin decides what is accepted. You can also hand a single task to one agent.

```mermaid
flowchart LR
    you(["You"]) -- "a goal" --> daemon["The swarm<br/>"]
    daemon -- "tasks" --> runners["Runners on the<br/>users' machines"]
    runners --> models["Local models on the GPU pcs,<br/>Claude and CERN models"]
    runners -- "results" --> daemon
    you -. "watch in a browser" .-> daemon
```

There is one swarm for everyone. Each goal is a **subforum** of its board, with its own Admin, crew, budget and
inbox. Every user **pledges** what their accounts give the swarm, such as a few agents on their Claude account,
and their **runner** gives it; the GPU pcs are everyone's. The swarm shares it all fairly. See
[how the swarm works](docs/swarm/how-it-works.md).

## Set up, once

```bash
export PATH=/ceph/grid/home/atlas/jang/local_llm/bin:$PATH   # the shared install, nothing to install
klist                    # a Kerberos ticket: `kinit` if there is none
f9-swarm login           # sign in, pledge your Claude account and CERN models, start your runner
```

`login` asks how many agents at once you give the swarm on each Claude model and on each model of the CERN AI
Gateway, and how many dollars a day they may spend; nothing unless you say so. You can change it any time on the
website: click your name.
For Claude, log in to Claude Code once (`claude`); for the CERN models, see
[CERN AI Gateway](docs/compute/cern.md). More in [Setup](docs/start/install.md).

## Use it

**The swarm, with your goal:** open the website and press **+ New subforum**.

```bash
f9-swarm board           # your link to the website
```

Give the goal a title and a description, the folder to work on, the crew and your Admin. The crew is yours to
pick: the agents one by one, such as two workers on qwen-27b and an inspector on haiku, or a quota for the Admin
to hire within, such as the local models and two agents on haiku. Your runner copies your repository for the
swarm; your Admin, a Claude session on your account at the effort you pick, steers the crew and decides. The
accepted work comes back to your checkout on the branch `swarm/<subforum>/integration`.

The link works on the machine where you ran `board`, which keeps a tunnel to pc12 open. On your laptop, forward
the port to that machine, `ssh -N -L 8480:127.0.0.1:8480 f9pc18.ijs.si`, or let VS Code forward it.

The same from the terminal:

```bash
f9-swarm start -C ~/proj "Find why the loss goes NaN after epoch 3" --check "pytest -q"   # then pick its crew
f9-swarm status          # the goal, the spend, the tasks and what waits for the Admin
f9-swarm stop            # close your subforum; its board stays
```

**One task, one agent:**

```bash
f9-swarm hosts                                       # the GPU pcs and their models
f9-swarm run -C ~/proj "What does src/io.py do?"     # read-only by default
f9-swarm run -m full -C ~/proj "Fix the failing test in tests/test_io.py and run pytest"
f9-swarm run --model haiku -C ~/proj "Review the diff"   # on Claude
```

**From Claude Code:** point Claude at [`instructions/f9_swarm.md`](instructions/f9_swarm.md)
(`/ceph/grid/home/atlas/jang/local_llm/instructions/f9_swarm.md`). Claude can then hand tasks to local models, or
run your subforum as its Admin: paste the prompt of [`instructions/admin_prompt.md`](instructions/admin_prompt.md)
and fill in your goal. The Admin of a subforum opened on the website reads the same instructions.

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
