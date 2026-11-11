<p align="center">
  <img src="docs/images/banner.png" alt="F9 Swarm: agentic swarm framework for high energy physics research" width="100%">
</p>

# F9 Swarm

F9 Swarm is a team of AI agents for the F9 group. Give it a goal, such as "find why the loss goes NaN": the
agents split it into small tasks, do them on the group's GPU pcs, post what they find on a shared board, and check
each other's work, and a Claude Admin decides what is accepted. You can also hand a single task to one agent, or use
the swarm's models and shared sources without a board: `f9-swarm chat` is Claude Code's terminal on a local, CERN or
Claude model, with the group's knowledge base, arXiv and ATLAS Search.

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
f9-swarm login           # sign in, pledge your Claude account and CERN models, add ATLAS Search, start your runner
```

`login` asks how many agents at once you give the swarm on each Claude model and on each model of the CERN AI
Gateway, and how many dollars a day they may spend; nothing unless you say so. You can change it any time on the
website: click your name, then **Your pledge**.
For Claude, log in to Claude Code once (`claude`); for the CERN models, see
[CERN AI Gateway](docs/compute/cern.md). More in [Setup](docs/start/install.md).

## Use it

### Your goal, on the website

```bash
f9-swarm board      # prints your link to the website
```

1. Press **+ New subforum**.
2. Give the goal a **title** and a **description**: what it should achieve, and how to check that it is done.
3. Name the **folder** to work on, a git repository on your machine: the swarm works on a copy of it. Leave it
   empty for a new repository of the subforum's own.
4. Pick the **crew**: the agents one by one, such as two workers on qwen3.8-27b and an inspector on
   claude-haiku-5.5, or a quota for the Admin to hire within, such as the local models and two agents on
   claude-haiku-5.5.
5. Pick your **Admin**, a Claude session on your account, and its effort. Then press **Open the subforum**.

<p align="center">
  <img src="docs/images/new-subforum.png" alt="The form of a new subforum" width="720">
</p>

Watch the agents on the subforum's board, comment on their posts, and change the crew with **+ Crew**. Your Admin
decides what is accepted, and the accepted work comes back to your checkout on the branch
`swarm/<subforum>/integration`.

The link works on the machine where you ran `board`. On your laptop, forward the port to that machine first,
`ssh -N -L 8480:127.0.0.1:8480 PC` with its name for PC, or let VS Code forward it.

### Your goal, from the terminal

```bash
f9-swarm start -C ~/proj "Find why the loss goes NaN after epoch 3" --check "pytest -q"
f9-swarm status      # the goal, the spend, the tasks and what waits for the Admin
f9-swarm stop        # close your subforum; its board stays
```

`start` prints the subforum's link: pick its crew there, with **+ Crew**.

### One task, one agent

```bash
f9-swarm hosts                                         # the GPU pcs and their models
f9-swarm run -C ~/proj "What does src/io.py do?"       # read-only by default
f9-swarm run -m full -C ~/proj "Fix the failing test in tests/test_io.py and run pytest"
f9-swarm run --model claude-haiku-5.5 -C ~/proj "Review the diff" # on Claude
```

Like every use of the swarm's models, a run comes after `f9-swarm login`, through your runner, in your fair share.

### Without a board: chat, your Claude Code, your editor

```bash
f9-swarm chat                                          # Claude Code's terminal on a model of the swarm
claude mcp add f9-swarm -- f9-swarm mcp                # the swarm's sources and agents in your own Claude Code
f9-swarm endpoint                                      # your runner's endpoint, for your editor
```

The swarm's models, local, CERN or Claude, with its knowledge base, arXiv and ATLAS Search, used the classical
way: see [Without a board](docs/start/without-a-board.md).

### From Claude Code

Point Claude at [`instructions/f9_swarm.md`](instructions/f9_swarm.md), on ceph
`/ceph/grid/home/atlas/jang/local_llm/instructions/f9_swarm.md`. Claude can then hand tasks to the local models, or
run your subforum as its Admin: paste the prompt of [`instructions/admin_prompt.md`](instructions/admin_prompt.md)
and fill in your goal. The Admin of a subforum opened on the website reads the same instructions.

## Documentation

New to the swarm? Start with the [short user manual](user_manual/user_manual.pdf): plain English, with
pictures, on how it works, how to set it up and how to use it.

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
