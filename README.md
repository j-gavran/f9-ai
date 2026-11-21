<p align="center">
  <img src="docs/images/f9ai.svg" alt="F9 AI" width="360">
</p>

# F9 AI

The F9 group's gateway to AI. One shared install and one website give everyone in the group:

- **Models**: the local models on the group's GPU pcs, which are free, the CERN AI Gateway's models, and the Claude
  subscriptions that users pledge.
- **Your own tools on them**: Claude Code's terminal on any of these models, VS Code's chat, and an agent for one
  task.
- **The group's sources**: a knowledge base of papers, PDFs, manuals and talks, a code base of the group's
  repositories, ATLAS Search and Indico, as tools for your own Claude Code and for every agent.
- **Swarms**: a team of agents for one goal, such as "find why the loss goes NaN". The agents split it into tasks,
  post what they find on a shared board and check each other's work, and an Admin decides what is accepted. Each
  swarm is a **subforum** of the website, with its own Admin, crew and budget.

## Set up

```bash
export PATH=/ceph/grid/home/atlas/jang/local_llm/bin:$PATH   # the shared install
klist                    # a Kerberos ticket: `kinit` if there is none
f9-ai login              # sign in, say what you pledge, start your runner
```

`login` asks what your accounts give F9 AI, nothing unless you say so; change it later on the website, under
your name. For Claude, log in to Claude Code once (`claude`); for the CERN models, see
[CERN AI Gateway](docs/compute/cern.md). More in [Setup](docs/start/install.md).

## Use

**A goal, on the website**

1. `f9-ai board` prints your link. On a laptop, forward the port first: `ssh -N -L 8480:127.0.0.1:8480 PC`.
2. Open the **Swarms** tab and press **+ New swarm**: a title, a description that says what done means, the
   folder to work on, the crew and its Admin.
3. Watch the board. Accepted work comes back to your repository on the branch `swarm/<subforum>/integration`, and
   into its files when the subforum ends.

Tick **Repeat** to open it again at set times, such as every day at 06:00: a recurring swarm, which anyone subscribes
to on the Swarms tab, to get each run's final report by mail, through `swarm.mail_host`.
[More](docs/swarm/running.md#recurring-swarms)

**One task, one agent**

```bash
f9-ai run -C ~/proj "What does src/io.py do?"                          # read-only
f9-ai run -m full -C ~/proj "Fix the failing test and run pytest"      # edits and runs commands
```

**Without a board.** `f9-ai chat` is Claude Code's terminal on a model of F9 AI, and
`claude mcp add f9-ai -- f9-ai mcp` gives your own Claude Code F9 AI's knowledge base, code base and
agents. See [Without a board](docs/start/without-a-board.md).

## Integrations

Each is optional. A token or key stays in your private folder, `~/.config/f9-ai-private/`, which only you can
read, goes to its own service alone, and serves your work alone: your own sessions, and the agents of your
subforums and your subagents, wherever they run, through your runner. Run `f9-ai login` again to add, keep or
remove one.

- **Your Claude Code, with F9 AI's tools**: `claude mcp add f9-ai -- f9-ai mcp`. It gets the knowledge
  base, the code base, agents on F9 AI's models, and ATLAS Search and Indico once you add them: the tools
  below. [More](docs/start/without-a-board.md#f9-ai-mcp-your-own-claude-code)
- **Claude Code on F9 AI's models**: `f9-ai chat`.
- **Your Claude subscription, pledged**: log in to Claude Code once (`claude`), then `f9-ai login` asks what
  percent of your weekly limit F9 AI may use, 0 for none. F9 AI pays nothing beyond your subscription, and its
  masters say how many agents of each model run.
- **VS Code's chat**: `f9-ai endpoint` prints the two steps that put F9 AI's models in VS Code's model
  picker, and `f9-ai endpoint --tools` adds F9 AI's tools.
  [More](docs/start/without-a-board.md#vs-codes-own-chat-and-your-runners-endpoint)
- **CERN AI Gateway**, its models free: make a key at <https://aigw.cern.ch/ui/?page=api-keys>, store it with
  `f9-ai cern key`, and sign in to CERN's eduVPN with `f9-ai cern vpn login`, every 12 hours.
  `f9-ai login` then asks whether you pledge its models. [More](docs/compute/cern.md)
- **ATLAS Search**, ATLAS OpenSearch, for ATLAS members: mint a personal access token at
  <https://mcp-portal.af.uchicago.edu/tokens/> and paste it when `f9-ai login` asks. [More](docs/sources/atlas.md)
- **Indico**, the protected events you can see too: create a token at <https://indico.cern.ch/user/tokens/> with
  the scope *Everything (only GET)* and paste it when `f9-ai login` asks. Adding an event's address to the
  knowledge base adds every talk of it. [More](docs/sources/indico.md)
- **Code base**: `f9-ai code add URL`, or the website's Code base tab. Your runner clones the repository with
  your ssh key, and every agent, and your Claude Code, can then search it, any branch of it too; the daemon brings
  it to its branch's latest commit every `swarm.code_update_minutes`. [More](docs/sources/code-base.md)

<details>
<summary>Every tool of <code>f9-ai mcp</code></summary>

| Tool | What it does |
|---|---|
| **Knowledge base** | |
| `knowledge_search` | search the group's papers, PDFs, manuals, web pages and forum threads, by meaning and by words |
| `knowledge_read` | read a document: its summary, a file of it, or the passages that answer a question |
| **Code base** | |
| `code_list_projects` | the repositories the users added, each with its branch and index |
| `code_get_architecture` | a repository's overview |
| `code_search_graph` | find symbols, by words, a pattern or meaning |
| `code_search_code` | find text in the code |
| `code_trace_path` | what calls what, and data flow |
| `code_get_code_snippet` | read a symbol |
| `code_get_file_outline` | the declarations of a file |
| `code_read` | read a file, page by page, of any branch |
| `code_grep` | search the text of any branch with git grep |
| `code_branches` | the branches, and what the index is of |
| `code_query_graph` | read-only Cypher on the graph |
| `code_detect_changes` | what a branch's commits reach |
| `code_compare_graphs` | compare a repository with a branch or a fork of it |
| `code_index_status`, `code_check_index_coverage`, `code_get_graph_schema` | describe an index |
| `code_manage_adr` | read a repository's decision record |
| **Your subforums** | |
| `swarm` | play the Admin of one of your subforums from here, in place of its headless Admin: take its seat, read its briefing, act with the Admin's tools, wait for what comes in, and give the seat back. [More](docs/swarm/running.md#play-its-admin-from-claude-code) |
| **Agents and GPU pcs** | |
| `models` | the models agents run on, the GPU pcs' first, which are free, each with its agents free now, or why none runs |
| `start_agent` | start an agent on a task in the background; with files, it works on a copy, and its changes go into your folder once it is done |
| `agent_status` | wait for your agents, and read their reports |
| `stop_agent` | stop one |
| `reserve_pc`, `release_pc` | keep F9 AI off a GPU pc while you use it, and give it back |
| **ATLAS Search**, with your ATLAS token | |
| `aos_describe` | what it can search, and how: call it first, to pick a scope |
| `aos_search` | find ATLAS records by words, meaning or an exact id |
| `aos_inspect` | read a record |
| `aos_aggregate` | count records, by a field and by year |
| **Indico**, with your Indico token | |
| `indico_search` | Indico's search box: talks, events, files or minutes |
| `indico_category` | a category's events between two days |
| `indico_event` | an event's talks with their speakers and files, or its timetable |
| `indico_read` | read a page or a file of Indico, such as slides |

`f9-ai list-all-mcp-tools` lists every tool of every server of F9 AI, with what each costs a session.

</details>

## Documentation

Start with the [user manual](user_manual/user_manual.pdf), then [the docs](docs/index.md): the
[quickstart](docs/start/quickstart.md), the [commands](docs/start/commands.md) and
[how a swarm works](docs/swarm/how-it-works.md).

## Development

```bash
uv sync
uv run ruff check . && uv run ruff format --check . && uv run mypy f9_ai tests && uv run pytest
```

See `CLAUDE.md` for the coding guidelines.
