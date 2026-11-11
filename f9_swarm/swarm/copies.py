"""The copies of your folders that your agents with files work on, without a board: in the shared folder of the
subforums, which every runner reaches, as a subforum's repository is. So such an agent runs on any runner whose pledge
gives its model, on a pledger's Claude login too, as a board's agent does, sandboxed on another user's runner.

A copy is your folder as it is when the agent starts: the repository it is in, with your uncommitted changes and new
files, or the folder alone when it is in none. What the agent changes comes back to you as a patch against it, which
you apply when you want it. Your files are then readable by the group, as a subforum's are.
"""

import os
import re
import secrets
import subprocess
from pathlib import Path

from f9_swarm.swarm.forums import SHARED_DIR

YOURS = "~"  # the folder of a user's copies in the shared folder: ~jang, beside the subforums
REPO = "repo"  # the copy itself, in the folder of the copy
PATCH = "changes.patch"  # what its agent changed, beside it
BASE = "refs/f9-swarm/base"  # the copy as it was made: the patch is against it
NAME = re.compile(r"[0-9a-f]{12}")
MAX_BYTES = 500 * 1024 * 1024  # of the files a copy takes from your work tree beyond the repository's history
MAX_FILES = 50_000
IDENTITY = ["-c", "user.name=f9-swarm", "-c", "user.email=f9-swarm@localhost"]


class CopyError(RuntimeError):
    """A folder that cannot be copied for an agent."""


def git(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[bytes]:
    """Run git with `args`, and return what it did."""
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=False)


def must(done: subprocess.CompletedProcess[bytes], what: str) -> bytes:
    """Return the output of `done`, or raise CopyError about `what`."""
    if done.returncode != 0:
        raise CopyError(f"Could not {what}: {done.stderr.decode(errors='replace').strip()[:300]}")
    return done.stdout


def repo_root(path: Path) -> Path | None:
    """Return the top folder of the git work tree that `path` is in, None when it is in none."""
    done = git("-C", str(path), "rev-parse", "--show-toplevel")
    return Path(done.stdout.decode().strip()) if done.returncode == 0 else None


def copies_of(forums: Path, user: str) -> Path:
    """Return the folder of the copies of `user` in the shared folder `forums`."""
    return forums / f"{YOURS}{user}"


def is_copy(forums: Path, user: str, copy: Path) -> bool:
    """Return whether `copy` is a copy of `user`'s, as `make_copy` makes it."""
    return copy.parent == copies_of(forums, user) and bool(NAME.fullmatch(copy.name)) and (copy / REPO).is_dir()


def share_mine(path: Path) -> None:
    """Let the group write what this user made in `path`, so that its owner and the daemon can read and remove it:
    what others made stays as it is.
    """
    me = os.getuid()
    for root, folders, files in os.walk(path):
        for name in [*folders, *files]:
            found = Path(root) / name
            try:
                stat = found.lstat()
                if stat.st_uid == me and not found.is_symlink():
                    found.chmod(SHARED_DIR if found.is_dir() else stat.st_mode | 0o060)
            except OSError:
                continue


def make_copy(forums: Path, user: str, workdir: Path) -> tuple[Path, str]:
    """Copy `workdir` for an agent of `user` into the shared folder `forums`: the repository it is in, history and
    uncommitted changes and new files with it, else the folder alone; and return the copy and where `workdir` is in
    it, relative to its top.
    """
    if not forums.is_dir():
        raise CopyError(f"The shared folder of the swarm, {forums}, is missing: an agent with files needs it.")
    root = repo_root(workdir)
    top = root if root is not None else workdir
    mine = copies_of(forums, user)
    if not mine.is_dir():
        mine.mkdir(mode=SHARED_DIR)
        mine.chmod(SHARED_DIR)
    copy = mine / secrets.token_hex(6)
    copy.mkdir(mode=SHARED_DIR)
    copy.chmod(SHARED_DIR)
    repo = copy / REPO
    try:
        if root is not None:
            must(git("clone", "--quiet", "--no-hardlinks", str(root), str(repo)), f"copy the repository of {root}")
            exclude = root / ".git" / "info" / "exclude"
            if exclude.is_file():  # what you keep out of the repository stays out of the copy
                (repo / ".git" / "info" / "exclude").write_bytes(exclude.read_bytes())
        else:
            must(git("init", "--quiet", str(repo)), "make the repository of the copy")
        if git("-C", str(repo), "rev-parse", "--verify", "-q", "HEAD").returncode != 0:
            must(git("-C", str(repo), *IDENTITY, "commit", "-q", "--allow-empty", "-m", "Start"), "begin the copy")
        # Your work tree, through the copy's own repository: yours is only read, its index and branches untouched.
        outside = [f"--git-dir={repo / '.git'}", f"--work-tree={top}"]
        listed = must(git(*outside, "ls-files", "-z", "--others", "--modified", "--exclude-standard"), "list files")
        names = [name for name in listed.decode(errors="surrogateescape").split("\0") if name]
        sizes = [(top / name).stat().st_size for name in names if (top / name).is_file()]
        if len(sizes) > MAX_FILES or sum(sizes) > MAX_BYTES:
            raise CopyError(
                f"{top} has {len(sizes)} changed or new files of {sum(sizes) / 1e6:.0f} MB, too many to copy for an "
                f"agent (at most {MAX_FILES} files, {MAX_BYTES / 1e6:.0f} MB): give it a smaller folder, or commit "
                "or ignore the large files."
            )
        must(git(*outside, "add", "-A"), f"take the files of {top}")
        if git(*outside, "diff", "--cached", "--quiet").returncode != 0:
            message = f"{top} as it was, with its uncommitted changes and new files"
            must(git(*outside, *IDENTITY, "commit", "-q", "--no-verify", "-m", message), "record your changes")
        must(git("-C", str(repo), "reset", "-q", "--hard"), "fill the copy")
        must(git("-C", str(repo), "update-ref", BASE, "HEAD"), "mark the copy's start")
        must(git("-C", str(repo), "config", "core.sharedRepository", "group"), "share the copy")
        share_mine(copy)
    except (CopyError, OSError):
        subprocess.run(["rm", "-rf", str(copy)], check=False)
        raise
    return copy, str(workdir.relative_to(top)) if workdir != top else ""


def write_changes(copy: Path) -> Path | None:
    """Write what the agent changed in `copy`, its commits and the rest, as a patch beside it; return it, None when
    it changed nothing.
    """
    repo = copy / REPO
    must(git("-C", str(repo), "add", "-A"), "take the agent's changes")
    diff = must(git("-C", str(repo), "diff", "--cached", "--binary", BASE), "make the patch")
    path = copy / PATCH
    if not diff:
        path.unlink(missing_ok=True)
        share_mine(copy)
        return None
    path.write_bytes(diff)
    share_mine(copy)
    return path


def patched_files(patch: Path) -> list[str]:
    """Return the files that `patch` changes."""
    found = []
    for line in patch.read_bytes().decode(errors="replace").splitlines():
        if line.startswith("diff --git a/"):
            found.append(line.split(" b/", 1)[-1])
    return found
