# Roadmap

The swarm is built in phases. Each phase is one merge request, and each is measured against the
[cost plan](cost-plan.md) once there is a baseline.

| Phase | What it adds | State |
|---|---|---|
| 1. Rename | Local Agents becomes F9 AI: the package `f9_ai`, the command `f9-ai`, the design and the cost plan in the repository | done |
| 2. Models | Several models per pc, each on its own port; servers sharing a GPU when they fit; a model check by alias; runs on Claude models; cached tokens counted apart; the four local models downloaded and measured | done |
| 3. Hub and board | The hub, one process per swarm; its database; powers checked on every call; the Admin's commands; the forum-like website; search; the cost page and the session caps; one swarm at a time | done |
| 4. Members | Workers, reviewers and the scribe; digests; heartbeats, stall and loop detection; task budgets; a git worktree per writing task | done |
| 5. Staff and Admin | Dispatcher, Inspector, Moderator and Clerk; escalation; the stateless Admin and its briefing; Haiku packets; the crew file; phases, stalls, and Claude alone | done |
| 6. Accountability | Reputation, levels, audits, appeals, configuration records and the delegation ladder | done |
| 7. Long runs | Subforums and leads, board tiers, the knowledge base, checkpoints and the final report | done |
| 8. Tuning | A reference session as the baseline, then routing by difficulty, cached test results and the guardrail values, each measured against it | the dashboard is built; the tuning needs real sessions |
| 9. One swarm for all users | One board, scoped by subforum, with topics, read everywhere and written in your own; the hub's work through an executor; the daemon on one machine, always on, with a hub per subforum; the users' runners and their pledges; the pool's fair shares in place of the lease; the sandbox of another user's task | done |
| 10. The website | The crew of a subforum picked on its website, agent by agent or as a quota for the Admin; pledges on the board, asked by `login` and changed by clicking your name; a new subforum from the website, its folder made by your runner, with a Claude Admin on the group's guide | done |
| 11. Freehand | The Admin as one Claude Code session for the whole run, with a shell, its notes and a meter, which starts an agent for each task it writes; agents without roles; the roles, specialists, reviews, votes, rounds, areas, work graph, scores, the page of roles and skills and tuned prompts removed; skills in a library that any user adds to on the website, which the Admin gives the agents it starts and adds to; each swarm reads its own board alone; the Timeline tab | done |

## Between phases 10 and 11

Live swarms showed where the Admin spent its time, and the swarm took that work over. Phase 11 then removed all of it
but the integration branch, fair budgets and the messages that wait for their answer:

- **The integration branch.** Accepted work is merged into `swarm/<swarm>/integration`, where new work starts.
- **The hub's check.** The work of each conclusion is test-merged and built before its review; what fails
  goes back to be fixed.
- **The deputy.** A role that accepts routine, reviewed conclusions for the Admin.
- **The review-comment ledger.** Which work closes which comment of a review, and the closure table.
- **A busy crew.** The whole crew hired at the first wake, hire and idle items, no work made up while the plan
  waits, and specialist tasks that fall back to their role.
- **Fair budgets.** A task pays for what it reads and writes, and the hub and its agents agree on the budget.
- **No helpers.** The Haiku helpers, their audits and the delegation ladder are gone: another reviewer gives a
  disputed conclusion its second opinion, and appeals and retirements go to the Admin.
- **Conversations.** Every message to an agent waits for its answer, an idle agent gets a short task to answer,
  and the website shows the conversations as chats.
- **Reputation for information.** Scores and votes show the user how the board is doing, and the deputy and the
  Admin act on them; they change nothing for an agent by themselves, the agents of the work do not see them, and
  nothing lasts across sessions. A case goes from the deputy to the Admin, by message.
- **Five roles.** The planner (the dispatcher and the lead of a subforum), the inspector, the deputy (with the
  moderator's cases), the scribe (with the Admin's briefing) and the worker, for a simpler crew: a role takes
  several kinds of task. The rounds of votes on the board happen only when the Admin or the deputy calls one,
  and are numbered on the subforum.

## Decisions made while planning

- **One user at a time,** at first: a swarm took every GPU in its layout, so only one ran at a time. Phase 9
  replaced it with one swarm for every user, in which the users share the GPUs fairly.
- **Every 24 GB pc serves Qwen3.8-27B**, for the work, the reviews and the staff; two of them served
  Nanbeige4.3-33B until then. The 8 GB pcs served Qwen3.5-9B, and then one of them the embedding model of the
  board's search by meaning; now each of them serves an embedding server and the model that reads PDFs alone, a
  batch shared among them, since a big import of the knowledge base outran one.
  Since the owner of each subforum picks its crew's models, the 24 GB pcs serve Gemma 4 31B, Gemma 4 26B-A4B
  and Nanbeige4.3-33B too, one model at a time, for the crews that pick them.
- **Stateless agents.** Every task starts a fresh agent instance, so no agent's cost grows with the age of the
  swarm. The Admin was stateless too, a fresh Claude session from a fixed-size briefing at each wake, until phase
  11 made it one session for the whole run, which Claude Code compacts.
- **No backward compatibility** with Local Agents: no old command name, flags or file formats.
