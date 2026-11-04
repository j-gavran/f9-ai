# How It Works

```text
this machine                                 GPU pc (f9pc12 to f9pc18)
f9-swarm     -- ssh: probe, start ------->   remote.py supervisor, in screen, one per model
             -- ssh tunnel: chat -------->   llama-server on 127.0.0.1, one port per model
tools run here, on local files               binary and models read from /ceph
```

## A run, step by step

1. **Probe.** `f9-swarm` probes the pcs that serve the run's model, all at once, over ssh. It sends
   `remote.py` on stdin, so nothing is installed on the pcs. The probe reports, for every model server of
   the pc, whether it answers, which model it serves, how many clients are connected and what each slot
   is doing; and for the GPU, the memory in use, the load, the power and every process with its user.
2. **Rank.** An idle server comes first, then a server with a free slot next to someone else's request,
   then one that is starting, then a GPU with room for a new server, and last a server whose slots are
   all taken. A pc that cannot serve the model is skipped, with the reason in the error message if no pc
   is left.
3. **Place.** Your runs place themselves one at a time, under a lock in the state directory, and count
   your runs already placed on a server as taking a slot there. Several runs started together therefore
   spread over the free slots: one per idle server first, then a second one per server. A resumed run
   prefers the pc it ran on, whose server still caches its prompt.
4. **Start.** On a pc whose GPU has room, `f9-swarm` copies `remote.py` to `/tmp/f9-swarm-$USER` and
   starts `remote.py supervise` in a detached `screen` session named after the port. The supervisor runs
   llama-server and waits for it to load.
5. **Connect.** An ssh tunnel from a free local port to the server's port on the pc stays open for later
   runs.
6. **Work.** The agent loop streams the model's replies, runs the tools it calls and saves the transcript
   after every turn. When the connection drops, because the server stopped during a long tool call for
   example, it starts the server again and continues.

## Servers and GPUs

- **One server per model and pc.** Every model has its own port, so all users share one server per
  model and pc. A pc can serve several models: pc18 serves the scribe model and the embedding model side
  by side.
- **Room on the GPU.** Every model declares the GPU memory its server takes (`vram_mib`). A server starts
  only when the GPU has that much free and nobody else's job runs on it. A model with `vram_mib: 0`
  needs the GPU to itself.
- **Stopping.** A supervisor stops its server after `idle_timeout` seconds without a connected client,
  or when someone else's job starts on the GPU while the server is idle. Any process of the configured
  llama-server binary is one of the swarm's servers, whoever started it, so the servers on one GPU do not
  push each other off.
- **The right model.** A server is used only when it serves the expected model: its alias, set with
  `--alias {name}`, or a model file of the same name. This also covers servers started by hand, which
  report their file.
- **Hand-started servers.** The server on f9pc12, which also serves the `@f9service review` bot, was
  started by hand. It is used but never stopped.

## The agent loop

- Each model turn is one streamed chat request with the tools of the run's mode.
- The context of a run is the context of one server slot, read from the server. Past `compact_at` (75 %)
  of it, old tool outputs and old reasoning are trimmed.
- An empty or cut-off reply gets up to two follow-ups. At the turn limit the agent is asked for its
  final report without tools.
- The transcript, with every message, tool call and output, is saved to
  `~/.local/state/f9-swarm/runs/<id>.json` after every turn. Runs record their prompt tokens, the part of
  them the server had cached, and the output tokens.

## Things to know

- `glob` and `grep` refuse to search a directory above the working directory, such as `/`, and stop
  after `search_timeout` seconds. A search of the whole filesystem walks `/afs`, `/cvmfs` and `/ceph` and
  never ends.
- The bash guard is a speed bump, not a sandbox: `full` mode can do anything your user can.
- Check the agent's work: read the diff and rerun the tests.
