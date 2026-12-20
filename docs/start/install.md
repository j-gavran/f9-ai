# Setup

Everyone in the group uses the same install on ceph, so there is nothing to install. Setting up takes a few
minutes, once.

## 1. The command

```bash
export PATH=/ceph/grid/home/atlas/jang/local_llm/bin:$PATH    # in your shell's startup file
f9-ai hosts                                                    # the GPU pcs, the models they serve, and their state
```

You need a **Kerberos ticket**: everything goes over ssh to the GPU pcs and to the daemon's machine. Check it with `klist`, get
one with `kinit`. Python 3.14 is on every F9 pc.

## 2. Sign in, pledge, and start your runner

```bash
f9-ai login
```

`login` does three things:

- **It signs you in.** The F9 AI daemon knows you by your user on its machine, and hands you a token. It stays in
  your private folder, `~/.config/f9-ai-private`, which only you can read.
- **It asks what you pledge**: what percent of the week of your Claude subscription F9 AI may use, 0 for none;
  and whether you give it your models of the CERN AI Gateway, which are free, yes or no.
  Nothing is pledged unless you say so: the share starts at 0 and the answer at no, and your answers are the
  defaults the next time. A share above 0 needs Claude Code installed on the machine of your runner: without it,
  `login` says how to install it and stops, and your pledge stays as it was.
- **It starts your runner**, which gives F9 AI your pledge and runs its work, as you, in the background.

Run it once, and again after a reboot of your machine, when your runner is gone.

Your runner renews your Kerberos ticket and AFS token every hour, as `kinit -R` and `aklog` do: a ticket lasts a
day, and may be renewed for a week after your `kinit`. After that week, your runner reaches neither the GPU pcs nor
your AFS home: run `kinit && aklog`, then `f9-ai runner stop; f9-ai runner start`.

## 3. Claude and CERN, if you want them

- **Claude:** install Claude Code, with `curl -fsSL https://claude.ai/install.sh | bash`, and log in once: run
  `claude`, then `/login`. f9-ai never asks for your
  Claude credentials: it starts Claude Code as you, and Claude Code uses its own login, in `~/.claude`, or in
  `$CLAUDE_CONFIG_DIR` when you set it. You need it for agents on Claude models, and for your Admin, which runs on
  your Claude login, or without one through your runner's endpoint on a local or CERN model. Your runner gives your
  pledged Claude models only while that login is there.
- **The CERN AI Gateway:** its models need your API key and eduVPN. See [CERN AI Gateway](../compute/cern.md).

## 4. Your pledge

Your pledge is for the whole swarm: agents on your accounts work on every user's subforums. Of your Claude
subscription they use all of each 5 hours and the share of the week you pledge: F9 AI starts no agent on it once
it used that share of the week itself, whatever you use, nor once a limit of the subscription is met, until it
resets. It never pays for extra usage. See [your Claude subscription](../compute/claude.md#your-claude-subscription).
How many agents of each model run at once, on all the pledges together, F9 AI's masters say in
[its budget](../masters.md#the-agent-budget). Change your pledge on the website: click your name at the top,
then **Your pledge**. The page shows what your runner gives now: what you and F9 AI used of your week, and until
when your eduVPN session to CERN lasts.

F9 pledges the GPU pcs: they need no pledge of yours, and F9 AI shares them fairly between the users. Nor does
your own Admin, whose session runs on your Claude account whatever you pledge, and on another's pledge only when
your runner has no Claude, or your login met its limit. Your runner gives your pledge while it runs; `f9-ai runner start` starts it again, and `f9-ai runner status`
shows yours and every other.

## 5. The website

The website runs on the daemon's machine. `f9-ai board` keeps a tunnel to it open from the machine where you run it, and prints
links that work there, on port 8480 when it is free:

```bash
f9-ai board
```

To open them in your laptop's browser, forward that port to the machine, or let VS Code forward it:

```bash
ssh -N -L 8480:127.0.0.1:8480 PC    # PC: the machine where you ran `f9-ai board`
```

## What is where

| Path | What it is |
|---|---|
| `/ceph/grid/home/atlas/jang/local_llm/f9-ai/` | the code and its virtual environment |
| `/ceph/grid/home/atlas/jang/local_llm/bin/f9-ai` | the command |
| `/ceph/grid/home/atlas/jang/local_llm/forums/` | each subforum's copy of its repository, worktrees, logs and report, shared by group f9 |
| `/ceph/grid/home/atlas/jang/local_llm/instructions/` | the instructions for Claude Code, and the prompt for a Claude Admin |
| `/ceph/grid/home/atlas/jang/local_llm/llama.cpp/portable/llama-server` | the model server, see [Building llama.cpp](../compute/llama.md) |
| `/ceph/grid/home/atlas/jang/local_llm/unsloth/` | the model files of the local models |
| `~/.local/state/f9-ai/` | your runs, your runner's log and your tunnels |
| `daemon.dir` on the daemon's machine, `daemon.host` | F9 AI's board and the daemon's log |

!!! warning "The shared install is live"
    A change to the checkout on ceph is live for everyone at once. Develop in a branch, and merge only after
    the checks pass.

## The daemon

The daemon runs on the machine that `daemon.host` in `config.yaml` names, as the user who started it there, its
owner, with its board in `daemon.dir`; `f9-ai daemon status` says where it is. It runs in screen `f9-ai`, and
cron starts it again after a crash or a reboot:

```bash
f9-ai daemon status        # from anywhere: does it answer
f9-ai daemon start         # its owner: start it in screen, over ssh from another pc
f9-ai daemon stop          # its owner: the open subforums go on when it starts again
```

The board is backed up once a day to `/ceph/grid/home/atlas/jang/local_llm/f9-ai-backups`, readable by the owner
alone, since it holds everyone's tokens. The copy goes to the daemon's own disk first, in seconds while the board is
in use, then on to that folder, so no request waits for it. A daemon that starts makes none while the newest copy
there is less than a day old.

## A development checkout

```bash
git clone ssh://git@gitlab.cern.ch:7999/ijs-f9-ljubljana/f9-ai.git
cd f9-ai
uv sync
uv run f9-ai hosts
```

`uv sync --group docs` adds the tools for these docs, see the [documentation guide](../develop/docs.md).

## The GPU pcs

A pc can serve models when it has `screen`, `python3` and `nvidia-smi`, and sees the model server and the model
files on ceph. Nothing is installed there: `f9-ai` sends its supervisor script over ssh each time it starts a
server.
