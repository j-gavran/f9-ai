# Using the F9 swarm

These instructions are for an AI coding assistant, such as Claude Code, working for a member of the
F9 group. They explain how to hand work to a local language model that runs on the group's GPU
workstations. Read them fully before the first use.

## What it is

`f9-swarm run` gives a task to a model served on the F9 GPU pcs. The default is Qwen3.8-27B on f9pc12,
f9pc13, f9pc14 and f9pc16; `--model` picks another one from the config, such as `gemma-26b` (Gemma 4
26B-A4B on f9pc18, fast) or `gemma-31b` (Gemma 4 31B on f9pc17). The model works on the task with tools,
on the machine where you run the command: it reads, searches and edits files, and in `full` mode runs
bash. When it is done it prints a final report.

- **It is free and private.** The model runs inside the institute, so code and data never leave the
  F9 network. That matters for unpublished analysis code and data.
- **It is weaker and slower than you.** It generates about 45 tokens/s, and a small task takes 15 s
  to a few minutes. Treat its result as a draft from a junior colleague, and check it.

Good tasks: bounded, mechanical work with a clear check. For example: review a diff (`read` mode has
read-only git), summarise what a file or module does, find every use of a function, add docstrings or
type hints, write unit tests for a small function, fix a failing test whose cause is local, or rename
something across a package.

Poor tasks: design decisions, subtle physics or statistics, large refactors across many files,
anything that needs the conversation's context, and anything outward-facing (pushing, emailing,
submitting jobs). Do those yourself.

## The command

```bash
/ceph/grid/home/atlas/jang/local_llm/bin/f9-swarm run [options] "task"
```

Below, `f9-swarm` means this path. Requirements:

- **A valid Kerberos ticket.** Everything goes over ssh with Kerberos. Check with `klist`. If the ticket
  is missing or expired, ask the user to run `kinit`, because you cannot type their password.
- **Python 3.14 at /usr/bin/python3.14.** All F9 pcs have it.

Before the first task, run `f9-swarm hosts`. It prints one line per GPU pc: its name, the models it may
serve, and its state:

| state | meaning |
|---|---|
| `qwen-27b up (...), 0 of 2 slot(s) in use` | ready, a run starts at once |
| `qwen-27b up (...), 1 of 2 slot(s) in use` | someone is using it, a run shares the server with them |
| `qwen-27b up (...), 2 of 2 slot(s) in use` | full, a run waits until a slot is free |
| `qwen-27b starting` | the model is loading |
| `servers stopped, GPU free` | a run starts a server here, which takes 1 to 5 minutes |
| `GPU busy ... by <user>` | a colleague is using the GPU, so this pc is skipped |
| `unreachable: ...` | ssh failed, usually a Kerberos problem |

`f9-swarm run` picks the pc by itself, among those that serve the run's model. It prefers one whose
server is ready, then one with a free slot next to someone else's run, then one whose GPU has room, and
last a full server. You do not need `--host` unless you want a specific pc.

`f9-swarm check` prints a fuller report per pc: each server, each GPU's memory, load and power, every
process on the GPU with its user, who is logged in, and whether a run of each model could use the pc.
Add `--json` for the same data as JSON. Use it when a run cannot find a host, or when the user asks who
is using the GPUs.

## Permission modes

| mode | what the model may do |
|---|---|
| `none` | nothing but answer from the task text |
| `read` (default) | read, list and search files, outline a file's classes and functions, find an installed Python module, read-only git (diff, log, show, blame) |
| `write` | also create and edit files, but only inside the working directory |
| `full` | also run bash commands in the working directory |

Use the least that does the job. Use `full` only when the model must run code or tests. Its bash
guard blocks `git push`, `sudo`, `rm -rf /` and a few others, but it is not a sandbox. Never use
`--allow-outside` or `--no-guard` unless the user asked for it.

## Writing the task

The model sees only the task text and the files it reads. It knows nothing of your conversation.

- Name the files or directories to look at, with paths relative to the working directory.
- Set `-C` to the directory the task is about. The model cannot search above it (for example `/`),
  so give other locations explicitly, such as the install path of a package it needs to read.
- Say what done means and how to check it, for example "run `pytest tests/test_io.py` and make it pass".
- Say what must not change, for example "do not edit the tests".
- Keep one goal per task. Split a big job into several runs.

## Running it

```bash
f9-swarm run -m full -C /path/to/repo --json "task"
```

- `-C DIR` sets the working directory. Writes are confined to it. The default is the current directory.
- The reasoning effort defaults to the model's own, `medium` for the default model. Pass `--effort high`
  for a hard task, which thinks longer and is slower, or `--effort low` for a trivial one.
- `--max-turns N` caps the model turns of a run (default 40).
- `--model NAME` picks the model. A Claude model, such as `haiku`, runs as a headless Claude Code
  session on the user's Claude login and costs money, so use it only when the user asks for it.
- `--json` prints a JSON object with `id`, `status`, `host`, `model`, `files_changed`, `cost_usd` and
  `final` (the report) on stdout. Progress lines go to stderr.
- Exit codes: `0` done, `2` turn limit reached (a report is still printed), `1` error, `130` interrupted.
- A task can take minutes, plus up to 3 minutes when a server has to start first. Run it in the
  background if your environment allows that, and keep working meanwhile.
- `--resume ID "follow-up"` continues a run with its full history, on the same pc when possible.
  `f9-swarm runs` shows your recent runs.
- `-f task.md` reads a long task from a file. `-` reads it from stdin.

## Letting the user watch

`f9-swarm monitor` serves a live web page of the GPU pcs and of the user's runs, with each run's
progress against its turn limit, its turns, tool calls and outputs. It runs until interrupted, so suggest that the user starts it in their
own terminal rather than starting it yourself. A run can be linked directly by adding `#run=ID` to the
URL it prints.

## Checking the result

Never pass the report on as fact. The model can claim that tests pass when they do not, or apply an
edit twice.

- Read the diff (`git diff`) of the files in `files_changed`.
- Rerun the tests or checks yourself.
- To see exactly what the model did, read the transcript in
  `~/.local/state/f9-swarm/runs/<id>.json`.

## Sharing the GPUs

The GPUs belong to colleagues' workstations, so be considerate.

- `f9-swarm` starts a server only on a pc whose GPU has room for it. A server stops by itself after 10
  minutes without clients, or as soon as someone else starts using the GPU while it is idle.
- Each server has two slots, so two people, or two runs, share one GPU, and a third request waits.
  Each run has a 64k-token context, and old tool outputs are trimmed past about 48k, so keep each
  task to one part of a job rather than a whole repository.
  You can start several runs at once, for example one per part of a review: they pick their pcs one
  at a time, one per idle server first, then a second one per server. Runs beyond the free slots wait,
  so do not start many more than that.
- `f9-swarm server stop HOST` stops only servers that you started. Never kill other people's servers.
  The server on f9pc12 was started by hand and also serves the GitLab review bot, so leave it alone.

## Being the Admin of a swarm

A swarm is a community of agents with one goal, for one user, using every GPU of the group. Start one only
when the user asks. Its hub wakes a headless Claude session as the Admin when a decision waits. With
`--admin manual` you are the Admin instead:

```bash
f9-swarm start --admin manual -C /path/to/repo "the goal"   # prints the board's URL: give it to the user
f9-swarm wait          # run it in the background; it returns when something waits for you
f9-swarm brief         # the state, the spend, what changed, and what waits most, with post and item ids
f9-swarm read POST     # a post with its whole thread
f9-swarm accept POST... --reason "..."   # or reject: every decision needs a reason the swarm reads
f9-swarm task "title" --detail "what done means" --role worker --priority 1
f9-swarm post guidance "title" --body "..." --pin
f9-swarm close ITEM --note "what was done"   # an item that needs no decision on a post
f9-swarm stop --reason "..."                 # when the goal is met, or no longer worth its cost
```

Accept a conclusion when a reviewer endorsed it and nothing on the board contradicts it. After each
decision, run `f9-swarm wait` again. The caps (`start --budget-usd`, `--gpu-hours`) pause the swarm; only
the user decides to raise them, with `f9-swarm budget`.

## Troubleshooting

- **`No host can serve <model>`**: every pc of that model is busy or unreachable. The message says why
  for each pc. Wait, try another `--model`, or do the task yourself.
- **`The GPUs are taken by <user>'s swarm`**: a swarm runs, and it has every GPU to itself until it
  stops. Only one swarm runs at a time for the whole group. Wait, use a Claude model with `--model`
  if the user agrees to the cost, or do the task yourself.
- **`ssh to ... failed: Permission denied`**: the Kerberos ticket is missing or expired. Ask the user to
  run `kinit`.
- **The server on a pc stopped while starting**: the error shows the end of the server log. The full
  log is `/tmp/f9-swarm-$USER/server-<port>.log` on that pc, where the port is that of the model.
- **Writes to `~/.local/state/f9-swarm` fail**: your home directory is on AFS and needs a token.
  `kinit` gives one, or `aklog` renews it.

The configuration, with the hosts, models, server commands, idle timeout and limits, is
`/ceph/grid/home/atlas/jang/local_llm/f9-swarm/config.yaml`. Pass your own copy with `--config` if
you need different settings.
