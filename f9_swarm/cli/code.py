"""`f9-swarm code`: the swarm's code base, through its daemon: the git repositories the users add, which their runners
clone and update on ceph, with the graphs graphify draws of them.
"""

import argparse
import sys
from typing import Any
from urllib.parse import urlencode

from f9_swarm.config import Config
from f9_swarm.swarm.client import HubError
from f9_swarm.swarm.link import DaemonLink, user_token


def add_commands(commands: Any, common: argparse.ArgumentParser) -> None:
    """Add `code` and its actions to `commands`."""
    code = commands.add_parser(
        "code", help="the code base: git repositories the users add, with their graphs, which every agent reads"
    )
    actions = code.add_subparsers(dest="code_command", required=True)
    actions.add_parser("list", parents=[common], help="the repositories, with their branch, commit and graph")
    add = actions.add_parser("add", parents=[common], help="add a repository: your runner clones it with your ssh key")
    add.add_argument("url", help="its https or ssh URL, such as https://gitlab.cern.ch/ijs-f9-ljubljana/SeeSawML")
    add.add_argument("--branch", default="", help="its branch (default: the remote's default)")
    update = actions.add_parser(
        "update", parents=[common], help="update a repository to its branch as it is on its remote now"
    )
    update.add_argument("repo")
    branch = actions.add_parser("branch", parents=[common], help="switch a repository to another branch of its remote")
    branch.add_argument("repo")
    branch.add_argument("branch")
    remove = actions.add_parser("remove", parents=[common], help="remove a repository you added, with its graph")
    remove.add_argument("repo")
    search = actions.add_parser(
        "search", parents=[common], help="search a repository by its graph, or without a query see its overview"
    )
    search.add_argument("repo")
    search.add_argument("query", nargs="?", default="", help="a question, or words (default: the overview)")
    explain = actions.add_parser(
        "explain", parents=[common], help="a file, class or function of a repository, and what it connects to"
    )
    explain.add_argument("repo")
    explain.add_argument("symbol")
    path = actions.add_parser("path", parents=[common], help="how two symbols of a repository connect")
    path.add_argument("repo")
    path.add_argument("source")
    path.add_argument("target")
    community = actions.add_parser(
        "community", parents=[common], help="the members of a community of a repository, by its id or name"
    )
    community.add_argument("repo")
    community.add_argument("community")


def _print(text: str) -> None:
    sys.stdout.write(f"{text}\n")


def main(args: argparse.Namespace, config: Config) -> int:
    """Run `code` and return the exit code."""
    link = DaemonLink.of(config)
    try:
        return _act(args, link, user_token(config, sign=False))
    except (HubError, OSError) as e:
        sys.stderr.write(f"{e}\n")
        return 1
    finally:
        link.close()


def repo_lines(repo: dict[str, Any]) -> list[str]:
    """Return a repository of the code base for `code list`: its name, branch, commit and graph, then where it is."""
    graph = repo.get("graph") or {}
    if graph.get("state") == "ready":
        drawn = f"graph of {graph['nodes']} nodes, {graph['edges']} edges, {graph['communities']} communities"
    else:
        drawn = f"graph {graph.get('state') or 'not drawn'}{f': {graph["error"]}' if graph.get('error') else ''}"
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
        _print(f"Added {repo['name']}: your runner clones it from {repo['remote']}, then graphify draws its graph.")
        _print("`f9-swarm code list` shows when it is ready.")
    elif action in ("update", "branch"):
        data = {"repo": args.repo, **({"branch": args.branch} if action == "branch" else {})}
        repo = link.call("POST", "/api/code/update", token, data)
        to = f" to {args.branch}" if action == "branch" else f" ({repo['branch']})"
        _print(f"Your runner updates {repo['name']}{to}, then graphify draws its graph again.")
    elif action == "remove":
        removed = link.call("POST", "/api/code/remove", token, {"repo": args.repo})["removed"]
        _print(f"Removed {removed}, its folder and its graph.")
    elif action == "search":
        _print(link.call("GET", f"/api/code/search?{urlencode({'repo': args.repo, 'q': args.query})}", token))
    elif action == "path":
        asked = urlencode({"repo": args.repo, "source": args.source, "target": args.target})
        _print(link.call("GET", f"/api/code/path?{asked}", token))
    elif action == "community":
        asked = urlencode({"repo": args.repo, "community": args.community})
        _print(link.call("GET", f"/api/code/community?{asked}", token))
    else:
        _print(link.call("GET", f"/api/code/explain?{urlencode({'repo': args.repo, 'symbol': args.symbol})}", token))
    return 0
