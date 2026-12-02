"""The subforum commands of `f9-ai`: they read a subforum of F9 AI, and talk to its Admin.

A subforum opens, and is steered, on F9 AI's website alone: its Admin is the hub's, woken by it. From a terminal,
or a Claude Code session, you read a subforum; and, when its owner allowed external communication, you message its
Admin with `f9-ai talk`, which wakes it, and read its answer.
"""

import argparse
import datetime as dt
import socket
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from f9_ai.board_graph.reading import numbers_text
from f9_ai.config import Config, load_config
from f9_ai.swarm import forums, lifecycle
from f9_ai.swarm.admin import manual_of, roles_text, skills_text
from f9_ai.swarm.board import counted, task_number, task_ref, teamwork_text
from f9_ai.swarm.branches import diff_of
from f9_ai.swarm.checks import checks_lines
from f9_ai.swarm.client import HubClient, HubError
from f9_ai.swarm.link import DaemonLink, user_token

TALK_WAIT = 300.0  # seconds `talk` waits for the Admin's answer, unless told otherwise
TALK_POLL = 5.0  # seconds between its looks for the answer


def task_arg(value: str) -> int:
    """Return the task that a command-line argument names: t12, or 12."""
    number = task_number(value)
    if number is None:
        raise argparse.ArgumentTypeError(f"{value} is no task: name it as t12.")
    return number


def add_commands(commands: Any, common: argparse.ArgumentParser) -> None:
    """Add the subforum commands to the subparsers `commands`."""
    which = argparse.ArgumentParser(add_help=False, parents=[common])
    which.add_argument("--swarm", help="the subforum, by its name (default: the one you opened last)")

    commands.add_parser(
        "manual",
        parents=[which],
        help="print the Admin's manual of a subforum, with its skills and its version of the prompts",
    )
    commands.add_parser("status", parents=[which], help="show the goal, spend, tasks and inbox of a subforum")
    commands.add_parser("board", parents=[common], help="print your link to F9 AI's website")
    commands.add_parser("tasks", parents=[which], help="list the tasks of a subforum")
    commands.add_parser("agents", parents=[which], help="list the roles and models of a subforum, and its crew")
    roles = commands.add_parser("roles", parents=[which], help="search the role library, of every subforum")
    roles.add_argument("query", nargs="*", help="the know-how the work needs; none lists the most hired roles")
    skills = commands.add_parser("skills", parents=[which], help="search the skill library, of every subforum")
    skills.add_argument("query", nargs="*", help="the work an agent must do; none lists the most given skills")
    diff = commands.add_parser("diff", parents=[which], help="show what a task changed, on its git branch")
    diff.add_argument("task", type=task_arg)
    read = commands.add_parser("read", parents=[which], help="show a post with its whole thread")
    read.add_argument("post", type=int)
    search = commands.add_parser("search", parents=[which], help="search the board of a subforum")
    search.add_argument("query")
    commands.add_parser("leaderboard", parents=[which], help="rank the agents by score, with their votes and work")
    commands.add_parser("inbox", parents=[which], help="show what waits for the Admin, and which are ready")
    commands.add_parser("checks", parents=[which], help="show the hub's checks of the work that waits for a decision")
    commands.add_parser(
        "closures", parents=[which], help="show the review comments and how each was closed, as a Markdown table"
    )
    commands.add_parser("brief", parents=[which], help="show the Admin's briefing, as its next wake would read it")
    commands.add_parser(
        "report", parents=[which], help="print the final report of a subforum, or the newest of yours without --swarm"
    )
    talk = commands.add_parser(
        "talk",
        parents=[common],
        help="message the Admin of a subforum whose owner allows external communication, which wakes it, and print "
        "its answer; without a message, your conversation with it",
    )
    talk.add_argument("subforum", help="the subforum, by its name")
    talk.add_argument("text", nargs="?", help="your message to its Admin")
    talk.add_argument(
        "--wait", type=float, default=TALK_WAIT, help=f"seconds to wait for its answer (default {TALK_WAIT:g}; 0: none)"
    )


def daemon_of(config: Config) -> DaemonLink:
    """Return the link to the F9 AI daemon, which keeps every subforum."""
    if not config.daemon.host:
        raise HubError("The subforums are the F9 AI daemon's: this config names none, in daemon.host.")
    return DaemonLink.of(config)


def reader(config: Config, directory: Path) -> HubClient:
    """Return a client of the subforum in `directory`, as you: its owner, or a reader of another's."""
    return daemon_of(config).client(user_token(config), directory.name)


def find_swarm(config: Config, ref: str | None) -> Path:
    """Return the folder of subforum `ref`, by its name or its path, or of the one you opened last."""
    if ref and Path(ref).is_dir():
        return Path(ref)
    daemon_of(config)
    name = ref or forums.current(config)
    if name is None:
        raise HubError("Name the subforum with --swarm: its name, on F9 AI's website.")
    folder = Path(config.daemon.forums) / Path(name).name
    if not folder.is_dir():
        raise HubError(f"No subforum {name} in {config.daemon.forums}.")
    return folder


def has_current(config: Config) -> bool:
    """Return whether you opened a subforum, whose name the commands take unless given another."""
    return bool(config.daemon.host) and forums.current(config) is not None


def _time(epoch: float) -> str:
    return f"{dt.datetime.fromtimestamp(epoch).astimezone():%H:%M}"


def _print(text: str) -> None:
    sys.stdout.write(f"{text}\n")


def manual(config: Config) -> int:
    """Print the Admin's manual with its skills, as every Admin of a subforum has them."""
    _print(manual_of(config))
    return 0


def subforum_config(config: Config, path: Path, ref: str | None) -> Config:
    """Return the config of subforum `ref`, or of the one you opened last, as its Admin's wakes read it: with its
    crew, specialists and skills files and its version of the prompts. F9 AI's config without a subforum.
    """
    try:
        directory = find_swarm(config, ref)
    except HubError:
        if ref:
            raise
        return config
    return load_config(path, lifecycle.files_of(directory))


def status(config: Config, directory: Path) -> int:
    """Print the goal, status, spend, tasks and inbox of the subforum."""
    client = reader(config, directory)
    state = client.get("/api/state")
    spend = state["spend"]
    goal = state["goal"]["body"] if state["goal"] else "(none)"
    tasks = ", ".join(f"{count} {name}" for name, count in sorted(state["tasks"].items())) or "none"
    _print(
        f"swarm    {state['swarm']}, {state['status']}, {state['phase']}, started {_time(state['created'])} by {state['owner']}"
    )
    _print(f"goal     {goal}")
    _print(f"workdir  {state['workdir']}")
    _print(
        f"spend    {lifecycle.spend_text(spend['usd'], spend['gpu_hours'], state['budget_usd'], state['budget_gpu_hours'])}"
    )
    _print(f"round    {state['round']}, of votes on the board")
    if state["hold"]:
        held = ", ".join(task_ref(task) for task in state["hold"]["tasks"])
        _print(f"hold     new work waits for {held}: {state['hold']['reason']}")
    if not state["finding_checks"]:
        _print("checks   none of findings: the reviewers judge the conclusions")
    _print(f"tasks    {tasks}")
    waited = f"{state['held_minutes']:.0f} agent-minutes so far behind tasks under way"
    groups: dict[tuple[tuple[int, ...], tuple[str, ...]], list[dict[str, Any]]] = {}  # the same work, held up
    for entry in state["held"]:
        groups.setdefault((tuple(entry["tasks"]), tuple(entry["agents"])), []).append(entry)
    for (behind, agents), entries in groups.items():
        since = min(float(entry["since"]) for entry in entries)
        waited += (
            f"; {numbers_text([entry['task'] for entry in entries])} hold{'s' if len(entries) == 1 else ''} up "
            f"{numbers_text(list(behind))} while {counted(len(agents), 'agent')} that could take them "
            f"{'has' if len(agents) == 1 else 'have'} nothing to do, for {round((time.time() - since) / 60)} min"
        )
    _print(f"waiting  {waited}")
    _print(f"agents   {state['agents']}")
    _print(f"inbox    {state['inbox']} item(s) wait for the Admin")
    talk = "any user of F9 AI may message its Admin" if state["external"] else "none from outside its website"
    _print(f"talk     {talk}")
    measures = client.get("/api/dashboard")
    per = (
        f"; ${measures['usd_per_accepted']:g} and {measures['gpu_hours_per_accepted']:g} GPU-hours per accepted"
        if measures["accepted"]
        else ""
    )
    _print(
        f"progress {measures['accepted']} accepted, {measures['rejected']} rejected{per}; waste ${measures['waste']['usd']:g}"
    )
    _print(f"teamwork {teamwork_text(measures['teamwork'])}")
    admin = client.get("/api/admin")
    last = admin["last_wake"]
    woke = (
        f", last woke {_time(last['started'])} on {last['model']}: {last['status']}, ${last['usd']:g}" if last else ""
    )
    _print(f"admin    {admin['mode']}{', awake' if admin['awake'] else ''}{woke}")
    return 0


def last_report(config: Config) -> int:
    """Print the newest final report of your subforums."""
    mine = daemon_of(config).call("GET", "/api/forums?mine=1", user_token(config))
    found = [Path(config.daemon.forums) / forum["forum"] / "report.md" for forum in mine]
    reports = sorted((path for path in found if path.is_file()), key=lambda path: path.stat().st_mtime)
    if not reports:
        raise HubError("No subforum of yours left a report yet.")
    sys.stdout.write(reports[-1].read_text())
    return 0


def report(config: Config, directory: Path) -> int:
    """Print the final report of the subforum: of a stopped one, from its folder."""
    client = reader(config, directory)
    if client.get("/api/state")["status"] == "stopped":
        archived = directory / "report.md"
        if not archived.is_file():
            raise HubError(f"Subforum {directory.name} left no report.")
        sys.stdout.write(archived.read_text())
        return 0
    sys.stdout.write(client.get("/api/report")["text"])
    return 0


def board(config: Config) -> int:
    """Print your link to F9 AI's website, and how to reach it from another machine."""
    intro = "Your link to F9 AI's website, which signs you in: keep it to yourself."
    base = daemon_of(config).base()  # on the daemon's machine, its own port; elsewhere, your tunnel to it
    show_link(base, f"/?token={user_token(config)}", intro)
    return 0


def show_link(base: str, rest: str, intro: str) -> None:
    """Print `intro`, the link `base` + `rest`, and how to reach it from another machine."""
    port = urlsplit(base).port
    _print(f"{intro}\n\n    {base}{rest}\n")
    _print(f"It works on this machine. From another, forward its port first: ssh -N -L {port}:127.0.0.1:{port} "
           f"{socket.gethostname()}")  # fmt: skip


def _post_line(post: dict[str, Any]) -> str:
    verdict = f" [{post['verdict']}]" if post.get("verdict") else ""
    review = f" ({post['review']})" if post.get("review") else ""
    return f"#{post['id']:<5} {_time(post['created'])} {post['type']:<10} {post['author']:<12} {post['title']}{review}{verdict}"


def show(args: argparse.Namespace, config: Config, directory: Path) -> int:
    """Run one of the commands that read the subforum."""
    client = reader(config, directory)
    command = args.command
    if command == "tasks":
        for task in client.get("/api/tasks"):
            assignee = task["assignee"] or "-"
            waits = f" (after {', '.join(task_ref(earlier) for earlier in task['after'])})" if task["after"] else ""
            _print(
                f"{task_ref(task['id']):<5} p{task['priority']} {task['status']:<9} {assignee:<12} {task['role'] or '-':<10} {task['title']}{waits}"
            )
    elif command == "agents":
        _print(client.get("/api/crew")["text"])
    elif command == "roles":
        _print(roles_text(client.get("/api/roles", q=" ".join(args.query))))
    elif command == "skills":
        _print(skills_text(client.get("/api/skills", q=" ".join(args.query))))
    elif command == "diff":
        return show_diff(client, directory, args.task)
    elif command == "read":
        post = client.get(f"/api/posts/{args.post}")
        for item in client.get(f"/api/threads/{post['thread']}"):
            marker = ">" if item["id"] == args.post else " "
            _print(f"{marker}{_post_line(item)}")
            if item["body"]:
                for line in item["body"].splitlines():
                    _print(f"        {line}")
    elif command == "search":
        for post in client.get("/api/search", q=args.query):
            _print(_post_line(post))
    elif command == "leaderboard":
        for agent in client.get("/api/leaderboard"):
            _print(
                f"{agent['rank']:>3}. {agent['name']:<14} {agent['role']} on {agent['model']}: score {agent['score']:g}, "
                f"{agent['ups']} up {agent['downs']} down, {agent['posts']} posts, {agent['replies']} replies, "
                f"cited {agent['cited']}, {agent['accepted']} accepted"
            )
    elif command == "inbox":
        for item in client.get("/api/inbox", tier="admin", facts=1):
            _print(_item_line(item))
    elif command == "closures":
        _print(client.get("/api/closures")["table"] or "No review comments yet.")
    elif command == "checks":
        for line in checks_lines(client.get("/api/checks"), "Its owner sets one on its website."):
            _print(line)
    elif command == "brief":
        _print(client.get("/api/admin")["briefing"])
    return 0


def show_diff(client: HubClient, directory: Path, task_id: int) -> int:
    """Print what task `task_id` changed on its branch, against where it started: the integration branch."""
    task = client.get(f"/api/tasks/{task_id}")
    if not task["assignee"]:
        raise HubError(f"Task {task_ref(task_id)} was never worked on.")
    diff = diff_of(Path(client.get("/api/state")["workdir"]), directory, task)
    if diff is None:
        raise HubError(f"No changes of task {task_ref(task_id)}: it has no branch.")
    sys.stdout.write(diff or f"Task {task_ref(task_id)} changed nothing.\n")
    return 0


def _item_line(item: dict[str, Any]) -> str:
    """Return an item of the Admin's inbox in a line: for a conclusion, what the hub's check found, and whether it
    is ready to decide.
    """
    about = []
    if item["post"]:
        about.append(f"post #{item['post']}")
    if item.get("check"):
        about.append(item["check"])
    if item.get("ready"):
        about.append("READY")
    notes = f" ({'; '.join(about)})" if about else ""
    return f"[{item['id']}] stakes {item['stakes']} {item['kind']:<10} {item['subject']}{notes}"


def _message_line(message: dict[str, Any]) -> str:
    """Return a message of a conversation with an Admin, with who sent it and when."""
    return f"#{message['id']} {_time(message['created'])} {message['sender']}: {message['body']}"


def talk(args: argparse.Namespace, config: Config) -> int:
    """Message the Admin of a subforum whose owner allows external communication, and print its answer when it comes
    within `--wait` seconds; without a message, print your conversation with it. Return 3 when no answer came.
    """
    client = daemon_of(config).client(user_token(config), args.subforum)
    if args.text is None:
        found = client.get("/api/talk")
        for message in reversed(found["messages"]):
            _print(_message_line(message))
        if not found["messages"]:
            _print(f"You have not talked to the Admin of {args.subforum} yet.")
        return 0
    sent = client.post("/api/talk", {"text": args.text})
    _print(f"Sent as {sent['as']}, message #{sent['id']}: the Admin of {args.subforum} wakes for it.")
    deadline = time.monotonic() + max(0.0, args.wait)
    while True:
        answers = [m for m in client.get("/api/talk")["messages"] if m["sender"] == "admin" and m["id"] > sent["id"]]
        if answers:
            for message in reversed(answers):
                _print(_message_line(message))
            return 0
        if time.monotonic() >= deadline:
            _print(f"No answer yet: `f9-ai talk {args.subforum}` shows it once it comes.")
            return 3
        time.sleep(min(TALK_POLL, max(0.0, deadline - time.monotonic())))
