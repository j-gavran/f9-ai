"""`f9-swarm code`: the swarm's code base, through its daemon: the git repositories the users add, which their runners
clone and update on ceph, with the indexes codebase-memory-mcp makes of them, and its tools that read them.
"""

import argparse
import json
import sys
from typing import Any

from f9_swarm.config import Config
from f9_swarm.swarm.client import HubError
from f9_swarm.swarm.codebase import TOOLS
from f9_swarm.swarm.link import DaemonLink, user_token


def add_commands(commands: Any, common: argparse.ArgumentParser) -> None:
    """Add `code` and its actions to `commands`."""
    code = commands.add_parser(
        "code", help="the code base: git repositories the users add, with their indexes, which every agent reads"
    )
    actions = code.add_subparsers(dest="code_command", required=True)
    actions.add_parser("list", parents=[common], help="the repositories, with their branch, commit and index")
    add = actions.add_parser("add", parents=[common], help="add a repository: your runner clones it with your ssh key")
    add.add_argument("url", help="its https or ssh URL, such as https://gitlab.cern.ch/ijs-f9-ljubljana/SeeSawML")
    add.add_argument(
        "--branch",
        default="",
        help="its branch (default: the remote's default); of a repository in already, that branch as an entry of its "
        "own beside it, such as REPO@dev",
    )
    update = actions.add_parser(
        "update", parents=[common], help="update a repository to its branch as it is on its remote now"
    )
    update.add_argument("repo")
    branch = actions.add_parser("branch", parents=[common], help="switch a repository to another branch of its remote")
    branch.add_argument("repo")
    branch.add_argument("branch")
    remove = actions.add_parser("remove", parents=[common], help="remove a repository you added, with its index")
    remove.add_argument("repo")
    search = actions.add_parser("search", parents=[common], help="search the symbols of a repository by words")
    search.add_argument("repo")
    search.add_argument("query", help="words, such as fit config")
    tool = actions.add_parser(
        "tool", parents=[common], help="run a tool of codebase-memory-mcp on the code base, such as trace_path"
    )
    tool.add_argument("name", choices=sorted(TOOLS.values()))
    tool.add_argument(
        "arguments", help='its arguments as JSON, a repository as its project: \'{"project": "SeeSawML", ...}\''
    )


def _print(text: str) -> None:
    sys.stdout.write(f"{text}\n")


def main(args: argparse.Namespace, config: Config) -> int:
    """Run `code` and return the exit code."""
    link = DaemonLink.of(config)
    try:
        return _act(args, link, user_token(config, sign=False))
    except (HubError, OSError, ValueError) as e:
        sys.stderr.write(f"{e}\n")
        return 1
    finally:
        link.close()


def repo_lines(repo: dict[str, Any]) -> list[str]:
    """Return a repository of the code base for `code list`: its name, branch, commit and index, then where it is."""
    graph = repo.get("graph") or {}
    if graph.get("state") == "ready":
        drawn = f"index of {graph['nodes']} nodes and {graph['edges']} edges"
    else:
        drawn = f"index {graph.get('state') or 'not made'}{f': {graph["error"]}' if graph.get('error') else ''}"
    commit = f" {repo['commit'][:8]} {repo['subject']}" if repo.get("commit") else ""
    state = "" if repo["state"] == "ready" else f"  [{repo['state']}{f': {repo["error"]}' if repo['error'] else ''}]"
    return [
        f"{repo['name']:<20} {repo['branch'] or '(default)':<16}{commit}{state}",
        f"    {drawn}; added by {repo['added_by']}, from {repo['url']}, in {repo['folder']}",
    ]


def _act(args: argparse.Namespace, link: DaemonLink, token: str) -> int:
    """Do the action of `args` through `link` with your `token`."""
    action = args.code_command
    if action == "list":
        repos = link.call("GET", "/api/code", token)["repos"]
        for repo in repos:
            for line in repo_lines(repo):
                _print(line)
        if not repos:
            _print("The code base has no repository yet: `f9-swarm code add URL` adds one.")
    elif action == "add":
        repo = link.call("POST", "/api/code", token, {"url": args.url, "branch": args.branch})
        _print(f"Added {repo['name']}: your runner clones it from {repo['remote']}, then the daemon indexes it.")
        _print("`f9-swarm code list` shows when it is ready.")
    elif action in ("update", "branch"):
        data = {"repo": args.repo, **({"branch": args.branch} if action == "branch" else {})}
        repo = link.call("POST", "/api/code/update", token, data)
        to = f" to {args.branch}" if action == "branch" else f" ({repo['branch']})"
        _print(f"Your runner updates {repo['name']}{to}, then the daemon indexes it again.")
    elif action == "remove":
        removed = link.call("POST", "/api/code/remove", token, {"repo": args.repo})["removed"]
        _print(f"Removed {removed}, its folder and its index.")
    elif action == "search":
        asked = {"tool": "search_graph", "arguments": {"project": args.repo, "query": args.query}}
        _print(link.call("POST", "/api/code/tool", token, asked))
    else:
        arguments = json.loads(args.arguments)
        if not isinstance(arguments, dict):
            raise ValueError(f"{args.arguments} is no JSON object of arguments.")
        _print(link.call("POST", "/api/code/tool", token, {"tool": args.name, "arguments": arguments}))
    return 0
