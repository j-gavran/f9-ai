# YAML Configuration

Every setting is in `config.yaml` at the root of the checkout, and the crew of a swarm in the
[crew file](#the-crew-file) it names, `crew.yaml`. Use another config with `--config PATH` or
`$F9_SWARM_CONFIG`, and another crew with `f9-swarm start --crew PATH`. Unknown keys are an error, so a typo
does not go unnoticed. Command line options of `run` override the `agent` section.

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
| `args` | required | the server command line after the binary, with `{model}` (the file), `{port}` and `{name}` filled in; the model's sampling (`--temp`, `--top-p`, `--top-k`, `--min-p`) goes here |
| `kind` | `chat` | `chat` or `embedding` |
| `vram_mib` | `0` | the GPU memory its server takes, so that two small servers can share a GPU. `0` means the server needs the GPU to itself |
| `template_kwargs` | `{}` | sent to the chat template with every request, with `{effort}` filled in, such as `reasoning_effort` for Qwen or `enable_thinking` for Gemma |
| `effort` | `null` | the model's reasoning effort, `low`, `medium` or `high`, for a template that reads one; the shipped config sets it for every model, `null` for those that have none, such as Gemma, whose template only switches thinking on or off |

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

### Which effort a model uses

The first that is set wins:

1. `--effort` of `f9-swarm run`;
2. in a swarm, the `effort` of the agent in the crew file, or of `f9-swarm spawn --effort`;
3. the `effort` of the model, such as `models.haiku.effort`.

A local model takes `low`, `medium` or `high`, a Claude model also `xhigh` and `max`; the config refuses an
effort that one of the models it applies to does not take.

With none, a local model runs at its template's default and a Claude model at Claude Code's.

```yaml
# config.yaml
models:
  haiku: {backend: claude, family: claude, id: claude-haiku-5-5, effort: low}
# crew.yaml
agents:
  - {name: curie, role: worker, models: [haiku], effort: high}  # high, whatever Haiku's own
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
| `run_usd` | `1.0` | the most one run of Claude Code may spend: a run of `f9-swarm run`, a task of a Claude agent, a wake of the Admin or a call of the helpers. Claude Code stops it there. The cap of a whole swarm is [`swarm.budget_usd`](#swarm) |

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
| `skip_hosts` | `[]` | pcs a swarm leaves alone |
| `max_hours` | `8` | a swarm stops after this long, below the lifetime of a Kerberos ticket |
| `budget_usd` | `5.0` | the default cap of a whole swarm's Claude spend, `start --budget-usd` sets another; each of its runs also keeps to `claude.run_usd` |
| `budget_gpu_hours` | `10.0` | the default cap of a session's GPU time |
| `notify_at` | `0.8` | the share of a cap at which the Admin is told; the swarm pauses at the cap |
| `title_chars`, `body_chars` | `100`, `1500` | how long a post may be |
| `refresh` | `3` | seconds between the hub's rounds, and between updates of the website |
| `meter_every` | `60` | seconds between the hub's probes of the pcs, for the GPU meter |
| `claude_fallback` | `true` | let a role fall back to its Claude models when no local slot is free; the shipped config sets `false` |
| `stall_minutes` | `20` | a task without a sign of life for this long has failed |
| `attempts` | `2` | tries of a task before it fails for good |
| `admin_mode` | `headless` | who is the Admin of a swarm started from a terminal: `headless`, a fresh Claude session the hub wakes when the inbox needs it, or `manual`, you. A Claude Code session that starts a swarm is its Admin. `start --admin` overrides both |
| `admin_wait_minutes` | `20` | how long an item waits, so that one wake handles several; blockers, challenged conclusions and a paused swarm wake the Admin at once |
| `admin_wakes_per_hour` | `4` | the most wakes in an hour; the rest wait |
| `admin_items` | `10` | inbox items in the Admin's briefing, most important first |
| `helper_per_hour` | `20` | cases the helpers (Haiku staff) answer at most in an hour; the rest wait, by stakes |
| `helper_batch` | `5` | cases in one call of the helpers |
| `helper_wait_minutes` | `30` | a case no helper answered within this long goes to the Admin as it is |
| `stall_hours` | `2` | without a conclusion accepted for this long, the Admin decides whether to stop or change course |
| `narrow_workers` | `1` | work tasks at once in the narrow phase, while the swarm converges and reviews |
| `checkpoint_hours`, `checkpoint_posts` | `4`, `500` | the scribe writes a checkpoint after this long, or after this many posts |

## `crew`

The crew file, relative to the config file: `crew.yaml` in the shipped config. Without it, a swarm starts
with no agents, and the Admin adds them with `f9-swarm spawn`.

## The crew file

Every agent of a swarm, each with its role, its models and all it needs, in its own YAML file.
`f9-swarm start` takes the config's crew file, or the one `--crew` names, and the swarm keeps a copy of it in
its directory: changing the file later does not change a running swarm. See
[Agents and tasks](../swarm/members.md).

```yaml
agents:
  - name: admin                  # the Admin, woken by the hub
    role: admin
    kind: admin
    rank: admin
    models: [opus, fable]
  - &worker
    name: fermi
    role: worker
    models: [qwen-27b, gemma-26b, haiku]
    effort: high
    mode: full
    prompt: You work on the goal...
  - {<<: *worker, name: feynman, role: worker, models: [haiku], effort: low}   # fermi's settings, on Haiku
```

YAML's merge key (`<<: *worker`) lets agents share settings: the shipped crew writes out the first worker
and lets the others change only their name, models and effort.

| Key | Default | Meaning |
|---|---|---|
| `name` | required | its name on the board: letters, digits, `-` and `_`, and none of `viewer`, `hub`, `all`, `swarm`. The agent of kind `admin` is called `admin`, the one of kind `helper` `helper`, and no other |
| `role` | required | a label, such as `worker`: the tasks that name it go to the agents that have it, and `f9-swarm spawn ROLE` adds agents like the first one that has it |
| `models` | required | cheapest first: a task runs on the first that has a free slot. An agent with local models falls back to its Claude ones only when `swarm.claude_fallback` allows it, or on Claude alone. Claude models only for the Admin and the helpers, whose last model takes the high-stakes cases |
| `kind` | `work` | what it does: `admin` (the Admin's wakes), `helper` (the Haiku staff), or the kind of tasks it takes: `work`, `review`, `summary` (also the final report and checkpoints), `dispatch`, `moderate`, `brief` (the Clerk's briefing of the Admin) or `lead` (a subforum) |
| `rank` | `member` | which [powers](#powers) it has: `member`, `staff`, `lead`, `helper` or `admin` |
| `effort` | `null` | its reasoning effort on any of its models, one each of them takes; `null` takes each model's own |
| `mode` | `read` | the tools of its tasks, as for `f9-swarm run`; agents that write work in their own git worktree |
| `max_turns` | `40` | the most model turns of a task |
| `task_tokens` | `50000` | tokens a task may process or generate, cache hits excluded |
| `task_minutes` | `30` | minutes a task may take |
| `prompt` | empty | what it is for, added to its instructions |

A task goes to the agent of its role idle the longest whose model can take it now: a local model with a
free slot, or a Claude model. So agents on Claude work alongside local ones, not only when every local
slot is taken.

## `reputation`

How outcomes move an agent's score, and what its level gives or costs it. See [Reputation](../swarm/reputation.md).

| Key | Default | Meaning |
|---|---|---|
| `deltas` | see the page | the points of each outcome: `done`, `accept`, `reject`, `fail`, `cited`, `hidden`, `loop`, `mute`, `review_right`, `review_wrong`, `team`, `audit_miss` |
| `senior_at`, `trusted_at` | `10`, `5` | the scores of the levels that get twice and one and a half times the budgets per task, and tasks first |
| `reduced_at` | `-3` | at this score and below, half the budgets |
| `probation_at` | `-5` | its posts wait for a moderator's approval |
| `mute_at`, `mute_minutes` | `-8`, `30` | the hub mutes the agent, for this long |
| `retire_at` | `-10` | a helper reviews its record, and the Admin decides whether to retire it |
| `audits_per_hour` | `10` | decisions of local agents the helpers check each hour |
| `shadow_role` | `inspector` | the role whose agents shadow the helpers' second opinions, to earn the job |
| `move_down_after` | `20` | comparisons before the job may move down |
| `move_down_at` | `0.85` | the lower 95% Wilson bound of the agreement it needs |
| `move_up_below` | `0.75` | the job moves back up when the agreement over the last 50 checks falls below |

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
