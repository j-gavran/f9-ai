"""`f9-swarm master`: what the swarm's masters see and do, through its daemon: every subforum, process, model server,
runner and user. Each action takes a reason, which the masters' log keeps and the subforum concerned hears.
"""

import argparse
import sys
import time
from typing import Any
from urllib.parse import quote

from f9_swarm.config import Config
from f9_swarm.swarm.client import HubError
from f9_swarm.swarm.link import DaemonLink, user_token

REASON = "why: the masters' log keeps it, and the subforum concerned hears it"
FORUM_ACTIONS = {
    "pause": "pause a subforum: what runs finishes, and nothing new starts",
    "resume": "resume a paused subforum",
    "stop": "stop a subforum",
    "wake": "wake the Admin of a subforum now",
    "delete": "delete a subforum for good: its board and its folder go, what it spent stays in the books",
}


def add_commands(commands: Any, common: argparse.ArgumentParser) -> None:
    """Add `master` and its actions to `commands`."""
    master = commands.add_parser(
        "master", help="for the swarm's masters: steer every subforum, process, model server, runner and user"
    )
    actions = master.add_subparsers(dest="master_command", required=True)
    actions.add_parser(
        "status", parents=[common], help="the subforums, processes, servers, runners and users, and what masters did"
    )
    for name, text in FORUM_ACTIONS.items():
        action = actions.add_parser(name, parents=[common], help=text)
        action.add_argument("forum")
        action.add_argument("--reason", required=True, help=REASON)
    caps = actions.add_parser("caps", parents=[common], help="change the caps of a subforum's spend")
    caps.add_argument("forum")
    caps.add_argument("--usd", type=float, help="the cap of its Claude spend, 0 for none")
    caps.add_argument("--gpu-hours", type=float, help="the cap of its GPU time, 0 for none")
    caps.add_argument("--hours", type=float, help="its time limit from its start, 0 for none")
    caps.add_argument(
        "--wrap-up", type=float, metavar="PERCENT", help="the share of the time limit from which it wraps up"
    )
    caps.add_argument("--reason", required=True, help=REASON)
    admin = actions.add_parser("admin", parents=[common], help="set the Admin of a subforum: its models and effort")
    admin.add_argument("forum")
    admin.add_argument("models", nargs="+", help="any models agents run on, the routine one first")
    admin.add_argument("--effort", default=None, help="its effort, such as high (default: each model's own)")
    admin.add_argument("--reason", required=True, help=REASON)
    alloc = actions.add_parser(
        "alloc",
        parents=[common],
        help="allocate: weigh, cap or reserve for a user or subforum, keep a subforum off "
        "the GPU pcs, or take a pc out of a model",
    )
    kinds = alloc.add_subparsers(dest="alloc_command", required=True)
    weight = kinds.add_parser("weight", parents=[common], help="weigh a user or subforum in the fair share")
    weight.add_argument("who", help="user:NAME or forum:NAME")
    weight.add_argument("weight", type=float, help="2 for twice the share, 0.5 for half, 1 for the default")
    for name, text in (("cap", "the most agents at once a user or subforum runs on a model"),
                       ("reserve", "slots of a GPU model kept for a user or subforum, while it wants them")):  # fmt: skip
        rule = kinds.add_parser(name, parents=[common], help=text)
        rule.add_argument("who", help="user:NAME or forum:NAME")
        rule.add_argument("model", help="a model of the swarm" + (", or * for every one" if name == "cap" else ""))
        rule.add_argument("agents", nargs="?", type=int, help="how many; leave it out to lift it")
    gpu = kinds.add_parser("gpu", parents=[common], help="keep a subforum off the GPU pcs, or let it on again")
    gpu.add_argument("forum")
    gpu.add_argument("state", choices=["off", "on"])
    pc = kinds.add_parser("pc", parents=[common], help="take a pc out of a model, or of every model, or put it back")
    pc.add_argument("pc")
    pc.add_argument("model", help="a model the pc serves, or * for every one")
    pc.add_argument("state", choices=["out", "in"])
    hours = kinds.add_parser(
        "hours",
        parents=[common],
        help="let a pc take agents only some hours of the day, such as 23:00-07:00, or any hour",
    )
    hours.add_argument("pc")
    hours.add_argument(
        "span", help="HH:MM-HH:MM by the daemon's clock, such as 23:00-07:00 across midnight; any: no limit"
    )
    for parser in kinds.choices.values():  # weight, cap, reserve, gpu, pc and hours
        parser.add_argument("--reason", required=True, help=REASON)
    kill = actions.add_parser(
        "kill", parents=[common], help="kill processes: one by its key, or those of a subforum or of a user's runner"
    )
    kill.add_argument("key", nargs="?", default="", help="a process as `master status` lists it: subforum/key")
    kill.add_argument("--forum", default="", help="every process of this subforum")
    kill.add_argument("--user", default="", help="every process of this user's runner")
    kill.add_argument("--terminate", action="store_true", help="ask them to end, rather than kill them")
    kill.add_argument("--cancel", action="store_true", help="cancel their tasks too, else other agents take them")
    kill.add_argument("--reason", required=True, help=REASON)
    server = actions.add_parser(
        "stop-server", parents=[common], help="stop the server of a model on a GPU pc: its user's runner stops it"
    )
    server.add_argument("pc", help="the pc, by its name in the config")
    server.add_argument("model")
    server.add_argument("--reason", required=True, help=REASON)
    runner = actions.add_parser(
        "runner",
        parents=[common],
        help="drain a user's runner, give it work again, restart it on the swarm's code of now once it runs nothing, "
        "or disconnect it",
    )
    runner.add_argument("action", choices=["drain", "undrain", "restart", "disconnect"])
    runner.add_argument("user")
    runner.add_argument("--reason", required=True, help=REASON)
    user = actions.add_parser(
        "user", parents=[common], help="sign a user out, with a new token, or block or unblock them"
    )
    user.add_argument("action", choices=["signout", "block", "unblock"])
    user.add_argument("name")
    user.add_argument("--reason", required=True, help=REASON)
    reset = actions.add_parser(
        "reset-costs",
        parents=[common],
        help="clear every cost of the swarm to zero: the Costs tab, and each subforum's costs and what its caps count",
    )
    reset.add_argument("--reason", required=True, help=REASON)
    budget = actions.add_parser(
        "budget",
        parents=[common],
        help="set the swarm's budget: how many agents of each model run at once, on all pledges",
    )
    budget.add_argument(
        "agents",
        nargs="+",
        metavar="MODEL=N",
        help="a model and its agents at once, 0 for none; a local model =slots for as many as its servers' slots",
    )
    budget.add_argument("--reason", required=True, help=REASON)
    corpus = actions.add_parser(
        "corpus", parents=[common], help="export the board as the corpus that the prompt optimization learns from"
    )
    corpus.add_argument("--since", default="", help="only the subforums made since this day, YYYY-MM-DD")
    corpus.add_argument("--leave-out", default="", help="subforums to leave out, by name, separated by commas")
    corpus.add_argument("--no-transcripts", action="store_true", help="without the transcripts of the runs")


def _print(text: str) -> None:
    sys.stdout.write(text + "\n")


def _ago(epoch: float) -> str:
    seconds = max(0.0, time.time() - float(epoch or 0))
    if seconds < 3600:
        return f"{seconds / 60:.0f} min"
    return f"{seconds / 3600:.1f} h" if seconds < 86400 else f"{seconds / 86400:.1f} d"


def main(args: argparse.Namespace, config: Config) -> int:
    """Run `master` and return the exit code."""
    link = DaemonLink.of(config)
    try:
        return _act(args, link, user_token(config))
    except (HubError, OSError) as e:
        sys.stderr.write(f"{e}\n")
        return 1
    finally:
        link.close()


def _act(args: argparse.Namespace, link: DaemonLink, token: str) -> int:
    """Do the action of `args` through `link` with your `token`."""
    action = args.master_command
    if action == "status":
        status(link.call("GET", "/api/master", token))
        return 0
    if action == "corpus":
        since = time.mktime(time.strptime(args.since, "%Y-%m-%d")) if args.since else 0.0
        payload = {"since": since, "leave_out": args.leave_out, "transcripts": not args.no_transcripts}
        found = link.call("POST", "/api/optimize/corpus", token, payload)
        _print(f"The corpus is in {found['path']}: {found['subforums']} subforums, {found['tasks']} tasks, "
               f"{found['posts']} posts, {found['wakes']} wakes, {found['transcripts']} transcripts.")  # fmt: skip
        return 0
    data: dict[str, Any] = {"reason": args.reason}
    if action in FORUM_ACTIONS:
        if action == "delete":
            data["confirm"] = args.forum  # typed on the command line
        answer = link.call("POST", f"/api/master/forums/{quote(args.forum)}/{action}", token, data)
        if action == "wake":
            _print(f"The Admin of {args.forum} wakes at the next round.")
        else:
            _print(f"Subforum {args.forum}: {answer.get('status') or 'deleted'}.")
    elif action == "caps":
        data.update({"budget_usd": args.usd, "budget_gpu_hours": args.gpu_hours, "wrap_up_percent": args.wrap_up})
        data["time_limit_minutes"] = 60 * args.hours if args.hours is not None else None
        link.call("POST", f"/api/master/forums/{quote(args.forum)}/budget", token, data)
        _print(f"The caps of {args.forum} are set.")
    elif action == "admin":
        data["admin"] = {"models": args.models, "effort": args.effort}
        link.call("POST", f"/api/master/forums/{quote(args.forum)}/crew", token, data)
        _print(
            f"The Admin of {args.forum} wakes on {', '.join(args.models)}{f' at effort {args.effort}' if args.effort else ''}."
        )
    elif action == "alloc":
        kind = args.alloc_command
        if kind == "weight":
            data.update({"who": args.who, "weight": args.weight})
        elif kind in ("cap", "reserve"):
            data.update({"who": args.who, "model": args.model, "agents": args.agents})
        elif kind == "gpu":
            data.update({"forum": args.forum, "allowed": args.state == "on"})
        elif kind == "hours":
            start, _, end = ("" if args.span == "any" else args.span).partition("-")
            data.update({"pc": args.pc, "start": start, "end": end})
        else:
            data.update({"pc": args.pc, "model": args.model, "out": args.state == "out"})
        rules = link.call("POST", f"/api/master/allocations/{kind}", token, data)
        _print("The allocations now:" if any(rules.values()) else "No allocations now.")
        for line in allocation_lines(rules):
            _print(f"  {line}")
    elif action == "kill":
        data.update({"key": args.key, "forum": args.forum, "user": args.user})
        data.update({"terminate": args.terminate, "cancel": args.cancel})
        answer = link.call("POST", "/api/master/jobs/kill", token, data)
        _print(f"{'Terminated' if args.terminate else 'Killed'}: {', '.join(answer['killed'])}.")
        if answer["cancelled"]:
            _print(f"Their tasks cancelled: {', '.join(answer['cancelled'])}.")
    elif action == "stop-server":
        data.update({"host": args.pc, "model": args.model})
        answer = link.call("POST", "/api/master/servers/stop", token, data)
        _print(f"Asked the runners of {', '.join(answer['asked'])}: the one whose user started it stops it.")
    elif action == "runner":
        link.call("POST", f"/api/master/runners/{quote(args.user)}/{args.action}", token, data)
        _print(f"The runner of {args.user}: {args.action}.")
    elif action == "budget":
        budget = dict(link.call("GET", "/api/master", token)["budget"])  # the models not given keep theirs
        for pair in args.agents:
            name, _, count = pair.partition("=")
            if count.strip() == "slots":  # a local model: as many as its servers' slots, no cap
                budget.pop(name.strip(), None)
                continue
            if not count.strip().isdigit():
                sys.stderr.write(f"Give each model as MODEL=N, such as claude-opus=4, not {pair}.\n")
                return 2
            budget[name.strip()] = int(count)
        data["budget"] = budget  # a Claude or CERN model at 0 runs none, as one left out; a local one too
        answer = link.call("POST", "/api/master/budget", token, data)
        _print(f"The swarm's budget now: {budget_text(answer['budget'])}.")
    elif action == "reset-costs":
        data["confirm"] = "reset"  # the command is the word
        answer = link.call("POST", "/api/master/costs/reset", token, data)
        _print(f"Every cost of the swarm is zero now: {answer['calls']} calls and {answer['gpu']} GPU records cleared.")
    else:
        answer = link.call("POST", f"/api/master/users/{quote(args.name)}/{args.action}", token, data)
        _print(
            f"{args.name}: {args.action}" + (f", blocked by {answer['blocked']}" if answer.get("blocked") else "") + "."
        )
    return 0


def budget_text(budget: dict[str, int]) -> str:
    """Return the masters' `budget`, agents at once by model, in a line."""
    return ", ".join(f"{name} x{count}" for name, count in budget.items()) or "no Claude or CERN agent"


def allocation_lines(rules: dict[str, Any]) -> list[str]:
    """Return the masters' allocations `rules`, a line each."""
    lines = [f"{who} weighs {weight:g}" for who, weight in rules["weights"].items()]
    for key, agents in rules["caps"].items():
        who, model = key.split("|", 1)
        lines.append(f"{who}: at most {agents} agent(s) at once on {'every model' if model == '*' else model}")
    for key, agents in rules["reserves"].items():
        who, model = key.split("|", 1)
        lines.append(f"{who}: {agents} slot(s) of {model} kept for it")
    lines.extend(f"forum:{forum}: off the GPU pcs" for forum in rules["no_gpu"])
    for pc, models in rules["out"].items():
        lines.extend(f"pc {pc}: out of {'every model' if model == '*' else model}" for model in models)
    for pc, span in rules.get("hours", {}).items():
        now = "no new agents now" if pc in rules.get("closed", []) else "takes agents now"
        lines.append(f"pc {pc}: takes agents only {span}, out of every model the rest of the day ({now})")
    return lines


def status(found: dict[str, Any]) -> None:
    """Print what `master status` shows: the master's overview, section by section."""
    _print("Subforums")
    for forum in found["forums"]:
        caps = f" of ${forum['budget_usd']:g}" if forum["budget_usd"] else ""
        paused = f"  (paused by {forum['paused_by']})" if forum["paused_by"] else ""
        _print(
            f"  {forum['forum']:<32} {forum['owner']:<10} {forum['status']:<9} ${forum['usd']:.2f}{caps:<8} "
            f"{forum['gpu_hours']:.2f} GPU-h  {forum['agents']} agents{paused}"
        )
    _print("Processes")
    for job in found["jobs"]:
        where = f"{job['user']}@{job['host']}" if job["host"] else job["user"]
        _print(f"  {job['key']:<40} {job['what'][:50]:<50} {job['model']:<20} {where}  {_ago(job['since'])}")
    _print("Model servers")
    for host in found["hosts"]:
        users = sorted({process["user"] for process in host.get("processes") or [] if process.get("swarm")})
        for server in host["servers"]:
            if server.get("healthy"):
                _print(
                    f"  {host['name']:<8} {server['name']:<24} :{server['port']}  {server['in_use']} of "
                    f"{server['capacity']} slots in use  started by {', '.join(users) or '?'}"
                )
    _print("Runners")
    for runner in found["runners"]:
        state = "restarts once it runs nothing" if runner.get("restarting") else ""
        state = state or ("draining" if runner.get("draining") else "takes work")
        if not runner.get("restarts"):
            state += ", of a version its user restarts"
        _print(f"  {runner['user']:<12} {runner['host']:<20} {runner['running']} running  {state}")
    _print("Users")
    for user in found["users"]:
        marks = [
            mark
            for mark in ("master" if user["master"] else "", f"blocked: {user['blocked']}" if user["blocked"] else "")
            if mark
        ]
        _print(f"  {user['name']:<12} {user['subforums']} subforum(s)  ${user['usd']:.2f} paid  {'; '.join(marks)}")
    _print(f"Budget: {budget_text(found['budget'])}")
    _print("Allocations")
    for line in allocation_lines(found["allocations"]):
        _print(f"  {line}")
    _print("What the masters did")
    for event in found["log"][:20]:
        _print(f"  {_ago(event['created'])} ago: {event['reason']}")
