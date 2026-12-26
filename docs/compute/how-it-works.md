# How It Works

This page is about the machinery under every agent: the GPU pcs, their model servers and the agent loop. A run of
`f9-ai run` does all of it on your machine. In a swarm, a runner does the same for each task it takes, on
its user's machine, and F9 AI's pool decides which runner takes which task.

```text
this machine                                 GPU pc (one of hosts in config.yaml)
f9-ai        -- ssh: probe, start ------->   remote.py supervisor, in screen, one per model
             -- ssh tunnel: chat -------->   llama-server on 127.0.0.1, one port per model
tools run here, on local files               binary and models read from /ceph
```

## A run, step by step

1. **Probe.** `f9-ai` probes the pcs that serve the run's model, all at once, over ssh. It sends
   `remote.py` on stdin, so nothing is installed on the pcs. The probe reports, for every model server of
   the pc, whether it answers, which model it serves, whose supervisor runs it, how many clients are connected
   and what each slot is doing; and for the GPU, the memory in use, the load, the power and every process with
   its user.
2. **Rank.** An idle server comes first, then a server with a free slot next to someone else's request,
   then one that is starting, then a GPU with room for a new server, then a server whose slots are all taken but
   where a run may take turns on one with another run (`agents_per_slot`), and last a server that holds as many
   runs as it takes. A pc that cannot serve the model is skipped, with the reason in the error message if no pc
   is left. Of pcs equally good, a server that answers comes first, so that the run starts now rather than when
   a server has loaded, then the one with the fewest of your runs, then the model's order of `hosts`.
3. **Place.** Your runs place themselves one at a time, under a lock in the state directory, and count
   your runs already placed on a server as taking a place there: a slot, or a turn on one. Several runs started
   together therefore spread over the free slots: one per idle server first, then a second one per server. A resumed run
   prefers the pc it ran on, whose server still caches its prompt. Your runner's endpoint places each conversation
   it serves the same way, such as a subagent of opencode, see
   [the endpoint](../start/without-a-board.md#vs-codes-own-chat-and-your-runners-endpoint).
4. **Start.** On a pc whose GPU has room, `f9-ai` copies `remote.py` to `/tmp/f9-ai-$USER` and
   starts `remote.py supervise` in a detached `screen` session named after the port. The supervisor runs
   llama-server in that folder, with its home there too, so that CUDA's cache is on the pc: starts in a home on AFS
   hung for up to 10 minutes. Then it waits for the server to load.
5. **Connect.** An ssh tunnel from a free local port to the server's port on the pc stays open for later
   runs.
6. **Work.** The agent loop streams the model's replies, runs the tools it calls and saves the transcript
   after every turn. When the connection drops, because the server stopped for example, it starts the server
   again and continues. An answer that breaks off with an error of the server is asked for again too, up to three
   times. When the server's pc was reserved since, or taken out of the model, it continues on a
   server of another pc instead. An agent of a swarm, or one you hired, that takes turns on a slot with your other
   runs looks every minute for a free slot on another pc, and moves there at its next turn, once a server there
   answers: its first request there reads its transcript anew, which takes some seconds.

## Servers and GPUs

- **One login per pc.** Your ssh commands to a pc, its probes and the starts of its servers, go over one
  connection, which the first opens and which stays open 30 minutes after the last: they log in on the pc once,
  not at every command. Its socket is in `/tmp/f9-ai-ssh-$USER`, a folder of yours alone; in a folder that another
  user made, or that others may open, each command logs in on its own. The tunnels to the servers have their own.
- **One probe a minute in a swarm.** The daemon asks one runner to probe every pc, for every user: the first to
  poll once the latest probe is a minute old, and that reaches the pcs. It asks another when that one brings no
  probe within 90 seconds, or leaves. A probe sees the servers of every user, those that still load too, so one
  is enough.
- **One server per model and pc.** Every model has its own port, so all users share one server per
  model and pc. A pc can serve several models, side by side when its GPU has room for them. In the shipped
  config, a pc with a 24 GB GPU has several models that each take most of it, so it serves one at a time, and
  another once that server has stopped; a pc with an 8 GB GPU has one.
- **Room on the GPU.** Every model declares the GPU memory its server takes (`vram_mib`). A server starts
  only when the GPU has that much free, and the jobs of other users on it take at most `others_max_mib`
  (500 MiB) together, such as an idle notebook that holds a little memory. A model with `fallbacks` also
  starts on a GPU with less free, with a smaller context. A model with `vram_mib: 0` needs the GPU to itself.
  No server starts on a GPU where a server of another model of yours still loads, or where a run of yours is
  about to start one: the memory it will take is not all in use yet.
- **Servers of their own kind.** A model may start another program than the configured llama-server (`binary`):
  another build of llama.cpp, or a launcher of another engine, as the models [on Strata](strata.md) do, with the
  program its server then runs on the GPU (`gpu_process`), which F9 AI takes for one of its servers. It may
  need RAM available on the pc too (`ram_mib`).
- **Stopping.** A supervisor stops its server after `idle_timeout` seconds without a connected client, or
  when the jobs of others on the GPU grow past `others_max_mib` while the server is idle. An agent of a swarm, or
  one you hired, keeps its server up while it waits on a long tool call, such as an add to the knowledge base:
  every minute it touches a file of the server, `server-PORT.keep` in your folder on the pc, and the supervisor
  counts one touched in the last 3 minutes as a client. Such a server still gives the GPU up to the jobs of others. A server of a model with
  a `ram_mib` also stops when the pc has less RAM available than `min_ram_available_mib`, its agents connected or
  not, since the pc's owner needs it: they go on on another pc. It starts only on a pc that has the model's
  `ram_mib` available and `min_ram_available_mib` more, so that it does not stop as soon as it has loaded. Any
  process of a configured server binary is one of F9 AI's servers, whoever started it, so the servers on one GPU do
  not push each other off.
- **Reserved pcs.** A user who needs the GPU of a pc reserves it: on the Compute page of the website, from now or
  from a day and hour of its calendar up to 30 days ahead, until another, such as from 23:00 today until 08:00
  tomorrow for a night, up to a week; with `f9-ai complain --pc 12`, for 30 minutes from now; or with the
  `reserve_pc` tool of `f9-ai mcp`, as their own Claude Code is asked to, from now or from a time to come.
  While a reservation holds, nothing of F9 AI starts on its pc, its servers there stop, and their agents go on
  on other pcs; one to come leaves the pc to F9 AI until it begins. A server the probes still see on a pc
  reserved now, such as one that was loading, is asked again to stop every two minutes. A user's reservations of
  one pc that overlap or meet are one; they, or a master, release one early or cancel one to come. Once it ends,
  the pc is F9 AI's again, only while its GPU has room, as above.
- **The right model.** A server is used only when it serves the expected model: its alias, set with
  `--alias {name}`, or a model file of the same name. This also covers servers started by hand, which
  report their file.
- **Hand-started servers.** A server started by hand, such as a review bot's, is used but never stopped.
- **Speed.** A server with `--metrics` in its args, as every model of the shipped config has, keeps llama.cpp's
  counters: the tokens it generated and read and the time each took, the prompt tokens it took from its cache, the
  tokens its draft model proposed and those accepted, and the requests waiting for a slot. The probes read them
  once a minute, and the daemon works out what each server did between two of them. The Compute page shows, on a
  pc's line, the tokens a second that each request got, while the server worked in the last five minutes; and, in
  the pc's details, what each server did in the latest interval it worked, and since it started: how much, how
  fast, and how many drafted tokens were accepted. A request counts once it ends, so a long one shows in the
  minute it ends. `f9-ai check` shows each server's part since it started.

## The agent loop

- Each model turn is one streamed chat request with the tools of the run's mode.
- The context of a run is the context of one server slot, read from the server: half of the server's,
  with two slots. The slots do not share their memory, so a long run never crowds out another one.
- A request that its server cannot hold, such as one with several large tool outputs, goes again with the old
  tool outputs shortened, then after a wait; one that still does not fit ends the run with its report, as
  `full`, and a swarm's task goes on in its next run.
- Every request of a run goes with the run's tools and its thinking, the handoff notes, the final report and
  the closing reply after a swarm's report tool included, so that the server reads only what is new: a chat
  template may write the tools and the effort of thinking first in the prompt, and a request with others would
  have the server read the whole transcript again. Where no tool call may come, the tools stay in the request
  with `tool_choice: none`, which llama.cpp still writes into the prompt.
- Past `compact_at` of it, the model writes handoff notes: what it did, the facts it still needs, the files
  it changed and what is left. The tool output behind them is dropped, and the run goes on from the notes,
  up to `max_compactions` times. When no notes come, as when the thinking took the whole output budget, they
  are asked for once more without thinking. A context full again after that ends the run with its report, as
  `full`. The review bot works the same way.
- Five turns before the turn limit, the model is told to wrap up. At the limit, and when a run must stop,
  it is asked for its final report; when its thinking takes the whole output budget, once more without
  thinking, so that the budget goes to the report. A tool call it makes then is refused, not run, and the
  report asked for again. After two refusals, the run is written out as plain text, with no tool calls for
  the model to imitate, and the report asked for without tools: a model asked without tools in its usual
  conversation may write a call out as text instead.
- A reply cut off in its reasoning, with nothing written, is dropped, and the model is told to think less;
  after the second such reply, the next turn runs without thinking. After three the run must report. An
  empty or cut-off answer gets up to two follow-ups. A tool call cut off in its arguments stays in the transcript
  with empty ones, `{}`, since a server fails every request whose transcript holds arguments that are no JSON; the
  tool's error tells the model what was wrong.
- The transcript, with every message, tool call and output, is saved to
  `~/.local/state/f9-ai/runs/<id>.json` after every turn, the messages the notes replaced included.
  Runs record their prompt tokens, the part of them the server had cached, and the output tokens, and their
  work: what the transcript grew by, and the output, which a swarm's task budgets count.

## Things to know

- `glob` and `grep` refuse to search a directory above the working directory, such as `/`, and stop
  after `search_timeout` seconds. A search of the whole filesystem walks `/afs`, `/cvmfs` and `/ceph` and
  never ends.
- The bash guard is a speed bump, not a sandbox: `full` mode can do anything your user can. It refuses a
  command where one stands, such as `reboot` or `sudo`, and no word of an argument: `pdflatex -halt-on-error`
  runs. In a swarm, a task from another user's subforum, or from a subforum opened without a folder, runs its
  commands in a real sandbox, bubblewrap, which hides your home, AFS, your Claude login, your folders on local disk,
  and `/tmp`, `/var/tmp` and your runtime folder.
- A call of `bash` or `run` returns when bash ends. A command still running at its timeout, `max_bash_timeout`
  at most, is killed with every process it started, in the sandbox too. A long job, such as a training, outlives
  its call when it starts in a session of its own with its output in a file, `setsid nohup CMD > LOG 2>&1 &`, as
  the description of `bash` tells the agents; they read LOG in later calls. In a swarm, the scratch of a task,
  its `$TMPDIR`, is deleted when the task ends, and so is its worktree: a job that runs past its task needs a
  TMPDIR of its own and its code and output outside both, such as `TMPDIR=DIR setsid nohup CMD > LOG 2>&1 &`.
- Check the agent's work: read the diff and rerun the tests.
