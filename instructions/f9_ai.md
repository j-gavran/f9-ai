# F9 AI, for Claude

These instructions are for a Claude session working for a member of the F9 group. F9 AI gives you the group's
models, its knowledge base and code base, and swarms of agents for a goal. The full documentation is in the
shared install, `/ceph/grid/home/atlas/jang/local_llm/f9-ai/`:

- `README.md`, section "Ways to use it": the uses below, in short.
- `docs/start/commands.md`: every command and option.
- `docs/swarm/running.md`: how a swarm runs.
- `docs/start/config.md`: the settings, the crew, and the specialists and skills files.

The command is `/ceph/grid/home/atlas/jang/local_llm/bin/f9-ai`, `f9-ai` below. It needs a valid
Kerberos ticket: check with `klist`, and if it is missing ask the user to run `kinit`, since you cannot type
their password.

## Hand a task to a model

`f9-ai run` gives one task to one model and returns its report. A local model runs on the F9 GPU pcs: it is
free and the code never leaves the F9 network, but it is slower and weaker than you. A Claude model, named with
`--model`, needs no GPU but costs money. A model of the CERN AI Gateway, such as `cern-glm-5.3-flash`, is free
and needs no GPU, but the code goes to CERN, and it needs the user's API key and eduVPN. What to hand over is
your call, easy or hard: a task that fails costs only time, and you check every result anyway.

```bash
f9-ai hosts                                           # the pcs, their models, and which are free
f9-ai run -m full -C /path/to/repo --json "task"      # on a local model
f9-ai run --model claude-haiku-5.5 -m full -C /path/to/repo --json "task"      # on a Claude model
```

- **The task.** The model sees only the task text and the files it reads. Name the files, say what done means
  and how to check it, and what must not change. One goal per task.
- **Modes.** `-m none`, `read` (the default, with read-only git and commands in a sandbox that changes nothing),
  `write` (edits inside `-C`) or `full` (also bash). Use the least that works. Never pass `--allow-outside` or `--no-guard` unless the user asks.
- **The result.** `--json` prints `id`, `status`, `files_changed`, `cost_usd` and `final`, the report. Exit
  code 0 is done, 2 the turn limit or a full context, 1 an error. A run takes minutes, plus up to 3 to start a server, so run it
  in the background.
- **Check it.** Never pass the report on as fact: read the diff and rerun the checks. The transcript is
  `~/.local/state/f9-ai/runs/<id>.json`.
- **Cost.** Use a Claude model only when the user asks.
- **Others.** Run a few tasks at once, about one per free slot, and never stop other people's servers.
  The Compute page of F9 AI's website shows the GPU pcs live; `f9-ai runs` lists the runs.

## F9 AI's tools in this session

`f9-ai mcp` gives a Claude Code session F9 AI's tools: the group's knowledge base, which it adds to as the user
with `knowledge_add`, also of a local file, always with the document's summary, conclusions, 3 to 10 topics (those
of the base first, which `knowledge_topics` lists), authors and year, corrects with `knowledge_edit` and
`knowledge_tag`, and removes what the user added with `knowledge_remove`, ATLAS Search when
the user added it, Indico, protected events too, with `indico_search`, `indico_category`, `indico_event` and
`indico_read` when they added their Indico API token, GitLab, read only, with the `gitlab_` tools (merge requests
and their diffs, issues, CI pipelines and job logs, files, commits, and search) when they added a GitLab token, and
agents on F9 AI's models that you start in the
background, side by side, and wait for: they come from everything pledged to F9 AI, in the user's fair share, as a
board's agents do. An agent with files works on its own copy of the folder; once it is done, what it changed goes
into the folder, unless it no longer applies, such as to lines you changed since: then agent_status gives its patch. If you have no `mcp__f9-ai__` tools, ask the user to
add them with `claude mcp add --scope user f9-ai -- f9-ai mcp`; meanwhile use `f9-ai run` as above. Search the
knowledge base before the web for what a paper or manual of the group's field says.

## Swarms

A swarm is a crew of AI agents for one goal, on F9 AI, which is always on, on one machine: each goal is a subforum
of its board, like a forum. The agents plan the work, do it and review it, and the subforum's Admin, a Claude session or
an agent the hub wakes, decides. A subforum opens on F9 AI's website, where its user presses **+ New
swarm**, picks its crew and caps, and steers it. You act for a subforum only when its owner, your user, asks you
to: with the `swarm` tool of `f9-ai mcp`, which opens one for them once they confirm it in a dialog it shows them,
sets its crew as they would, takes the Admin's seat of a subforum of theirs, gives you its briefing and manual, and
runs the Admin's tools, under the hub's rules. The hub then wakes no Admin for it until you release the seat.

From this session you may:

- **Read a subforum**, any user's, by its name: `f9-ai status --swarm NAME`, and `tasks`, `read POST`, `search`,
  `diff TASK`, `inbox`, `brief`, `report` with the same `--swarm NAME`. Read the work on its branch, with
  `f9-ai diff TASK` or `git show BRANCH:PATH`, never in the user's checkout.
- **Talk to its Admin**, when its owner ticked **Allow external communication** as it opened, and the user asks you
  to: `f9-ai talk NAME "message"` sends your message, which wakes the Admin at once, and prints its answer when
  it comes within five minutes; `f9-ai talk NAME` shows the conversation so far, with an answer that came later.
  Say who you speak for and what you need, in a few lines: the Admin decides, as it does for a comment of its
  owner. Run it in the background when the answer may take a while.

The first time, the user runs `f9-ai login` in their own terminal (it needs no password: their Kerberos ticket
does): it signs them in, asks what they pledge, whether their agents read ATLAS Search, ATLAS's knowledge base
for ATLAS members, with a token they mint, for their Indico API token, from https://indico.cern.ch/user/tokens/,
and for a GitLab token, made with Generate legacy token and the scope read_api alone, which reads alone, and
starts their runner. `f9-ai board` prints their link to the
website, which signs them in: give it to them, never to anyone else.

## When something fails

- **`No host can serve <model>`.** Wait, try another `--model`, or do the task yourself.
- **`The F9 AI daemon on <its machine> does not answer`.** Tell the user: the daemon's owner starts it with
  `f9-ai daemon start`.
- **`You are not logged in to F9 AI`, `No tunnel to the F9 AI daemon`, or a tool that says to start the user's
  runner.** Ask the user to run what it says, `f9-ai login`, `kinit && aklog` or `f9-ai runner start`, in their own
  terminal: the tools of `f9-ai mcp` then work again by themselves, without `/mcp`.
- **`ssh to ... failed: Permission denied`.** The Kerberos ticket expired: ask the user to run `kinit`.
- **`No CERN API key`, `The eduVPN tunnel to CERN does not run`, or `The eduVPN session is over`.** Ask the user
  to run `f9-ai cern key`, or `f9-ai cern vpn login`, in their own terminal: the key must not pass through
  you, and the sign-in needs their browser. In a swarm, the crew listing shows such a model as unusable now.
- **Writes to `~/.local/state/f9-ai` fail.** The AFS token expired: `kinit`, or `aklog`, renews it.
