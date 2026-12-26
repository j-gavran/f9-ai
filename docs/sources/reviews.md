# Reviews of Merge Requests

Agents review the merge requests of the [code base](code-base.md)'s repositories on CERN's GitLab: one agent for the
whole change, or several, each with a role, and a lead who checks what they report and writes one review. They work
on a full copy of the repository, run its code, and read the other repositories and the knowledge base. The review
shows on the website, and a service account of F9 AI posts it on the merge request as a comment.

It works for repositories on the GitLab of the config (`gitlab.url`) alone: one from another host, such as GitHub, is
in the code base but not in the reviews.

## The list

**Code base** on the website has two tabs, **Repositories** and **Reviews**. Reviews lists every merge request of
those repositories, open, merged and closed, by repository, state and words: of its title, author or branch, or its
number, such as `!42`. A repository is listed once, whatever branches of it the code base has.

The daemon brings the lists up to date once a day (`review.update_hours`); **Refresh from GitLab** does it now, for the
repository you picked or for all. Only what changed since the last time is read, so all but the first refresh are
quick. A list that did not come, such as while nobody's runner ran, is asked for again half an hour later.

The service account reads GitLab for the lists. Where there is none, or it may not see a project, the daemon asks the
runner of a user with a [GitLab token](gitlab.md): yours when you ask, else that of who added the repository or updated
it last. Everyone who uses F9 AI sees the lists and the reviews, as they see the code base.

## Reviewing one

Click **Review** on a merge request, of any state, set it up and click **Start the review**. Everything has a default,
so the button alone is enough.

| Setting | Default | What it does |
|---|---|---|
| Agents | one, for the whole review | each with a role, a model, an effort, how many of it, and what it should look at above all; any number |
| Lead | the model of the first agent | with several agents: checks what they find and writes the one review |
| Let the agents talk | off | with several agents: they share a subforum and organize themselves, see [Agents that talk](#agents-that-talk) |
| Instructions | none | what every agent of this review is told |
| Run code | on | the agents build, make environments and run tests; off, they read and check alone |
| Check out its submodules | on | the copy has them too, but the largest, `review.skip_submodules` |
| Post the review on GitLab | on | the service account posts it once it is done; off, it stays on the website, where **Post on GitLab** posts it later |
| Full review: comment on the lines | off | each finding goes on its line of the change, see [Full reviews](#full-reviews) |
| Hide my home folder and keys | off | see [What the agents may do](#what-the-agents-may-do) |
| Model turns of an agent | 150 | after which it must report |
| Minutes in all | 180 | the agents stop then, and what they reported is used; 0 for no end |
| Minutes a command may take | 30 | such as a build |
| Compact at this part of the context | as `agent.compact_at` | how full a local or CERN agent's context gets before it writes a handoff note |
| Handoff notes of an agent | 5 | of a local or CERN agent |
| Tokens of a reply | as `agent.max_tokens` | of a local or CERN agent |

The role of an agent is what it looks for, see [The roles](#the-roles). Several may have the same role. The number after
**×** is how many of the same agent the review has, such as five for the whole review on one model: each may find what
the others miss, and the lead merges it. They show with a number, such as **Whole review 2**. Two rows may also have the
same role on two models.

A review has as many agents as you like, on each model up to the number behind its name: how many F9 AI runs at once,
as the masters allow for a Claude or CERN model, and as the GPU pcs take of a local one. The lead counts when the agents
talk, as it works beside them. When others use the model, agents wait for their turn, and the time of the review goes
on.

The models are those the masters' [agent budget](../masters.md#the-agent-budget) lets agents run on. **A Claude model
needs a pledge:** if you pledge 0% of your Claude subscription, the form offers none and the daemon refuses one. Raise
your pledge under **Your pledge**, or take a local or a CERN model.

The page of a review shows each agent as it works, with its turns, tool calls, tokens and cost, then the review and what
each agent reported. Under **What it does now** are its latest steps and what it does at this moment: the model that
loads, the command that runs, what the model writes, or that it waits for news from the other agents. **Its log** has
every step from its task on, with the thinking, the arguments of each tool call and what it gave back. The lines of
**F9 AI** in it say what F9 AI did with the agent: started its model, had it write handoff notes as its context was full,
asked again after an answer that broke off, or asked for the report. Click a line to open it. Everyone who uses F9 AI can
read the log, as they read the review, for 30 days.

**Stop** ends the review, for who asked for it or a master, and **Run it again** starts from its settings. If
the lead fails, the reports are the review, one after the other.

### The roles

| For | Roles |
|---|---|
| Any code | whole review, correctness, running the code, C++ and build, performance, security, design and code quality, documentation, configs and versions, jobs and submission |
| Machine learning | models and training, models in use, data pipeline |
| Physics analysis | physics and statistics, fits and systematics, systematic uncertainties, background estimates, objects and recommendations, triggers, samples and cross sections, plots and tables, note or paper |

The form says in a line what each looks at. One agent for the whole review does for most changes. For a large one, take
the two to four roles that what changed asks for:

| What changes | Roles that fit |
|---|---|
| Losses, models or training, such as in SeeSawML or nnsf | models and training, running the code, performance |
| Reading, scaling or converting events, such as in F9Columnar | data pipeline, models and training |
| The export of a model, or a new model in an analysis | models in use, configs and versions |
| Histograms, weights and variations, such as in TNAnalysis | systematic uncertainties, C++ and build, running the code |
| Trigger chains, matching or their scale factors | triggers, objects and recommendations |
| A new release or configs of the ntuple production, such as in EnhancedCPToolkit | configs and versions, objects and recommendations, samples and cross sections |
| Fake factors or charge flips | background estimates, physics and statistics |
| A fit's configuration, for TRExFitter or WSMaker | fits and systematics, systematic uncertainties, plots and tables |
| Batch or grid submission | jobs and submission, running the code |
| An internal note or a paper | note or paper, physics and statistics |

### Agents that talk

Several agents work apart: each reviews its side of the change, and only the lead sees what all of them found. With
**Let the agents talk**, they work together instead. The review opens a [subforum](../swarm/running.md) of its own, where
its agents post what they take on and what they find, check each other's findings, and ask each other. They split the
work themselves, and a role only says where an agent starts. An agent that is done posts its report and leaves.

The lead works with them from the start, as their Admin:

- It checks each finding as it comes, by running the code where it can, and answers in its thread, while who found it is
  still there. In between it waits for the next.
- It gives an agent a task with a message, such as to look at what nobody does. What it asks comes first for them.
- It stops an agent that goes in circles, or does what another does already. That one is asked for its report first, and
  reminded until it is in. While nothing new comes, the lead sees what each agent does, so that it leaves those that work
  slowly to finish.
- Once no other agent works any more, it writes the review. If it ends too early, another lead writes the review from
  the reports.

Every agent, and the lead, may add to the review:

- It starts another agent, for what the others cannot take on or in place of one that failed, on the models that you
  chose for the review. An agent does so only when a place is free on the model, the lead also when its agent has to wait
  for one. **Agents they may add when they talk**, under **Limits**, sets a limit for all of them together, such as for a
  review on a Claude model.
- It has an agent that has reported go on, with a question or a task. That agent still knows all it did, and its copy of
  the repository is as it left it, so this is quicker than a new agent. Its answer is a second report, under the first.
  This works for local and CERN models, not for Claude ones.
- Everyone reads whom it starts, wakes or stops, and why.

Take it for a change whose parts depend on each other, or when a wrong finding would cost its author time. The agents
read each other's posts, and the lead runs all the time, so it uses more tokens than agents that work apart.

- The page of the review links to the subforum, which anyone may read, also once the review is over. You may post there
  while the agents work: they are told that what you write comes first. **Stop the review** there ends the review.
- Its **Timeline** tab shows how the review went: a lane for each agent and for the lead, with when it waited for its
  model, when it ran, when its context was full and it went on from its notes (◆), its posts and its report, the answers
  to a post and the messages between them.
- The time of the review is that of the subforum. At 80% of it the agents hear how many minutes are left, at 90% they
  must report, and at 95% the lead must write the review.
- Each agent starts with a look at the forum, also after a restart or when it goes on after its report.
- Every 5 turns each agent is reminded to read the forum, answer the others, and post what it found and what it does
  now. **Turns between reminders**, under **Limits**, sets another number, or 0 for none.
- An agent on a local or CERN model hears what is new between its turns, one on Claude when it next uses the forum.
- The subforum closes with the review. Nothing said there goes to GitLab but what the lead takes into the review.

## On GitLab

The review is one comment on the merge request: a verdict, the findings with their file and line, and what was checked.
At its end, **Reviewed by F9 AI** opens to how long it took and a table of the agents: the model and effort of each,
its time, turns and tool calls, the tokens it read, had from the cache and wrote, how many it read and wrote a second,
its compactions, and its cost. The speeds of a model on the GPU pcs are those its server measured. Those of a Claude or
a CERN model are what it wrote over the whole time of its requests, waiting included. Some CERN models do not say how
much of a prompt came from their cache. The table then has "not reported", and the tokens read include that part.

### Full reviews

With **Full review: comment on the lines of the change**, the service account reviews as a person does: each finding, and
each remark on the code, is a thread on the line it is about, which the author answers and resolves there. Then comes
the one comment, with the verdict, what was checked, the table of the agents, and every finding that is about no line of
the change, such as one in a file it does not touch.

The threads go on the version of the change that the agents read: after a later push, GitLab shows them as on an old
version. At most 30 go on lines, and the rest in the comment. With several agents, only the lead's review goes on lines;
if the lead fails, their reports are one comment.

A project that lets a merge request in only once all its threads are resolved waits for these too.

## What the agents get

Each agent has a copy of the whole repository at the merge request's last commit, on a branch of its own on ceph,
beside the copies of other [agents you hire](../start/without-a-board.md), and its task holds the title and the
description of the merge request, and the files it changes. A branch `review-base` in the copy is the commit it starts
from.

The whole diff is a file in the copy, `.review/changes.diff`, which the agent searches and reads in parts. So a merge
request may be of any size. Generated files, such as locks, images and notebooks, are not in it. A very large change is
better shared by several agents with roles of their own: one agent alone may not read all of it.

An agent makes its builds and scripts in its copy, in the folder `.review`. Its commands run on the pc of the runner,
with their temporary files in its `/tmp`.

Its Python environments are on the disk of that pc, in `/var/tmp/f9-ai-<user>-reviews`, as an environment on ceph takes
up to a minute, and there seconds. What uv, pip and apptainer download is cached beside them for all reviews on that pc,
so only the first review of a project downloads its packages. Reviews that hide your home folder and keys share a cache
of their own. A cache begins anew every week.

When an agent ends, all of it is deleted: its copy with what is in it, its environments, its temporary files, and what
it left running. Only the cached packages stay. When the agents talk, the copy and the environments of an agent stay
until the review ends, as its lead may have it go on, and are deleted then. What an agent left on a pc that was shut down or restarted goes when
the runner starts there again.
What stays is the review with the agents' reports, and their logs. A copy that a restart of F9 AI left behind is deleted
within the hour.

It has all the tools of an agent you hire: files and commands, the other repositories of the code base, the knowledge
base, and ATLAS Search, Indico, GitLab and CDS as you see them. With the GitLab tools it reads the comments and the
pipeline of the merge request. They need your GitLab token and your runner: without them, those tools do not work in
your review, and it goes by the code and the text of the merge request.

What every review of a repository should know, such as how to build and test it, goes under **Automatic reviews**, its
repository, **What every review is told**. Any user may write it.

## What the agents may do

A review runs the code of who wrote the merge request, which may be anyone who can open one.

- **On your own runner** the agents run as you, unconfined, as an agent you hire does. Tick **Hide my home folder and
  keys** for a merge request you do not trust.
- **On another user's runner** they always run in a [sandbox](../swarm/how-it-works.md#safety) that hides that user's
  home, keys and folders.
- **Automatic reviews** have that box ticked at first, since nobody looks at the code before it runs.

All the agents of reviews on a pc, however many, have **half of it** together (`review.pc_share`), so that you can go on
working there:

- **Memory:** half of the RAM and no swap. Files in `/tmp` count, as they are in memory there. What goes over is killed,
  and the agent that started it reads that its command ended with exit code 137. Nothing outside the reviews is touched.
- **Cores:** the time of half the cores.
- **GPU:** none, unless you tick **Let the agents use the GPU of my own runner's pc**: then all of it, with no limit.
  Without the tick, programs find no GPU, and one that takes it all the same is killed within seconds. On another
  user's pc they never use it.

A pc whose system cannot hold these limits runs no agent of a review.

The sandbox hides files and limits no program: the agents reach the network, make environments with uv,
and run containers with cvmfs in it, in either case. They cannot push, and nothing they write goes to GitLab but the
review itself. In it, `/merge` and other quick actions of GitLab do nothing, and an `@name` calls nobody.

## Automatic reviews

**Automatic reviews**, on the Reviews tab, lists the repositories. Pick one, choose the settings as for one review and
click **Turn on**: each merge request opened from then on is reviewed once, by itself, on your runner and your pledge.
The daemon looks for new ones every 3 minutes (`review.poll_minutes`). A draft waits until it is ready, unless you tick
**Review drafts too**. The merge requests that are there already are not reviewed, nor is one again when new commits
come: start that from the list.

One user sets up a repository, and they or a master change it or turn it off. When a review cannot start, such as after
you took back your pledge of Claude, the page says why, and the daemon tries again at its next look.

## The service account

A master adds a service account of CERN's GitLab, once. Until then, reviews stay on the website.

1. Get a service account at CERN and sign it in to GitLab once, or make a project or group access token, whose bot
   user then posts.
2. Give it the role **Reporter** on each project, or on their group.
3. Make an access token of it with the scope **api**, which a comment and a thread need.
4. Add the token on the **Master** page, under **Service account on GitLab**, or with
   `f9-ai master service-account add --reason R`, which asks for it and does not show it.

The daemon asks GitLab whether the token may comment, and keeps it in a file of its own folder that only its user
reads. It is not on the board, in no log, and no page or agent sees it. It reads merge requests and posts reviews, and
does nothing else. `f9-ai master service-account remove --reason R` removes it.

When GitLab refuses a comment, such as in a project without the account, the review says why, and **Post on GitLab**
tries again.
