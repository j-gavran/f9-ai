"""The swarm's git branches: a worktree and branch per task that writes, and the integration branch.

Each task that writes works in a git worktree of its own, on the branch `swarm/<swarm>/t<task>-<agent>`, so that
two agents never edit one file at once. The hub keeps the swarm's integration branch, `swarm/<swarm>/integration`:
it starts at the commit of the user's checkout, and the work of every conclusion the Admin accepts is merged into
it. New tasks start from it, and the agents that only read work in its worktree, so everyone builds on the
accepted work. The user's own checkout and branches are never touched.
"""

import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from f9_ai.log import logger
from f9_ai.swarm.board import task_ref

# Caches are left out of commits, also in a repository whose .gitignore does not exclude them.
CACHES = [":(exclude,glob)**/__pycache__/**", ":(exclude,glob)**/*.pyc", ":(exclude,glob)**/.pytest_cache/**"]
# The files that Claude Code's sandbox guards, which it makes empty in a session's working directory, to mount over,
# when they are missing: an agent's commit leaves them out while they are untracked and empty, as they are no work.
GUARDED = frozenset({
    ".env", ".env.local", ".env.development", ".env.development.local", ".env.test", ".env.test.local",
    ".env.production", ".env.production.local", "bunfig.toml", "package.json", "package-lock.json", "yarn.lock",
    "pnpm-lock.yaml", ".npmrc", ".yarnrc", ".yarnrc.yml", ".gitmodules",
})  # fmt: skip
# The swarm's own commits and merges skip the hooks of the repository, such as a pre-commit that needs a tool the
# agents' environment lacks: the hub's check is what holds the work to the rules.
NO_HOOKS = ("--no-verify",)
GIT_SECONDS = 600.0  # a git command that runs longer is stopped: one stuck on a file system would hold its caller
SLOW_GIT = 10.0  # seconds after which the log names a git command: on ceph, one took minutes in a busy swarm


def git(path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run git in `path` and return the result, whatever its exit code: one that ran GIT_SECONDS is stopped, and
    failed.
    """
    command = ["git", "-C", str(path), *args]
    start = time.monotonic()
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=GIT_SECONDS)
    except subprocess.TimeoutExpired:
        said = f"git {args[0] if args else ''} in {path} ran {GIT_SECONDS:.0f} s and was stopped"
        logger.warning(said)
        return subprocess.CompletedProcess(command, 1, "", said)
    took = time.monotonic() - start
    if took > SLOW_GIT:
        logger.warning(f"git {' '.join(args)[:120]} in {path} took {took:.0f} s")
    return done


def as_author(name: str) -> list[str]:
    """Return the git options that make `name` the author of a commit."""
    return ["-c", f"user.name={name}", "-c", f"user.email={name}@f9-ai"]


def is_repository(path: Path) -> bool:
    """Return whether `path` is in a git work tree."""
    found = git(path, "rev-parse", "--is-inside-work-tree")
    return found.returncode == 0 and found.stdout.strip() == "true"


FILE_TRANSPORT = ("-c", "protocol.file.allow=always")  # submodules from the copies on disk, which git refuses unasked


def top_of_repository(path: Path) -> bool:
    """Return whether `path` is the top of a git work tree of its own: not a folder in another, such as a submodule
    that is not checked out.
    """
    found = git(path, "rev-parse", "--show-toplevel")
    return path.is_dir() and found.returncode == 0 and Path(found.stdout.strip()).resolve() == path.resolve()


def take_submodules(repo: Path, source: Path) -> str:
    """Check out the submodules of `repo`, a copy of the repository at `source`, recursively: each from its checkout
    in `source` when it has one, without the network. The worktrees of the copy then take theirs from the copy's own,
    which every runner reads, as `source` is its user's alone. Return what went wrong, "" when nothing did or it has
    no submodules.
    """
    if not (repo / ".gitmodules").is_file():
        return ""
    found = git(repo, "config", "-f", ".gitmodules", "--get-regexp", r"^submodule\..*\.path$")
    names = []
    for line in found.stdout.splitlines():
        key, _, where = line.partition(" ")
        name = key.removeprefix("submodule.").removesuffix(".path")
        names.append(name)
        if top_of_repository(source / where):
            git(repo, "config", f"submodule.{name}.url", str((source / where).resolve()))
    done = git(repo, *FILE_TRANSPORT, "submodule", "update", "--init", "--recursive", "--quiet")
    for name in names:
        module = repo / ".git" / "modules" / name
        if module.is_dir():
            git(repo, "config", f"submodule.{name}.url", str(module))
    if done.returncode != 0:
        said = done.stderr.strip()[:300]
        logger.warning(f"The submodules of {repo} are not all there: {said}")
        return said
    return ""


def submodules(path: Path) -> None:
    """Check out the submodules of the worktree at `path`, recursively, from the copies of the subforum's repository
    (see `take_submodules`): its agents build and run with them. One that cannot come is left out, with a warning.
    """
    if not (path / ".gitmodules").is_file():
        return
    done = git(path, *FILE_TRANSPORT, "submodule", "update", "--init", "--recursive", "--quiet")
    if done.returncode != 0:
        logger.warning(f"The submodules of {path.name} are not all there: {done.stderr.strip()[:300]}")


def has_branch(path: Path, branch: str) -> bool:
    """Return whether the repository of `path` has branch `branch`."""
    return git(path, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").returncode == 0


def integration_branch(directory: Path) -> str:
    """Return the integration branch of the swarm in `directory`."""
    return f"swarm/{directory.name}/integration"


def integration_tree(directory: Path) -> Path:
    """Return where the worktree of the integration branch is, in which the agents that only read work."""
    return directory / "worktrees" / "integration"


def accepted_tree(workdir: str, directory: Path) -> Path | None:
    """Return where the accepted work of the swarm in `directory` is to read: the worktree of its integration
    branch, or without one the folder it works on, `workdir`; None when that is not a folder here.
    """
    tree = integration_tree(directory)
    if tree.is_dir():
        return tree.resolve()
    return Path(workdir).resolve() if workdir and Path(workdir).is_dir() else None


def base_of(workdir: Path, directory: Path) -> str:
    """Return what new work starts from: the integration branch, or without one, the commit of the checkout."""
    branch = integration_branch(directory)
    if has_branch(workdir, branch):
        return branch
    return git(workdir, "rev-parse", "HEAD").stdout.strip()


def start_integration(workdir: Path, directory: Path) -> str | None:
    """Make sure that the integration branch and its worktree exist, and return the branch; None outside git.

    A new branch starts at the commit of the checkout at `workdir`; a resumed swarm goes on with its branch.
    """
    if not is_repository(workdir):
        return None
    branch = integration_branch(directory)
    path = integration_tree(directory)
    if path.is_dir():
        return branch
    path.parent.mkdir(parents=True, exist_ok=True)
    git(workdir, "worktree", "prune")  # a worktree removed at the last stop
    if has_branch(workdir, branch):
        added = git(workdir, "worktree", "add", "-q", str(path), branch)
    else:
        added = git(workdir, "worktree", "add", "-q", "-b", branch, str(path), "HEAD")
    if added.returncode != 0:
        raise RuntimeError(f"Cannot check out the integration branch {branch}: {added.stderr.strip()[:300]}")
    submodules(path)
    return branch


CONFLICT = "conflict"  # what `merge` says of work that conflicts with the branch it merges into


def merge(path: Path, branch: str, message: str, author: str = "f9-ai") -> str | None:
    """Merge `branch` into the branch checked out at `path`, and return None; else undo the merge and return why
    not: CONFLICT when the work of both sides conflicts, or what git said, such as of changes in the worktree that
    the merge would overwrite.
    """
    done = git(path, *as_author(author), "merge", *NO_HOOKS, "--no-ff", "--no-edit", "-m", message, branch)
    if done.returncode == 0:
        return None
    conflicted = git(path, "diff", "--name-only", "--diff-filter=U").stdout.split()
    git(path, "merge", "--abort")
    said = (done.stdout + done.stderr).strip()[:300]
    logger.info(f"Merging {branch} in {path.name} failed: {said}")
    return CONFLICT if conflicted else said or "git merge failed"


def tidy(path: Path, keep: Path) -> tuple[list[str], Path | None]:
    """Put the worktree at `path` back to its commit when something changed it, such as a script an agent ran there,
    which would stop every merge into it: what changed, untracked files too, is kept as a patch in folder `keep`.
    Return the files that changed, and the patch; none and None when nothing did. The empty files that Claude Code's
    sandbox makes, of the names of GUARDED, are no change: they go, without a patch.
    """
    status = git(path, "status", "--porcelain", "--untracked-files=all")
    if status.returncode != 0:
        return [], None
    changed = []
    sandbox = []
    for line in status.stdout.splitlines():
        if not line.strip():
            continue
        file = path / line[3:]
        guarded = line.startswith("?? ") and file.name in GUARDED and file.is_file() and not file.is_symlink()
        if guarded and file.stat().st_size == 0:
            sandbox.append(file)
        else:
            changed.append(line[3:])
    if not changed:
        for file in sandbox:  # a merge that brings a file of that name would stop at it
            file.unlink(missing_ok=True)
        return [], None
    git(path, "add", "-A")
    patch = git(path, "diff", "--cached", "--binary", "HEAD").stdout
    keep.mkdir(parents=True, exist_ok=True)
    saved = keep / f"{path.name}-{time.strftime('%Y%m%d-%H%M%S')}-{time.time_ns() % 1000000}.patch"
    saved.write_text(patch)
    git(path, "reset", "-q", "--hard", "HEAD")
    return changed, saved


def merged(path: Path, branch: str, into: str = "HEAD") -> bool:
    """Return whether all the work of `branch` is in `into` already."""
    return git(path, "merge-base", "--is-ancestor", branch, into).returncode == 0


def tree_of(directory: Path, task: dict[str, Any]) -> Path:
    """Return where the worktree of `task` is: its own, or for a fix, that of the work it fixes."""
    tree = task["parent"] if task["kind"] == "revise" and task["parent"] else task["id"]
    return directory / "worktrees" / f"t{tree}"


def worktree(workdir: Path, directory: Path, task: dict[str, Any], agent: str) -> tuple[Path, str] | None:
    """Return a git worktree of `workdir` for `task`, and its branch, or None outside git.

    New work gets a new branch from the integration branch, which the Admin's acceptance merges it into. A retry,
    or a fix of the work done there, goes on with the branch of the work: in its worktree when it is still there,
    or in a new one, since a worktree goes when its task ends.
    """
    if not is_repository(workdir):
        return None
    path = tree_of(directory, task)
    if path.exists():
        top = git(path, "rev-parse", "--show-toplevel")
        if top.returncode == 0 and Path(top.stdout.strip()).resolve() == path.resolve():
            head = git(path, "rev-parse", "--abbrev-ref", "HEAD")
            return path, head.stdout.strip()
        shutil.rmtree(path, ignore_errors=True)  # no worktree any more, such as a directory an agent made in its place
    git(workdir, "worktree", "prune")  # a worktree removed by hand
    known = branch_of(workdir, directory, task)
    if known is not None:
        added = git(workdir, "worktree", "add", "-q", str(path), known)
        if added.returncode != 0:
            raise RuntimeError(
                f"Cannot check out the work of task {task_ref(task['id'])}: {added.stderr.strip()[:300]}"
            )
        submodules(path)
        return path, known
    branch = f"swarm/{directory.name}/t{task['id']}-{agent}"
    start = git(workdir, "rev-parse", base_of(workdir, directory)).stdout.strip()
    added = git(workdir, "worktree", "add", "-q", "-B", branch, str(path), start)
    if added.returncode != 0:
        raise RuntimeError(f"Cannot make the worktree of task {task_ref(task['id'])}: {added.stderr.strip()[:300]}")
    git(workdir, "update-ref", start_ref(directory, path.name), start)  # for its diff, once it is merged
    submodules(path)
    return path, branch


def start_ref(directory: Path, tree: str) -> str:
    """Return the ref of the commit the worktree `tree` of the swarm in `directory` started from."""
    return f"refs/f9-ai/{directory.name}/{tree}"


def branch_of(workdir: Path, directory: Path, task: dict[str, Any]) -> str | None:
    """Return the branch with the work of `task`, or None when it has none.

    It is named after the agent of the first attempt, and a fix works on the branch of the work it fixes.
    """
    pattern = f"refs/heads/swarm/{directory.name}/{tree_of(directory, task).name}-*"
    found = git(workdir, "for-each-ref", "--format=%(refname:short)", pattern).stdout.split()
    return found[0] if found else None


def diff_of(workdir: Path, directory: Path, task: dict[str, Any]) -> str | None:
    """Return what the branch of `task` changed, or None when it has no branch.

    Before its work is merged into the integration branch, the diff is what merging it would add there; after,
    what it changed since it started.
    """
    branch = branch_of(workdir, directory, task)
    if branch is None:
        return None
    base = integration_branch(directory) if has_branch(workdir, integration_branch(directory)) else "HEAD"
    start = start_ref(directory, tree_of(directory, task).name)
    if (
        base != "HEAD"
        and merged(workdir, branch, base)
        and git(workdir, "rev-parse", "--verify", "--quiet", start).returncode == 0
    ):
        return git(workdir, "diff", start, branch).stdout
    return git(workdir, "diff", f"{base}...{branch}").stdout


def checkout(workdir: Path, directory: Path, name: str, branch: str) -> Path:
    """Check `branch` out, detached, into a worktree of its own named `name`, such as a review's look at the work
    of the task it reviews, and return it. What is done there is not kept.
    """
    path = directory / "worktrees" / name
    git(workdir, "worktree", "prune")
    if not path.exists():
        added = git(workdir, "worktree", "add", "-q", "--detach", str(path), branch)
        if added.returncode != 0:
            raise RuntimeError(f"Cannot check out {branch}: {added.stderr.strip()[:300]}")
        submodules(path)
    return path


def drop(workdir: Path, path: Path) -> None:
    """Remove the worktree at `path`, whatever is in it: its task is over, and its work is on its branch."""
    done = git(workdir, "worktree", "remove", "--force", str(path))
    if done.returncode != 0:
        logger.warning(f"The worktree {path.name} stays: {done.stderr.strip()[:200]}")


def remove_worktrees(workdir: Path, directory: Path) -> None:
    """Remove the git worktrees of a swarm from the repository of `workdir`; their branches stay, with what the
    worktrees of tasks still held, committed as unfinished.
    """
    root = directory / "worktrees"
    if not root.is_dir():
        return
    for path in sorted(root.iterdir()):
        if path.name.startswith("t") and git(path, "status", "--porcelain").stdout.strip():
            git(path, "add", "-A", "--", ".", *CACHES, *placeholders(path))
            git(
                path,
                *as_author("f9-ai"),
                "commit",
                *NO_HOOKS,
                "-q",
                "-m",
                f"Task {task_ref(path.name[1:])}: unfinished when the swarm stopped",
            )
        drop(workdir, path)


def placeholders(path: Path) -> list[str]:
    """Return the pathspecs that leave out of a commit the empty files that Claude Code's sandbox made in the worktree
    at `path`: those untracked of the names of GUARDED, with nothing in them.
    """
    found = []
    for name in git(path, "ls-files", "--others", "--exclude-standard", "-z").stdout.split("\0"):
        file = path / name
        if name and file.name in GUARDED and file.is_file() and not file.is_symlink() and file.stat().st_size == 0:
            found.append(f":(exclude,literal){name}")
    return found


def commit(path: Path, task: dict[str, Any], agent: str) -> str | None:
    """Commit what the agent changed in its worktree, and return the commit, or None when it changed nothing."""
    added = git(path, "add", "-A", "--", ".", *CACHES, *placeholders(path))
    if added.returncode != 0:
        raise RuntimeError(f"Cannot stage the changes of task {task_ref(task['id'])}: {added.stderr.strip()[:300]}")
    if git(path, "diff", "--cached", "--quiet").returncode == 0:
        return None
    done = git(
        path, *as_author(agent), "commit", *NO_HOOKS, "-q", "-m", f"Task {task_ref(task['id'])}: {task['title']}"
    )
    if done.returncode != 0:
        raise RuntimeError(f"Cannot commit the changes of task {task_ref(task['id'])}: {done.stderr.strip()[:300]}")
    return git(path, "rev-parse", "--short", "HEAD").stdout.strip()


def ahead(path: Path, base: str) -> str | None:
    """Return the commit of the worktree at `path` when it holds work that `base`, a branch or commit, lacks."""
    if merged(path, "HEAD", base):
        return None
    return git(path, "rev-parse", "--short", "HEAD").stdout.strip()
