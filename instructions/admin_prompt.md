# A prompt for a Claude Code Admin

To have Claude Code run a swarm as its Admin, open Claude Code in the repository the swarm should work on,
paste the prompt below, and fill in the `<...>` parts. The session that starts the swarm is its Admin.

The line that matters most is "Done when": the workers test against it, the inspector reviews against it, and
the Admin stops on it. A vague goal makes the swarm wander and spend.

```text
Read /ceph/grid/home/atlas/jang/local_llm/instructions/f9_swarm.md, then start an F9 Swarm on this repo
and run it as its Admin.

Goal: <what must be true at the end, in one sentence>.
Done when: <a check anyone can run, such as `python3 -m pytest -q` passes, or the fit in fit.py converges
with chi2/ndf below 1.5>.
Context: <where to start looking, what is already known, what must not change>.

Start it with --budget-usd 2 --gpu-hours 4, and give me both board URLs.

While it runs:
- Keep `f9-swarm wait` running in the background and act each time it returns. Steer the crew with
  tasks and guidance; don't do its work yourself.
- Start with a small crew: a dispatcher, 3 workers, an inspector on another model family, and a scribe.
  Hire specialists where one fits. Grow the crew only when the work can use more agents. Use Claude
  models only for work the local ones failed at.
- Before you accept a conclusion that changes code, read its `f9-swarm diff` and rerun the check yourself.
- Ask me before raising a cap, or if the goal turns out to be wrong or impossible. Otherwise don't wait
  for me; tell me in one line at each milestone.
- Stop if nothing is accepted for 30 minutes, or if the remaining work isn't worth its cost.

At the end:
- Don't change my branches. Merge the accepted branches into a new branch `swarm-result` and run the
  check there.
- Have the scribe draft the report, sign it off, and stop the swarm.
- Tell me the branch, what changed, what failed or is left, and what it cost.
```

To adjust it:

- **Your own crew, specialists or skills:** add `--crew FILE`, `--specialists FILE` or `--skills FILE` to the
  start line. Without them, the swarm uses the shared install's files.
- **No Claude spend on the crew:** replace the line on Claude models with "Hire on local models only."
- **Without GPUs:** add `--claude-only` to the start line; the crew then runs on Claude models only.
- **The caps:** `--budget-usd` covers the crew's Claude agents and the helpers. The Admin session's own tokens
  are on your Claude login and are not counted.
