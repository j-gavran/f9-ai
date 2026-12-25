# CERN AI Gateway

The [CERN AI Gateway](https://ml.docs.cern.ch/aigw/gettingstarted/) serves models such as GLM-5.3, Qwen3.8 and
Gemma 4 through an OpenAI-compatible API at `https://aigw.cern.ch`. Agents run on them as on the local models:
the same loop and tools, with each turn a request to the gateway instead of to a GPU pc. They are free with an
API key of yours. From outside CERN's network the gateway answers only through CERN's eduVPN, which f9-ai
signs in to and tunnels through on its own, as your user and without root.

## Set up, once

### 1. An API key

Make a key at [aigw.cern.ch/ui/?page=api-keys](https://aigw.cern.ch/ui/?page=api-keys), after the CERN
sign-in: in your team, such as `sandbox`, with access to all of the team's models. Copy it, then store it:

```bash
f9-ai cern key
```

Paste the key when it asks; it is not shown. Never put the key on a command line: it would show in everyone's
`ps` and stay in your shell's history. The key goes to `~/.config/f9-ai-private/cern-api.key`, in a folder
only you can read (see [what is kept](#what-is-kept-and-where)). `$CERN_API_KEY`, when set, takes its place.

A model of another team, such as `cern-test`, uses a key of that team: give its entry in the config
`key_file: cern-test-api.key`, and store the key with `f9-ai cern key --model NAME`.

### 2. eduVPN, every 12 hours

```bash
f9-ai cern vpn login
```

It prints a short link, such as `http://127.0.0.1:46318/`. Open it in a browser, sign in with your CERN account,
and approve *eduVPN for Linux*: the page that follows says you are done, and the command starts the tunnel on
this machine. The sign-in waits ten minutes.

The browser's answer goes to a port of the machine that runs the command. On a GPU pc, with the browser on your
laptop, first run the line it prints on the laptop, and leave it running:

```bash
ssh -N -L 46317:127.0.0.1:46317 -L 46318:127.0.0.1:46318 PC    # the GPU pc where you ran the command
```

The log of eduVPN's library goes to `eduvpn.log` in the private folder, not to the terminal.

A session of CERN's eduVPN lasts 12 hours, by CERN's setting: then a sign-in in the browser is needed again. The
tunnel no longer gets through, a run fails, and your runner stops taking tasks on the gateway's models. To keep
them going:

- **Renew it early,** when it suits you: `f9-ai cern vpn login` starts a new session of 12 hours at any time,
  and moves the tunnel to it at once. `f9-ai cern vpn status` says how long the session has left.
- **The Pledges page shows it,** for every user whose runner runs: until when the CERN models of their pledge last, from the session
  of their last sign-in, and that they ended once they have.
- **One click.** When your browser is still signed in at CERN, the sign-in only asks you to approve eduVPN.

To give F9 AI the models of the gateway, pledge them: `f9-ai login` asks whether you do, yes or no, and
the website changes it, under your name, see [your pledge](../start/install.md#4-your-pledge). A pledge gives every
CERN model of F9 AI; how many agents of each run at once, F9 AI's masters say in
[its budget](../masters.md#the-agent-budget). Your runner gives them only while your key and your tunnel are
ready.

### 3. Check

```bash
f9-ai cern check
f9-ai cern check --chat cern-glm-5.3-flash
```

It prints when the session ends, whether the tunnel runs and the gateway answers, and the models each key
may use, by the gateway's name and the config's. `--chat` also asks a model for one short reply, with its
tokens and how long it took.

## Use the models

Name one with `--model`:

```bash
f9-ai run --model cern-glm-5.3-flash -C ~/proj "Explain what fit.py does"
```

In a swarm, pick them for a subforum's [crew](../start/config.md#the-crew) on its website, with a cap on the
agents of each, as the gateway's capacity is shared: such as four agents on `cern-glm-5.3-flash` beside the local
models. Their agents run on the pledges of the users, as many at once as the masters' budget gives each. The Admin
reads them as *CERN AI Gateway, free*, with
the efforts each takes. Without a key or a tunnel, a runner does not give them, and their agents wait until one
does: while no runner gives one, the Admin reads it as *unusable now*, with the runners' reason, such as a tunnel
that does not run, and starts no agent on it. That is the runners' tunnels and keys, never the daemon's machine.

The shipped config has these:

| Name | Model of the gateway | Context | Efforts, default first | Notes |
|---|---|---|---|---|
| `cern-glm-5.3-flash` | `glm-5.3-flash-int4` | 262144 of 917504 | high; none, low, max | the largest context |
| `cern-qwen3.8-27b` | `qwen3.8-27b-fp16` | 98304 | medium; low, xhigh | the model of `Qwen3.8-27B-72k-2-slots` and `Qwen3.8-27B-144k`, at full precision |
| `cern-qwen3.8-flash-next` | `qwen3.8-flash-next-int4` | 229376 | medium; none, low, xhigh | |
| `cern-gemma-4-12b` | `gemma-4-12b-it-qat-w4a16-ct` | 98304 | none: it thinks or not | |

A request that the gateway drops, refuses as too many or fails on its side, also in the middle of its answer, is sent
again 5, 15, 30, 60 and 90 seconds later, about three and a half minutes in all, since CERN's server of a model
sometimes drops requests for a while. Then the run stops, and its message says which failed: the gateway, when it does not answer either, or
the model, while the gateway answers. In a swarm, the Admin hears when a model stopped runs that way more
than once within an hour, so that it can move their work to another model.

An agent keeps to the context of the config, compacting its transcript before it fills: a request of nearly a
million tokens would be slow. Effort `none` turns thinking off. The models of the gateway change: `f9-ai cern
check` lists those of your key. Add one like this, see [the keys](../start/config.md#cern-models):

```yaml
models:
  cern-new:
    backend: cern
    family: new                  # a review goes to another family when one is free
    id: new-model-id             # as `f9-ai cern check` lists it
    context: 131072
    max_tokens: 32768
    efforts: [low, high]
    effort: high
    request: {reasoning_effort: "{effort}"}
```

## How the tunnel works

`f9-ai cern vpn login` signs in to CERN's eduVPN server, `https://eduvpn.cern.ch/`, with eduVPN's own
library, as the eduVPN client for Linux does, and keeps the WireGuard configuration the server hands out.
CERN's configuration routes CERN's networks alone, the gateway among them.

`f9-ai cern vpn up`, which `login` runs, starts [wireproxy](https://github.com/windtf/wireproxy) on that
configuration: WireGuard in userspace, without root or a network interface, offered as an HTTP proxy on
`127.0.0.1` behind a random password, so that other users of the pc cannot use your tunnel. Only f9-ai's
requests to the gateway go through it; everything else of the pc goes on as before.

| Command | What it does |
|---|---|
| `f9-ai cern vpn login` | signs in, in a browser, and starts the tunnel or restarts it on the new configuration |
| `f9-ai cern vpn up` | starts the tunnel, after a reboot for example; it runs until `down` or the pc stops |
| `f9-ai cern vpn down` | stops it |
| `f9-ai cern vpn status` | when the session ends, whether the tunnel runs, and whether the gateway answers |

Each machine runs its own tunnel. Two on one sign-in would share one WireGuard key and knock each other out,
so `up` refuses while another machine runs one: stop that one with `f9-ai cern vpn down` there, or sign in
again here, which gives this machine a key of its own.

The shared build of wireproxy is `/ceph/grid/home/atlas/jang/local_llm/bin/wireproxy`, which `cern.wireproxy`
names. To build it elsewhere, with Go:

```bash
GOBIN=$HOME/bin go install github.com/windtf/wireproxy/cmd/wireproxy@v1.1.3
```

On CERN's network, or behind a VPN of the system, the gateway needs no tunnel: set `cern.proxy: ""`. Any other
proxy that reaches it goes in `cern.proxy` as a URL.

## What is kept, and where

In the private folder, `~/.config/f9-ai-private` unless `cern.private_dir` says otherwise:

| File | What it holds |
|---|---|
| `cern-api.key` | your API key, and the keys of other teams under their own names |
| `eduvpn/` | eduVPN's state, with the tokens of the sign-in |
| `eduvpn-wireguard.conf` | the WireGuard configuration, with its private key |
| `eduvpn-session.json` | when the session ends |
| `tunnel-HOST.json` | the tunnel of machine `HOST`: its process, port and proxy password |
| `wireproxy-HOST.conf`, `wireproxy-HOST.log` | its configuration and its log |
| `eduvpn.log` | the log of eduVPN's library during the sign-ins |

They are secrets. The folder has mode 700 and its files 600, which on AFS protects nothing: any user of the
cell may read a file whose folder lets `system:authuser` in, as your home's `.config` does. So on AFS f9-ai
also drops every other user and group from the folder's access list, keeping you and
`system:administrators`, and stops when it cannot.

## When something fails

| Message | What to do |
|---|---|
| No CERN API key in ... | `f9-ai cern key`, or `--model M` for a model with a key of its own |
| The gateway refuses the key | the key expired or was deleted: make a new one, and store it |
| The eduVPN tunnel to CERN does not run on this machine | `f9-ai cern vpn up`, or `login` when the session is over |
| The eduVPN session is over | `f9-ai cern vpn login` |
| The CERN AI Gateway does not answer | `f9-ai cern vpn status`: the session may have ended |
| The CERN AI Gateway answers, but its model ... failed 6 requests in a row | CERN's server of that model is busy or down: use another model, or try later |
| wireproxy stopped at once | read `wireproxy-HOST.log` in the private folder |
| A tunnel of this sign-in runs on ... | stop it there, or sign in again here |
