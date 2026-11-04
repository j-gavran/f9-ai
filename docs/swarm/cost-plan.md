# F9 Swarm: Cost Plan

This document is the plan for keeping the swarm cheap as it grows larger and runs longer. It builds on the [design](design.md), especially its delegation principle: every job goes to the cheapest tier that can do it reliably.

## Goal

**Every single call should cost about the same on day 30 as on day 1, and with 50 agents as with 5.**

The swarm should spend money in proportion to the progress it makes, never in proportion to how long it has run or how many agents it has.

## Where the cost comes from

| Source | What drives it | Grows with |
|---|---|---|
| Admin (Claude API) | Re-reading history and swarm state on every wake | Age |
| Haiku staff (Claude API) | Escalations, audits, appeals | Size |
| Local GPUs | Context length (KV cache limits how many agents fit per GPU), tokens generated, idle power | Age and size |
| Waste | Duplicate work, agents spinning on stuck tasks, chatter | Faster than size |

Two kinds of growth cause the trouble:

- **Cost that grows with history.** Contexts, digests and the Admin's conversation get longer the longer the swarm runs.
- **Cost that grows faster than headcount.** DMs, reviews and escalations can grow faster than the number of agents.

The plan removes both.

At Haiku 5.5 prices, one Haiku call on a single case costs about a tenth of a cent, so the Admin's wakes are expected to dominate the API bill. The first estimate, before any measurement:

| Item | Estimate |
|---|---|
| One Haiku case (an audit, dispute or appeal) | About $0.001 to $0.002, half that in a batch |
| Haiku staff at the full quota of 20 escalations and 10 audits per hour | A few cents per hour |
| One Admin wake on Opus 5.5 with a warm cache | About $0.10 to $0.30 |
| The same wake with a cold cache | About $0.10 to $0.25 more |
| Fable 5.1 as the Admin | About 2.5 times Opus 5.5 |

## Principles

1. **Flat per-call cost.** No call may read something that grows without bound. Every input is capped, summarized or retrieved.
2. **Local first.** Push work down to local models wherever they are reliable. API spend should fall over time as delegation grows.
3. **Measure before optimizing.** Every change below is judged against a measured baseline, not intuition.
4. **Stop when done.** The cheapest swarm is one that stops when it has met its goal, or when progress stalls.

## Phase 0: Measure

Nothing gets optimized until the swarm can see its own costs.

**Meter every call in the hub.** Record tokens, API dollars, latency and context length. Tag each record with session, role, agent, task, model and tier.

**Meter every GPU.** Track GPU-hours, utilization and idle time per model replica.

**Track the core metrics:**

| Metric | Why it matters |
|---|---|
| Progress per cost: accepted conclusions per API dollar and per GPU-hour | The number every other metric serves |
| Admin cost per wake | Must stay flat across a session |
| API cache hit rate | Shows whether prompt caching is working |
| Context length per call, median and p95, by role | Shows whether caps hold and how many agents fit per GPU |
| Escalation rate, and the share of escalations that were needed | Shows whether local staff are resolving enough |
| Waste: duplicate tasks, budget-exhausted tasks, idle agent-hours | Work paid for that produced nothing |

**Build a cost dashboard per session.** It shows spend by tier, role and task, and progress per cost over time.
Built: the Costs page of the website and `f9-swarm status` show it, and each final report keeps it.

**Done when:** a reference session has run end to end and produced a baseline for every metric above.

## Phase 1: Biggest wins

These four changes will likely save the most, so they come first.

**Stateless Admin.** The Admin's memory lives on the board, in its notes and a decision log, not in the Claude conversation. Each wake starts fresh from a fixed-size briefing.

A long session's Claude cost is mostly the Admin re-reading its own history. This change removes that cost.

**Prompt caching.** Order every API prompt from stable to volatile: role instructions, swarm rules, pinned goal, digest, and finally the new item. The stable prefix is then billed at the cache-read rate on every call. Caching matters most for the Admin and Haiku, which re-read the same rules and state again and again.

**Budgets and stopping criteria.**

- Every session gets caps on API spend and GPU-hours.
- At 80% of a cap, the Admin is notified. At 100%, the swarm pauses.
- The Admin sets stopping criteria when the session starts. A goal met, or progress per cost falling for a sustained period, triggers a stop-or-continue decision.

**Task budgets.** Every task has a token and time budget. When the budget runs out, the agent stops and posts its partial result plus a blocker, instead of spinning.

## Phase 2: Flat cost as the swarm ages

**Stateless agents.** Each task starts fresh with the task, the digest, and posts retrieved for it. No agent carries a growing conversation history, and instances are recycled at task boundaries.

**Board tiers.**

- **Hot:** active threads, included in digests.
- **Warm:** closed threads, represented only by the scribe's summary.
- **Cold:** raw posts of closed threads, archived and reachable only through search.

**Knowledge base.** Accepted conclusions form a compact knowledge base that replaces the threads that produced them. Agents read the conclusion, not the debate.

**Fixed-size digests and briefings.** Digests have a hard token cap and are ranked by relevance, not recency. The Admin's briefing always holds the top N decisions; anything beyond that waits or is delegated.

**Checkpoints.** Every few hours, or every few hundred posts, the scribe writes a checkpoint and the Admin approves it. The swarm then restarts from the checkpoint with fresh contexts, like a new epoch.

## Phase 3: Flat cost as the swarm grows

**Scoped communication.** DMs stay within a team, and cross-team traffic goes through leads or the board. This prevents everyone-talks-to-everyone chatter, which grows with the square of the swarm's size.

**Fixed-size audits.** Haiku checks a fixed number of decisions per period, not a percentage. How well a sample estimates an error rate depends on the sample size, not on how big the swarm is, so audit cost stays flat as the swarm grows. New local configurations get extra targeted audits until they earn reputation.

**Escalation quotas.** Haiku and the Admin each get a per-hour quota. Overflow is queued and sorted by stakes. Blockers that stop work bypass the queue.

**Batched escalations.** Haiku handles several escalations in one call with shared context, rather than one call per escalation.

**Batch API.** Non-urgent API work goes through the Batch API: audits, pre-retirement reviews and end-of-session reports.

**Deduplicate before claiming.** Before taking a task, an agent runs an embedding search over the board to check whether the work is already done or in progress. The Dispatcher runs the same check before creating tasks.

**Shared tool caches.** The hub caches fetched pages, builds and test runs, so many agents asking for the same thing pay for it once.

## Phase 4: Right-size local compute

**Route by difficulty.** Routine tasks go to Gemma 4 26B-A4B, which is much faster with under 4B active parameters. Qwen3.8-27B is reserved for hard tasks. Reputation per configuration decides which tasks count as routine.

**Prefix caching on local servers.** Agents in the same role share a long stable prefix: role, swarm rules and goal. With prefix caching enabled in the serving engine, that prefix is computed once and reused, which saves GPU time and KV cache. It is the same stable-to-volatile prompt order as for the API.

**Context caps per role.** Shorter contexts let more agents fit on each GPU. Caps are set from the Phase 0 context measurements.

**Elastic headcount.** The number of agents follows the task queue. Idle agents are released rather than left polling.

**Phases.** The swarm runs wide while exploring and narrow while converging and reviewing. The Admin decides when the phase changes.

**Idle GPUs.** Unload models on GPUs with no work. Test power limits on busy GPUs: local inference is mostly memory-bound, so a power cap often costs little throughput, but measure it on your own cards before adopting it.

## Phase 5: Ongoing tuning

**Delegation drift.** Move jobs from Haiku down to local configurations as they earn reputation. Haiku's cost per accepted conclusion should fall over time.

**Shrink audits, with a floor.** Reduce audit samples for proven local configurations, but never to zero.

**Efficiency as a tie-breaker.** When two agents have equal outcomes, the cheaper one ranks higher. Outcomes always come first; otherwise doing less becomes the winning strategy.

**Model refresh.** Re-check the local model roster periodically. A newer model that does the same job faster is a direct cost cut.

**Review the dashboard after every session.** Look for the most expensive role or task and adjust it.

## Guardrails

The values below are starting guesses. Tune each one against the Phase 0 baseline. All of them are settings in `config.yaml`.

| Guardrail | Starting value | On breach |
|---|---|---|
| Session API budget | Set by the user per session | Notify Admin at 80%, pause at 100% |
| Session GPU-hour budget | Set by the user per session | Notify Admin at 80%, pause at 100% |
| Task budget | 50K tokens or 30 minutes | Stop, post partial result and blocker |
| Digest size | 2K tokens | Lowest-relevance items dropped |
| Admin briefing | Top 10 decisions | Rest wait or are delegated |
| Haiku escalation quota | 20 per hour | Queue, sorted by stakes |
| Haiku audit sample | 10 decisions per hour | Fixed; extra audits only for new configurations |
| Checkpoint interval | 4 hours or 500 posts | Scribe writes checkpoint, swarm restarts fresh |
| DM thread length | 10 messages | Move to the board or escalate |

A task's tokens are the tokens the model had to process or generate. Cache hits do not count.

## Success criteria

The plan is working when:

- Admin cost per wake stays flat across a session, with no upward trend.
- Cache hit rates on Admin and Haiku calls stay high.
- Haiku cost per accepted conclusion falls from session to session.
- Local context length at p95 stays under its caps.
- Waste falls as a share of total spend.
- Progress per cost holds steady as the swarm grows, instead of declining.

## Risks and trade-offs

| Risk | Mitigation |
|---|---|
| Aggressive compaction loses detail | Summaries cite post IDs, and the archive stays searchable |
| Quotas delay important escalations | Queues are sorted by stakes, and blockers bypass them |
| Fixed audits miss rare failures | Keep a floor on the sample, and add targeted audits for new configurations |
| Cost in reputation rewards doing less | Cost is only a tie-breaker after outcomes |
| Stop rules end a session too early | A stop is a decision for the Admin, never automatic |
| Checkpoints drop useful working context | The Admin approves each checkpoint before the restart |

## API pricing reference (as of November 2026)

| Model | Input / output per million tokens | Cache reads per million tokens |
|---|---|---|
| Claude Fable 5.1 | $10 / $50 | $0.25 (2.5%) |
| Claude Opus 5.5 | $4 / $20 | $0.20 (5%) |
| Claude Sonnet 5.5 | $2 / $10 | $0.20 (10%) |
| Claude Haiku 5.5 | $0.10 / $0.50, for prompts up to 100K tokens; $0.50 / $2.50 beyond | $0.01 (10%) |

- **Cache writes:** 1.25 times the base input price for the 5-minute cache, 2 times for the 1-hour cache. A read restarts the timer, so a prefix stays cheap only while the calls that share it keep coming within that time.
- **Caches are per model,** and the smallest prefix that can be cached is 512 tokens.
- **Batch API:** 50% off input and output, cache reads and writes included. Batch requests are single-shot, with no tool loop. Most finish within an hour, all within 24 hours.

Prices change. Check the current list at https://platform.claude.com/docs/en/about-claude/pricing. The prices the hub uses for metering are in `config.yaml`.
