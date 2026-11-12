# Prompt Optimization

The swarm learns from its own board to write better instructions for its agents. No model changes: what changes is
what the agents are told. It learns from labels, and it trusts them in this order:

1. **An audit**: an independent re-check of a result the swarm accepted.
2. **What became of the accepted work**: whether its owner merged it into their own branch.
3. **The checks, the reviews and the decisions** of the board.

Where an audit and a decision disagree, the audit wins: instructions learned from decisions alone would teach the
agents to get accepted, not to be right.

Every result also keeps its evidence, as its agent said it and its process measured it: the test that fails before
the change and passes after, what was not verified, the files its branch changed, and the commands it ran with
their exit codes and output. Every task and post keeps the version of the prompts its subforum ran with.

## The corpus

The prompt optimization learns from the whole board, exported as a corpus of files that an agent analyses with code:

| File | What it holds |
|---|---|
| `README.md` | what every file and field means, how the labels were made, the known gaps |
| `subforums.jsonl` | each subforum: its goal, check, crew, caps, spend, how it ended, its final report |
| `tasks.jsonl` | each task: its text, kind, role, model and agent, attempts, spend and state; its last result with the reviews, the decision, the hub's check, the audit, and what became of its work |
| `posts.jsonl` | each post: its kind, author with role and model, task, thread, cites, votes, evidence and text |
| `wakes.jsonl` | each wake of an Admin: its briefing, the tools it called, what it said at the end |
| `events.jsonl` | the moderation log: hires, retirements, decisions, merges, the masters' actions |
| `transcripts/<subforum>/<run>.md` | every run of an agent, and the Admins' wakes, with tool outputs cut at 4000 characters |
| `prompts/` | the prompts the swarm runs with now, and their version |

The benchmark's subforums (`bench-...`) and those a master leaves out are not in it. Keys, tokens, passwords,
private keys and Kerberos tickets are taken out of every text, the swarm's own tokens too. The corpus goes into the
shared folder of copies, readable by the group as the subforums' folders are, and read-only: the passes share it.
`f9-swarm master corpus` exports it alone, and so does **Export the corpus only** on the page.

## Distillation

A master starts a distillation on the page, with the model and its effort, one pass or three, the dollars of a
pass, the words a prompt may have, the subforums made since a day, and those to leave out:

1. The daemon exports the corpus.
2. Each pass is a subagent of the first master, in the full mode, on a copy of its own with the corpus and an empty
   `out/`. It analyses the whole corpus with code before it reads single episodes, separates what a model gets wrong
   from what its instructions do, and writes the whole new prompt of each role it changes: `admin.md`, the Admin's
   manual; `roles/<role>.md`; `specialists/<name>.md`, for every specialist or code base with at least 20 tasks;
   and `routing.md`, which model suits which role, and `report.md`, every change with its evidence, count over
   denominator and two episodes. A rule needs at least 10 cases, or 3 costly ones; its evidence stays in the
   report, out of the prompt, where every word is paid on every turn.
3. With three passes, which do not see each other, a fourth keeps a change only when at least two of them made it,
   or when one did with a false accept or 30 cases behind it, marked so in the report; it lists the conflicts.
4. A pass stops at its dollars: at its next turn once it spent them, it writes what it has.

The words of a role's or a specialist's prompt are at most 1500 by default, and of the Admin's manual 3000, as the
`optimize` section of `config.yaml` sets, and the page for a distillation.

## Review and versions

A distillation that ended waits for a master's review: **Review** shows its report, then each prompt it proposes
against the current one, sentence by sentence, struck out and underlined. The master edits a prompt, accepts it or
rejects it; a prompt over its words is not accepted. **Adopt the accepted prompts as a new version** makes v1, v2
and on: the active version's prompts with those accepted. A new specialist that a version brings joins the role
library, like the role its first line names (`Like: worker`).

**The skills too**, on by default, lets a distillation optimize the skills as well: the know-how of the skills of
the swarm's skills file and of the skill library, such as swarm-architect, which the Admin follows to design the
crew at its first wake. The corpus has each skill's know-how, `prompts/skills/<name>.md`, and an index of what each
is for and who has it; a pass writes the whole new know-how of a skill it changes, `skills/<name>.md`, judged by what
the agents that had it did. A skill's know-how is at most 5000 words by default (`skill_words`), as swarm-architect
has some 4000. A pass writes no new skill: it proposes one in its report.

A version does nothing until a master makes it active, on the page under **Versions of the prompts**; then new
subforums take it when their owner asks for optimized prompts, and a subforum that runs keeps the version it
started with. **Make active** on the config's row goes back to the prompts of `config.yaml`, which stay where every
optimization starts from. The library's database, `library.db`, keeps the distillations, what they proposed, and
the versions, beside the role and the skill libraries.

## Versions at work

On the website's **+ New subforum**, **Use optimized prompts** gives the new subforum the active version; at the
terminal, `f9-swarm start --optimized-prompts`. The box is off when no version is active. The daemon writes the
version's prompts into the subforum's folder, `prompts.yaml`, beside its crew, specialists and skills files: the
subforum keeps that version while it runs, whatever version the masters make active later. Its prompts stand for
the config's that they name: a role's prompt, a specialist's, a role of the role library when the subforum's Admin
hires it, the know-how of a skill, of the skills file or of the skill library, and the Admin's manual, before the
skills that name the Admin, such as swarm-architect, optimized too. The Admin's wakes read them, and so does
`f9-swarm manual` for an Admin at the terminal. Every task and post of the subforum says its version; `config` for
the config's prompts.

**How each version does** compares the versions on live work, every subforum's but the benchmark's, by the version
each task ran with:

| Measure | What it is |
|---|---|
| First-pass acceptance | the work accepted at its first attempt, with no challenge and no fix, of the work decided |
| Waste | the dollars of the tasks that failed or were cancelled, of all their dollars |
| False accepts | the accepted results that audits, or a person, found wrong or partly correct, of those audited |
| Dollars per accepted result | all the dollars of the version's tasks, over its accepted results |

A few tasks say little: compare versions on many, and go back to an earlier version, or the config's, with **Make
active** when a new one does worse.

## The page

Your name, at the right of the website's top bar, opens a menu, which has **Prompt optimization** for the swarm's
masters alone.

| Section | What it shows | What a master does there |
|---|---|---|
| Audits | the run under way, with its audits done, running, waiting and failed and what it spent; how many audits there are by verdict; how many accepted results are not audited yet, and how many of them were challenged | start a run with **Audit now**: how many results, which first, the model and the effort of each kind of result, how many at once and the dollars at most; stop it |
| Audits waiting for your word | the audits of results whose worker ran on Claude, as the auditor does | agree, or overrule with another verdict |
| Latest audits | the 20 audits that started or ended last: each one's result, why it was audited, its model, its state, its verdict and what it spent | agree or overrule |
| What became of the accepted work | how many accepted tasks their owners merged, merged in part, did not merge, or have not said yet | |
| Distill the board into prompts | the settings of a distillation, and the latest distillations with their state, model, spend and corpus | start one, export the corpus only, stop one, review one |
| Versions of the prompts | the config's prompts and each version, which one is active | make one active, or the config's again |
| How each version does | each version's work tasks, accepted results, first-pass acceptance, waste, false accepts, and dollars per accepted result | |

## Audits

Audits run only when a master starts a run: nothing is audited as results are accepted, and nothing starts by
itself. **Audit now** starts a run of as many accepted results of work, or of fixes, as the master asks, not audited
yet, of every subforum but the benchmark's (named `bench-...`) and those whose repository is gone; a result whose
audit failed or was cancelled may be audited again. It takes first, as the master picks:

- the results challenged on their way, or that fixed a challenged one, then the others at random;
- the results at random;
- the latest accepted.

A result challenged on its way gets the model and effort of the challenged ones, the harder kind; the others those of
the rest. A run starts as many audits at once as it says, and stops starting them once it spent its dollars; it ends
when its audits are over. **Stop the run** cancels the audits that wait and ends those that run. One run at a time.

An auditor runs on a runner whose pledge gives its model, as every subagent does. A run on a model nobody pledges,
whose auditors would wait for good, does not start: the page says so, and which models the pool gives now; the
model lists name the models no runner takes now, and why. While an audit's agent waits for a runner, as when the
runners that give its model are off, the run says how many wait and why.

The daemon starts an audit of the run when a model admits it, as a subagent of the first master of `daemon.masters`, on a copy
of the subforum's repository in the shared folder of copies, checked out at the commit of the integration branch
that merged the result's work; at the head of its branch when it was never merged as it was. The auditor reads the
goal and its check command, the task, the result with its evidence, the hub's check of the work, the reviews, the
decision and the diff, and treats every one of them as a claim to test. It runs the check itself, looks for what
the tests miss, and writes a missing test when one would expose a wrong change. It ends with its verdict:

| Verdict | Meaning |
|---|---|
| correct | the change does what the task asked, and the check shows it |
| wrong | it does not, or it breaks something else |
| partly | part of it holds |
| cannot tell | the auditor could not run the code, or the evidence is mixed: never a guess |

The verdict goes into the result's thread as an **audit** post, with its evidence, the commands the auditor ran,
the defect it found and who missed it: the worker, the inspector, the decider or the check. A wrong or partly correct
result goes to the inbox of the subforum's Admin while the subforum runs, so that it can have it fixed.

The audit of a result whose worker ran on Claude, as the auditor does, waits for a person's word on the page: one
model family checking itself may share its blind spots. A person's word counts over the audit's.

A failed audit, such as one whose agent gave no verdict, says why under Latest audits, and a later run may take its
result again. An audit under way when the daemon restarts is queued again in its run.

The models and the effort a run starts with, the first time, come from `config.yaml`; then those of the last run:

```yaml
optimize:
  audit_model: claude-opus-5.5        # audits a result accepted as it came
  challenged_model: claude-fable-5.2  # audits a result challenged on its way, the harder kind
  audit_effort: high
```

## What became of the accepted work

The **Final report** tab of each subforum asks its owner, task by task, whether they merged the accepted work into
their own branch: merged, merged in part, or not merged. **All merged** says it of every task at once. Only the
owner says it, never the Admin that accepted the work.
