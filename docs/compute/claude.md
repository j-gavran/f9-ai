# Claude Models

A model with `backend: claude` runs a task as a headless Claude Code session instead of a local agent
loop. It needs no API key: the session uses your Claude Code login.

```bash
f9-ai run --model claude-haiku-5.5 -C ~/proj "Review the diff of this branch against main"
```

## What the session may do

`f9-ai` starts `claude -p` in the working directory with:

| Flag | Why |
|---|---|
| `--tools` and `--allowedTools` | only the Claude Code tools of the run's mode: `Read`, `Glob`, `Grep`, then `Edit` and `Write`, then `Bash`. The edits are allowed by their folder, `Edit(//DIR/**)` for the working directory and the task's scratch directory: an edit elsewhere would need a prompt, and is refused. The modes without `Bash` get it for the read-only git commands alone, such as `git show` and `git diff`, to read the work of others on its branch; and `run` from F9 AI's MCP server, which runs any command in a sandbox that changes nothing but the task's scratch |
| `--disallowedTools "Bash(git push *)" "Bash(sudo *)"` | the same speed bump as the bash guard of the local tools |
| `--permission-prompts none` | anything that would need a permission prompt is refused |
| `--restricted` | no settings files, and the file tools stay inside the working directories |
| `--strict-mcp-config` | no MCP servers but those of `--mcp-config`: in a swarm, the board's, with the tools of the task's kind |
| `--add-dir /` | the whole filesystem is a working directory, to read: a session reads any file its user reads, as an agent on a local model does |
| `--settings` | in a swarm, for a task of another user's subforum or of a subforum opened without a folder: Claude Code's sandbox, which hides your home, AFS, your Claude login and your folders on local disk from its commands and file tools, and refuses to start unconfined |
| `--no-session-persistence` | the session does not appear in your Claude Code history |
| `--max-budget-usd` | the most the session may spend: for a task, `claude.run_usd` and at most what is left of its subforum's budget, if it has one; for the Admin's session, what is left of that budget, and none without one; else `claude.run_usd`, and none when that is 0, the default. The hub stops a task at its budget of tokens |
| `--effort` | the run's reasoning effort |

The session gets the same instructions as a local agent: work alone, and end with a self-contained final
report.

An agent you hire, or one of a [review](../sources/reviews.md), that runs in the sandbox in `full` mode has no `Bash` of
Claude Code's for its commands: Claude Code's own sandbox takes the network and containers from it. It gets the `bash` of a
local agent instead, from F9 AI's MCP server, in the sandbox of F9 AI alone.

In a swarm, the session of a task of another user's subforum, or of a subforum opened without a folder, runs whole
in the sandbox of that task's commands, bubblewrap, so its file tools, which read anywhere else, see no more than its
commands: not your home, AFS, your folders on local disk, or what your other programs keep in `/tmp`, `/var/tmp` and
`/run/user/<uid>`, such as your Kerberos tickets and grid proxy. Claude Code itself sees your Claude login, to read and refresh it; `--settings`
denies it to its tools. The commands it runs, and its MCP servers, get no Anthropic or cloud key of your
environment.

## What is recorded

The session streams its events, and `f9-ai` writes them into the run transcript in the same shape as a
local run: each turn with its text and tool calls, each tool output, and the final report. The run
records the prompt tokens, the cached tokens, the output tokens and the cost Claude Code reports.

## Costs

Claude models cost money, unlike the local ones. The prices in the config are for the cost meter; the
cost of a run is what Claude Code reports. Use a Claude model when the user asks for it, and prefer the
local models otherwise. See the [cost plan](../swarm/cost-plan.md) for how F9 AI keeps its Claude
spend low.

A run on a Claude model cannot be resumed: start a new one, with the earlier report in the task.

## Your Claude subscription

Anthropic counts what a Claude login uses in two windows: the 5 hours since its first request, and the week. A model
such as Fable may have a weekly share of its own. Your pledge, with `f9-ai login` or under **Your pledge** on the
website, is one number: the percent of the week of your subscription F9 AI may use, 0 for none. It gives every
Claude model of F9 AI. How many agents of each model run at once, on all pledges together, F9 AI's masters
say in [its budget](../masters.md#the-agent-budget). Your pledge gives F9 AI:

- **All of each 5 hours.** F9 AI uses the 5-hour window to its end.
- **The share of the week you pledge.** F9 AI starts no agent on your login once it used that share of the week
  itself, or of the model's weekly share, whatever you used yourself: at 95% of your own use with little of it the
  swarm's, it goes on until the week is all used. Agents that run finish, and may pass it a little.
  Anthropic says what your account used, not who used it, so the daemon counts F9 AI's part: each rise of the
  week between two readings, ten minutes apart, in which an agent of F9 AI ran on your login, also one that ended
  before a restart of the daemon or of your runner. A rise in which you used it too counts as F9 AI's: it stops a
  little early, never late. The count starts anew each week and is kept over a restart of the daemon. The Admin of
  your own subforum runs on your login until the week is all used, whatever the share, and what its session uses
  alone counts as yours, not F9 AI's.
- **The same for everyone.** Each Claude agent goes to the pledge that F9 AI has used the least this week, as a
  share of that login's week, and of equals to the one that runs the fewest Claude agents now. So every pledge
  drains at the same rate, whatever its size or what is left of it: pledges of 50% and 10% both give the first 10% of
  their week, and then the 50% one goes on alone.
- **Nothing beyond the subscription.** A limit of your subscription met, of the 5 hours, of the week or of a model's
  weekly share, the subscription is spent until it resets, and F9 AI starts no agent on your login. Claude Code
  would go on on extra usage, which Anthropic bills by the token when it is on for your account: an agent of the
  swarm stops itself as Claude Code says that its requests are paid, as at a limit. On a key of Anthropic's API, where
  every token is paid, your login takes no agent.

How F9 AI knows:

- **Your runner reads your subscription.** While you pledge Claude, your runner reads what your login used every 10
  minutes, as Claude Code's `/usage` does, with the token of your Claude Code login. It never renews the token, and
  tells the daemon only the percentages, when the windows reset, and whether extra usage is on for your account with
  what it spent this month. Anthropic answers a client about 30 times an hour, your own tools included, so the runner
  asks rarely, and waits an hour when refused.
- **Each session says when it would pay.** Claude Code tells a session when its requests go on extra usage, and on
  which key it runs. F9 AI gives each of its agents nothing to pay beyond the subscription, so the session stops
  itself there, and its runner tells the daemon. A session of your own, outside F9 AI, has no such cap.
- **What the website shows.** The Pledges page shows, for each user whose runner runs, their share of the week and
  what F9 AI used of it, what is left of their 5 hours and of their week, when each resets, and why F9 AI starts no
  agent on their login now.

When a session meets a limit it may not go past, Claude Code says so: a `rate_limit_event` that is rejected, then a
result such as "You've hit your limit"; or the session stops itself at what it may pay. What happens next:

- **An agent of a subforum** ends without a report. Its work stays on its branch, and its task goes back to open
  without counting as a failed run. Its runner tells the daemon, which counts your subscription spent until the limit
  resets, or for half an hour when Claude Code did not say when: the task goes on on another user's pledge, or waits.
- **The Admin's session** fails, and a later round starts it again: on a pledge of its model, if its owner's login
  met its limit and a pledge has room.
- **A subagent** of `hire_agent` ends, and its report says your login met its limit.
