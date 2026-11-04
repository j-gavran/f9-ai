# Command Reference

Every command reads the configuration from `config.yaml` in the checkout, from `$F9_SWARM_CONFIG`, or
from `--config PATH`. These options work with every command:

| Option | Meaning |
|---|---|
| `--config PATH` | the YAML configuration to use |
| `-v`, `--verbose` | stream the model's output to stderr |
| `-q`, `--quiet` | print only warnings and errors to stderr |

## `f9-swarm run`

Runs one agent on a task and prints its final report.

```bash
f9-swarm run [options] "task"
f9-swarm run [options] -f task.md
echo "task" | f9-swarm run [options] -
```

| Option | Meaning |
|---|---|
| `TASK` | the task text, `-` reads it from stdin |
| `-f`, `--task-file FILE` | read the task from a file, joined with `TASK` when both are given |
| `-m`, `--mode MODE` | what the agent may do: `none`, `read`, `write` or `full` (default from the config) |
| `-C`, `--workdir DIR` | the working directory of the tools (default: the current directory) |
| `--model NAME` | the model, a name from the config (default `agent.model`) |
| `--host NAME` | run on this pc only |
| `--resume RUN` | continue a run, given by id, id prefix or path, with its full history |
| `--max-turns N` | the most model turns of the run (default 40) |
| `--max-tokens N` | the most output tokens of one turn |
| `--effort LEVEL` | the reasoning effort: `low`, `medium` or `high` (default `medium`) |
| `--temperature T` | the sampling temperature (default: the server's) |
| `--allow-outside` | allow edits outside the working directory |
| `--no-guard` | turn off the guard that blocks destructive bash commands |
| `--json` | print a JSON object with `id`, `status`, `host`, `model`, `files_changed`, `cost_usd` and `final` |

The modes:

| Mode | Tools |
|---|---|
| `none` | none, the agent answers from the task alone |
| `read` | `read_file`, `list_dir`, `glob`, `grep`, `outline`, `find_module` and read-only `git` |
| `write` | also `write_file` and `edit_file`, inside the working directory only |
| `full` | also `bash`, in the working directory |

On a Claude model the same modes give the Claude Code tools `Read`, `Glob` and `Grep`, then `Edit` and
`Write`, then `Bash`.

Exit codes: `0` done, `1` error, `2` turn limit reached (a report is still printed), `130` interrupted.

## `f9-swarm runs`

Lists your twenty most recent runs, oldest first: id, status, pc, model, mode, turns and the first line
of the task.

## `f9-swarm hosts`

Probes every GPU pc at once and prints one line per pc: its name, ssh name, the models it may serve, and
what runs there.

## `f9-swarm check`

Prints a full report per pc: each model server and its slots, each GPU's memory, load and power, every
process on the GPU with its user, who is logged in, and whether a run of each model could use the pc.
`--json` prints the same as JSON.

## `f9-swarm monitor`

Serves a live web page of the GPU pcs and your runs on `127.0.0.1`, and prints its URL. The URL carries a
secret token, because other users of the machine can reach `127.0.0.1` too. From another machine, forward
the port with the `ssh -L` command the monitor prints. Stop it with ++ctrl+c++.

## `f9-swarm server`

Starts or stops the model servers of one pc.

```bash
f9-swarm server start pc18                    # every model of pc18
f9-swarm server start pc18 --model qwen-embed  # only one
f9-swarm server stop pc18
```

`start` prints the local URL of each server, through its ssh tunnel. `stop` stops only servers you
started. A server started by hand, like the review bot's on pc12, is never stopped.
