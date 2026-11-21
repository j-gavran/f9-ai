# The Code Base

The code base holds the git repositories the users add, such as the group's analysis code, for every agent of the
swarm to read. It sits beside the [knowledge base](knowledge.md), which holds the outside sources. Each repository is
indexed by [codebase-memory-mcp](https://github.com/DeusData/codebase-memory-mcp): every file, class and function,
what calls, imports and inherits what, with a search by words and by meaning. The agents have its tools that read the
index, and read the files; the users look at it in its Lens.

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
  one with a click, with its own branch and index; one already in says so.
- **Updating one.** Any user updates a repository, or switches it to another branch of its remote: their runner
  fetches it and checks the branch out as it is on the remote. Whatever was changed in the folder is dropped, so a
  repository of the code base is always a branch of its remote. Everyone sees the new code at once, and its index
  follows.
- **Updated by itself.** Every `swarm.code_update_minutes`, 480 by default (8 hours), the daemon brings each repository to its
  branch's latest commit: by the runner of who added it or updated it last, whose ssh key reaches its remote, or of
  anyone for a remote over https. A repository whose commit moved is indexed again; one that did not move costs a
  fetch alone. The board's log says each move. Its branch is the one selected for it, main unless its users chose
  another, such as athena's `next`.
- **Branches of their own.** Add a repository that is in already again with another branch, or click **Add beside**
  with a branch chosen on its row, and that branch is an entry of its own beside it, `NAME@BRANCH`, such as
  `ijs-f9-ljubljana/SeeSawML@dev`: its own clone, in `SeeSawML@dev` beside the repository's folder, a branch's slashes
  as `~`, as in `SeeSawML@feature~fit`, and its own index, while the repository stays as it is for everyone. It keeps
  its branch: an update brings it to that branch as it is on its remote, and another branch is another entry. Its last
  part names it too, such as `SeeSawML@dev`. The agents search it as any repository, compare it with the repository
  with `code_compare_graphs`, and see what its commits reach with `code_detect_changes` and `base_branch` `main`: a
  clone holds its own branch alone, so the code base asks for the remote's, `origin/main`. It costs a clone and an
  index of its own: some 1.6 GB of index for athena, little for the others.
- **Never pushed.** A runner only clones, fetches and checks out; the push URL of every repository goes nowhere. Its
  git refuses local and command transports, such as a `file://` URL.
- **Removing one.** Whoever added it, or a master, removes it: its folder and its index go, and its group's folder
  too once it holds no other repository.
- **Permissions.** A runner clones and updates with its user's umask set to 002, and the repository shared with the
  group, so any user's runner updates a repository that another one cloned.

A runner needs git, and your ssh key known to the remote, in an ssh agent or without a passphrase, since nobody types
a password for it. Its readiness says when it cannot.

## The indexes

After each clone and update, the daemon indexes the repository with codebase-memory-mcp, one repository at a time.
codebase-memory-mcp is a single program, with the tree-sitter grammars of some 160 languages and its model of meaning
inside it, and calls no other model: the daemon runs it without any key. The daemon starts its daemon as it starts,
on its own pc, below its own priority, and stops it as it stops; every index and every answer runs in it. Its indexes
are SQLite databases in `cbm` beside the board, on the daemon's local disk, outside the repositories. It indexes with
4 processes, so that it takes what the daemon's pc has spare, and only the code base's folder; no watcher polls the
repositories on ceph, as the daemon indexes each after its changes. A repository that it has no index of, such as
one indexed before the daemon's disk was wiped, is indexed again when the daemon starts.

In the index, a repository is a project of codebase-memory-mcp, of its name with its slashes and any `@` as dashes:
`atlas/athena` is `atlas-athena`, and `atlas/athena@dev` is `atlas-athena-dev`. Its answers name a repository so, and
the tools take either name.

On the daemon's pc, athena's fork, of some 53 000 files, took 4 minutes, for 498 000 nodes and 2.1 million edges,
with 5 GB of memory while it indexed and a database of 1.6 GB after. f9-swarm takes 4 seconds, for 5 700 nodes.
Answers take under a second, a search by meaning up to 5 seconds on athena.

## Lens

The **Code base** page lists the repositories with their branch, commit and index, and what each user may do to them.
**Launch graph** opens codebase-memory-mcp's Lens of a repository in a new tab: its architecture, its graph in 3D, its
files with their source, and the calls of a symbol. The daemon passes Lens on from codebase-memory-mcp's port on
127.0.0.1, at `lens.localhost` of the port your tunnel reaches it at, such as `http://lens.localhost:8765/`, so that
its pages keep their own paths. Chrome and Firefox find `lens.localhost` on your machine by themselves; Safari needs
the line `127.0.0.1 lens.localhost` in `/etc/hosts`. The link signs you in with your token, which leaves the address
at once for a cookie of Lens alone, for 12 hours: then open Lens again from the page.

Lens reads the indexes, and the users write a repository's decision record in it, which the agents read. It indexes
no folder, deletes no index, changes none of codebase-memory-mcp's settings and browses none of the pc's folders: the
Code base page adds, updates and removes repositories. A user of the daemon's pc reaches codebase-memory-mcp's port
there, as they reach its model servers.

## The agents' tools

Every agent of a subforum and its Admin, every subagent of a user, and a user's own Claude Code, chat and VS Code
through [`f9-swarm mcp`](../start/without-a-board.md) read the code base through the daemon. They have every tool of
codebase-memory-mcp that reads an index, by its name with `code_` before it, as codebase-memory-mcp describes it, its
`project` a repository of the code base. Those graph tools read the index of each repository's selected branch alone,
and each answer begins with the branch and the commit the index was made from, and where the branch is now when it
moved since. `code_read` and `code_grep` read any branch of its remote, straight from git, without moving the shared
checkout: a branch the clone lacks, such as one pushed a minute ago, is fetched first. Each of their answers begins with
the branch and the commit it read, which may differ from the one an agent needs:

| Tool | What it does |
|---|---|
| `code_list_projects` | the repositories, with their branch, commit and index |
| `code_read` | a file of a repository, page by page, or the entries of a folder: of its selected branch, or of any other with `branch` |
| `code_grep` | its text with git grep, an extended regular expression: of its selected branch, or of any other with `branch` |
| `code_branches` | the branches of its remote, the latest first, with their commits, and what its checkout and its index are of |
| `code_search_graph` | its symbols, by words, by meaning, or by name, with their files and lines |
| `code_search_code` | its text, ranked by the graph |
| `code_query_graph` | a Cypher query of its graph, read only |
| `code_trace_path` | what calls a function and what it calls, its data flow, or the path between two |
| `code_get_code_snippet` | the source of a symbol |
| `code_get_file_outline` | the declarations of a file |
| `code_get_architecture` | its overview: languages, packages, entry points, hotspots, clusters and more |
| `code_get_graph_schema` | its kinds of nodes and edges, and their counts |
| `code_detect_changes` | what a git diff changes, such as since a commit or from a branch, and what that reaches |
| `code_compare_graphs` | what two repositories' indexes differ in, such as a repository and a branch of its own, or two forks |
| `code_index_status` | its index: how ready it is, its counts, and what it missed |
| `code_check_index_coverage` | whether paths of it are indexed |
| `code_manage_adr` | its decision record, to read: the users write it in Lens |

Their answers are cut at 30 000 characters. The daemon indexes and deletes the indexes itself, and nobody else
writes into them, which every agent shares: the agents have neither `index_repository`, `delete_project` nor
`ingest_traces`, nor `manage_adr` to write, nor `detect_changes` with a config file of its own.

An agent is told of the code base when the swarm has one, and that its repositories are shared copies that it
never changes: it changes code in its working directory. The Admin's manual says so too, and that it reads what a
goal concerns before it plans, and names the repository, its files and its symbols in the tasks it makes. A Claude
Code session that started `f9-swarm mcp` before the code base came gets its tools once it connects again (`/mcp`).

## From the command line

| Command | What it does |
|---|---|
| `f9-swarm code list` | the repositories, with their branch, commit and index |
| `f9-swarm code add URL [--branch B]` | adds a repository: your runner clones it; of one in already, branch `B` as an entry of its own beside it, such as `SeeSawML@dev` |
| `f9-swarm code update REPO` | updates it to its branch as it is on its remote now; `REPO` is its whole name, such as `atlas/athena`, or its last part while that is the only one |
| `f9-swarm code branch REPO BRANCH` | switches it to another branch of its remote |
| `f9-swarm code remove REPO` | removes a repository you added, with its index |
| `f9-swarm code search REPO QUERY` | searches its symbols by words |
| `f9-swarm code tool NAME JSON` | runs tool `NAME` of codebase-memory-mcp, such as `trace_path`, with its arguments as JSON: `'{"project": "SeeSawML", "function_name": "fit"}'` |

## Setting it up

The shared config sets `swarm.code_dir`, `swarm.cbm`, codebase-memory-mcp's program, and `swarm.cbm_port`, its Lens's
port on the daemon's pc, 9749 by default. codebase-memory-mcp is one static program, of a version kept in its own
folder: its tools' schemas in `f9_swarm/swarm/cbm_tools.json` are those of that version, and a test says when the
two differ.

```bash
V=v0.12.1; D=/ceph/grid/home/atlas/jang/local_llm/codebase-memory-mcp/$V
curl -LO https://github.com/DeusData/codebase-memory-mcp/releases/download/$V/codebase-memory-mcp-linux-amd64-portable.tar.gz
curl -LO https://github.com/DeusData/codebase-memory-mcp/releases/download/$V/checksums.txt
grep ' codebase-memory-mcp-linux-amd64-portable.tar.gz$' checksums.txt | sha256sum -c -
mkdir -p $D && tar xzf codebase-memory-mcp-linux-amd64-portable.tar.gz -C $D codebase-memory-mcp LICENSE
mkdir -p /ceph/grid/home/atlas/jang/local_llm/code_base
chgrp f9 /ceph/grid/home/atlas/jang/local_llm/code_base && chmod 2775 /ceph/grid/home/atlas/jang/local_llm/code_base
```

Never run its `install`, which writes agent configs and hooks for the clients it finds: the daemon runs the program
as it is.
