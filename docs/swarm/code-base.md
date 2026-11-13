# The Code Base

The code base holds the git repositories the users add, such as the group's analysis code, for every agent of the
swarm to read. It sits beside the [knowledge base](knowledge.md), which holds the outside sources. Each repository
has a graph of its code by [graphify](https://github.com/Graphify-Labs/graphify): every file, class and function,
and what calls, imports, contains and inherits what. The agents search that graph, see what a symbol connects to,
and read the files.

## The repositories

The repositories are in `/ceph/grid/home/atlas/jang/local_llm/code_base` (`swarm.code_dir`), a folder of group f9,
which every user and every agent reads.

- **Names.** A repository goes by its path on its host, as its URL gives it, and sits in that folder of the code
  base: `https://gitlab.cern.ch/atlas/athena` is `atlas/athena`, in `code_base/atlas/athena`, and its fork
  `https://gitlab.cern.ch/atlas-dch-seesaw-analyses/athena` is `atlas-dch-seesaw-analyses/athena`, beside it. The
  tools, the commands and the website take its whole name, or only its last part while no other repository ends
  so: `SeeSawML` for `ijs-f9-ljubljana/SeeSawML`. With both athenas in, `athena` names neither, and the answer
  lists their whole names.

- **Adding one.** Give its https or ssh URL on the **Code base** page of the website, or with
  `f9-swarm code add URL`, and a branch, by default its remote's. Your runner clones it there, with your ssh key. A
  gitlab.cern.ch https URL is cloned over ssh, at `ssh://git@gitlab.cern.ch:7999/`, so that a private repository
  of a group you are in, such as `https://gitlab.cern.ch/ijs-f9-ljubljana/f9-swarm`, works as a public one does.
  A browser's URL of its tree works too.
- **Submodules.** A repository is cloned without its submodules: each is a repository of its own. The Code base
  page lists a repository's submodules, with the URL each resolves to and the name it has as a repository, and adds
  one with a click, with its own branch and graph; one already in says so.
- **Updating one.** Any user updates a repository, or switches it to another branch of its remote: their runner
  fetches it and checks the branch out as it is on the remote. Whatever was changed in the folder is dropped, so a
  repository of the code base is always a branch of its remote. Everyone, and graphify, sees the new code at once.
- **Never pushed.** A runner only clones, fetches and checks out; the push URL of every repository goes nowhere. Its
  git refuses local and command transports, such as a `file://` URL.
- **Removing one.** Whoever added it, or a master, removes it: its folder and its graph go, and its group's folder
  too once it holds no other repository.
- **Permissions.** A runner clones and updates with its user's umask set to 002, and the repository shared with the
  group, so any user's runner updates a repository that another one cloned.

A runner needs git, and your ssh key known to the remote, in an ssh agent or without a passphrase, since nobody types
a password for it. Its readiness says when it cannot.

## The graphs

After each clone and update, the daemon draws the repository's graph with graphify, one repository at a time, in
`.graphs` of the code base, outside the repository itself. graphify reads the code with tree-sitter, for some 40
languages, and calls no model: the daemon runs it without any key. f9-swarm's 221 files take some 8 seconds, for
6162 nodes and 17469 edges in 294 communities. It reads with 4 processes, at the lowest priority, so that it takes
only what the daemon's pc has spare.

A search loads the repository's graph into graphify's server, graphify-mcp, which the daemon starts on the first
search and keeps for the searches that follow, of every user and agent: the first takes a second or so, the next ones
a few hundredths. While a server starts, the searches of its repository wait for it rather than load the graph again.
A graph searched no more for 10 minutes leaves the memory, and each search starts the 10 minutes again. A graph drawn
anew, or a repository removed, ends its server: the next search loads the new graph. The servers run below the
daemon's priority, and several repositories' at once.

graphify loads a graph of up to 1 GiB, as its graph.json, rather than its own 512 MiB. One of athena's size, some
0.7 GB, loads in about half a minute and holds some 1.5 GB of memory while it is loaded; a search of it takes up to
a few seconds. A larger graph cannot be searched.

The **Code base** page lists the repositories with their branch, commit and graph, and what each user may do to
them; a repository's page shows its graph as graphify draws it, with its communities in colors, a search, and each
node's connections on a click. Above 5000 nodes, graphify draws its communities instead of its nodes; of a graph too
big even for that, such as athena's, it draws no page, and the repository's page says so.

## The agents' tools

Every agent of a subforum and its Admin, every subagent of a user, and a user's own Claude Code, chat and VS Code
through [`f9-swarm mcp`](../start/without-a-board.md) read the code base through the daemon:

| Tool | What it does |
|---|---|
| `code_search` | without a repository, lists them with their branch and commit; with one and no question, its overview: its size, its most connected symbols, which everything flows through, and its largest communities; with a question, the files, classes and functions that answer it, each with its file and line, and how they connect |
| `code_explain` | a file, class or function, and what it connects to: what it calls and what calls it, what it imports, contains and inherits |
| `code_path` | how two symbols connect: the shortest path between them in the graph, hop by hop, with how sure each hop is |
| `code_community` | the members of a community, a part of the repository whose symbols belong together, each with its file: by its id, as the overview gives them, or its name, as a search shows it |
| `code_read` | a file of a repository, page by page, or the entries of a folder |

An agent is told of the code base when the swarm has one, and that its repositories are shared copies that it
never changes: it changes code in its working directory. The Admin's manual says so too, and that it reads what a
goal concerns before it plans, and names the repository, its files and its symbols in the tasks it makes. A Claude
Code session that started `f9-swarm mcp` before the code base came gets its tools once it connects again (`/mcp`).

## From the command line

| Command | What it does |
|---|---|
| `f9-swarm code list` | the repositories, with their branch, commit and graph |
| `f9-swarm code add URL [--branch B]` | adds a repository: your runner clones it |
| `f9-swarm code update REPO` | updates it to its branch as it is on its remote now; `REPO` is its whole name, such as `atlas/athena`, or its last part while that is the only one |
| `f9-swarm code branch REPO BRANCH` | switches it to another branch of its remote |
| `f9-swarm code remove REPO` | removes a repository you added, with its graph |
| `f9-swarm code search REPO [QUERY]` | searches it by its graph; without a query, its overview |
| `f9-swarm code explain REPO SYMBOL` | a symbol, and what it connects to |
| `f9-swarm code path REPO SOURCE TARGET` | how two symbols connect |
| `f9-swarm code community REPO COMMUNITY` | the members of a community, by its id or name |

## Setting it up

The shared config sets `swarm.code_dir` and `swarm.graphify`. graphify runs from an environment of its own, so that
its tree-sitter grammars stay out of the swarm's:

```bash
uv venv /ceph/grid/home/atlas/jang/local_llm/graphify-env --python /usr/bin/python3.14   # the system's, not AFS's
VIRTUAL_ENV=/ceph/grid/home/atlas/jang/local_llm/graphify-env uv pip install "graphifyy[mcp]==0.9.103"
mkdir -p /ceph/grid/home/atlas/jang/local_llm/code_base
chgrp f9 /ceph/grid/home/atlas/jang/local_llm/code_base && chmod 2775 /ceph/grid/home/atlas/jang/local_llm/code_base
```
