# YAML Configuration

Every setting is in `config.yaml` at the root of the checkout. Use another file with `--config PATH` or
`$F9_SWARM_CONFIG`. Unknown keys are an error, so a typo does not go unnoticed. Command line options of
`run` override the `agent` section.

## `server`

How model servers run on the GPU pcs, shared by every local model. A host can override any key, see
[`hosts`](#hosts).

| Key | Default | Meaning |
|---|---|---|
| `binary` | required | the llama.cpp server, as seen from the pcs |
| `env` | `{}` | extra environment variables for the servers |
| `idle_timeout` | `600` | seconds without a connected client before a server stops |
| `startup_timeout` | `300` | seconds to wait for a model to load (the shipped config sets 600, a cold read from ceph on a busy pc is slow) |
| `poll_interval` | `10` | seconds between the supervisor's checks |
| `yield_to_others` | `true` | stop an idle server as soon as someone else's job uses the GPU |
| `max_gpu_used_mib` | `1000` | memory a GPU may have in use, by the desktop for example, and still count as free |
| `python` | `python3` | runs the supervisor on the pc, standard library only |
| `remote_dir` | `/tmp/f9-swarm-{user}` | the supervisor script, state and server logs on each pc |

## `ssh`

| Key | Default | Meaning |
|---|---|---|
| `options` | `[-o, BatchMode=yes, -o, GSSAPIAuthentication=yes, -o, ConnectTimeout=10]` | options of every ssh call |

## `models`

One entry per model, by name. The name is what `--model` and the rest of the config refer to.

### Local models

A local model runs in llama.cpp on the pcs it lists.

| Key | Default | Meaning |
|---|---|---|
| `backend` | `local` | |
| `family` | required | models of one family share blind spots, so the swarm never lets one review the other |
| `file` | required | the model file, as seen from the pcs |
| `port` | required | the port of its server on each pc, bound to `127.0.0.1` |
| `hosts` | required | the pcs that may serve it, best first |
| `args` | required | the server command line after the binary, with `{model}` (the file), `{port}` and `{name}` filled in |
| `kind` | `chat` | `chat` or `embedding` |
| `vram_mib` | `0` | the GPU memory its server takes, so that two small servers can share a GPU. `0` means the server needs the GPU to itself |
| `template_kwargs` | `{}` | sent to the chat template with every request, with `{effort}` filled in, such as `reasoning_effort` for Qwen or `enable_thinking` for Gemma |

Start each server with `--alias {name}`: a pc's server is used only when it serves the expected model,
by its alias or by the name of its file.

```yaml
models:
  gemma-26b:
    family: gemma
    file: /ceph/grid/home/atlas/jang/local_llm/google/gemma-4-26B-A4B-it-qat-q4_0-gguf/gemma-4-26B_q4_0-it.gguf
    port: 8082
    hosts: [pc18]
    vram_mib: 19500
    args: [--model, "{model}", --alias, "{name}", --host, 127.0.0.1, --port, "{port}",
           --jinja, -ngl, "99", -c, "262144", --parallel, "4"]
    template_kwargs: {enable_thinking: true}
```

### Claude models

A Claude model runs as a headless Claude Code session, see [Claude models](../compute/claude.md).

| Key | Default | Meaning |
|---|---|---|
| `backend` | | `claude` |
| `family` | required | `claude` |
| `id` | required | the model id, such as `claude-haiku-5-5` |
| `input_usd`, `output_usd`, `cache_read_usd` | `0` | prices in dollars per million tokens, for the cost meter |
| `effort` | `null` | the model's default reasoning effort: `low`, `medium`, `high`, `xhigh` or `max` |

### Which effort a Claude model uses

The first that is set wins:

1. `--effort` of `f9-swarm run`;
2. the `effort` of the role, such as `roles.admin.effort`, which applies on any of its models;
3. the `effort` of the model, such as `models.haiku.effort`;
4. `agent.effort`.

```yaml
models:
  haiku: {backend: claude, family: claude, id: claude-haiku-5-5, effort: low}
roles:
  admin: {rank: admin, kind: admin, models: [opus, fable], effort: high}  # high on both, whatever their own
```

## `hosts`

The GPU pcs, in the order used when several are equally good for a model that lists them in no
particular order.

| Key | Default | Meaning |
|---|---|---|
| `name` | required | the short name used everywhere else, such as `pc13` |
| `ssh` | required | the ssh destination, `host` or `user@host` |
| `server` | `{}` | keys of the `server` section that differ on this pc |

To add a pc, add it here and to the `hosts` of the models it should serve.

## `agent`

The defaults of `run`.

| Key | Default | Meaning |
|---|---|---|
| `model` | required | the model of a run, a name from `models` |
| `mode` | `read` | `none`, `read`, `write` or `full` |
| `max_turns` | `40` | the most model turns of a run |
| `max_tokens` | `32768` | the most output tokens of one turn |
| `effort` | `null` | the reasoning effort, for chat templates that read it and for Claude; the shipped config sets `medium` |
| `temperature` | `null` | `null` leaves it to the server |
| `compact_at` | `0.75` | trim old tool outputs when the context is this full |
| `request_timeout` | `1800` | seconds, a request may queue behind others |

## `tools`

| Key | Default | Meaning |
|---|---|---|
| `max_output_chars` | `30000` | tool output handed back to the model per call |
| `max_bash_timeout` | `900` | seconds |
| `guard` | `true` | block `git push`, `sudo`, `rm -rf /`, `find /` and similar in `bash` |
| `search_timeout` | `15` | seconds before `glob` or `grep` stops and returns what it found |
| `python` | `null` | the interpreter of `find_module`; `null` tries `$VIRTUAL_ENV`, then `.venv` in the working directory, then `python3` |
| `skip_dirs` | `.git`, `node_modules`, `.venv`, `build`, ... | directories `glob` and `grep` skip |

## `claude`

| Key | Default | Meaning |
|---|---|---|
| `command` | `claude` | the Claude Code command |
| `budget_usd` | `1.0` | the most one session may spend, Claude Code stops it there |

## `monitor`

| Key | Default | Meaning |
|---|---|---|
| `port` | `8765` | a free port is used instead when this one is taken |
| `runs_refresh` | `3` | seconds between updates of the runs on the page |
| `hosts_refresh` | `15` | seconds between host probes, shared by every open page |
| `host_refresh` | `5` | seconds between updates of an open host panel |

## `swarm`

How swarms run. See [Running a swarm](../swarm/running.md).

| Key | Default | Meaning |
|---|---|---|
| `dir` | `/tmp/f9-swarm-{user}/swarms` | where each swarm keeps its board, logs and tokens, on local disk: AFS tokens expire under long-running processes |
| `lease` | empty | the lease file on a shared filesystem that keeps it to one swarm at a time for the group; empty for no lease |
| `lease_stale` | `300` | seconds after which a lease its hub stopped renewing is free |
| `skip_hosts` | `[]` | pcs a swarm leaves alone; the shipped config leaves pc12 to the review bot |
| `max_hours` | `8` | a swarm stops after this long, below the lifetime of a Kerberos ticket |
| `budget_usd` | `5.0` | the default cap of a session's Claude spend |
| `budget_gpu_hours` | `10.0` | the default cap of a session's GPU time |
| `notify_at` | `0.8` | the share of a cap at which the Admin is told; the swarm pauses at the cap |
| `title_chars`, `body_chars` | `100`, `1500` | how long a post may be |
| `refresh` | `3` | seconds between the hub's rounds, and between updates of the website |
| `meter_every` | `60` | seconds between the hub's probes of the pcs, for the GPU meter |
| `roster` | `{}` | agents per role at the start; the shipped config has three workers, a reviewer and the scribe |
| `claude_fallback` | `true` | let a role fall back to its Claude models when no local slot is free; the shipped config sets `false` |
| `stall_minutes` | `20` | a task without a sign of life for this long has failed |
| `attempts` | `2` | tries of a task before it fails for good |
| `admin_mode` | `headless` | who plays the Admin: `headless`, a fresh Claude session the hub wakes when the inbox needs it, or `manual`, you; `start --admin` overrides it |
| `admin_wait_minutes` | `20` | how long an item waits, so that one wake handles several; blockers, challenged conclusions and a paused swarm wake the Admin at once |
| `admin_wakes_per_hour` | `4` | the most wakes in an hour; the rest wait |
| `admin_items` | `10` | inbox items in the Admin's briefing, most important first |

## `roles`

One entry per role of the swarm's agents, by name. See [Agents and tasks](../swarm/members.md).

| Key | Default | Meaning |
|---|---|---|
| `models` | required | the models that may play the role, cheapest first; Claude models only for `admin` and `helper`, whose last model takes the high-stakes cases |
| `rank` | `member` | the rank of its agents, which sets their [powers](#powers) |
| `kind` | `work` | what the role does: `admin` (the Admin's wakes), `helper` (the Haiku staff), or the kind of its tasks: `work`, `review`, `summary`, `dispatch`, `moderate` or `brief` (the Clerk's briefing of the Admin) |
| `mode` | `read` | the tools of its tasks, as for `f9-swarm run` |
| `max_turns` | `40` | the most model turns of a task |
| `task_tokens` | `50000` | tokens a task may process or generate, cache hits excluded |
| `task_minutes` | `30` | minutes a task may take |
| `effort` | `null` | the reasoning effort of its tasks, on any of its models; `null` takes the model's own effort, then that of the `agent` section |
| `prompt` | empty | what the role is for, added to the instructions of its agents |

## `powers`

What each rank may do, checked by the hub on every call. The ranks are `member`, `staff`, `lead` and
`helper`. The Admin's own powers cannot be given to any rank: setting the goal, approving the plan,
accepting or rejecting conclusions, promoting and retiring agents, large reallocations of compute,
pinning posts, stopping the swarm and signing off the final report.

| Power | Lets a rank |
|---|---|
| `post`, `message`, `report` | post on the board, send direct messages, finish its own task |
| `create_task`, `assign`, `nudge` | add tasks, assign them, and send instructions, also to all agents |
| `review` | endorse, challenge or flag a conclusion |
| `reject_post`, `lock_thread`, `mute_temporarily`, `small_reputation` | moderate |
| `settle_dispute`, `probation`, `hear_appeal`, `audit`, `review_retirement` | the work of the Haiku staff |
| `read_messages` | read every conversation, not only its own |

## `state_dir`

Default `~/.local/state/f9-swarm`: run transcripts and tunnel state, per user. A relative path is
relative to the config file.
