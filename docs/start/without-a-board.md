# Without a board

F9 AI shares the group's resources: the models on the GPU pcs, those of the CERN AI Gateway and Claude, the
knowledge base, arXiv and ATLAS Search. A subforum uses them as a crew on a board. You can also use them the
classical way, as one assistant at your terminal or in your editor: no board, no Admin, no crew. Nothing here
opens a subforum.

Four ways, all of them as you. Log in first, with `f9-ai login`: it sets your pledge, what your Claude and CERN
accounts give F9 AI, and starts your runner. F9 AI then shares it all, as for a board: every way can use
every model, local, CERN or Claude, from the whole pool, in your fair share. Your use without a board is one more
share of yours, beside your subforums, under the masters' allocations.

- **Your own session**, the chat, your editor's assistant or a run, is yours: it runs on your machine.
    - **A local model:** each request leases a slot of the GPU pcs from F9 AI's pool first. When your turn has
      not come, it waits, up to 15 minutes.
    - **A CERN model:** on your own key, when your runner has one. Else the daemon passes each request to the runner
      of a pledge of the model with room, which answers it on its key, and the answer back as it comes.
    - **A Claude model:** on your own Claude login. A Claude login serves Claude Code alone, so no pledge answers
      your session's requests. Without a login, `f9-ai run` runs its agent on a pledge, as below; the chat
      offers the local and CERN models, and its agents on Claude come from the pledges.
- **Its agents**, those it hires with `hire_agent`, and a run on Claude without your login, come from the whole
  pledge of F9 AI, as a board's agents do. The pool places each on a runner whose pledge gives its model: a
  pledger's Claude login or CERN key, or any runner for a local model. It runs whole there, as that user, sandboxed
  on another user's runner, as a task of another user's subforum is: it writes its own copy alone.
    - **No file tools (mode none)**, such as research in the knowledge base: nothing more.
    - **Reads or changes files:** it works on its own copy of your folder, made when it starts, in F9 AI's
      shared folder of copies, `daemon.subagents`, beside that of the subforums, which every runner reaches:
      `subagents/<you>/<id>/repo`. The copy is one git repository at its top: the repository your
      folder is in, with its history, your uncommitted changes and new files; or, when the folder is in none, the
      folder alone, in a repository of its own. Repositories nested in it come along as plain files of the copy, so
      that one repository holds every change. What a repository ignores stays out of it.
    - **Its folder** is the one it is given; else the chat's, or the folder of `f9-ai mcp -C`; else your
      editor's workspace folder, which VS Code gives F9 AI's tools when they ask; else where they run. Never
      your home folder, nor one that holds it, in any mode: its copy would be too large, and readable by the
      group. Such an agent, or a run, is refused, with the folder to give instead: your project's.
    - **What it changed goes into your folder once it is done**: your files changed, new files made and gone ones
      removed, into the nested repositories too, as changes you commit when you want. Your session puts them there
      as it hears the agent is done, or your runner within a minute when no session did, and only on the machine
      the copy came from, as each pc has a `/data0` of its own; a run on a pledge does it at its end. Changes that
      no longer apply as a whole, such as to lines you changed since, leave your files as they were: the patch is
      then beside your runs (`~/.local/state/f9-ai/subagents/`), for `git apply` at the top. An agent that did
      not end done, such as one stopped, leaves its patch there too. Your folder never gets a `.git` of the
      swarm's.
    - Its report comes back through the daemon.

| | What it is | Its models |
|---|---|---|
| `f9-ai chat` | Claude Code's terminal, on a model of F9 AI | local, CERN, or Claude on your login |
| `f9-ai mcp` | F9 AI's tools for your own Claude Code | your Claude, plus agents on F9 AI's models |
| VS Code's own chat, through your runner's endpoint | F9 AI's models in VS Code's model picker; OpenAI's and Anthropic's APIs for other editors | local and CERN |
| `f9-ai run` | one agent on a task | local, CERN or Claude |

All four give the knowledge base and, when you added it, ATLAS Search. The agent of `f9-ai run` and the agents
you start search arXiv too; your Claude Code searches the web itself.

A copy of your folder is readable by the group, as a subforum's repository is: give an agent with files no folder
that holds what others must not read. A copy is removed a day after its agent ended.

## `f9-ai chat`

```bash
f9-ai chat                          # pick a model from the list
f9-ai chat --model Qwen4-35B-A3B-192k    # or name it
f9-ai chat --model cern-glm-5.3-flash -C ~/proj -- --resume
f9-ai chat --model Qwen4-35B-A3B-192k --window 65536      # the tokens of one request, which it compacts before
```

It opens Claude Code's terminal, and it works as Claude Code does: the same commands, tools, permissions and
subagents. Only the model differs. The list holds the models F9 AI's masters turn on in the agent budget
(`f9-ai master budget`): a local model unless the budget turns it off with 0, a CERN or Claude model only when the
budget gives it agents. `--model` refuses one the budget turns off.

- **A local or CERN model** runs behind your runner's endpoint. The chat, Claude Code's subagents and its quick
  tasks all run on it; `--small-model` gives the quick tasks, such as titles, a smaller one. Nothing goes to
  Anthropic, and your claude.ai connectors are off: they need your claude.ai login, for which the endpoint's key
  stands in. A local model is free and stays in the F9 network; a CERN model is free, and what you write goes to
  CERN.
- **A Claude model** runs on your own Claude login, as `claude` does, and costs what Claude costs.

Either way the chat has F9 AI's tools, from `f9-ai mcp`: the shared sources, and agents on F9 AI's
models, Claude's too, which it starts to work side by side. Options after `--` go to `claude`. Claude Code must be
installed, see [Setup](install.md).

**Its models and effort.** On a local or CERN model, `/model` lists F9 AI's models that the budget turns on, local
and CERN, each with the efforts it takes, and switches the chat to one: the chat gives Claude Code that list
(`modelPicker`), as its own discovery of a gateway's models keeps none whose name lacks "claude". `/effort`, or
`--effort` after `--`, sets the effort Claude Code asks for, `low` to `max`, and each model answers at the nearest
it takes, the higher of two as near: Qwen4-35B-A3B, which takes `low`, `high` and `xhigh`, answers `medium` at
`high` and `max` at `xhigh`; Qwen3.8-27B, which takes `low` to `high`, answers `xhigh` and `max` at `high`. A model
without effort levels, such as GLM-4.7-Flash, thinks as its config says, and with thinking off a model goes at its
lowest effort. Without an effort asked, a model answers at its own, `effort` in `config.yaml`. The chat sends each
model's chat-template settings too, as agents get them, such as Gemma's switch for thinking.

**Its thinking.** A model thinks by default: Claude Code asks for it in every request until you turn it off (with
`MAX_THINKING_TOKENS=0`, say), and then the model answers without thinking, at its lowest effort. Claude Code shows the
thinking, keeps it, and sends it back with the turns after, so each turn's thinking carries over to the next, as it
does for an agent: the server of a local model hands it to the model's chat template, whose own settings keep it,
Qwen's, GLM's, Nemotron's, Inkling's and Muse Glimmer's in every turn, Gemma's in its turns of tool calls; a CERN
model gets it as its `reasoning_content`.

**Its window.** Claude Code compacts the conversation before it fills the context of one request: it keeps the
room of its longest reply free, and some more. A local model's server shares its context between its slots, such as
`Qwen4-35B-A3B-96k-2-slots`' two, 98,304 tokens each on a free GPU, so the chat says at its start how many tokens one
request of its model holds: those of the model's servers that run now, else a free GPU's; `--window` sets it. On a local
model the chat also leaves out the tools of Claude Code's background work, cron, worktrees and teams, some 10,000
tokens of every request, and keeps replies under 16,384 tokens. No model of the endpoint runs Claude Code's web
search, which is Anthropic's own; its WebFetch works. A request longer than its server's slot comes back as the
context too full, as Anthropic's API says it.

## `f9-ai mcp`: your own Claude Code

```bash
claude mcp add --scope user f9-ai -- /ceph/grid/home/atlas/jang/local_llm/bin/f9-ai mcp
```

`--scope user` adds it for every folder you start Claude Code in, not only this one. Your Claude Code then
has the tools of server `f9-ai`:

| Tool | What it does |
|---|---|
| `knowledge_search`, `knowledge_read` | the group's knowledge base: search it by meaning and words, and read a document, its summary or a passage. Each hit and document names the path of its whole text, its `text.md` on ceph, which Claude Code reads or greps there at once |
| `code_list_projects`, `code_read` and the other `code_` tools | the group's [code base](../sources/code-base.md): its repositories, their files, and every tool of codebase-memory-mcp that reads their indexes, such as `code_search_graph`, `code_trace_path` and `code_get_architecture` |
| ATLAS Search's tools | when you added your ATLAS token, see [ATLAS Search](../sources/atlas.md) |
| `models` | F9 AI's models: where each runs, what it costs, and as the daemon says, how many of its agents the masters allow at once, are online (through whose runners, for Claude and CERN), run and are free now, or why none runs on it, such as the masters' budget; and the efforts it takes; an agent without a model gets the first of `agent.models` the pool runs now, else a local one, and one on a model that no agent runs on is refused |
| `hire_agent` | hires an agent of the F9 group for a task, in the background: local, CERN or Claude from the pledge, on a model the masters' agent budget allows, with the tools of its mode on a copy of a folder, and the shared sources; from the whole pledge, in your fair share. Claude Code first asks you how many agents of which kinds to hire, and at which effort, one of the model's or auto, with what `models` shows of each; you decide, and it gives each its task as it hires it, picking the effort each task needs where you chose auto. A local agent needs a minute or two to start when no server of its model runs; a CERN one may be unavailable; a Claude one comes from the pledges. Its hire ends with its report. Claude Code sizes each agent's run to its task: `max_turns`, the most model turns it takes; of a local or CERN agent, `max_compactions`, the handoff notes it may write as its context fills before it must report, and `compact_at`, how full the context gets before it writes them. Without them, a local or CERN agent runs as the config's `agent` section says, 40 turns and 3 handoff notes, which a long task, such as reading through a large repository, outgrows. A Claude agent has no cap of dollars, and none of turns but its `max_turns`, at which the daemon stops it: it hears of its turns every 30 s |
| `agent_status` | the agents you hired, a line each; with their ids, each one waiting for its turn, running, or its report, with the patch of what it changed; it waits for them, up to 10 minutes |
| `fire_agent` | fires one, which stops at once |
| `reserve_pc` | keeps F9 AI off the GPU of a pc you need: from now for 30 minutes, as `f9-ai complain` does, or as long as you ask, up to a week; or from a time to come until another, such as for a night. Its servers there stop as it begins |
| `release_pc` | gives a pc you reserved back to F9 AI before then, or cancels your next reservation of it |
| `ocr_pdf` | reads a PDF or an image of your machine with OCR, as the knowledge base reads its PDFs: Granite-Docling on the GPU pcs writes each page in Markdown, its tables and its formulas in LaTeX, a scan too. The Markdown goes into a file, the PDF's name with `.md` beside it, or `out`; it refuses to write over a file that is there. The answer gives the file and its first 2,000 characters. `pages`, such as `3-7`, reads some of them; blank pages are left out. Some 12 pages go at once: 16 pages took 29 s |

An agent of `hire_agent` runs as `f9-ai run` does, on the runner the pool picked; its transcript stays there.

Claude Code asks before it reads a file outside your project, such as a text of the knowledge base. To let it read
and grep the base without asking, in every project, add this rule to `permissions.allow` in `~/.claude/settings.json`;
a Read rule covers Grep too:

```json
{"permissions": {"allow": ["Read(//ceph/grid/home/atlas/jang/local_llm/knowledge_base/**)"]}}
```

Claude Code shows Claude only the server's instructions and its tools' names when a session starts, and loads a
tool's description and parameters when Claude searches for it. The instructions of `f9-ai` say what each part is
for and where to start, such as `code_list_projects` and `code_get_architecture` for the code base, and
`knowledge_search`, `code_list_projects`, `code_search_graph` and `hire_agent` load at once.
[`f9-ai list-all-mcp-tools`](commands.md#f9-ai-list-all-tools-and-list-all-mcp-tools) shows both. A session
keeps the tools its server had when it started: after F9 AI gains a tool, reconnect `f9-ai` with `/mcp`, or
start a new session.

**It stays connected.** `f9-ai mcp` answers Claude Code from its start, logged in or not, so `/mcp` never shows
it failed for want of a login or a tunnel:

- **Your login.** Until you log in, its tools answer that you run `f9-ai login`. It reads your login at its next call,
  with no restart.
- **The daemon.** It opens its tunnel to the daemon at its first call, and again when the tunnel broke. A call waits
  for a daemon that restarts as long as it waits for its answer, a minute. When ssh opens no tunnel, as with an
  expired Kerberos ticket, its tools say to run `kinit && aklog`, and it reconnects at the next call.
- **Calls at once.** Each tool call runs in a thread of its own, while the next ones run too: the agents of an
  assistant that share one `f9-ai mcp`, as opencode's do, search while another waits in `agent_status`. When Claude
  Code cancels a call, such as when you press Esc while `agent_status` waits, its answer is never sent: a late answer
  made Claude Code drop the connection.
- **What only you can do.** When agents wait as no runner runs their model, and yours does not run either,
  `hire_agent`, `agent_status` and `models` say so, with how to start it: `f9-ai runner start`, after
  `kinit && aklog` when your ticket expired. Claude Code tells you.

## `f9-ai run`

`f9-ai run` needs your login, in the shared config (`daemon.login_first`), and on a local or CERN model your
runner: its agent goes through your runner's endpoint, as your chat does, in your fair share. On Claude it runs on
your own Claude login, as before. Without one, it runs on a pledge of the model, as an agent of `hire_agent`: on a
copy of its folder, whose changes it applies to the folder at its end; when they no longer apply, as you changed the
same lines meanwhile, it says where the patch is. `--host` runs on that pc directly.

## VS Code's own chat, and your runner's endpoint

Your runner serves F9 AI's local and CERN models on `127.0.0.1` of its machine, port 8095 or the next free one,
for you alone, with OpenAI's API and Anthropic's: it answers your own user on this machine whatever key a program
gives, and another user's program only with your key, of `f9-ai endpoint --show-key`. VS Code's own chat uses them as models of its own, from its
model picker: no other extension, and no GitHub account (VS Code 1.122 or later).

```bash
f9-ai endpoint --json     # F9 AI's models for VS Code, to paste
f9-ai endpoint --vscode      # or written into VS Code's settings here, when VS Code runs on this machine
```

- **Paste them:** in VS Code, run **Chat: Manage Language Models**, then **Add Models** and **Custom Endpoint**. It
  asks for a name, such as `F9 AI`; an API key: any word, such as `f9`, as the endpoint knows you by your user;
  and the API type: **Chat Completions**. In the `chatLanguageModels.json` it then opens, put what `--json` prints
  in place of its new entry. Its models then show in the chat's model picker as `Qwen4-35B-A3B-96k-2-slots (F9, local)`,
  `cern-glm-5.3-flash (F9, CERN)` and so on, each with the tokens of one request on a free GPU, and tools.
- **F9 AI's tools**, its knowledge base, ATLAS Search and agents, in the chat's Agent mode: run
  `f9-ai endpoint --tools` on the pc. It adds their server, `f9-ai mcp`, to `~/.copilot/mcp-config.json`
  there, which VS Code's chat connected to the pc reads, as **MCP: Open Remote User Configuration** shows, in
  Copilot's format, `mcpServers`. Reload VS Code's window: **MCP: List Servers** then shows `f9-ai`.
- **`--vscode`** writes them itself, when VS Code runs on this machine: into its `~/.config/Code/User`, or the
  `chatLanguageModels.json` or `User` folder at PATH, in place of an earlier list of F9 AI's.
- **Over Remote-SSH**, VS Code keeps its settings on your laptop, not on the pc: paste them there, as above. If its
  chat does not reach the endpoint, forward port 8095 in VS Code's Ports view.
- **Without a GitHub account**, VS Code's titles and commit messages take a model of its own: set
  `chat.utilityModel` and `chat.utilitySmallModel` to models of F9 AI, such as Qwen4-35B-A3B-96k-2-slots.
- **Claude Code** on a model of F9 AI: `f9-ai chat`.
- **Another assistant of OpenAI's API**, such as Continue or Cline: base URL `http://127.0.0.1:8095/v1`, any key,
  and a model of `f9-ai endpoint`.
- **opencode**: `f9-ai endpoint --opencode`, see [below](#opencode).

A request names a model. A local one starts on a free GPU when it is not up, as for `f9-ai run`, and its server
answers through the ssh tunnel: llama.cpp speaks both APIs. A CERN one goes to the gateway through the eduVPN
tunnel, Anthropic's API translated to OpenAI's on the way. A request for a model the endpoint has not, such as
Claude Code's own small one, gets the first of `agent.models`. The endpoint leases each slot of the GPU pcs from
the pool, and takes it on a server that runs, or starts one where the GPU is free; an idle server stops by itself.
It asks the pool where each request to a CERN model runs: on your own key, or on a pledge whose runner answers it,
through the daemon. `daemon.endpoint_port` sets the port, `0` none.

Each conversation with a local model gets a server, chosen as [an agent's run](../compute/how-it-works.md)
chooses its own. Conversations at once, such as an assistant's subagents, spread over the free slots of the
model's pcs, and start a server on a free GPU when none has room. A conversation goes on on its server, which
keeps its transcript cached, so a turn reads only what is new. The endpoint knows a conversation by its start, its
system prompt and first message, which an assistant sends again at every turn; each subagent starts its own.
A conversation holds its slot for 5 minutes after an answer that calls tools, while they run. Any other answer
frees it at once, such as a subagent's last, so that the next conversation can take it; should the conversation
go on, it goes back to its pc when there is room, whose server may still cache it. A request without tools, such
as one for a session's title, holds none, and starts no server while one of the model answers or loads for you:
a session's first request and its title's start one server between them. When your other conversations fill a
conversation's server, it looks every minute for a free slot on another pc and moves there, as a run does.

A model that is not up loads first, which takes up to 20 minutes for the largest. Claude Code, through `f9-ai
chat`, and opencode, through `f9-ai endpoint --opencode`, wait for the answer up to an hour; other assistants may
give up sooner and ask again. A request whose assistant gives up, or that you stop, gives its slot back. A
conversation whose assistant gave up while its server loads keeps its place there for 5 minutes, so that when the
assistant asks again it waits for that server rather than start another on a second pc.

## opencode

[opencode](https://opencode.ai), an open-source coding agent in the terminal, runs on F9 AI's models too, with F9
AI's tools. Run this on the machine where opencode and your runner run:

```bash
f9-ai endpoint --opencode
```

It needs opencode 2, started once, which makes its config folder, `~/.config/opencode`: the command asks opencode
where it is. In its `opencode.jsonc` there, or its `opencode.json`, it puts two entries in place of earlier ones of
F9 AI's, and keeps the rest:

- **The provider `f9`**: F9 AI's local and CERN models through your runner's endpoint, as `f9/Qwen4-35B-A3B` and so
  on. Each has the tokens of one request on a free GPU, and opencode compacts a session before it fills them. A
  model's efforts are its variants, such as `f9/Qwen4-35B-A3B#low`, and `#none` turns thinking off where the model
  can. A model without a default effort has no variants: it thinks as its chat template decides.
- **The MCP server `f9-ai`**: F9 AI's tools, its knowledge base, ATLAS Search, Indico, GitLab and agents.

It first asks which of the models get a subagent of opencode; Enter keeps those that have one. Each is a general
agent on one model, such as `f9-Qwen4-35B-A3B` on `f9/Qwen4-35B-A3B`: opencode's own prompt and all its tools, as
its `general` subagent has them, questions to you aside. Its description tells opencode's agent where the model
runs and how many tokens it reads at once, so that it hands each piece of work to a fitting one, several at once.
They are files in `~/.config/opencode/agents/f9-ai/`, a folder of F9 AI's alone: the command writes it anew each
time, and keeps your own agents beside it. Without a terminal, it keeps the subagents there are.

opencode reads the file again by itself. Pick a model with `/models`, or make one the default in the file:
`"model": "f9/Qwen4-35B-A3B"`. The file is plain JSON afterwards: when it had comments, the file as it was stays
beside it, as `opencode.jsonc.bak`. Run the command again when your runner's port changes, or F9 AI's models do.
It changes nothing for opencode 1, whose config has another shape: update it to opencode 2 first.

**Subagents.** A subagent of your own runs on a model of F9 AI when its file names it. This one,
`~/.config/opencode/agents/reviewer.md`, reviews on a CERN model and changes nothing:

```markdown
---
description: Reviews the current changes for bugs, reading only
mode: subagent
model: f9/cern-glm-5.3-flash#high
permissions:
  - action: edit
    resource: "*"
    effect: deny
  - action: shell
    resource: "*"
    effect: deny
---
List the bugs of the current changes, most severe first, with file and line.
```

Ask opencode's agent to use a subagent, such as `f9-Qwen4-35B-A3B` or the reviewer. opencode runs a subagent's
tools in your folder, and only its model runs on F9 AI, each request in a slot of your fair share: subagents that
work at once take a slot each, on servers of their own while the pcs have room, see
[the endpoint](#vs-codes-own-chat-and-your-runners-endpoint). F9 AI's own `hire_agent` instead runs a whole agent on
F9 AI, on a copy of the folder, Claude from the pledges too.
