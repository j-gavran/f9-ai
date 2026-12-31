# F9 AI

Models, sources and agents in your own Claude Code.

## What we have

- **Models**: local models on the group's GPU pcs (free, and your code stays in the F9 network), the models of the
  CERN AI Gateway (free), and the Claude subscriptions users pledge.
- **Sources**: a knowledge base of papers, PDFs, manuals and talks, a code base of the group's repositories, ATLAS
  Search, Indico, CERN's GitLab and CDS.
- **Agents**: agents on any of these models, one for a task or several side by side.
- **Swarms**: a team of agents for one goal, such as "find why the loss goes NaN". Its Admin, one Claude Code
  session, splits the goal into tasks, starts an agent on each and accepts what is good.

## Get started

1. Put `f9-ai` in your shell, once. Every new terminal then has it, with nothing to source:

   ```bash
   echo 'export PATH=/ceph/grid/home/atlas/jang/local_llm/bin:$PATH' >> ~/.bashrc
   source ~/.bashrc
   ```

2. Check that you have a Kerberos ticket with `klist`, and get one with `kinit` if not.
3. Sign in with `f9-ai login`. It asks what you pledge, nothing unless you say so, and starts your runner. Run it again
   after your machine reboots.
4. Install [Claude Code](https://claude.com/claude-code) and log in once with `claude`. Then give it F9 AI's tools:

   ```bash
   claude mcp add --scope user f9-ai -- /ceph/grid/home/atlas/jang/local_llm/bin/f9-ai mcp
   ```

## Ways to use it

| | What it does |
|---|---|
| **Your Claude Code**, with `f9-ai mcp` | searches the knowledge base, the code base, ATLAS Search, Indico, GitLab and CDS; hires agents on F9 AI's models; reads a PDF of yours with OCR into Markdown; keeps F9 AI off a GPU pc you need |
| `f9-ai chat` | Claude Code's chat on any model of F9 AI: a local one, a CERN one or Claude |
| `f9-ai endpoint` | F9 AI's models in VS Code's chat |
| `f9-ai board` | the website, for watching: what runs, the GPU pcs, costs, pledges and the swarms. You can open a swarm there too |

The website runs on the daemon's machine. To open it on a laptop, forward its port first:
`ssh -N -L 8480:127.0.0.1:8480 PC`, where PC is the machine you ran `f9-ai board` on.

## Optional

`f9-ai login` asks about the first six, and you can run it again to change your answers. Tokens and keys stay in
your private folder, `~/.config/f9-ai-private/`, and serve only your own work.

- **Pledge your Claude subscription**: say what percent of your weekly limit F9 AI may use. It never pays for extra
  usage.
- **CERN AI Gateway**: make a key at <https://aigw.cern.ch/ui/?page=api-keys>, store it with `f9-ai cern key`, and
  sign in to CERN's eduVPN with `f9-ai cern vpn login` every 12 hours. [More](docs/compute/cern.md)
- **ATLAS Search**: paste a token from <https://mcp-portal.af.uchicago.edu/tokens/>. [More](docs/sources/atlas.md)
- **Indico**: paste a token from <https://indico.cern.ch/user/tokens/> with the scope *Everything (only GET)*.
  [More](docs/sources/indico.md)
- **GitLab**: paste a token from <https://gitlab.cern.ch/-/user_settings/personal_access_tokens> with the scope
  *read_api* alone. F9 AI then reads merge requests, issues and pipelines as you, and changes nothing.
  [More](docs/sources/gitlab.md)
- **CDS**: type your CERN password when `kinit` asks. F9 AI keeps the Kerberos ticket, which your runner renews
  for a week, and reads CDS as you, ATLAS's internal notes too. [More](docs/sources/cds.md)
- **Your repositories in the code base**: `f9-ai code add URL`. [More](docs/sources/code-base.md)
- **The knowledge base's texts, read without asking**: Claude Code asks before it reads outside your project. Add
  `"Read(//ceph/grid/home/atlas/jang/local_llm/knowledge_base/**)"` to `permissions.allow` in
  `~/.claude/settings.json`, and it reads them whole there. [More](docs/start/without-a-board.md)

## Documentation

- [User manual](user_manual/user_manual.pdf): the start for a new user.
- [Quickstart](docs/start/quickstart.md), [every command](docs/start/commands.md),
  [every tool of `f9-ai mcp`](docs/start/without-a-board.md#f9-ai-mcp-your-own-claude-code) and
  [how a swarm works](docs/swarm/how-it-works.md).

## Development

```bash
uv sync
uv run ruff check . && uv run ruff format --check . && uv run mypy f9_ai tests && uv run pytest
```

See `CLAUDE.md` for the coding guidelines.

## License

Copyright 2026 Jan Gavranovic. F9 AI is under the [Apache License 2.0](LICENSE). The website's copy of KaTeX is under
its own [MIT license](f9_ai/web/katex/LICENSE).
