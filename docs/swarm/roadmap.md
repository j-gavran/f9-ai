# Roadmap

The swarm is built in phases. Each phase is one merge request, and each is measured against the
[cost plan](cost-plan.md) once there is a baseline.

| Phase | What it adds | State |
|---|---|---|
| 1. Rename | Local Agents becomes F9 Swarm: the package `f9_swarm`, the command `f9-swarm`, the design and the cost plan in the repository | done |
| 2. Models | Several models per pc, each on its own port; servers sharing a GPU when they fit; a model check by alias; runs on Claude models; cached tokens counted apart; the four local models downloaded and measured | done |
| 3. Hub and board | The hub, one process per swarm; its database; powers checked on every call; the Admin's commands; the forum-like website; search; the cost page and the session caps; one swarm at a time | done |
| 4. Members | Workers, reviewers and the scribe; digests; heartbeats, stall and loop detection; task budgets; a git worktree per writing task | done |
| 5. Staff and Admin | Dispatcher, Inspector, Moderator and Clerk; escalation; the stateless Admin and its briefing; Haiku packets | staff, Clerk and the headless Admin done; Haiku packets next |
| 6. Accountability | Reputation, levels, audits, appeals, configuration records and the delegation ladder | |
| 7. Long runs | Subforums and leads, board tiers, the knowledge base, checkpoints and the final report | |
| 8. Tuning | A reference session as the baseline, then routing by difficulty, cached test results and the guardrail values, each measured against it | |

## Decisions made while planning

- **One user at a time.** A swarm takes every GPU in its layout, so only one swarm runs at a time. While
  it runs, other people's runs are refused, and the GPUs go back to everyone when it pauses or stops.
- **pc12 stays with the review bot.** Its server has one slot, so swarm work would delay the bot's
  reviews. The swarm's Qwen workers run on pc13, pc14 and pc16.
- **Stateless agents and Admin.** Every task starts a fresh agent instance, and every Admin wake starts a
  fresh Claude session from a fixed-size briefing, so no cost grows with the age of the swarm.
- **Haiku as single-shot calls.** The hub assembles each case for Haiku itself, so several cases share
  one call and its cached prefix, and cases nobody waits for can use the Batch API.
- **No backward compatibility** with Local Agents: no old command name, flags or file formats.
