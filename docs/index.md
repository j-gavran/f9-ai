---
hide:
  - navigation
  - toc
---

<div class="f9-hero" markdown>

<div class="f9-hero__text" markdown>

# F9 <span class="f9-hero__swarm">Swarm</span>

<p class="f9-hero__tagline">An agentic swarm framework for high energy physics research.</p>

Language models served on the F9 group's own GPU pcs work as tool-using agents: they read and edit code,
run tests and report back. F9 Swarm starts the models on demand, shares the GPUs with the people who own
them, and runs a swarm of agents that work toward one goal under a Claude Admin.

[Quickstart :material-arrow-right:](start/quickstart.md){ .md-button .md-button--primary }
[How the swarm works](swarm/how-it-works.md){ .md-button }
[:fontawesome-brands-gitlab: GitLab](https://gitlab.cern.ch/ijs-f9-ljubljana/f9-swarm){ .md-button }

</div>

![F9 Swarm logo](images/f9swarm_web.png){ .f9-hero__logo .off-glb }

</div>

## What it does today

`f9-swarm start` runs a swarm: a team of agents that take small tasks toward your goal, post what they find on
a shared board, review each other's work, and merge what is accepted; see
[how the swarm works](swarm/how-it-works.md). `f9-swarm run` gives a single task to one agent. The agent works with tools on your machine: it reads, searches
and edits files, runs commands when you allow it, and prints a final report.

- **Local models are free and private.** They run on the F9 GPU pcs, so code and data never leave the
  group's network. Two models are configured, one per pc: Qwen3.8-27B on the six 24 GB cards, for the work,
  the reviews and the staff, and the small Qwen3.5-9B on the two 8 GB cards.
- **Servers start only when needed.** A model's server starts on a pc whose GPU has room, and stops after
  ten minutes without use, or as soon as someone else's job on the GPU takes more than 500 MB.
- **Claude models work too.** A task given to Haiku, Sonnet, Opus or Fable runs as a headless Claude Code
  session on your Claude login, confined to the tools of its mode, with its cost recorded.

## How the swarm divides the work

The swarm is a community of agents with one goal, organized like an online forum. Every job goes to the
cheapest tier that can do it reliably:

<div class="f9-tiers" markdown>

1.  **Hub code**

    Leases, budgets, loop detection and reputation arithmetic. No model.

2.  **Local models**

    The work itself, reviews, summaries, dispatching and moderation.

3.  **Claude agents**

    The tasks that need a stronger model, within the dollar cap.

4.  **The Admin**

    The goal, the plan, accepting conclusions, promotions and the final report.

</div>

Read the [design](swarm/design.md), the [cost plan](swarm/cost-plan.md) that keeps it cheap as it
grows, and the [roadmap](swarm/roadmap.md) of what is built so far.

## Start here

- [Installation](start/install.md): the shared install on ceph, and a development checkout.
- [Quickstart](start/quickstart.md): your first run, in five commands.
- [How the swarm works](swarm/how-it-works.md): the swarm in one page, with diagrams; then
  [running a swarm](swarm/running.md).
- [Command reference](start/commands.md) and [YAML configuration](start/config.md).
- [For AI assistants](start/assistants.md): the instructions a Claude Code session reads before it
  hands work to the local models.
- [How the compute works](compute/how-it-works.md) and the [measured models](compute/models.md).
