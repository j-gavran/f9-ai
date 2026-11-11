# Without a board

The swarm shares the group's resources: the models on the GPU pcs, those of the CERN AI Gateway, the knowledge
base, arXiv and ATLAS Search. A subforum uses them as a crew on a board. You can also use them the classical way,
as one assistant at your terminal or in your editor: no board, no Admin, no crew. Nothing here opens a subforum.

Three ways, all of them as you. Log in first, with `f9-swarm login`: it sets your pledge, what your Claude and CERN
accounts give the swarm, and starts your runner. The swarm then shares it all, as for a board:

- **Your own session**, the chat or your editor's assistant, runs on your login and your runner. On a local model each
  of its requests leases a slot of the GPU pcs from the swarm's pool first, in your fair share: your use without a
  board is one more share of yours, beside your subforums, under the masters' allocations. When your turn has not
  come, the request waits, up to 15 minutes. A CERN model runs on your own key, Claude on your own login.
- **Its subagents**, the agents it starts with `start_agent`, come from the whole pledge of the swarm, as a board's
  agents do: the pool places each on a runner whose pledge gives its model, a pledger's Claude or CERN account, or
  any runner for a local model, in your fair share. One with no file tools (mode none), such as research in the
  knowledge base, runs on any such runner. One that reads or changes files works in your folder, which only your
  runner reaches: it runs there, within your own pledge. Its report comes back through the daemon.

| | What it is | Its models |
|---|---|---|
| `f9-swarm chat` | Claude Code's terminal, on a model of the swarm | local, CERN or Claude |
| `f9-swarm mcp` | the swarm's tools for your own Claude Code | your Claude, plus agents on the swarm's models |
| your runner's endpoint | OpenAI's and Anthropic's APIs, for your editor | local and CERN |

All three give the knowledge base, arXiv and, when you added it, ATLAS Search; and so does every agent of
`f9-swarm run` while you are logged in.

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
- **A Claude model** runs on your own Claude login, as `claude` does, and costs what Claude costs.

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

## Your runner's endpoint: your editor

Your runner serves the swarm's local and CERN models on `127.0.0.1` of its machine, port 8095 or the next free
one, for your key alone. `f9-swarm endpoint` shows its address and how to use it, and `--show-key` its key.

- A request names a model. A local one starts on a free GPU when it is not up, as for `f9-swarm run`, and its
  server answers through the ssh tunnel: llama.cpp speaks both APIs. A CERN one goes to the gateway through the
  eduVPN tunnel, Anthropic's API translated to OpenAI's on the way. A request for a model the swarm has not, such
  as Claude Code's own small one, gets the first of `agent.models`.
- **Claude Code in VS Code** on a model of the swarm: set `ANTHROPIC_BASE_URL`, `ANTHROPIC_AUTH_TOKEN` and
  `ANTHROPIC_MODEL`, as `f9-swarm endpoint` prints them, in the setting `claudeCode.environmentVariables`.
  Its subagents run on the same models. Open VS Code on the machine of your runner, such as over Remote-SSH.
- **An assistant that speaks OpenAI's API**, such as Continue or Cline: base URL `http://127.0.0.1:8095/v1`, your
  key as the API key, and a model of `f9-swarm endpoint`.

The endpoint leases each slot of the GPU pcs from the pool, as above, and then takes it on a server that runs, or
starts one where the GPU is free; an idle server stops by itself. `daemon.endpoint_port` sets the port, `0` none.
