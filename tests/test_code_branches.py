"""The code base reads and searches any branch straight from git, names the branch and commit of every answer, and
keeps each repository at its branch's latest commit, indexed again only once it changed.
"""

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from f9_swarm.swarm.board import Board
from f9_swarm.swarm.codebase import CodeBase, CodeError, Repo, index_line, state_of

GIT = ["-c", "user.name=t", "-c", "user.email=t@t"]


def commit(folder: Path, files: dict[str, str], message: str) -> str:
    """Write `files` in the checkout `folder`, commit them, and return the commit."""
    for name, text in files.items():
        (folder / name).write_text(text)
    subprocess.run(["git", "-C", str(folder), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(folder), *GIT, "commit", "-q", "-m", message], check=True)
    return subprocess.run(
        ["git", "-C", str(folder), "rev-parse", "HEAD"], capture_output=True, text=True
    ).stdout.strip()


class Pool:
    """The runners, as the code base sees them: of `users`, which do its git jobs on this machine, as a runner does."""

    def __init__(self, users: list[str]) -> None:
        self.users = users
        self.jobs: list[tuple[str, str]] = []

    def listing(self) -> list[dict[str, Any]]:
        return [{"user": user} for user in self.users]

    def git(self, user: str, job: dict[str, Any], timeout: float) -> tuple[str, int, str]:
        self.jobs.append((user, str(job["action"])))
        folder = Path(job["dir"])
        subprocess.run(["git", "-C", str(folder), "fetch", "-q", "--prune", "origin"], check=True)
        if job["action"] == "sync":
            branch = job["branch"]
            subprocess.run(["git", "-C", str(folder), "checkout", "-q", "-B", branch, f"origin/{branch}"], check=True)
        return "done", 0, json.dumps(state_of(folder, 60))


@pytest.fixture
def code(tmp_path):
    """Return the code base with one repository, org/tool, cloned on its main from a remote of main and dev."""
    remote = tmp_path / "remote"
    subprocess.run(["git", "init", "-q", "-b", "main", str(remote)], check=True)
    main = commit(remote, {"fit.py": "def fit():\n    return 1\n"}, "Fit")
    subprocess.run(["git", "-C", str(remote), "checkout", "-q", "-b", "dev"], check=True)
    dev = commit(remote, {"fit.py": "def fit():\n    return 2\n", "dev.txt": "dev\n"}, "Dev")
    subprocess.run(["git", "-C", str(remote), "checkout", "-q", "main"], check=True)
    root = tmp_path / "code"
    subprocess.run(["git", "clone", "-q", str(remote), str(root / "org" / "tool")], check=True)
    pool = Pool(["bob"])
    base = CodeBase(root, Board(tmp_path / "board.db"), pool)  # no codebase-memory-mcp
    graph = {"state": "ready", "commit": main, "branch": "main", "nodes": 2}
    base.repos["org/tool"] = Repo(
        "org/tool", "https://example.org/org/tool", "https://example.org/org/tool.git", "main", "bob", 1.0,
        state="ready", commit=main, graph=graph, branches=["dev", "main"],
    )  # fmt: skip
    yield base, pool, remote, main, dev


def test_any_branch_is_read_and_searched_straight_from_git_each_answer_with_its_commit(code):
    base, pool, _, main, dev = code
    assert base.read("org/tool", "fit.py") == f"org/tool, main at {main[:8]}, fit.py:\ndef fit():\n    return 1\n"
    assert (
        base.read("org/tool", "fit.py", branch="dev")
        == f"org/tool, dev at {dev[:8]}, fit.py:\ndef fit():\n    return 2\n"
    )
    assert base.read("org/tool", "", branch="dev") == f"org/tool, dev at {dev[:8]}, its root:\ndev.txt\nfit.py"
    assert base.read("org/tool", "fit.py", 15, branch="dev").endswith(":\nreturn 2\n")  # a page, as of the checkout
    assert (
        base.grep("org/tool", "return [0-9]")
        == f"org/tool, main at {main[:8]}, 1 matching line:\nfit.py:2:    return 1"
    )
    assert base.grep("org/tool", "return", branch="dev").endswith(":\nfit.py:2:    return 2")
    assert base.grep("org/tool", "nothing here") == f"org/tool, main at {main[:8]}: no line matches nothing here."
    for path in ("../x", ".git/config"):
        with pytest.raises(CodeError, match="is no file"):
            base.read("org/tool", path, branch="dev")
    listed = base.branches("org/tool")
    assert listed.startswith(f"org/tool: its checkout is main at {main[:8]}\n{index_line(base.repos['org/tool'])}\n")
    *_, newest, oldest = listed.splitlines()
    assert newest.startswith(f"dev {dev[:8]} ") and newest.endswith(": Dev")  # the latest first
    assert oldest.startswith(f"main {main[:8]} ") and oldest.endswith(": Fit")
    assert pool.jobs == []  # nothing fetched: the clone has them all


def test_a_branch_the_clone_lacks_is_fetched_first_and_one_the_remote_lacks_is_said(code):
    base, pool, remote, main, _ = code
    subprocess.run(["git", "-C", str(remote), "checkout", "-q", "-b", "hot"], check=True)
    hot = commit(remote, {"hot.py": "x = 1\n"}, "Hot")  # pushed since the clone's last fetch
    assert base.read("org/tool", "hot.py", branch="hot") == f"org/tool, hot at {hot[:8]}, hot.py:\nx = 1\n"
    assert pool.jobs == [("bob", "fetch")]  # by the runner of who added it, its checkout as it was
    assert base.repos["org/tool"].commit == main and "hot" in base.repos["org/tool"].branches
    with pytest.raises(CodeError, match=r"has no branch nope on its remote\. Its branches: dev, hot, main"):
        base.grep("org/tool", "x", branch="nope")


def test_the_index_says_its_branch_and_commit_and_where_the_branch_is_now(code):
    base, _, _, main, _ = code
    repo = base.repos["org/tool"]
    assert index_line(repo) == f"The index of org/tool, which the graph tools read, is of main at {main[:8]}."
    repo.commit = "b" * 40  # the checkout moved since: its index is made again
    assert index_line(repo) == (
        f"The index of org/tool, which the graph tools read, is of main at {main[:8]}; main is at bbbbbbbb now, and "
        "the index is made again."
    )
    repo.graph = {"state": "failed", "error": "no codebase-memory-mcp"}
    assert index_line(repo) == "org/tool has no index for the graph tools yet: no codebase-memory-mcp."


def test_a_repository_goes_to_its_branchs_latest_commit_and_is_indexed_again_only_once_it_changed(code, monkeypatch):
    base, pool, remote, main, _ = code
    queued: list[str] = []
    monkeypatch.setattr(base._queue, "put", queued.append)
    base._refresh("org/tool")  # nothing new on its remote
    assert pool.jobs == [("bob", "sync")] and queued == [] and base.repos["org/tool"].commit == main
    newer = commit(remote, {"fit.py": "def fit():\n    return 3\n"}, "Newer")
    base._refresh("org/tool")
    assert base.repos["org/tool"].commit == newer and queued == ["org/tool"]  # its index made again
    said = [event["reason"] for event in base.board.events(limit=10)]
    assert said == [f"The swarm brought org/tool to the latest main, {newer[:8]}"]


def test_the_runner_that_fetches_a_repository_is_one_whose_key_reaches_its_remote(code):
    base, pool, _, _, _ = code
    repo = base.repos["org/tool"]
    assert base._runner_for(repo) == "bob"  # who added it
    pool.users = ["carol", "dave"]
    assert base._runner_for(repo) == "carol"  # anyone's, for a remote over https
    repo.updated_by = "dave"
    assert base._runner_for(repo) == "dave"  # who updated it last, before anyone
    repo.remote, repo.updated_by = "ssh://git@gitlab.cern.ch:7999/org/tool.git", ""
    assert base._runner_for(repo) == ""  # nobody whose ssh key reaches it runs now
