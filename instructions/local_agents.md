# Using the F9 local agents

These instructions are for an AI coding assistant, such as Claude Code, working for a member of the
F9 group. They explain how to hand work to a local language model that runs on the group's GPU
workstations. Read them fully before the first use.

## What it is

`local-agent` gives a task to a model served on one of the F9 GPU pcs (today Qwen3.8-27B on f9pc12,
f9pc13, f9pc14, f9pc16, f9pc17 and f9pc18). The model works on the task with tools, on the machine
where you run the command: it reads, searches and edits files, and in `full` mode runs bash. When it
is done it prints a final report.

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
/ceph/grid/home/atlas/jang/local_llm/bin/local-agent [options] "task"
```

Below, `local-agent` means this path. Requirements:

- **A valid Kerberos ticket.** Everything goes over ssh with Kerberos. Check with `klist`. If the ticket
  is missing or expired, ask the user to run `kinit`, because you cannot type their password.
- **Python 3.14 at /usr/bin/python3.14.** All F9 pcs have it.

Before the first task, run `local-agent --hosts`. It prints one line per GPU pc:

| state | meaning |
|---|---|
| `server up (...), 0 of 2 slot(s) in use` | ready, a run starts at once |
| `server up (...), 1 of 2 slot(s) in use` | someone is using it, a run shares the server with them |
| `server up (...), 2 of 2 slot(s) in use` | full, a run waits until a slot is free |
| `server starting` | the model is loading |
| `server stopped, GPU free` | a run starts the server here, which takes 1 to 3 minutes |
| `GPU busy ... by <user>` | a colleague is using the GPU, so this pc is skipped |
| `unreachable: ...` | ssh failed, usually a Kerberos problem |

`local-agent` picks the pc by itself. It prefers one whose server is ready, then one with a free slot
next to someone else's run, then one with a free GPU, and last a full server. You do not need `--host` unless you want a specific pc.

`local-agent --check` prints a fuller report per pc: the server, each GPU's memory and load, every
process on the GPU with its user, who is logged in, and whether a run could use the pc. Add `--json`
for the same data as JSON. Use it when a run cannot find a host, or when the user asks who is using
the GPUs.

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
local-agent -m full -C /path/to/repo --json "task"
```

- `-C DIR` sets the working directory. Writes are confined to it. The default is the current directory.
- The reasoning effort defaults to `medium`. Pass `--effort high` for a hard task, which thinks longer
  and is slower, or `--effort low` for a trivial one.
- `--max-turns N` caps the model turns of a run (default 40). The old name `--max-steps` still works.
- `--json` prints a JSON object with `id`, `status`, `host`, `files_changed` and `final` (the report)
  on stdout. Progress lines go to stderr.
- Exit codes: `0` done, `2` turn limit reached (a report is still printed), `1` error, `130` interrupted.
- A task can take minutes, plus up to 3 minutes when a server has to start first. Run it in the
  background if your environment allows that, and keep working meanwhile.
- `--resume ID "follow-up"` continues a run with its full history, on the same pc when possible.
  `--list` shows your recent runs.
- `-f task.md` reads a long task from a file. `-` reads it from stdin.

## Letting the user watch

`local-agent --monitor` serves a live web page of the GPU pcs and of the user's runs, with each run's
progress against its turn limit, its turns, tool calls and outputs. It runs until interrupted, so suggest that the user starts it in their
own terminal rather than starting it yourself. A run can be linked directly by adding `#run=ID` to the
URL it prints.

## Checking the result

Never pass the report on as fact. The model can claim that tests pass when they do not, or apply an
edit twice.

- Read the diff (`git diff`) of the files in `files_changed`.
- Rerun the tests or checks yourself.
- To see exactly what the model did, read the transcript in
  `~/.local/state/local-agents/runs/<id>.json`.

## Sharing the GPUs

The GPUs belong to colleagues' workstations, so be considerate.

- `local-agent` starts a server only on a pc whose GPU is free. The server stops by itself after 10
  minutes without clients, or as soon as someone else starts using the GPU while it is idle.
- Each server has two slots, so two people, or two runs, share one GPU, and a third request waits.
  Each run has a 64k-token context, and old tool outputs are trimmed past about 48k, so keep each
  task to one part of a job rather than a whole repository.
  You can start several runs at once, for example one per part of a review: they pick their pcs one
  at a time, one per idle server first, then a second one per server. Runs beyond the free slots wait,
  so do not start many more than that.
- `local-agent --stop HOST` stops only a server that you started. Never kill other people's servers.
  The server on f9pc12 was started by hand and also serves the GitLab review bot, so leave it alone.

## Troubleshooting

- **`No host can serve the model`**: every GPU is busy or unreachable. The message says why for each pc.
  Wait, or do the task yourself.
- **`ssh to ... failed: Permission denied`**: the Kerberos ticket is missing or expired. Ask the user to
  run `kinit`.
- **The server on a pc stopped while starting**: the error shows the end of the server log. The full
  log is `/tmp/local-agents-$USER/server-8080.log` on that pc.
- **Writes to `~/.local/state/local-agents` fail**: your home directory is on AFS and needs a token.
  `kinit` gives one, or `aklog` renews it.

The configuration, with the hosts, model, server command, idle timeout and limits, is
`/ceph/grid/home/atlas/jang/local_llm/local-agents/config.yaml`. Pass your own copy with `--config` if
you need different settings.
