# Reviews of Merge Requests

Agents review the merge requests of the [code base](code-base.md)'s repositories on CERN's GitLab: one agent for the
whole change, or several, and a lead who checks what they report and writes one review. They work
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
| Agents | one | each with a model, an effort, how many of it, and what it should look at above all; any number |
| Lead | the model of the first agent | with several agents: checks what they find and writes the one review |
| Let the agents talk | off | with several agents: they share a subforum, where the lead gives each its role, see [Agents that talk](#agents-that-talk) |
| Agents for hire | none | with agents that talk: more of them, which start only when the work needs it, see [Agents for hire](#agents-for-hire) |
| Instructions | none | what every agent of this review is told |
| Run code | on | the agents build, make environments and run tests; off, they read and check alone |
| Check out its submodules | on | the copy has them too, but the largest, `review.skip_submodules` |
| Post the review on GitLab | on | the service account posts it once it is done; off, it stays on the website, where **Post on GitLab** posts it later |
| Full review: comment on the lines | off | each finding goes on its line of the change, see [Full reviews](#full-reviews) |
| Model turns of an agent | 150 | after which it must report; with agents that talk, the lead has no limit while another agent works, and this many after that |
| Minutes in all | 180 | the agents stop then, and what they reported is used; 0 for no end |
| Minutes an agent waits for a command | 3 | it is stopped then, whatever the agent asks for; a longer one, such as a build, runs in the background while the agent goes on |
| Compact at this part of the context | as `agent.compact_at` | how full a local or CERN agent's context gets before it writes a handoff note |
| Handoff notes of an agent | 5 | of a local or CERN agent |
| Compact the lead at this many tokens of context | 256000 | the lead sums up what it knows and goes on from that, on a Claude model too, at least 100,000; less costs less and forgets more. On a model with a smaller context it does so earlier, as the other agents do |
| Tokens of a reply | as `agent.max_tokens` | of a local or CERN agent |

One agent does for most changes. The number after **×** is how many of the same agent the review has, such as five on one
model. They show with a number, such as **Agent 2**. Without talking, each of them reviews the whole change alone: one may
find what the others miss, and the lead merges their reports. When they talk, they share the change among them.

A review has as many agents as you like, on each model up to the number behind its name: how many F9 AI runs at once,
as the masters allow for a Claude or CERN model, and as the GPU pcs take of a local one. The lead counts when the agents
talk, as it works beside them, and so do those for hire. When others use the model, agents wait for their turn, and the time of the review goes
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

**Kill**, beside an agent that waits or works, stops that one alone, at once and without a report: such as one that goes
in circles, or costs too much. It shows as **killed**, with who did it, and the others go on. What it reported before it
was woken again counts. No agent takes its place, not even that of the lead: kill the lead, and the review is the reports of
the others, one after the other. Whoever may stop the review may kill its agents.

### Agents that talk

Several agents work apart: each reviews the whole change, and only the lead sees what all of them found. With **Let the
agents talk**, they work together instead. The review opens a [subforum](../swarm/running.md) of its own, where its
agents have a role each, post what they find, check each other's findings, and ask each other. An agent that is done
posts its report and leaves.

You pick no roles. The lead reads the change first, and then gives each agent the role that this change asks for, such as
the weights after a new cut, or the callers that a new name left behind. With each role it names another agent, and what
the two settle with each other, such as what one part writes and the other reads.

F9 AI sees to it that the agents share the work and answer each other:

- **Each file is one agent's.** An agent that has no role 5 minutes after the lead began, or that is done with its role,
  claims a part of the change with its files. When others have them, it hears who does, and which files nobody has. The
  lead is told of those files once the roles are given, and so is each agent that is about to leave.
- **A finding is there once.** When a new one says much the same as another agent's, above all about the same line, it
  is not posted. Its agent is shown the first one, and answers there with what it saw. If it is another finding after
  all, it says so and posts it.
- **Another agent checks each finding, at once.** It goes to the agent that has the file it names, or else to the one
  with the fewest to check, while who found it is still there to answer. Each agent gets 3 at most. **Findings of others
  an agent checks**, under **Limits**, sets another number, or 0 for none.
- **Nobody leaves the others waiting.** A report counts once its agent has checked its findings, settled what the lead
  asked it to settle, and answered the messages and the questions that name it. One that checked fewer than 3 findings
  gets more, of those that no other agent has answered. An agent that only writes its report again may leave after the
  third time, and nothing holds it once the time runs out.

The lead works with them from the start, as their Admin:

- It gives each agent its role, with a task and files, and another one once an agent is done.
- It checks each finding as it comes, by running the code where it can, and gives its verdict in the thread: whether it
  holds, and whether it goes into the review. Who found it can still object. It is told of findings without a verdict
  when it wants to wait for the next.
- It asks an agent something with a message. What it asks comes first for them.
- It stops an agent that goes in circles, or does what another does already. That one is asked for its report first, and
  reminded until it is in. While nothing new comes, the lead sees what each agent does, so that it leaves those that work
  slowly to finish.
- Once no other agent works any more, it writes the review. If it ends before that, for whatever reason, another lead
  takes its place at once, up to five times. It reads what was said in the forum and goes on from there. What the leads
  used is added up. If the last of them ends early too, one more writes the review from the reports.

Every agent, and the lead, may add to the review:

- It starts one of the [agents for hire](#agents-for-hire), if you picked any, or another in place of one that ended
  without a report, on the same model and effort. An agent does so only when a place is free on the model, the lead also
  when its agent has to wait for one. **They start no other agents**: none on the model of the lead, for example, unless
  you picked one there.
- It has an agent that has reported go on, with a question or a task. That agent still knows all it did, and its copy of
  the repository is as it left it, so this is quicker than a new agent. Its answer is a second report, under the first.
  This works for local and CERN models, not for Claude ones.
- When an agent reports and can go on, the lead is told so once, with what the others still work on. It then gives it
  what is open, such as a part that a slow agent has not got to.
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
- Every 5 turns each agent is told what the others wait for from it. One that owes them nothing is reminded to read the
  forum and to post what it found and what it does now, or, when it wrote nothing since the last time, asked for what it
  has so far. **Turns between reminders**, under **Limits**, sets another number, or 0 for none.
- An agent that was reminded three times of a message and did not answer has no other tool until it does: each one tells
  it to say first what it knows so far. This ends too when who asked is gone, or when it is time to write its report.
- An agent on a local or CERN model hears what is new between its turns, one on Claude when it next uses the forum.
- The subforum closes with the review. Nothing said there goes to GitLab but what the lead takes into the review.

### Agents for hire

Pick them under **Let the agents talk**, with **Add an agent for hire**: a model, an effort and how many. They do not
start with the review and cost nothing until then. The lead or an agent starts one when it is needed, for a part of the
change that none of the others gets to in time, or a serious question that they cannot settle. It says why in the
subforum. Each starts once. The page of the review lists those that have not started.

Use them to start a review small and let it grow with the work: for example three local agents, and one on a Claude model
for hire. Without any, the review has the agents that you gave it and no others.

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
better shared by several agents that talk: one agent alone may not read all of it.

An agent makes its builds and scripts in its copy, in the folder `.review`. Its commands run on the pc of the runner,
with their temporary files in its `/tmp`.

Its Python environments are on the disk of that pc, in `/var/tmp/f9-ai-<user>-reviews`, as an environment on ceph takes
up to a minute, and there seconds. What uv, pip and apptainer download is cached beside them for all reviews on that pc,
so only the first review of a project downloads its packages. The cache begins anew every week.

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

- **They always run in a [sandbox](../swarm/how-it-works.md#safety)**, on your own runner too. It shows them the system,
  cvmfs and ceph, and they write in their copy alone. The home, AFS, `/tmp` and the other folders of the user whose
  runner it is are empty there. In it they build, run tests and use the network as anywhere else.
- **They cannot submit jobs to a cluster or the grid**, such as Vega or Arnes, nor upload files there or log in to
  another pc. The programs are there, such as `arcsub` and `ssh`, but the sandbox hides what they need: the grid proxy
  and its certificate, the ssh keys and the Kerberos ticket. The agents are told to test such code with a dry run or a
  stand-in. Do not keep a grid proxy or a key on ceph, where they could read it.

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
and run containers with cvmfs in it. They cannot push, and nothing they write goes to GitLab but the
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
