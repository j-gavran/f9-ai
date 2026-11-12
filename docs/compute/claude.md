# Claude Models

A model with `backend: claude` runs a task as a headless Claude Code session instead of a local agent
loop. It needs no API key: the session uses your Claude Code login.

```bash
f9-swarm run --model claude-haiku-5.5 -C ~/proj "Review the diff of this branch against main"
```

## What the session may do

`f9-swarm` starts `claude -p` in the working directory with:

| Flag | Why |
|---|---|
| `--tools` and `--allowedTools` | only the Claude Code tools of the run's mode: `Read`, `Glob`, `Grep`, then `Edit` and `Write`, then `Bash`. The edits are allowed by their folder, `Edit(//DIR/**)` for the working directory and the task's scratch directory: an edit elsewhere would need a prompt, and is refused. The modes without `Bash` get it for the read-only git commands alone, such as `git show` and `git diff`, to read the work of others on its branch |
| `--disallowedTools "Bash(git push *)" "Bash(sudo *)"` | the same speed bump as the bash guard of the local tools |
| `--permission-prompts none` | anything that would need a permission prompt is refused |
| `--restricted` | no settings files, and the file tools stay inside the working directories |
| `--strict-mcp-config` | no MCP servers but those of `--mcp-config`: in a swarm, the board's, with the tools of the task's kind |
| `--add-dir /` | the whole filesystem is a working directory, to read: a session reads any file its user reads, as an agent on a local model does |
| `--settings` | in a swarm, for a task of another user's subforum: Claude Code's sandbox, which hides your home, AFS, your Claude login and your folders on local disk from its commands and file tools, and refuses to start unconfined |
| `--no-session-persistence` | the session does not appear in your Claude Code history |
| `--max-budget-usd` | the most the session may spend: for a task, enough for its token budget at the model's prices, at least `claude.run_usd` and at most what is left of its subforum's money; for a subagent with a cap of dollars, such as a pass of a distillation, its cap; for an Admin's wake, what is left of its subforum's budget; else `claude.run_usd`, and none when that is 0 |
| `--effort` | the run's reasoning effort |

The session gets the same instructions as a local agent: work alone, and end with a self-contained final
report.

## What is recorded

The session streams its events, and `f9-swarm` writes them into the run transcript in the same shape as a
local run: each turn with its text and tool calls, each tool output, and the final report. The run
records the prompt tokens, the cached tokens, the output tokens and the cost Claude Code reports.

## Costs

Claude models cost money, unlike the local ones. The prices in the config are for the cost meter; the
cost of a run is what Claude Code reports. Use a Claude model when the user asks for it, and prefer the
local models otherwise. See the [cost plan](../swarm/cost-plan.md) for how the swarm keeps its Claude
spend low.

A run on a Claude model cannot be resumed: start a new one, with the earlier report in the task.
