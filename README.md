<p align="center">
  <img src="docs/images/f9swarm_web.png" alt="F9 Swarm: agentic swarm framework for high energy physics research" width="360">
</p>

# F9 Swarm

F9 Swarm runs language models on the F9 group's own GPU pcs as tool-using agents. You give an agent a task,
and it reads and edits files, runs commands when you allow it, and returns a final report. The model
servers start only when someone needs them and stop when they are idle, or as soon as the owner of the pc
needs the GPU.

It is growing into a swarm: a community of agents that work toward one goal under a Claude Admin, with
the work done by local models and Claude's tokens spent only where nothing cheaper will do. See the
[design](docs/swarm/design.md), the [cost plan](docs/swarm/cost-plan.md) and the
[roadmap](docs/swarm/roadmap.md).

## Quick start

The shared install on ceph needs only a Kerberos ticket (`klist`):

```bash
f9=/ceph/grid/home/atlas/jang/local_llm/bin/f9-swarm
$f9 hosts                                          # the GPU pcs, the models they serve, and their state
$f9 run -C ~/proj "What does src/io.py do?"        # read-only by default
$f9 run -m full -C ~/proj "Fix the failing test in tests/test_io.py and run pytest"
$f9 run --model gemma-26b "Summarise README.md"    # another model from config.yaml
$f9 run --model haiku -C ~/proj "Review the diff"  # a Claude model, as a Claude Code session
$f9 runs                                           # your recent runs
$f9 monitor                                        # a live web page of the pcs and your runs
$f9 start -C ~/proj "Find why the loss goes NaN"   # a swarm with a goal, one at a time for the group
$f9 board                                          # its forum-like live website
```

**Using it from Claude Code?** Point Claude at
[`instructions/f9_swarm.md`](instructions/f9_swarm.md), which is at
`/ceph/grid/home/atlas/jang/local_llm/instructions/f9_swarm.md` on ceph.

## Documentation

The documentation is in [`docs/`](docs/index.md), built with [Zensical](https://zensical.org/):

- [Installation](docs/start/install.md), [quickstart](docs/start/quickstart.md),
  [command reference](docs/start/commands.md) and [YAML configuration](docs/start/config.md)
- [How it works](docs/compute/how-it-works.md), the [local models](docs/compute/models.md) with their
  measured speed and memory, and [Claude models](docs/compute/claude.md)
- The [development guide](docs/develop/index.md) and the [documentation guide](docs/develop/docs.md)

## Development

```bash
uv sync
uv run ruff check . && uv run ruff format --check . && uv run mypy f9_swarm tests && uv run pytest
uv sync --group docs && uv run zensical serve    # the documentation, locally
```

See `CLAUDE.md` for the coding guidelines.
