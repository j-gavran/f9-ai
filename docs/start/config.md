# YAML Configuration

Every setting is in `config.yaml` at the root of the checkout. What the crew of a swarm may be is in three
files it names: the [crew file](#the-crew-file) `crew.yaml`, the [specialists file](#the-specialists-file)
`specialists.yaml` and the [skills file](#the-skills-file) `skills.yaml`. Use another config with
`--config PATH` or `$F9_SWARM_CONFIG`, and other files for a swarm with `f9-swarm start --crew PATH`,
`--specialists PATH` and `--skills PATH`. The shared install's files are everyone's: to change one for your
swarms, copy it, edit the copy and pass it. Unknown keys are an error, so a typo does not go unnoticed. Command
line options of `run` override the `agent` section.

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
| `yield_to_others` | `true` | stop an idle server as soon as the jobs of others take more than `others_max_mib` of the GPU |
| `max_gpu_used_mib` | `1000` | memory a GPU may have in use, by the desktop for example, and still count as free for a model with `vram_mib: 0` |
| `others_max_mib` | `500` | memory other users' jobs may take on a GPU, all together, with a server still starting and running next to them; a job whose memory the driver does not report counts as more |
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
| `vram_mib` | `0` | the GPU memory its server needs free to start, loading included, so that two small servers can share a GPU. `0` means the server needs the GPU to itself |
| `fallbacks` | `[]` | smaller contexts, each `{context, vram_mib}`, for a GPU with less free, such as one shared with a desktop or a small job: a server starts with the largest context the free memory holds, and its supervisor tries the next when it runs out of memory while loading. Needs `-c` in `args` |
| `template_kwargs` | `{}` | sent to the chat template with every request, with `{effort}` filled in, such as `reasoning_effort` for Qwen3.8 or `enable_thinking` for Nanbeige |
| `effort` | `null` | the model's reasoning effort, `low`, `medium` or `high`, for a template that reads one; the shipped config sets it for every model, `null` for those that have none, such as Nanbeige, whose template only switches thinking on or off |

Start each server with `--alias {name}`: a pc's server is used only when it serves the expected model,
by its alias or by the name of its file.

```yaml
models:
  nanbeige-33b:
    family: nanbeige
    file: /ceph/grid/home/atlas/jang/local_llm/bartowski/Nanbeige_Nanbeige4.3-33B-GGUF/Nanbeige_Nanbeige4.3-33B-IQ4_XS.gguf
    port: 8081
    hosts: [pc17, pc18]
    vram_mib: 24000
    args: [--model, "{model}", --alias, "{name}", --host, 127.0.0.1, --port, "{port}",
           --jinja, -ngl, "99", -c, "55296", --parallel, "1"]
    template_kwargs: {enable_thinking: true, preserve_thinking: true, tool_call_format: xml}
```

### Claude models

A Claude model runs as a headless Claude Code session, see [Claude models](../compute/claude.md).

| Key | Default | Meaning |
|---|---|---|
| `backend` | | `claude` |
| `family` | required | one of its own, such as `claude-haiku`: Claude models of different sizes review each other |
| `id` | required | the model id, such as `claude-haiku-5-5` |
| `input_usd`, `output_usd`, `cache_read_usd` | `0` | prices in dollars per million tokens, for the cost meter |
| `effort` | `null` | the model's default reasoning effort: `low`, `medium`, `high`, `xhigh` or `max` |

### Which effort a model uses

The first that is set wins:

1. `--effort` of `f9-swarm run`;
2. in a swarm, the `effort` of the agent: the one its entry of the crew file's `models` fixes, else the one the
   Admin hired it at;
3. the `effort` of the model, such as `models.haiku.effort`.

A local model takes `low`, `medium` or `high`, a Claude model also `xhigh` and `max`; the config refuses an
effort that one of the models it applies to does not take.

With none, a local model runs at its template's default and a Claude model at Claude Code's.

```yaml
# config.yaml
models:
  haiku: {backend: claude, family: claude-haiku, id: claude-haiku-5-5, effort: low}
# crew.yaml
models:
  - {model: haiku, effort: high, agents: 1}  # high, whatever Haiku's own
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
| `models` | `[]` | the local models `run` tries without `--model`, the first with a free slot. Claude models cost money, so `run` uses one only when `--model` names it |
| `mode` | `read` | `none`, `read`, `write` or `full` |
| `max_turns` | `40` | the most model turns of a run |
| `max_tokens` | `32768` | the most output tokens of one turn |
| `compact_at` | `0.75` | when the context is this full, the model writes handoff notes, and the run goes on from them |
| `max_compactions` | `3` | the handoff notes a run may write. A context full again after them ends the run with its report |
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
| `run_usd` | `1.0` | the most one run of Claude Code may spend: a run of `f9-swarm run`, a wake of the Admin or a call of the helpers. Claude Code stops it there. A task of a Claude agent may spend what its token budget needs at the model's prices, at least this and at most what is left of the swarm's money; a task stopped there is metered at Claude Code's own count and goes on in its next attempt. The cap of a whole swarm is [`swarm.budget_usd`](#swarm) |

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
| `read_dirs` | `[]` | directories Claude agents may read, not change, besides the working directory, such as the sources of the work; `start --read-dir` adds more. Local agents read anywhere |
| `max_hours` | `8` | a swarm stops after this long, below the lifetime of a Kerberos ticket |
| `budget_usd` | `5.0` | the default cap of a whole swarm's Claude spend, `start --budget-usd` sets another; each of its runs also keeps to `claude.run_usd` |
| `budget_gpu_hours` | `10.0` | the default cap of a session's GPU time |
| `notify_at` | `0.8` | the share of a cap at which the Admin is told; the swarm pauses at the cap |
| `title_chars`, `body_chars` | `100`, `1500` | how long a post may be |
| `admin_body_chars` | `6000` | how long the Admin's posts may be: its goal, guidance, decisions and notes; at least `body_chars`. Digests keep the first `body_chars` of a longer goal |
| `refresh` | `3` | seconds between the hub's rounds, and between updates of the website |
| `meter_every` | `60` | seconds between the hub's probes of the pcs, for the GPU meter |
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
| `answer_minutes` | `5` | a question of an agent that no other agent answered for this long becomes a task for a worker |
| `post_every` | `5` | turns of a task without a post after which its agent is told to share what it found; 0 turns it off |
| `discuss_minutes` | `10` | an idle agent gets a round on the board's new posts, to vote and reply, at most this often; a round gives way to a task that waits for the agent or its model; 0 turns the rounds off |
| `max_splits` | `3` | subtasks an agent may split off the task it works on, for others; 0 turns splitting off |
| `dispatch_minutes` | `2` | agents that do work and have nothing to take get tasks planned for them by the dispatcher at once, again after this long, and then less often while the plans leave them idle |
| `idle_minutes` | `5` | agents idle for this long raise an item for the Admin; 0 turns it off |
| `fallback_minutes` | `10` | a task for a specialist, or a role the Admin made, that waits this long with none of its agents free goes to an idle agent of the role it is like; 0 turns it off |
| `backlog_minutes` | `3` | ready tasks that no agent can take for this long, while the crew file has room for more agents, raise an item for the Admin to hire; 0 turns it off |
| `check` | `""` | the shell command that checks the work of each conclusion, merged onto the integration branch, such as its build and tests; `start --check` sets a swarm's own, and `f9-swarm checks --command` changes it while it runs. Empty: the hub only test-merges |
| `check_minutes` | `10` | a check that runs longer is stopped; its conclusion goes on to its review, which hears that the check ran out of time |

## `roles`

The roles the Admin hires agents for, by name. A role says what its agents do; the
[crew file](#the-crew-file) says which models they may run on, and the Admin picks for the goal, agent by
agent. For a special job, the Admin makes a role of its own, like one of these with a prompt of its own. See
[Agents and tasks](../swarm/members.md#the-crew).

```yaml
roles:
  worker:
    kind: work
    mode: full
    prompt: You work on the goal...
  inspector:
    kind: review
    rank: staff
    max_turns: 20
    prompt: You give every conclusion its first review...
```

| Key | Default | Meaning |
|---|---|---|
| the name | required | letters, digits, `-` and `_`, and none of `viewer`, `hub`, `all`, `swarm`, `admin` and `helper` |
| `kind` | `work` | the tasks its agents take: `work`, `review`, `summary` (also the final report and checkpoints), `dispatch`, `moderate`, `brief` (the Clerk's briefing of the Admin) or `lead` (a subforum) |
| `rank` | `member` | which [powers](#powers) its agents have: `member`, `staff` or `lead` |
| `mode` | `read` | the tools of its tasks, as for `f9-swarm run`; agents that write work in their own git worktree |
| `max_turns` | `40` | the most model turns of a task |
| `task_tokens` | `300000` | tokens a task may read or write: what its transcript grew by and its output, so a local server that reads the transcript again because another task took its cache costs the task nothing. The agent is told at 80%, and the hub stops it at 100%. The hub takes the roles again when the config file changes, so a change of the budgets holds from then on; the shipped roles are sized to the models' contexts |
| `task_minutes` | `30` | minutes a task may take |
| `prompt` | empty | what its agents are for, added to their instructions |

A task goes to the agent of its role idle the longest whose model can take it now: a local model with a
free slot, or a Claude model. So agents on Claude work alongside local ones, not only when every local
slot is taken.

## `crew`, `specialists` and `skills`

The crew, specialists and skills files, relative to the config file: `crew.yaml`, `specialists.yaml` and
`skills.yaml` in the shipped config. Without a crew file, the Admin has no models to hire agents on, a headless
Admin none to wake on, and there are no helpers. Without the others, there are no specialists and no skills.

## The crew file

What the crew of a swarm may run on, in its own YAML file: the models of the Admin and of the helpers, and
those the Admin may hire agents on. `f9-swarm start` takes the config's crew file, or the one `--crew` names,
and the swarm keeps a copy of it in its directory: changing the file later does not change a running swarm.
The same holds for the specialists and skills files. A file that is missing or wrong stops `start` with a line
that names it.

```yaml
admin:
  models: [opus, fable]       # the Admin; its last model takes the high-stakes wakes
helper:
  models: [haiku, sonnet]     # the helpers; their last model takes appeals and retirements
  effort: high
models:                       # what the Admin may hire agents on
  - local                     # every local chat model of config.yaml
  - {model: haiku, effort: high, agents: 1}
  - {model: opus, effort: high, agents: 1}
```

`admin` and `helper` take Claude models only:

| Key | Default | Meaning |
|---|---|---|
| `models` | required | cheapest first; the last takes the high-stakes cases: a challenged conclusion and the final report for the Admin, appeals and retirements for the helpers |
| `effort` | `null` | their reasoning effort; `null` takes each model's own |

Without `admin`, only a manual Admin (`start --admin manual`) runs a swarm; without `helper`, the helpers'
cases go to the Admin.

Each entry of `models` is `local`, the name of a model, or:

| Key | Default | Meaning |
|---|---|---|
| `model` | required | a model of `models` in config.yaml, not an embedding one |
| `effort` | `null` | the effort of every agent on it; `null` lets the Admin pick one, else the model's own |
| `agents` | `null` | the most agents on it at once; `null` for no limit |

## The specialists file

Specialists are roles for jobs that recur, which the Admin hires by name when the goal needs one. Each says
what its agents can do, which the Admin reads to pick them and its agents read as their job, and the models it
may run on. The Admin still makes up roles of its own for jobs no specialist knows.

```yaml
# specialists.yaml
physicist:
  description: >-
    Checks physics code and results: units and normalizations, cross sections and luminosity, kinematics,
    detector effects, and the statistics of fits and limits. Says what is wrong and why, with the numbers.
  models: [opus, local]
tester:
  description: >-
    Writes small tests that reproduce a bug before it is fixed, and tests the edge cases a change touches.
  models: [local]
```

Each key is the specialist's name, which its agents are named after (`physicist-1`), and which tasks give as
their role. It must differ from the roles of the config.

| Key | Default | Meaning |
|---|---|---|
| `description` | required | what its agents can do, in a sentence or two: the Admin's listing shows it, and it goes into the agents' instructions |
| `models` | required | the models it may be hired on: models of `models`, or `local` for every local chat model. The crew file still caps the agents on each model, so the Admin hires a specialist on the models both allow |
| `like` | `worker` | the role of the config whose kind of tasks, tools and budgets it has: `inspector`, say, for a specialist that reviews |

## The skills file

Skills are know-how for the agents: commands, checks and pitfalls of a kind of work. A skill goes into the
instructions of every agent of the roles and specialists it names, and the Admin may give it to any agent it
hires, with `hire --skill`.

```yaml
# skills.yaml
torch-nan:
  description: Find where a PyTorch loss or gradient turns NaN or infinite.
  agents: [ml-engineer]
  instructions: |
    Reproduce on a small batch with a fixed seed (`torch.manual_seed`), on the CPU if the GPU is busy.
    `torch.autograd.set_detect_anomaly(True)` names the operation whose backward made the NaN.
```

Each key is the skill's name.

| Key | Default | Meaning |
|---|---|---|
| `description` | required | what it is for, in a line: the Admin's listing shows it |
| `instructions` | required | the know-how itself. Keep it short: it goes into the prompt of every agent that has it |
| `agents` | `[]` | the roles of the config and the specialists whose agents have it, from the moment they are hired |

`local` stands for every local chat model of config.yaml, without a limit: they cost no money, and the slots
of their servers bound the work. An entry of its own for a local model takes its place, such as
`{model: nanbeige-33b, agents: 2}`. A model may come twice, each time at an effort of its own:
`{model: haiku, effort: low, agents: 2}` and `{model: haiku, effort: high, agents: 1}`. On Claude alone
(`start --claude-only`), the Admin hires on the Claude models only.

## `reputation`

How outcomes move an agent's score, and what its level gives or costs it. See [Reputation](../swarm/reputation.md).

| Key | Default | Meaning |
|---|---|---|
| `deltas` | see the page | the points of each outcome: `done`, `accept`, `reject`, `fail`, `cited`, `hidden`, `loop`, `mute`, `review_right`, `review_wrong`, `team`, `contributed`, `audit_miss`, `upvoted`, `downvoted` |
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
| `vote` | vote on the posts of others, up or down |
| `create_task`, `assign`, `nudge` | add tasks (a member: a few subtasks of the task it works on), assign them, and send instructions, also to all agents |
| `review` | endorse, challenge or flag a conclusion |
| `reject_post`, `lock_thread`, `mute_temporarily`, `small_reputation` | moderate |
| `settle_dispute`, `probation`, `hear_appeal`, `audit`, `review_retirement` | the work of the Haiku staff |
| `read_messages` | read every conversation, not only its own |

## `state_dir`

Default `~/.local/state/f9-swarm`: run transcripts and tunnel state, per user. A relative path is
relative to the config file.
