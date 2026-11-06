# Quickstart

Five commands take you from nothing to a finished run. They assume the shared install,
see [Installation](install.md).

## 1. Check the GPU pcs

```bash
f9-swarm hosts
```

One line per pc: its name, the models it may serve, and their state.

```text
pc12   f9pc12.ijs.si   qwen-27b             qwen-27b up (not managed by you), 0 of 1 slot(s) in use
pc13   f9pc13.ijs.si   qwen-27b             servers stopped, GPU free (15/24564 MiB used)
pc17   f9pc17.ijs.si   qwen-27b             servers stopped, GPU free (15/24564 MiB used)
pc18   f9pc18.ijs.si   qwen-27b             servers stopped, GPU free (15/24564 MiB used)
```

`unreachable` usually means your Kerberos ticket expired: run `kinit`.

## 2. Run a task

```bash
f9-swarm run -C ~/my/repo "What does src/io.py do? Name its public functions."
```

`f9-swarm` picks a pc that serves the model, starts the server there if needed, and runs the agent.
Progress goes to stderr, one line per model turn, and the final report to stdout. The default mode
`read` lets the agent read and search files, but not change them.

## 3. Let it change files

```bash
f9-swarm run -m full -C ~/my/repo "Fix the failing test in tests/test_io.py and run pytest to check."
```

`write` lets the agent edit files inside the working directory, `full` also lets it run commands.
Read the diff before you trust the report.

## 4. Look back

```bash
f9-swarm runs
f9-swarm monitor
```

`runs` lists your recent runs. `monitor` serves a live web page of the GPU pcs and your runs, with each
run's turns, tool calls and outputs. Open the URL it prints.

## 5. Free the GPUs

```bash
f9-swarm server stop pc13
```

Servers stop by themselves after ten minutes without use. Stopping yours earlier gives the GPU back to
its owner at once.

## Next

- Another model: `f9-swarm run --model qwen-9b "..."`. The models are listed in the
  [configuration](config.md#models).
- A Claude model: `f9-swarm run --model haiku "..."`, see [Claude models](../compute/claude.md).
- A model of the CERN AI Gateway: `f9-swarm run --model cern-glm-5.3-flash "..."`, once it is
  [set up](../compute/cern.md).
- Every command and option: the [command reference](commands.md).
