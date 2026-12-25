"""The copies of a repository that the agents of a review work on, made on a runner with git and its user's ssh key.

A review has a copy for each of its agents, `<user>/<id>/repo` in F9 AI's shared folder of copies, as the agents that
users hire have: made from the code base's clone, whose objects it borrows, on a branch of its own at the merge
request's last commit. An agent may change it, build in it and make environments in its folder WORK, which git
ignores there. The review deletes its copies when it ends; the code base's clone is never touched, and nothing here
can push.
"""

import json
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from f9_ai.swarm.codebase import (
    FOLDER,
    GIT_SECONDS,
    NO_PUSH,
    OUTPUT_CHARS,
    CodeError,
    branch_of,
    git,
    remote_of,
    submodules_of,
)  # fmt: skip
from f9_ai.swarm.copies import BASE, NAME, REPO, copies_of
from f9_ai.swarm.forums import SHARED_DIR

ACTION = "review"  # of a job of the code base: make the copies of a review
COPYING = 8  # copies made at once: the shared folder takes several as fast as one
WORK = ".review"  # in a copy, ignored by git: an agent's scripts, environments and builds
BEFORE = "review-base"  # the branch of a copy at the commit the merge request starts from
DIFF_CHARS = 60_000  # of the diff that the agents get with their task: the rest they read with git
STAT_FILES = 300  # changed files listed with the task
# Files whose changes nobody reviews line by line: generated, or a lock of versions. Their diff is not in the task.
QUIET = (
    "*.lock", "*lock.json", "*lock.yaml", "go.sum", "*.min.js", "*.min.css", "*.bundle.js", "*_pb2.py", "*.pb.go",
    "*.svg", "*.ipynb", "*.root", "*.pdf", "*.png",
)  # fmt: skip


def make_review(job: dict[str, Any], code_dir: str, shared: str) -> list[Any]:
    """Make the copies of a review as `job` asks, on a runner: of a folder of the code base in `code_dir`, into the
    folder of copies `shared`; return its result as the daemon takes it: done and what the merge request changes, as
    JSON, or fail and why.
    """
    made: list[Path] = []
    try:
        source = Path(str(job["dir"]))
        root = Path(code_dir) if code_dir else None
        if root is None or not source.is_relative_to(root) or not FOLDER.match(source.relative_to(root).as_posix()):
            raise CodeError(f"{source} is not a folder of the code base here ({code_dir or 'none'}).")
        remote = str(job["remote"])
        user, names = str(job["user"]), [str(name) for name in job["copies"]]
        if not shared or not names or not all(NAME.fullmatch(name) for name in names) or "/" in user:
            raise CodeError("The copies of a review go to the shared folder of copies, daemon.subagents.")
        mine = copies_of(Path(shared), user)
        if not mine.is_dir():
            mine.mkdir(mode=SHARED_DIR, parents=True, exist_ok=True)
            mine.chmod(SHARED_DIR)
        for name in names:
            made.append(mine / name)
            (mine / name).mkdir(mode=SHARED_DIR)
            (mine / name).chmod(SHARED_DIR)
        first = made[0] / REPO
        skip = [str(name) for name in job.get("skip") or []]
        found = checkout(source, first, remote, job)
        found["submodules"] = add_submodules(first, skip) if job.get("submodules") else []
        with ThreadPoolExecutor(COPYING) as pool:
            list(pool.map(lambda copy: copy_of(first, copy / REPO), made[1:]))
        return ["done", 0, json.dumps(found)]
    except (CodeError, ValueError, KeyError, OSError, subprocess.SubprocessError) as e:
        for copy in made:
            shutil.rmtree(copy, ignore_errors=True)
        return ["fail", None, str(e)[-OUTPUT_CHARS:]]


def copy_of(first: Path, folder: Path) -> None:
    """Copy the finished copy `first` to `folder`, for another agent."""
    subprocess.run(["cp", "-a", str(first), str(folder)], check=True, capture_output=True, timeout=GIT_SECONDS)


def sha_of(text: Any) -> str:
    """Return `text` as a commit's id, ValueError for anything else, such as an option of git."""
    found = str(text)
    if len(found) != 40 or not all(letter in "0123456789abcdef" for letter in found):
        raise ValueError(f"{found or 'Nothing'} is no commit.")
    return found


def checkout(source: Path, folder: Path, remote: str, job: dict[str, Any]) -> dict[str, Any]:
    """Make the copy `folder` of the code base's clone `source` at the merge request of `job`: its last commit on a
    branch of its own, and BEFORE at the commit it starts from. Return what it changes: the files, and the diff as
    far as DIFF_CHARS goes.
    """
    head, base = sha_of(job["head"]), sha_of(job["base"])
    # From this machine's folder, which GUARDS refuses elsewhere: a path of ours, checked above. The clone of the code
    # base is another user's perhaps, and its objects stay where they are.
    trusted = ["-c", "protocol.file.allow=always", "-c", "safe.directory=*"]
    shared = ["--shared", "--no-checkout", "--config", "core.sharedRepository=group"]
    git(folder, [*trusted, "clone", *shared, "--", str(source), str(folder)], GIT_SECONDS, cwd=folder.parent)
    git(folder, ["remote", "set-url", "origin", remote], GIT_SECONDS)
    git(folder, ["remote", "set-url", "--push", "origin", NO_PUSH], GIT_SECONDS)
    for commit in (head, base):  # GitLab gives a commit of a merge request, even once its branch is gone
        if not has(folder, commit):
            git(folder, ["fetch", "--no-tags", "origin", commit], GIT_SECONDS)
    try:  # the target branch as it is now: an old merge request's may be gone
        target = branch_of(str(job["target"]))
        git(folder, ["fetch", "--no-tags", "origin", f"+refs/heads/{target}:refs/remotes/origin/{target}"], GIT_SECONDS)
    except (CodeError, ValueError):
        pass
    git(folder, ["checkout", "--force", "-B", f"review/{int(job['iid'])}", head, "--"], GIT_SECONDS)
    git(folder, ["branch", "--force", BEFORE, base], GIT_SECONDS)
    git(folder, ["update-ref", BASE, head], GIT_SECONDS)  # what an agent changed itself is against this
    with (folder / ".git" / "info" / "exclude").open("a") as file:
        file.write(f"/{WORK}/\n")
    (folder / WORK).mkdir(mode=SHARED_DIR, exist_ok=True)
    stat = git(folder, ["diff", "--no-color", "--stat=160", f"--stat-count={STAT_FILES}", BEFORE, "HEAD"], GIT_SECONDS)
    diff, omitted = diff_of(folder)
    return {"stat": stat.rstrip(), "diff": diff, "omitted": omitted}


def has(folder: Path, commit: str) -> bool:
    """Return whether repository `folder` has `commit`, whole."""
    try:
        git(folder, ["cat-file", "-e", f"{commit}^{{commit}}"], GIT_SECONDS)
    except CodeError:
        return False
    return True


def diff_of(folder: Path) -> tuple[str, list[str]]:
    """Return the diff of the merge request in copy `folder`, file by file as far as DIFF_CHARS goes, and the changed
    files it leaves out: too large, or QUIET.
    """
    names = [
        name for name in git(folder, ["diff", "-z", "--name-only", BEFORE, "HEAD"], GIT_SECONDS).split("\0") if name
    ]
    quiet = [f":(exclude,glob)**/{pattern}" for pattern in QUIET]
    shown = git(folder, ["diff", "-z", "--name-only", BEFORE, "HEAD", "--", ".", *quiet], GIT_SECONDS).split("\0")
    parts, omitted, used = [], [], 0
    for name in names:
        diff = ""
        if name in shown and used < DIFF_CHARS:
            diff = git(folder, ["diff", "--no-color", BEFORE, "HEAD", "--", f":(literal){name}"], GIT_SECONDS)
        if not diff or used + len(diff) > DIFF_CHARS:
            omitted.append(name)
            continue
        parts.append(diff.rstrip())
        used += len(diff)
    return "\n".join(parts), omitted[:STAT_FILES]


def add_submodules(folder: Path, skip: list[str]) -> list[str]:
    """Check out the submodules of copy `folder`, their last commit alone, but the repositories named in `skip`, such
    as atlas/athena, which are too large; return a line on each that is not there.
    """
    missing = []
    for found in submodules_of(folder, GIT_SECONDS):
        path = found["path"]
        try:
            name = remote_of(found["url"])[1]
        except ValueError:
            missing.append(f"{path}: {found['url']} is not cloned")
            continue
        if name in skip:
            missing.append(f"{path}: {name} is left out, as it is large")
            continue
        try:
            git(folder, ["submodule", "update", "--init", "--depth", "1", "--", path], GIT_SECONDS)
        except CodeError as e:
            missing.append(f"{path}: {name} could not be cloned ({str(e).splitlines()[-1][:200]})")
    return missing
