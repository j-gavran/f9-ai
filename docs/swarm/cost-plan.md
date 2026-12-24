# F9 AI: Cost Plan

This document is the plan for keeping the swarm cheap as it grows larger and runs longer. It builds on the [design](design.md), especially its delegation principle: every job goes to the cheapest tier that can do it reliably.

## Goal

**Every single call should cost about the same on day 30 as on day 1, and with 50 agents as with 5.**

The swarm should spend money in proportion to the progress it makes, never in proportion to how long it has run or how many agents it has.

## Where the cost comes from

| Source | What drives it | Grows with |
|---|---|---|
| Admin (Claude API) | Re-reading its session's context on every turn, up to the context at which it compacts | Age, up to the compaction |
| Claude agents (Claude API) | The tasks the Admin gives to Claude models | Size |
| Local GPUs | Context length (KV cache limits how many agents fit per GPU), tokens generated, idle power | Age and size |
| Waste | Duplicate work, agents spinning on stuck tasks, chatter | Faster than size |

Two kinds of growth cause the trouble:

- **Cost that grows with history.** Contexts, digests and the Admin's conversation get longer the longer the swarm runs.
- **Cost that grows faster than headcount.** DMs and the reports that come in for the Admin can grow faster than the number of agents.

The plan removes both.

The Admin's session and the Claude agents are the API bill; the crew's Claude agents are capped per model by the crew its owner picked, and by the masters' budget for the whole swarm, on the pledges. The Admin's session is the part that grows: every turn reads its whole context again, at the cache-read rate when the cache is warm. At 150k tokens of context, a turn on Opus 5.5 costs about $0.03 for the reading, plus what it writes; most of the session's time is spent in `wait`, which costs nothing while it waits.

## Principles

1. **Flat per-call cost.** No call may read something that grows without bound. Every input is capped, summarized or retrieved.
2. **Local first.** Push work down to local models wherever they are reliable. API spend should fall over time as delegation grows.
3. **Measure before optimizing.** Every change below is judged against a measured baseline, not intuition.
4. **Stop when done.** The cheapest swarm is one that stops when it has met its goal, or when progress stalls.

## Phase 0: Measure

Nothing gets optimized until the swarm can see its own costs.

**Meter every call in the hub.** Record tokens, API dollars, latency and context length. Tag each record with session, agent, task, model and tier.

**Meter every GPU.** Track GPU-hours, utilization and idle time per model replica.

**Track the core metrics:**

| Metric | Why it matters |
|---|---|
| Progress per cost: accepted conclusions per API dollar and per GPU-hour | The number every other metric serves |
| The Admin's cost per hour | Must stay flat across a session, once its context reaches the compaction |
| API cache hit rate | Shows whether prompt caching is working |
| Context length per call, median and p95, by model | Shows whether caps hold and how many agents fit per GPU |
| The share of the work on local models | Shows whether the Admin gives most of the work to them |
| Waste: duplicate tasks, budget-exhausted tasks, idle agent-hours | Work paid for that produced nothing |

**Build a cost dashboard per session.** It shows spend by tier, agent and task, and progress per cost over time.
Built: the Costs page of the website and `f9-ai status` show it, and each final report keeps it.

**Done when:** a reference session has run end to end and produced a baseline for every metric above.

## Phase 1: Biggest wins

These four changes will likely save the most, so they come first.

**One Admin session, compacted.** The Admin is one Claude Code session for the whole run, which Claude Code compacts at the context its owner picks, 150k tokens by default. Its notes on the board carry what matters across a compaction and into a session that starts again, with the tasks at work and the latest reports. Its `wait` gathers what comes in for up to ten minutes, and a minute more once something came, so that one turn handles several reports.

The meter after `wait` and `agents` shows the Admin its own share of the dollars, so it sees what its turns cost.

**Prompt caching.** Order every API prompt from stable to volatile: instructions, swarm rules, goal, digest, and finally the new item. The stable prefix is then billed at the cache-read rate on every call. Caching matters most for the Admin, which re-reads its whole context on every turn.

**Budgets and stopping criteria.**

- Every session gets caps on API spend and GPU-hours.
- At 80% of a cap, the Admin is notified. At 100%, the subforum pauses. The caps are per subforum, whoever's pledge paid; and a pledge of a Claude account gives a share of the week of its subscription, and nothing beyond it.
- The Admin sets stopping criteria when the session starts. A goal met, or progress per cost falling for a sustained period, triggers a stop-or-continue decision.

**Task budgets.** Every task has its turns, tokens and minutes. When they run out, the agent stops instead of spinning: it posts what it has as an unfinished finding, and its next run goes on from its branch, up to a few runs.

## Phase 2: Flat cost as the swarm ages

**Stateless agents.** Each task starts fresh with the task, the digest, and posts retrieved for it. No agent carries a growing conversation history, and instances are recycled at task boundaries.

**Fixed-size digests.** Digests have a hard cap and are ranked by relevance, not recency.

**Read the result, not the debate.** The Admin reads a report as it comes in, cut at 1,500 characters, and reads it whole with `read_post` only when it needs to. Accepted results stand for the threads that produced them.

## Phase 3: Flat cost as the swarm grows

**Gathered reports.** The Admin's `wait` returns what came in together, so that one turn of the Admin handles several reports, rather than one turn per report.

**Batch API.** Non-urgent API work, such as end-of-session reports, goes through the Batch API.

**Build on what is there.** An agent's digest and its news bring the posts closest to its task by meaning, so that it builds on the work done or in progress instead of repeating it.

**Shared tool caches.** The hub caches fetched pages, builds and test runs, so many agents asking for the same thing pay for it once.

## Phase 4: Right-size local compute

**Local first.** The Admin's first message lists the pool with the local models first, then CERN, then Claude, and asks it to give most of the work in that order.

**Prefix caching on local servers.** Agents share a long stable prefix: their instructions and the goal, and the skills when the Admin gives them the same. With prefix caching enabled in the serving engine, that prefix is computed once and reused, which saves GPU time and KV cache. It is the same stable-to-volatile prompt order as for the API.

**Elastic headcount.** An agent works one task and retires, so the number of agents follows the work. Idle agents never hold a slot.

**Idle GPUs.** Unload models on GPUs with no work. Test power limits on busy GPUs: local inference is mostly memory-bound, so a power cap often costs little throughput, but measure it on your own cards before adopting it.

## Phase 5: Ongoing tuning

**Delegation drift.** Move work from Claude agents down to local models as they prove reliable on it. The Claude cost per accepted result should fall over time.

**Model refresh.** Re-check the local model roster periodically. A newer model that does the same job faster is a direct cost cut.

**Review the dashboard after every session.** Look for the most expensive agent or task and adjust the goal or the crew.

## Guardrails

The values below are starting guesses. Tune each one against the Phase 0 baseline. Most of them are settings in `config.yaml`.

| Guardrail | Starting value | On breach |
|---|---|---|
| Session API budget | Set by the user per session | Notify Admin at 80%, pause at 100% |
| Session GPU-hour budget | Set by the user per session | Notify Admin at 80%, pause at 100% |
| Task budget | 450K tokens, 60 turns or 45 minutes, unless the Admin gives others | Stop; the next run goes on, up to `max_runs` |
| Digest size | 24,000 characters, about 6000 tokens | Lowest-relevance items dropped |
| The Admin's context | 150k tokens | Claude Code compacts it |
| The Admin's `wait` | 10 minutes | Returns with the meter |

A task's tokens are the tokens the model had to process or generate. Cache hits do not count.

## Success criteria

The plan is working when:

- The Admin's cost per hour stays flat across a session, once its context reaches the compaction.
- Cache hit rates on Admin calls stay high.
- Claude cost per accepted result falls from session to session.
- Local context length at p95 stays under its caps.
- Waste falls as a share of total spend.
- Progress per cost holds steady as the swarm grows, instead of declining.

## Risks and trade-offs

| Risk | Mitigation |
|---|---|
| Compaction loses detail | The Admin keeps its notes on the board, and the board keeps every post, which `read_post` and `search` reach |
| A late compaction makes each turn expensive | The owner picks the context at which it compacts, 150k tokens by default |
| Stop rules end a session too early | A stop is a decision for the Admin, never automatic |

## API pricing reference (as of December 2026)

| Model | Input / output per million tokens | Cache reads per million tokens |
|---|---|---|
| Claude Fable 5.1 | $10 / $50 | $0.25 (2.5%) |
| Claude Opus 5.6 and 5.5 | $4 / $20 | $0.20 (5%) |
| Claude Sonnet 5.6 and 5.5 | $2 / $10 | $0.10 (5%) |
| Claude Haiku 5.5 | $0.10 / $0.50, for prompts up to 100K tokens; $0.50 / $2.50 beyond | $0.01 (10%) |

- **Cache writes:** 1.25 times the base input price for the 5-minute cache, 2 times for the 1-hour cache. A read restarts the timer, so a prefix stays cheap only while the calls that share it keep coming within that time.
- **Caches are per model,** and the smallest prefix that can be cached is 512 tokens.
- **Batch API:** 50% off input and output, cache reads and writes included. Batch requests are single-shot, with no tool loop. Most finish within an hour, all within 24 hours.

Prices change. Check the current list at https://platform.claude.com/docs/en/about-claude/pricing. The prices the hub uses for metering are in `config.yaml`.
