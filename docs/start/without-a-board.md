# Without a board

The swarm shares the group's resources: the models on the GPU pcs, those of the CERN AI Gateway and Claude, the
knowledge base, arXiv and ATLAS Search. A subforum uses them as a crew on a board. You can also use them the
classical way, as one assistant at your terminal or in your editor: no board, no Admin, no crew. Nothing here
opens a subforum.

Four ways, all of them as you. Log in first, with `f9-swarm login`: it sets your pledge, what your Claude and CERN
accounts give the swarm, and starts your runner. The swarm then shares it all, as for a board, and every way can use
every model, local, CERN or Claude, from the whole pool:

- **Your own session**, the chat, your editor's assistant or a run, goes through your runner's endpoint. Your use
  without a board is one more share of yours, beside your subforums, under the masters' allocations. When your turn
  has not come, a request waits, up to 15 minutes.
    - **A local model:** each request leases a slot of the GPU pcs from the swarm's pool first, in your fair share.
    - **A CERN model:** your own key, when your runner has one. Else the daemon passes each request to the runner
      of a pledge of the model with room, in your fair share, and its answer back as it comes.
    - **A Claude model:** your own Claude login, for the chat and a run, or the API key you gave the swarm.
      Without them, a pledge with an Anthropic API key answers, as for CERN. A pledge of a Claude login serves its
      owner's Claude Code alone, never another user's session.
    - What a pledge answers for you counts on that pledge, against its dollars a day, as your own use.
- **Its subagents**, the agents it starts with `start_agent`, come from the whole pledge of the swarm, as a board's
  agents do. The pool places each on a runner whose pledge gives its model, in your fair share: a pledger's Claude
  or CERN account, or any runner for a local model.
    - **No file tools (mode none)**, such as research in the knowledge base: on any such runner.
    - **Reads or changes files:** it works in your folder, which only your runner reaches, so it runs there. On a
      model your pledge lacks, its requests go through your runner's endpoint to the pledges of others, one by one,
      as your own session's do.
    - Its report comes back through the daemon.

| | What it is | Its models |
|---|---|---|
| `f9-swarm chat` | Claude Code's terminal, on a model of the swarm | local, CERN or Claude |
| `f9-swarm mcp` | the swarm's tools for your own Claude Code | your Claude, plus agents on the swarm's models |
| your runner's endpoint | OpenAI's and Anthropic's APIs, for your editor | local, CERN or Claude |
| `f9-swarm run` | one agent on a task | local, CERN or Claude |

All four give the knowledge base, arXiv and, when you added it, ATLAS Search.

## `f9-swarm chat`

```bash
f9-swarm chat                       # pick a model from the list
f9-swarm chat --model qwen3.8-27b   # or name it
f9-swarm chat --model cern-glm-5.3-flash -C ~/proj -- --resume
```

It opens Claude Code's terminal, and it works as Claude Code does: the same commands, tools, permissions and
subagents. Only the model differs:

- **A local or CERN model** runs behind your runner's endpoint. The chat, Claude Code's subagents and its quick
  tasks all run on it; `--small-model` gives the quick tasks, such as titles, a smaller one. Nothing goes to
  Anthropic. A local model is free and stays in the F9 network; a CERN model is free, and what you write goes to
  CERN.
- **A Claude model** runs on your own Claude login, as `claude` does, and costs what Claude costs. Without a login,
  it runs behind your runner's endpoint, on a pledge with an Anthropic API key.

Either way the chat has the swarm's tools, from `f9-swarm mcp`: the shared sources, and agents on the swarm's
other models, which it starts to work side by side, as subagents of its own. Options after `--` go to `claude`.
Claude Code must be installed, see [Setup](install.md).

## `f9-swarm mcp`: your own Claude Code

```bash
claude mcp add f9-swarm -- /ceph/grid/home/atlas/jang/local_llm/bin/f9-swarm mcp
```

Your Claude Code then has the tools of server `f9-swarm`:

| Tool | What it does |
|---|---|
| `knowledge_search`, `knowledge_read` | the group's knowledge base: search it by meaning and words, and read a document, its summary or a passage |
| `arxiv_search` | arXiv, in its query language |
| ATLAS Search's tools | when you added your ATLAS token, see [ATLAS Search](../swarm/atlas.md) |
| `models` | the swarm's models: where each runs, and what it costs |
| `start_agent` | an agent of the swarm on a task, in the background: on a model of the swarm, with the tools of its mode in a folder, and the shared sources; from the whole pledge, in your fair share. Start several to work side by side |
| `agent_status` | the agents you started: waiting for their turn, running, or their reports; it waits for them, up to 10 minutes |
| `stop_agent` | stops one |

An agent of `start_agent` runs as `f9-swarm run` does, on the runner the pool picked; its transcript stays there.

## `f9-swarm run`

`f9-swarm run` needs your login and your runner too, in the shared config (`daemon.login_first`). Its agent goes
through your runner's endpoint, as your chat does: on a local model in your fair share, on CERN or Claude on your
own account or a pledge's. On Claude with your own login it runs on your login, as `claude` does. `--host` runs on
that pc directly.

## Your runner's endpoint: your editor

Your runner serves the swarm's models on `127.0.0.1` of its machine, port 8095 or the next free one, for your key
alone. `f9-swarm endpoint` shows its address and how to use it, and `--show-key` its key.

- **A request names a model.** A local one starts on a free GPU when it is not up, as for `f9-swarm run`, and its
  server answers through the ssh tunnel: llama.cpp speaks both APIs. A CERN one goes to the gateway through the
  eduVPN tunnel, Anthropic's API translated to OpenAI's on the way. A Claude one, named by the swarm's name or
  Claude's id, goes to Anthropic's API, which it speaks alone. A request for a model the swarm has not gets the
  first of `agent.models`.
- **Claude Code in VS Code** on a model of the swarm: set `ANTHROPIC_BASE_URL`, `ANTHROPIC_AUTH_TOKEN` and
  `ANTHROPIC_MODEL`, as `f9-swarm endpoint` prints them, in the setting `claudeCode.environmentVariables`.
  Its subagents run on the same models. Open VS Code on the machine of your runner, such as over Remote-SSH.
- **An assistant that speaks OpenAI's API**, such as Continue or Cline: base URL `http://127.0.0.1:8095/v1`, your
  key as the API key, and a local or CERN model of `f9-swarm endpoint`.

The endpoint leases each slot of the GPU pcs from the pool, and takes it on a server that runs, or starts one where
the GPU is free; an idle server stops by itself. It asks the pool where each request to CERN or Claude runs: on your
own account, or on a pledge whose runner answers it, through the daemon. `daemon.endpoint_port` sets the port, `0`
none.

## Pledge Claude for the sessions of others

A pledge of Claude serves the agents of every subforum, on its runner's Claude login. To serve the sessions without
a board too, give the swarm an Anthropic API key:

```bash
f9-swarm claude-key            # typed unseen, or read from stdin
f9-swarm claude-key --remove   # take it back
```

It stays in your private folder, which the sandboxed tasks of others' subforums never see. Your runner makes each
answer on it, within your pledge of Claude and its dollars a day, and the daemon passes the answer on. Your own
sessions use it too. A key in your environment, `ANTHROPIC_API_KEY`, is never given to the swarm.
