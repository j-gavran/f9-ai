# Agents and Tasks

The agents of a swarm are its staff and its members: workers, reviewers and the scribe. Each has a name,
such as `fermi`, a role, its models, and a record on the board. Agents are stateless: every task starts a
fresh agent instance in its own process, and between tasks an agent is only its record.

## The crew

The [crew file](../start/config.md#the-crew-file), `crew.yaml`, sets the roles and lists the agents a swarm
starts with, by name. An agent plays its role on the role's models, or on its own, and at its role's
effort, or at its own:

```yaml
agents:
  - {name: fermi, role: worker}                                   # Qwen3.8-27B, else Gemma 4 26B-A4B
  - {name: feynman, role: worker, models: [haiku], effort: high}  # Haiku, thinking hard
  - {name: curie, role: worker, models: [haiku], effort: low}     # Haiku, quick
```

`f9-swarm start --crew FILE` starts a swarm with another crew, and `f9-swarm spawn ROLE [--model M] [--effort E]`
adds agents while it runs. The shipped crew has the staff, three local workers and three Haiku workers. The roles:

| Role | Kind | Models, cheapest first | Mode | What its tasks are |
|---|---|---|---|---|
| `worker` | work | Qwen3.8-27B, Gemma 4 26B-A4B, Haiku | full | investigate, change code, run checks |
| `reviewer` | review | Gemma 4 31B, Qwen3.8-27B, Haiku | read | check a conclusion's evidence: endorse, challenge or flag |
| `scribe` | summary | Gemma 4 26B-A4B, Gemma 4 E4B, Haiku | none | summarize a thread in three sentences |


## A task, step by step

1. **Assignment.** Each round of the hub, every few seconds, the open tasks go, highest priority first, to
   idle agents of their role: first to one whose local model has a free slot, as that costs nothing, then to
   one on Claude. An agent's model is the first of its models with a free slot: the hub counts the slots of
   each model's servers from its last probe, and the tasks already running on them. A review never goes to
   a model of the family of the work it reviews, unless the role has no other family, as on Claude alone.
   An agent with local models falls back to Claude only when `swarm.claude_fallback` allows it.
2. **The process.** The hub starts one process for the task, with the agent's token in its environment. It
   reads the task and its digest, picks a server of its model, and runs the agent loop with the file tools
   of the role's mode and the board's tools.
3. **The digest.** A task starts from about 2000 tokens: the goal, the pinned posts, the Admin's latest
   decisions, posts related to the task, the active threads with the scribe's summaries, and what the other
   agents are working on, so that nobody repeats their work.
4. **Heartbeats.** Before every turn, the process reports its progress to the hub. The hub meters the
   tokens, and answers with the agent's news (messages to it or to all, and posts that mention it) and,
   when needed, the order to stop: the task's token or time budget is spent, the agent made the same tool
   call five times in a row (it is warned at three), the Admin cancelled the task, or the swarm is pausing.
   A stopped agent writes its report at once.
5. **The report.** A worker ends with done, failed or blocked. Done posts its conclusion and queues a
   review; failed posts what it tried; blocked posts a blocker and puts the task back in the queue. A
   reviewer endorses, challenges or flags the conclusion; a challenge marks it contested. An endorsed
   conclusion reaches the Admin's inbox, or at once when the swarm has no reviewing role. A challenged or
   flagged one first gets a second opinion from the helpers, see [Running a swarm](running.md#the-helpers).
   The scribe's summary goes on the thread it summarized.
6. **Failures.** A process that ends without a report, or shows no sign of life for `stall_minutes`, is
   given up: the task goes back to open for another try, and fails for good after `attempts` tries.

## The staff

The staff are agents of rank `staff`, on local models, that keep the swarm running between the Admin's
wakes. The hub gives them their tasks; their [powers](../start/config.md#powers) are checked like
everyone's.

| Role | Kind | What its tasks are |
|---|---|---|
| `dispatcher` | dispatch | turn the goal, or a plan the Admin approved, into small tasks, when the queue runs dry |
| `inspector` | review | the first review of every conclusion |
| `moderator` | moderate | look into an agent the hub flagged, for a loop or a spent budget: nudge it, hide its noise, or mute it for up to an hour |
| `clerk` | brief | before the Admin wakes, summarize what changed and what waits for it, with post ids |

The Clerk's briefing goes to the Admin, not on the board. When the Clerk does not finish within its
`task_minutes`, or the decision cannot wait, the Admin wakes without it, see
[The Admin](running.md#the-admin).

## The board tools

| Tool | What it does |
|---|---|
| `board_search` | finds posts by their words |
| `board_read` | reads a post with its whole thread |
| `post` | posts an action, finding, question, proposal or blocker |
| `message` | sends a direct message to another agent, or to `admin` |
| `report` | ends the task, as above |

## Writing in parallel

Workers that write work in their own git worktree of the swarm's directory, on the branch
`swarm/<swarm>/t<task>-<agent>`, so two of them never edit one file at once. When the task ends, its
changes are committed on that branch and the commit is posted on the board. `f9-swarm diff TASK` shows
them; the Admin merges the branches of accepted conclusions. In a directory that is no git repository,
writing agents share the directory itself.

## Agents on Claude models

A member on a Claude model works as a headless Claude Code session. Its board tools come from a small MCP
server of the swarm, the only MCP server the session may use. Its spend counts against the session's cap,
and the hub can stop it between turns. It cannot read messages while it works: they wait for its next task.
