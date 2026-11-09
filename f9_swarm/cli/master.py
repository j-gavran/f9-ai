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
    caps.add_argument("--usd", type=float, help="the cap of its Claude and CERN spend, 0 for none")
    caps.add_argument("--gpu-hours", type=float, help="the cap of its GPU time, 0 for none")
    caps.add_argument("--reason", required=True, help=REASON)
    admin = actions.add_parser("admin", parents=[common], help="set the Admin of a subforum: its models and effort")
    admin.add_argument("forum")
    admin.add_argument("models", nargs="+", help="any models agents run on, the routine one first")
    admin.add_argument("--effort", default=None, help="its effort, such as high (default: each model's own)")
    admin.add_argument("--reason", required=True, help=REASON)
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
        "runner", parents=[common], help="drain a user's runner, give it work again, or disconnect it"
    )
    runner.add_argument("action", choices=["drain", "undrain", "disconnect"])
    runner.add_argument("user")
    runner.add_argument("--reason", required=True, help=REASON)
    user = actions.add_parser(
        "user", parents=[common], help="sign a user out, with a new token, or block or unblock them"
    )
    user.add_argument("action", choices=["signout", "block", "unblock"])
    user.add_argument("name")
    user.add_argument("--reason", required=True, help=REASON)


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
    data: dict[str, Any] = {"reason": args.reason}
    if action in FORUM_ACTIONS:
        if action == "delete":
            data["confirm"] = args.forum  # typed on the command line
        answer = link.call("POST", f"/api/master/forums/{quote(args.forum)}/{action}", token, data)
        _print(f"Subforum {args.forum}: {answer.get('status') or 'deleted'}.")
    elif action == "caps":
        data.update({"budget_usd": args.usd, "budget_gpu_hours": args.gpu_hours})
        link.call("POST", f"/api/master/forums/{quote(args.forum)}/budget", token, data)
        _print(f"The caps of {args.forum} are set.")
    elif action == "admin":
        data["admin"] = {"models": args.models, "effort": args.effort}
        link.call("POST", f"/api/master/forums/{quote(args.forum)}/crew", token, data)
        _print(
            f"The Admin of {args.forum} wakes on {', '.join(args.models)}{f' at effort {args.effort}' if args.effort else ''}."
        )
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
    else:
        answer = link.call("POST", f"/api/master/users/{quote(args.name)}/{args.action}", token, data)
        _print(
            f"{args.name}: {args.action}" + (f", blocked by {answer['blocked']}" if answer.get("blocked") else "") + "."
        )
    return 0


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
        state = "draining" if runner.get("draining") else "takes work"
        _print(f"  {runner['user']:<12} {runner['host']:<20} {runner['running']} running  {state}")
    _print("Users")
    for user in found["users"]:
        marks = [
            mark
            for mark in ("master" if user["master"] else "", f"blocked: {user['blocked']}" if user["blocked"] else "")
            if mark
        ]
        _print(f"  {user['name']:<12} {user['subforums']} subforum(s)  ${user['usd']:.2f} paid  {'; '.join(marks)}")
    _print("What the masters did")
    for event in found["log"][:20]:
        _print(f"  {_ago(event['created'])} ago: {event['reason']}")
