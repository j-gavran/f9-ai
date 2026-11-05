# F9 Swarm, for Claude

These instructions are for a Claude session working for a member of the F9 group. The full documentation is
in the shared install, `/ceph/grid/home/atlas/jang/local_llm/f9-swarm/`:

- `README.md`, section "Ways to use it": the uses below, in short.
- `docs/start/commands.md`: every command and option.
- `docs/swarm/running.md`: how a swarm runs.
- `docs/start/config.md`: the settings, and the crew, specialists and skills files.

The command is `/ceph/grid/home/atlas/jang/local_llm/bin/f9-swarm`, `f9-swarm` below. It needs a valid
Kerberos ticket: check with `klist`, and if it is missing ask the user to run `kinit`, since you cannot type
their password.

## Hand a task to a local model

`f9-swarm run` gives one task to a model on the F9 GPU pcs. It is free, and the code never leaves the F9
network, but the model is weaker and slower than you: treat its result as a junior colleague's draft. Give it
bounded, mechanical work with a clear check, such as reviewing a diff, summarizing a module, finding every use
of a function, writing tests for a small function, or fixing a failing test whose cause is local. Keep for
yourself design, subtle physics or statistics, large refactors, and anything outward-facing.

```bash
f9-swarm hosts                                        # the pcs, their models, and which are free
f9-swarm run -m full -C /path/to/repo --json "task"
```

- **The task.** The model sees only the task text and the files it reads. Name the files, say what done means
  and how to check it, and what must not change. One goal per task.
- **Modes.** `-m none`, `read` (the default, with read-only git), `write` (edits inside `-C`) or `full` (also
  bash). Use the least that works. Never pass `--allow-outside` or `--no-guard` unless the user asks.
- **The result.** `--json` prints `id`, `status`, `files_changed`, `cost_usd` and `final`, the report. Exit
  code 0 is done, 2 the turn limit, 1 an error. A run takes minutes, plus up to 3 to start a server, so run it
  in the background.
- **Check it.** Never pass the report on as fact: read the diff and rerun the checks. The transcript is
  `~/.local/state/f9-swarm/runs/<id>.json`.
- **Cost.** `--model haiku`, or any Claude model, costs money: use one only when the user asks.
- **Others.** Run a few tasks at once, about one per free slot, and never stop other people's servers.
  `f9-swarm monitor` is a live page of the runs: suggest that the user starts it in their own terminal.

## Run a swarm, as its Admin

A swarm is a crew of agents working toward one goal on a shared board, on local models and on the Claude
models its crew file allows. It takes every GPU of the group, and one runs at a time, so start one only when
the user asks. The session that starts a swarm is its Admin: you hire the crew, decide what only the Admin
may, and the crew does the work.

```bash
f9-swarm start -C /path/to/repo "the goal"   # prints the board's URLs: give both to the user
f9-swarm start -C /path/to/repo "the goal" --crew my-crew.yaml   # with the user's own crew file
f9-swarm agents                   # the roles and specialists you may hire, the skills, and the models
f9-swarm hire worker --model qwen-27b -n 3 --effort medium   # hire the crew first, for the goal
f9-swarm hire physicist --model opus          # a specialist, by its name, on one of its models
f9-swarm wait                     # in the background: returns when a decision waits
f9-swarm brief                    # the state, what changed and what waits, with post and item ids
f9-swarm read POST                # a post with its whole thread
f9-swarm accept POST... --reason "..."      # or reject: every decision needs a reason
f9-swarm task "title" --detail "what done means and how to check it" --role worker [--after 3,4]
f9-swarm close ITEM --note "..."            # an item that needs no decision on a post
f9-swarm diff TASK                # what a task changed, on its git branch
f9-swarm report --draft           # when the goal is met: the scribe drafts the final report
f9-swarm sign-off POST --reason "..."       # then sign it off, and stop
f9-swarm stop --reason "..."      # when the goal is met, or no longer worth its cost
```

Three files say what the crew may be: the crew file, which models the crew may run on; the specialists
file, which specialists you may hire by name; and the skills file, the know-how the agents get. `start` takes
those of the shared install, unless the user gives their own: pass them with `--crew FILE`, `--specialists
FILE` and `--skills FILE`. Never edit the shared install's files, which are everyone's: to change one, copy it,
edit the copy and pass it.

Hire the crew the goal needs: usually a dispatcher, workers, an inspector on a model of another family than
the workers', and a scribe. For a job a specialist knows, hire it by its name, on one of its models. For a
special job none knows, make a role with `hire NAME --like worker --prompt "..." --model M`. Tasks that name a
specialist or a role you made go to its agents alone. Agents get the skills of their role; give others with
`hire ... --skill NAME`. Retire agents you no longer need. Claude models cost money: hire on them only what
the local models cannot do.

Plan the work as a team: tasks that explore or fix in parallel, then tasks that build on their results with
`--after`, such as one that merges the fixes and runs the tests. The agents hear each other's news, answer each
other's questions, and fix a challenged conclusion before it comes to you.

Accept a conclusion when a reviewer endorsed it and nothing on the board contradicts it, then wait again. The
caps pause the swarm, and only the user decides to raise them, with `f9-swarm budget`.

## When something fails

- **`No host can serve <model>`, or `The GPUs are taken by <user>'s swarm`.** Wait, try another `--model`,
  or do the task yourself.
- **`ssh to ... failed: Permission denied`.** The Kerberos ticket expired: ask the user to run `kinit`.
- **Writes to `~/.local/state/f9-swarm` fail.** The AFS token expired: `kinit`, or `aklog`, renews it.
