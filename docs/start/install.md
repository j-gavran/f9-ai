# Installation

## The shared install

Everyone in the group runs the same checkout on ceph, with a virtual environment built from the system
Python. Nothing needs to be installed:

```bash
/ceph/grid/home/atlas/jang/local_llm/bin/f9-swarm hosts
```

Add `/ceph/grid/home/atlas/jang/local_llm/bin` to your `PATH` to type `f9-swarm` alone.

You need:

- **A Kerberos ticket.** Every step goes over ssh to the GPU pcs with Kerberos. Check it with `klist`,
  get one with `kinit`.
- **Python 3.14 at `/usr/bin/python3.14`.** All F9 pcs have it.
- **Claude Code**, only to run tasks on Claude models: the `claude` command on your `PATH`, logged in.
- **An API key of the CERN AI Gateway**, only to run tasks on its models, which also need a CERN account for
  eduVPN: see [CERN AI Gateway](../compute/cern.md).

Your run transcripts and tunnel state go to `~/.local/state/f9-swarm`.

!!! warning "The shared install is live"
    A change to the checkout on ceph is live for everyone at once. Develop in your own checkout, and
    update the shared one only after the checks pass.

## The layout on ceph

| Path under `/ceph/grid/home/atlas/jang/local_llm` | What it is |
|---|---|
| `f9-swarm/` | the git checkout, with its virtual environment in `.venv` |
| `bin/f9-swarm` | the command, a link into the virtual environment |
| `instructions/f9_swarm.md` | the instructions for AI assistants, a link into the checkout |
| `llama.cpp/portable/llama-server` | the model server binary, a portable CUDA build of llama.cpp, see [Building llama.cpp](../compute/llama.md) |
| `unsloth/`, `google/`, `Qwen/` | the model files, in the layout of their Hugging Face repositories |

## A development checkout

```bash
git clone ssh://git@gitlab.cern.ch:7999/ijs-f9-ljubljana/f9-swarm.git
cd f9-swarm
uv sync
uv run f9-swarm hosts
```

`uv sync` installs the package and the development tools. To build these docs too, add
`--group docs`, see the [documentation guide](../develop/docs.md).

## The GPU pcs

A pc can serve models when it has `screen`, `python3` and `nvidia-smi`, and sees the binary and the model
files on ceph. Nothing is installed there: `f9-swarm` sends its supervisor script over ssh each time it
starts a server.
