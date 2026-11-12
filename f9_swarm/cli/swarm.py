"""The swarm commands of `f9-swarm`: open a subforum of the swarm with a goal, or start a swarm of your own, stop
it, and act on its board as its Admin.
"""

import argparse
import datetime as dt
import os
import shutil
import socket
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from f9_swarm.cern.gateway import CernModel, ready
from f9_swarm.cli.daemon import start_runner
from f9_swarm.config import Config, load_config
from f9_swarm.swarm import forums, lifecycle
from f9_swarm.swarm.admin import manual_of, roles_text, skills_text
from f9_swarm.swarm.board import task_number, task_ref, teamwork_text
from f9_swarm.swarm.branches import diff_of
from f9_swarm.swarm.checks import checks_lines
from f9_swarm.swarm.client import HubClient, HubError
from f9_swarm.swarm.closures import read_file
from f9_swarm.swarm.link import CHECK_SECONDS, DaemonLink, user_token

STOP_WAIT = 120.0  # seconds for the hub to stop the swarm's servers and exit
# What an Admin at the terminal reads after the manual: the commands that stand for its tools.
AT_THE_TERMINAL = """At the terminal
You are the Admin as a session at the terminal: each tool of the manual is the f9-swarm command of the same name, \
such as `f9-swarm hire`, `f9-swarm hold` or `f9-swarm accept`, and `f9-swarm COMMAND -h` shows its options. These \
have other names:
- add_task: `f9-swarm task`, with `--name` and `--after`
- open_subforum: `f9-swarm subforum`; close_subforum: `f9-swarm close-subforum`
- read_post: `f9-swarm read`; close_item: `f9-swarm close`; cancel_task: `f9-swarm cancel`
- crew: `f9-swarm agents`; message: `f9-swarm say`; post with pin: `f9-swarm post guidance TITLE --pin`
- set_phase: `f9-swarm phase`; finding_checks: `f9-swarm finding-checks`
- write_report: `f9-swarm write-report TITLE FILE`, the report in a Markdown file; stop_swarm: `f9-swarm stop`
- approve_checkpoint: `f9-swarm approve-checkpoint`
- make_skill: `f9-swarm make-skill NAME --description TEXT FILE`, the know-how in a Markdown file
- files: list the folders yourself, in the copy of the repository that `f9-swarm status` names
- notes, design: you keep them yourself; your reply goes to your user in this session
`f9-swarm brief` shows the briefing, and `f9-swarm wait` returns when something new waits for you. The caps are \
your user's to change, with `f9-swarm budget`."""
WAIT_POLL = 5.0  # seconds between looks at the inbox in `wait`


def task_arg(value: str) -> int:
    """Return the task that a command-line argument names: t12, or 12."""
    number = task_number(value)
    if number is None:
        raise argparse.ArgumentTypeError(f"{value} is no task: name it as t12.")
    return number


def add_commands(commands: Any, common: argparse.ArgumentParser) -> None:
    """Add the swarm commands to the subparsers `commands`."""
    which = argparse.ArgumentParser(add_help=False, parents=[common])
    which.add_argument("--swarm", help="the swarm directory or id (default: your running swarm)")

    start = commands.add_parser("start", parents=[common], help="start a swarm with a goal")
    start.add_argument("goal", help="the goal of the swarm, pinned on its board")
    start.add_argument("-C", "--workdir", help="the directory the swarm works on (default: the current directory)")
    start.add_argument(
        "--name", help="the subforum's name, unique: lower case letters, digits and - (default: from the goal)"
    )
    start.add_argument("--budget-usd", type=float, help="a cap of the subforum's Claude spend (default: none)")
    start.add_argument("--gpu-hours", type=float, help="a cap of the subforum's GPU time (default: none)")
    start.add_argument(
        "--hours",
        type=float,
        help="the time limit of the subforum from its start, for its Admin to plan by (default: none)",
    )
    start.add_argument(
        "--wrap-up",
        type=float,
        metavar="PERCENT",
        help="the share of the time limit from which the Admin wraps up (default: 80)",
    )
    start.add_argument(
        "--specialists", help="the specialists file: roles the Admin may hire by name (default: the config's)"
    )
    start.add_argument(
        "--skills", help="the skills file: know-how for the agents of given roles (default: the config's)"
    )
    start.add_argument(
        "--admin",
        choices=lifecycle.ADMIN_MODES,
        help="manual: you, or the Claude Code session that starts the swarm, are the Admin; headless: the hub wakes "
        "a fresh Claude session as the Admin (default: manual from Claude Code, else swarm.admin_mode)",
    )
    start.add_argument(
        "--check",
        help="a shell command that checks the work of each conclusion, merged onto the integration branch, such as "
        "its build and tests; the hub runs it before the conclusion goes to review (default: swarm.check)",
    )
    start.add_argument(
        "--check-before",
        help="a shell command that runs the test files {tests}: the hub runs those a piece of work changes on the "
        "code before the work, and sends back work whose tests pass there (default: swarm.check_before)",
    )
    start.add_argument(
        "--topic", action="append", default=[], help="a topic of the goal, such as pytorch, to find it by; repeatable"
    )
    start.add_argument(
        "--run-on",
        choices=["any", "owner"],
        default="any",
        help="on the swarm: any runner takes the work (default), or only yours, for work that needs your machine",
    )
    start.add_argument(
        "--optimized-prompts",
        action="store_true",
        help="on the swarm: run with the active version of the optimized prompts, which it keeps while it runs",
    )
    start.add_argument(
        "--no-finding-checks",
        action="store_true",
        help="no check of each new finding by another agent, for a goal whose findings need no second look, such "
        "as a text to write: the reviewers still judge every conclusion",
    )

    commands.add_parser(
        "manual",
        parents=[which],
        help="print the Admin's manual of the subforum you act in, with its skills and its version of the prompts: "
        "how to start a subforum well, and how to decide",
    )
    stop = commands.add_parser("stop", parents=[which], help="stop the swarm, its servers, and archive its board")
    stop.add_argument("--reason", default="stopped by the Admin", help="why, for the moderation log")

    commands.add_parser("status", parents=[which], help="show the goal, spend, tasks and inbox of the swarm")
    commands.add_parser("board", parents=[which], help="print the URL of the swarm's live website")

    post = commands.add_parser("post", parents=[which], help="post on the board as the Admin")
    post.add_argument("type", help="goal, guidance, or one of the members' types: action, finding, question, ...")
    post.add_argument("title")
    post.add_argument("--body", default="", help="the text of the post")
    post.add_argument("--reply-to", type=int, help="the post this one answers, which puts it in its thread")
    post.add_argument(
        "--refs",
        default="",
        help="the posts it cites, comma-separated: 12 of this subforum, f/<subforum>/12 of another",
    )
    post.add_argument("--pin", action="store_true", help="pin it to the top of the board")

    say = commands.add_parser(
        "say", parents=[which], help="send a direct message to an agent, which answers it before it reports, or to all"
    )
    say.add_argument("to", help="an agent's name, or all")
    say.add_argument("text")
    say.add_argument("--reply-to", type=int, help="the id of the agent's message you answer")

    task = commands.add_parser("task", parents=[which], help="add a task")
    task.add_argument("title")
    task.add_argument("--detail", default="", help="what done means and how to check it")
    task.add_argument("--role", default="", help="the role that should do it, such as worker or reviewer")
    task.add_argument("--priority", type=int, default=2, help="1 high, 2 normal, 3 low")
    task.add_argument("--to", help="assign it to this agent")
    task.add_argument(
        "--after",
        help="tasks whose results it builds on, such as t3,t4, or names you gave: it starts when they are over",
    )
    task.add_argument("--name", default="", help="a short name for it, which --after of the next tasks may use")
    task.add_argument("--subforum", default="", help="the subforum it belongs to, whose lead rolls its result up")
    task.add_argument("--closes", default="", help="the review comments it closes, such as EB1:M2,EB1:M3")
    task.add_argument("--fixes", type=int, help="the conclusion it fixes: once accepted, the fix replaces it")
    task.add_argument(
        "--tools", default="", help="the tools it needs that not every agent has, such as bash,knowledge_add"
    )

    commands.add_parser("tasks", parents=[which], help="list the tasks of the swarm")
    commands.add_parser(
        "agents", parents=[which], help="list the roles and models the Admin may hire, and the agents of the crew"
    )
    roles = commands.add_parser(
        "roles", parents=[which], help="search the role library, of every subforum, for a role to hire as it is"
    )
    roles.add_argument("query", nargs="*", help="the know-how the work needs; none lists the most hired roles")
    skills = commands.add_parser(
        "skills", parents=[which], help="search the skill library, of every subforum, for a skill to give as it is"
    )
    skills.add_argument("query", nargs="*", help="the work an agent must do; none lists the most given skills")
    make_skill = commands.add_parser(
        "make-skill", parents=[which], help="make a skill, which the skill library keeps, for every subforum"
    )
    make_skill.add_argument("name", help="its name: letters, digits, - and _")
    make_skill.add_argument("file", help="a Markdown file with the know-how, in steps an agent follows")
    make_skill.add_argument("--description", required=True, help="what it is for, in a line")
    hire = commands.add_parser("hire", parents=[which], help="hire agents of a role on a model")
    hire.add_argument("role", help="a role that `agents` lists, or a new one made --like one")
    hire.add_argument("--model", required=True, help="a model that `agents` lists")
    hire.add_argument("--effort", help="their reasoning effort (default: the crew's, else the model's)")
    hire.add_argument("-n", "--count", type=int, default=1)
    hire.add_argument("--name", help="the name of a single agent (default: after its role)")
    hire.add_argument("--like", help="for a new role: the role whose kind, tools and budgets it has")
    hire.add_argument("--prompt", help="for a new role: what its agents are for")
    hire.add_argument(
        "--skill",
        action="append",
        default=[],
        help="a skill that `agents` lists, besides those of the role; repeatable",
    )
    cancel = commands.add_parser("cancel", parents=[which], help="cancel a task, stopping its agent")
    cancel.add_argument("task", type=task_arg)
    cancel.add_argument("--reason", default="", help="why, for the moderation log")
    diff = commands.add_parser("diff", parents=[which], help="show what a task changed, on its git branch")
    diff.add_argument("task", type=task_arg)
    read = commands.add_parser("read", parents=[which], help="show a post with its whole thread")
    read.add_argument("post", type=int)
    search = commands.add_parser("search", parents=[which], help="search the board")
    search.add_argument("query")
    vote = commands.add_parser("vote", parents=[which], help="vote a post up or down, for the record")
    vote.add_argument("post", type=int)
    vote.add_argument("value", choices=["up", "down"])
    commands.add_parser("leaderboard", parents=[which], help="rank the agents by score, with their votes and work")
    commands.add_parser("inbox", parents=[which], help="show what waits for the Admin, and which are ready")
    checks = commands.add_parser(
        "checks", parents=[which], help="show the hub's checks of the work that waits for a decision"
    )
    checks.add_argument(
        "--command", dest="check_command", help="set the swarm's check command; an empty one turns the check off"
    )
    checks.add_argument(
        "--before",
        dest="check_before",
        help="set the command that runs the test files {tests} of a piece of work on the code before it; an empty "
        "one turns it off",
    )
    commands.add_parser("brief", parents=[which], help="show the Admin's briefing, as its next wake would read it")
    close = commands.add_parser("close", parents=[which], help="close an item of the Admin's inbox")
    close.add_argument("item", type=int)
    close.add_argument("--note", required=True, help="what was done about it, for the record")
    wait = commands.add_parser("wait", parents=[which], help="wait until something new waits for the Admin")
    wait.add_argument("--timeout", type=float, default=3600, help="seconds to wait at most (default 3600)")
    wait.add_argument("--all", action="store_true", help="return every open item, also those returned before")

    for verdict in ("accept", "reject"):
        decide = commands.add_parser(verdict, parents=[which], help=f"{verdict} conclusions, with a reason")
        decide.add_argument("posts", type=int, nargs="+", help="the conclusions")
        decide.add_argument("--reason", required=True, help="why, logged on the board")
        if verdict == "accept":
            decide.add_argument(
                "--closes", help="the review comments they close, instead of those of their tasks, such as EB1:M2"
            )
    closures = commands.add_parser(
        "closures", parents=[which], help="show the review comments and how each was closed, as a Markdown table"
    )
    closures.add_argument("--file", help="register the comments of a file, one `LABEL: text` per line")
    closures.add_argument("--add", help="register one comment by its label, such as EB1:M2, with --text")
    closures.add_argument("--text", default="", help="the text of the comment of --add")
    closures.add_argument("--replace", action="store_true", help="change the text of comments registered already")

    subforum = commands.add_parser("subforum", parents=[which], help="open a subforum for a sub-goal, led by a planner")
    subforum.add_argument("name", help="short: letters, digits, - and _")
    subforum.add_argument("goal", help="the sub-goal")
    subforum.add_argument(
        "--topic", action="append", default=[], help="a topic of its area, such as datasets; repeatable"
    )
    close_area = commands.add_parser(
        "close-subforum", parents=[which], help="close an area the goal no longer needs: its open tasks are cancelled"
    )
    close_area.add_argument("name")
    close_area.add_argument("--reason", required=True, help="why, for the moderation log")
    report = commands.add_parser(
        "report", parents=[which], help="print the final report, or ask the scribe for a draft"
    )
    report.add_argument("--draft", action="store_true", help="ask the scribe to draft it from the accepted conclusions")
    report.add_argument("--guidance", default="", help="what the draft should do better")
    write = commands.add_parser(
        "write-report", parents=[which], help="write the final report yourself, in Markdown, and sign it off"
    )
    write.add_argument("title")
    write.add_argument("file", type=Path, help="the report, in Markdown")
    write.add_argument("--reason", required=True, help="why, for the moderation log")
    sign = commands.add_parser("sign-off", parents=[which], help="sign off the final report")
    sign.add_argument("post", type=int)
    sign.add_argument("--reason", required=True, help="why, for the moderation log")
    checkpoint = commands.add_parser("approve-checkpoint", parents=[which], help="approve a checkpoint of the scribe")
    checkpoint.add_argument("post", type=int)
    checkpoint.add_argument("--reason", required=True, help="why, for the moderation log")
    promote = commands.add_parser("promote", parents=[which], help="reward an agent: a higher rank or a stronger model")
    promote.add_argument("agent")
    promote.add_argument("--reason", required=True, help="why, for the moderation log")
    promote.add_argument("--rank", choices=("member", "staff", "lead"), help="its new rank")
    promote.add_argument("--model", help="a model that `agents` lists, to move it to")
    promote.add_argument("--effort", help="its reasoning effort on that model (default: the crew's, else the model's)")
    retire = commands.add_parser("retire", parents=[which], help="retire an agent: it stops its task and takes no more")
    retire.add_argument("agent")
    retire.add_argument("--reason", required=True, help="why, for the moderation log")
    overturn = commands.add_parser(
        "overturn", parents=[which], help="overturn a penalty, by its event id from the mod log"
    )
    overturn.add_argument("event", type=int)
    overturn.add_argument("--reason", required=True, help="why, for the moderation log")
    commands.add_parser(
        "round", parents=[which], help="call a round: the idle agents vote on and answer the new posts of others"
    )
    phase = commands.add_parser("phase", parents=[which], help="run the swarm wide, or narrow with few workers")
    phase.add_argument("phase", choices=("wide", "narrow"))
    phase.add_argument("--reason", required=True, help="why, for the moderation log")
    hold = commands.add_parser(
        "hold",
        parents=[which],
        help="hold new work until the results of tasks are decided, such as a design the rest follows",
    )
    hold.add_argument("tasks", nargs="*", type=task_arg, help="such as t3; none ends the hold")
    hold.add_argument("--reason", required=True, help="why, for the moderation log")
    checks = commands.add_parser(
        "finding-checks", parents=[which], help="have each new finding checked by another agent, or not"
    )
    checks.add_argument("setting", choices=("on", "off"))
    checks.add_argument("--reason", required=True, help="why, for the moderation log")
    budget = commands.add_parser("budget", parents=[which], help="change the caps of the session's spend")
    budget.add_argument("--usd", type=float, help="the cap of the Claude spend, 0 for none")
    budget.add_argument("--gpu-hours", type=float, help="the cap of the GPU time, 0 for none")


def admin_client(config: Config, directory: Path) -> HubClient:
    """Return a client of the hub of the swarm in `directory`, as its Admin: on the swarm's daemon, as the owner of
    the subforum, else the hub of a swarm of your own.
    """
    if config.daemon.host:
        return DaemonLink.of(config).client(user_token(config), directory.name, admin=True)
    return HubClient.admin(directory)


def has_current(config: Config) -> bool:
    """Return whether you act in a subforum, or a swarm of yours runs."""
    if config.daemon.host:
        return forums.current(config) is not None
    return lifecycle.current(config.swarm) is not None


def find_swarm(config: Config, ref: str | None) -> Path:
    """Return the directory of the swarm `ref`, a path or an id, or of your running swarm; on the swarm's daemon,
    the folder of subforum `ref`, or of the subforum you act in.
    """
    if config.daemon.host:
        name = ref or forums.current(config)
        if name is None:
            raise HubError(
                "You act in no subforum: open one on the website or with `f9-swarm start` and your goal, or name one "
                "with --swarm."
            )
        folder = Path(config.daemon.forums) / Path(name).name
        if not folder.is_dir():
            raise HubError(f"No subforum {name} in {config.daemon.forums}.")
        return folder
    if ref is None:
        directory = lifecycle.current(config.swarm)
        if directory is None:
            raise HubError("No swarm of yours is running. Start one with `f9-swarm start`.")
        return directory
    path = Path(ref)
    if path.is_dir():
        return path
    directory = config.swarm.directory() / ref
    if not directory.is_dir():
        raise HubError(f"No swarm {ref} in {config.swarm.directory()}.")
    return directory


def _time(epoch: float) -> str:
    return f"{dt.datetime.fromtimestamp(epoch).astimezone():%H:%M}"


def _print(text: str) -> None:
    sys.stdout.write(f"{text}\n")


def swarm_files(args: argparse.Namespace) -> dict[str, Path]:
    """Return the specialists and skills files that `start` names on the command line."""
    files = {}
    if args.command == "start":
        for name in lifecycle.SWARM_FILES:
            given = getattr(args, name, None)
            if given:
                files[name] = Path(given).expanduser().resolve()
    return files


def time_note(args: argparse.Namespace) -> str:
    """Return what `start` says of the time limit it was given, if any."""
    if not args.hours:
        return ""
    return f" Time limit: {args.hours:g} hours, wrap up from {args.wrap_up or 80:g}% of it."


def manual(config: Config) -> int:
    """Print the Admin's manual with its skills, as every Admin of a subforum has them, and the commands that stand
    for its tools.
    """
    _print(f"{manual_of(config)}\n\n{AT_THE_TERMINAL}")
    return 0


def subforum_config(config: Config, path: Path, ref: str | None) -> Config:
    """Return the config of subforum `ref`, or of the one you act in, as its Admin's wakes read it: with its crew,
    specialists and skills files and its version of the prompts. The swarm's config when you act in none.
    """
    try:
        directory = find_swarm(config, ref)
    except HubError:
        if ref:
            raise
        return config
    return load_config(path, lifecycle.files_of(directory))


def check_goal(goal: str, config: Config) -> None:
    """Refuse a goal the board would refuse: empty, or longer than the Admin's posts may be."""
    if not goal.strip():
        raise HubError("The goal is empty: say what the swarm should achieve, and what done means.")
    if len(goal) > config.swarm.admin_body_chars:
        raise HubError(
            f"The goal has {len(goal)} characters, the limit is {config.swarm.admin_body_chars} "
            "(swarm.admin_body_chars). "
            "Put the details in a file in the working directory, and name the file in the goal."
        )


def join(args: argparse.Namespace, config: Config, config_file: Path) -> int:
    """Open a subforum of the swarm for the goal, start your runner, and print where to watch it."""
    check_goal(args.goal, config)
    workdir = Path(args.workdir or os.getcwd()).expanduser().resolve()
    if not workdir.is_dir():
        raise HubError(f"Working directory {workdir} does not exist.")
    token = user_token(config)  # signs you in, the first time
    link = DaemonLink.of(config)
    link.call("GET", "/health", token, retry=CHECK_SECONDS)
    parent = Path(config.daemon.forums)
    try:
        forum = forums.check_name(args.name or forums.suggest_name(args.goal), [path.name for path in parent.iterdir()])
    except ValueError as e:
        raise HubError(f"{e}{'' if args.name else ' Name it with --name.'}") from e
    directory = parent / forum
    copied = forums.make_folder(directory, workdir, config.files)
    admin = args.admin or ("manual" if os.environ.get("CLAUDECODE") == "1" else config.swarm.admin_mode)
    budget_usd = args.budget_usd if args.budget_usd is not None else config.swarm.budget_usd
    gpu_hours = args.gpu_hours if args.gpu_hours is not None else config.swarm.budget_gpu_hours
    data = {
        "forum": forum, "goal": args.goal, "source": str(workdir), "budget_usd": budget_usd,
        "budget_gpu_hours": gpu_hours, "admin_mode": admin,
        "time_limit_minutes": 60 * args.hours if args.hours else None, "wrap_up_percent": args.wrap_up,
        "check": args.check, "check_before": args.check_before, "run_on": args.run_on, "topics": args.topic,
        "finding_checks": not args.no_finding_checks, "prompts": args.optimized_prompts,
    }  # fmt: skip
    try:
        link.call("POST", "/join", token, data)
    except HubError:  # such as a name a deleted subforum had: its folder goes
        shutil.rmtree(directory, ignore_errors=True)
        raise
    forums.set_current(config, forum)
    started = start_runner(config, config_file)
    _print(f"Subforum {forum} opened on the swarm, with your goal pinned.")
    if copied:
        _print(
            f"The work happens on a copy of {workdir} in {directory / 'repo'}; your runner brings its branches back."
        )
    else:
        _print(f"{workdir} is no git repository: the work runs on your runner alone, in it.")
    _print("Your runner started: it gives the swarm your pledge." if started else "Your runner runs already.")
    _print(f"Caps: {lifecycle.caps_text(budget_usd, gpu_hours)}.{time_note(args)}")
    if admin == "manual":
        _print(
            "You are the Admin: run `f9-swarm wait` in the background; it returns when a decision waits, such as the"
        )
        _print("crew to hire within its quota (`f9-swarm agents` lists the roles and models, `f9-swarm hire` hires).")
    _print("")
    website(
        config, f"/f/{forum}/", "#/crew",
        "No agent works until you pick its crew, on its website: the agents one by one, or a quota for the Admin to "
        "hire within.",
    )  # fmt: skip
    return 0


def start(args: argparse.Namespace, config: Config, config_file: Path) -> int:
    """Open a subforum of the swarm, or on your own start a swarm, and print its website."""
    if config.daemon.host:
        return join(args, config, config_file)
    # Before anything is made: a goal the board refuses would leave a swarm without one, holding the GPUs.
    check_goal(args.goal, config)
    running = lifecycle.current(config.swarm)
    if running is not None and lifecycle.hub_alive(running):
        raise HubError(f"Your swarm {running.name} is running. Stop it first with `f9-swarm stop`.")
    workdir = Path(args.workdir or os.getcwd()).expanduser().resolve()
    if not workdir.is_dir():
        raise HubError(f"Working directory {workdir} does not exist.")
    budget_usd = args.budget_usd if args.budget_usd is not None else config.swarm.budget_usd
    gpu_hours = args.gpu_hours if args.gpu_hours is not None else config.swarm.budget_gpu_hours
    blocked: dict[str, list[str]] = {}  # why CERN models cannot be used yet, and which
    for offer in config.crew.models:
        model = config.models[offer.model]
        why = ready(config.cern, model) if isinstance(model, CernModel) else None
        if why is not None and offer.model not in blocked.get(why, []):
            blocked.setdefault(why, []).append(offer.model)
    for why, names in blocked.items():
        _print(f"Agents on {', '.join(names)} wait until this is fixed: {why}")
    # A Claude Code session that starts a swarm is its Admin; Claude Code marks the commands it runs.
    admin = args.admin or ("manual" if os.environ.get("CLAUDECODE") == "1" else config.swarm.admin_mode)
    try:
        directory = lifecycle.create(
            config.swarm, args.goal, workdir, budget_usd, gpu_hours, config.files, admin, args.check, args.check_before,
            60 * args.hours if args.hours else config.swarm.time_limit_minutes, args.wrap_up,
        )  # fmt: skip
    except ValueError as e:
        raise HubError(str(e)) from e
    lifecycle.start_hub(directory, config_file)
    lifecycle.set_current(config.swarm, directory)
    client = HubClient.admin(directory)
    goal = client.post("/api/goal", {"text": args.goal})["id"]
    _print(f"Swarm {directory.name} started, goal pinned as post {goal}.")
    _print(f"Caps: {lifecycle.caps_text(budget_usd, gpu_hours)}.{time_note(args)}")
    if admin == "manual":
        _print("You are the Admin. Hire the crew first: `f9-swarm agents` lists the roles and models, `f9-swarm hire`")
        _print("hires. Then run `f9-swarm wait` in the background; it returns when a decision waits.")
    else:
        _print("The Admin hires the crew for the goal now, then decides what its inbox needs.")
    board(args, config, directory)
    return 0


def stop(args: argparse.Namespace, config: Config, directory: Path) -> int:
    """Stop the swarm and wait for its hub to exit; on the daemon, close the subforum."""
    client = admin_client(config, directory)
    client.post("/api/stop", {"reason": args.reason})
    if config.daemon.host:
        deadline = time.monotonic() + STOP_WAIT
        while client.get("/api/state")["status"] != "stopped" or not (directory / "report.md").is_file():
            if time.monotonic() > deadline:
                raise HubError(f"Subforum {directory.name} is still stopping.")
            time.sleep(0.5)
        _print(
            f"Subforum {directory.name} stopped; its board stays on the swarm, its report is {directory / 'report.md'}."
        )
        return 0
    deadline = time.monotonic() + STOP_WAIT
    while lifecycle.hub_alive(directory) and time.monotonic() < deadline:
        time.sleep(0.5)
    if lifecycle.hub_alive(directory):
        raise HubError(f"The hub of {directory.name} is still stopping, see {directory / 'hub.log'}.")
    _print(f"Swarm {directory.name} stopped, its board is archived in {config.state_dir / 'swarms'}.")
    return 0


def status(args: argparse.Namespace, config: Config, directory: Path) -> int:
    """Print the goal, status, spend, tasks and inbox of the swarm."""
    client = admin_client(config, directory)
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
    _print(f"agents   {state['agents']}")
    _print(f"inbox    {state['inbox']} item(s) wait for the Admin")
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
    """Print the newest final report in the archive, or of your subforums, for when none runs."""
    if config.daemon.host:
        mine = DaemonLink.of(config).call("GET", "/api/forums?mine=1", user_token(config))
        found = [Path(config.daemon.forums) / forum["forum"] / "report.md" for forum in mine]
        reports = sorted((path for path in found if path.is_file()), key=lambda path: path.stat().st_mtime)
        if not reports:
            raise HubError("No subforum of yours left a report yet.")
        sys.stdout.write(reports[-1].read_text())
        return 0
    reports = sorted((config.state_dir / "swarms").glob("*-report.md"), key=lambda path: path.stat().st_mtime)
    if not reports:
        raise HubError("No swarm of yours left a report yet.")
    sys.stdout.write(reports[-1].read_text())
    return 0


def report(args: argparse.Namespace, config: Config, directory: Path) -> int:
    """Print the final report of the swarm, or ask its scribe for a draft; a stopped swarm's comes from its archive."""
    archived = config.state_dir / "swarms" / f"{directory.name}-report.md"
    if config.daemon.host:
        archived = directory / "report.md"
    alive = admin_client(config, directory).get("/api/state")["status"] != "stopped" if config.daemon.host else None
    if alive is False or (alive is None and not lifecycle.hub_alive(directory)):
        if not archived.is_file():
            raise HubError(f"Swarm {directory.name} left no report.")
        sys.stdout.write(archived.read_text())
        return 0
    client = admin_client(config, directory)
    if args.draft:
        task = client.post("/api/report/draft", {"guidance": args.guidance})["task"]
        _print(f"The scribe drafts the report in task {task_ref(task)}; `f9-swarm wait` tells you when it is in.")
        return 0
    sys.stdout.write(client.get("/api/report")["text"])
    return 0


def board(args: argparse.Namespace, config: Config, directory: Path | None) -> int:
    """Print your link to the swarm's website, and how to reach it from another machine."""
    intro = "Your link to the swarm's website, which signs you in: keep it to yourself."
    if config.daemon.host:
        website(config, "/", "", intro)
        return 0
    if directory is None:
        raise HubError("No swarm of yours is running. Start one with `f9-swarm start`.")
    port = HubClient.admin(directory).port
    mine = directory / "user.token"  # it comments as you; the viewer's only reads
    token = (mine if mine.is_file() else directory / "viewer.token").read_text().strip()
    show_link(f"http://127.0.0.1:{port}", f"/?token={token}", intro)
    return 0


def website(config: Config, path: str, hash_: str, intro: str) -> None:
    """Print `intro` and your link to page `path` of the swarm's website, which signs you in."""
    base = DaemonLink.of(config).base()  # on the daemon's machine, its own port; elsewhere, your tunnel to it
    show_link(base, f"{path}?token={user_token(config)}{hash_}", intro)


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


def act(args: argparse.Namespace, config: Config, directory: Path) -> int:
    """Run one of the Admin's commands on the board."""
    client = admin_client(config, directory)
    command = args.command
    if command == "post":
        refs = [ref.strip() for ref in args.refs.split(",") if ref.strip()]  # 12, or f/<subforum>/12
        data = {
            "type": args.type,
            "title": args.title,
            "body": args.body,
            "reply_to": args.reply_to,
            "refs": refs,
            "pin": args.pin,
        }
        _print(f"Posted #{client.post('/api/posts', data)['id']}.")
    elif command == "say":
        sent = client.post("/api/messages", {"to": args.to, "body": args.text, "reply_to": args.reply_to})["id"]
        _print(f"Sent message #{sent} to {args.to}.")
    elif command == "task":
        after = [part.strip() for part in args.after.split(",") if part.strip()] if args.after else []
        data = {
            "title": args.title, "detail": args.detail, "role": args.role, "priority": args.priority, "to": args.to,
            "after": after, "subforum": args.subforum, "closes": args.closes, "fixes": args.fixes,
            "tools": [tool.strip() for tool in args.tools.split(",") if tool.strip()], "name": args.name,
        }  # fmt: skip
        _print(f"Task {task_ref(client.post('/api/tasks', data)['id'])} added.")
    elif command == "tasks":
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
    elif command == "make-skill":
        instructions = Path(args.file).expanduser().read_text()
        payload = {"name": args.name, "description": args.description, "instructions": instructions}
        _print(client.post("/api/skills", payload)["text"])
    elif command == "hire":
        data = {
            "role": args.role, "model": args.model, "effort": args.effort, "count": args.count, "name": args.name,
            "like": args.like, "prompt": args.prompt, "skills": args.skill,
        }  # fmt: skip
        _print(f"Hired {', '.join(client.post('/api/agents', data)['agents'])}.")
    elif command == "cancel":
        client.post(f"/api/tasks/{args.task}/cancel", {"reason": args.reason})
        _print(f"Task {task_ref(args.task)} cancelled; its agent stops before its next turn.")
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
    elif command == "vote":
        votes = client.post(f"/api/posts/{args.post}/vote", {"value": args.value})
        _print(f"Voted #{args.post} {args.value}: it has {votes['up']} up and {votes['down']} down.")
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
        comments = [{"label": label, "text": text} for label, text in read_file(Path(args.file))] if args.file else []
        if args.add:
            comments.append({"label": args.add, "text": args.text})
        if comments:
            found = client.post("/api/closures", {"comments": comments, "replace": args.replace})
            _print(f"Registered {len(comments)} review comment(s); tasks and acceptances name only these now.")
        else:
            found = client.get("/api/closures")
        _print(found["table"] or "No review comments yet: register them with --file or --add.")
    elif command == "checks":
        if args.check_command is not None or args.check_before is not None:
            data = {"command": args.check_command, "before": args.check_before}
            found = client.post("/api/checks", {key: value for key, value in data.items() if value is not None})
        else:
            found = client.get("/api/checks")
        _print_checks(found)
    elif command == "brief":
        _print(client.get("/api/admin")["briefing"])
    elif command == "close":
        answer = client.post(f"/api/inbox/{args.item}/close", {"note": args.note})
        _print(f"Closed item {args.item}." if answer["was_open"] else f"Item {args.item} was closed already.")
    elif command == "wait":
        return wait(client, directory, args.timeout, args.all)
    elif command in ("accept", "reject"):
        verdict = "accepted" if command == "accept" else "rejected"
        data = {"posts": args.posts, "verdict": verdict, "reason": args.reason}
        if getattr(args, "closes", None) is not None:
            data["closes"] = args.closes
        decisions = client.post("/api/decide", data)["decisions"]
        _print(
            f"{verdict.capitalize()} {', '.join(f'#{post}' for post in args.posts)}; decisions posted as {', '.join(f'#{post}' for post in decisions)}."
        )
    elif command == "close-subforum":
        cancelled = client.post(f"/api/subforums/{args.name}/close", {"reason": args.reason})["cancelled"]
        _print(f"Closed f/{args.name}; {cancelled} of its tasks cancelled.")
    elif command == "subforum":
        task = client.post("/api/subforums", {"name": args.name, "goal": args.goal, "topics": args.topic})["task"]
        _print(f"Opened f/{args.name}; its lead plans it in task {task_ref(task)}.")
    elif command == "write-report":
        data = {"title": args.title, "text": args.file.read_text(), "reason": args.reason}
        answer = client.post("/api/report/write", data)
        _print(f"Signed off the final report #{answer['post']}. It is in {answer['path']}.")
    elif command == "sign-off":
        client.post("/api/report/sign", {"post": args.post, "reason": args.reason})
        _print(f"Signed off #{args.post}.")
    elif command == "approve-checkpoint":
        client.post("/api/checkpoint", {"post": args.post, "reason": args.reason})
        _print(f"Approved checkpoint #{args.post}.")
    elif command == "promote":
        data = {"reason": args.reason, "rank": args.rank, "model": args.model, "effort": args.effort}
        client.post(f"/api/agents/{args.agent}/promote", data)
        _print(f"Promoted {args.agent}.")
    elif command == "retire":
        client.post(f"/api/agents/{args.agent}/retire", {"reason": args.reason})
        _print(f"Retired {args.agent}.")
    elif command == "overturn":
        client.post("/api/overturn", {"event": args.event, "reason": args.reason})
        _print(f"Overturned event {args.event}.")
    elif command == "round":
        called = client.post("/api/round", {})
        if called["agents"]:
            _print(f"Round {called['round']} goes to {', '.join(called['agents'])}.")
        else:
            _print(f"No round: no idle agent has new posts of others to vote on. The last was round {called['round']}.")
    elif command == "phase":
        client.post("/api/phase", {"phase": args.phase, "reason": args.reason})
        _print(f"The swarm runs {args.phase}.")
    elif command == "hold":
        state = client.post("/api/hold", {"tasks": [task_ref(task) for task in args.tasks], "reason": args.reason})
        held = state["hold"]
        _print(
            f"New work waits for {', '.join(task_ref(task) for task in held['tasks'])}."
            if held
            else "The hold is over."
        )
    elif command == "finding-checks":
        client.post("/api/finding-checks", {"on": args.setting == "on", "reason": args.reason})
        _print(f"Checks of findings are {args.setting}.")
    elif command == "budget":
        state = client.post("/api/budget", {"budget_usd": args.usd, "budget_gpu_hours": args.gpu_hours})
        _print(
            f"Caps: {lifecycle.caps_text(state['budget_usd'], state['budget_gpu_hours'])}; the swarm is {state['status']}."
        )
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


def _print_checks(found: dict[str, Any]) -> None:
    """Print the check command, the check of the integration branch, and the work that waits for a decision."""
    for line in checks_lines(found, "Set one with `f9-swarm checks --command CMD`."):
        _print(line)


def wait(client: HubClient, directory: Path, timeout: float, every: bool = False) -> int:
    """Wait until the Admin's inbox has items it did not return before, print them, and remember them; or return 3
    when `timeout` passes first. With `every`, print every open item.
    """
    cursor = directory / "wait.cursor"  # the last item it returned
    try:
        seen = 0 if every else int(cursor.read_text())
    except (OSError, ValueError):
        seen = 0
    deadline = time.monotonic() + timeout
    while True:
        items = [item for item in client.get("/api/inbox", tier="admin") if item["id"] > seen]
        if items:
            for item in client.get("/api/inbox", tier="admin", facts=1):
                if item["id"] > seen:
                    _print(_item_line(item))
            cursor.write_text(str(max(seen, *(item["id"] for item in items))))
            return 0
        if time.monotonic() >= deadline:
            _print("Nothing new waits for the Admin; `f9-swarm inbox` lists what waits.")
            return 3
        time.sleep(min(WAIT_POLL, max(0.0, deadline - time.monotonic())))
