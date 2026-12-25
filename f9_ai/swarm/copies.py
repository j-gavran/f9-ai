"""The copies of your folders that your agents with files work on, without a board: in F9 AI's shared folder of
copies, `daemon.subagents`, a copy a folder `<user>/<id>/repo`, which every runner reaches, as it reaches a subforum's
repository beside it. So such an agent runs on any runner whose pledge
gives its model, on a pledger's Claude login too, as a board's agent does, sandboxed on another user's runner.

A copy is your folder as it is when the agent starts, as one git repository at its top: the folder you opened, or the
root of the repository it is in, with its history then. It holds your uncommitted changes and new files, and the
files of the repositories nested in it, as plain files of its own, each without what its repository ignores. What the
agent changes, anywhere in it, comes back as one patch against it, which `git apply` applies at the top, into the
nested repositories too: once the agent is done, it goes into your folder, on the machine the copy was made on, see
`give_back`. Your files are then readable by the group, as a subforum's are.
"""

import contextlib
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import time
from pathlib import Path

from f9_ai.swarm.forums import SHARED_DIR

REPO = "repo"  # the copy itself, in the folder of the copy
PATCH = "changes.patch"  # what its agent changed, beside it
ORIGIN = "origin.json"  # where the copy came from: the machine and the folder its changes go back into
GIVEN = "given.json"  # what became of its changes there: applied, or why not
TRANSCRIPT = "transcript.json"  # the run of an agent of a review, which its lead may have go on after its report
BASE = "refs/f9-ai/base"  # the copy as it was made: the patch is against it
NAME = re.compile(r"[0-9a-f]{12}")
MAX_BYTES = 500 * 1024 * 1024  # of the files a copy takes from your folder beyond its repository's history
MAX_FILES = 50_000
IDENTITY = ["-c", "user.name=f9-ai", "-c", "user.email=f9-ai@localhost"]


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


def copies_of(shared: Path, user: str) -> Path:
    """Return the folder of the copies of `user` in the shared folder of copies `shared`."""
    return shared / user


def is_copy(shared: Path, user: str, copy: Path) -> bool:
    """Return whether `copy` is a copy of `user`'s, as `make_copy` makes it."""
    return copy.parent == copies_of(shared, user) and bool(NAME.fullmatch(copy.name)) and (copy / REPO).is_dir()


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


def discard(folder: Path) -> bool:
    """Delete `folder` with all it holds, what its owner made read-only too, and return whether it is gone."""
    shutil.rmtree(folder, ignore_errors=True)
    if folder.exists():  # a folder that nothing can be deleted from, such as a cache of packages
        for root, folders, _ in os.walk(folder):
            for path in [Path(root), *(Path(root) / name for name in folders)]:
                with contextlib.suppress(OSError):  # another user's
                    if not path.is_symlink():
                        path.chmod(SHARED_DIR)
        shutil.rmtree(folder, ignore_errors=True)
    return not folder.exists()


def end_work(folder: Path) -> None:
    """Kill what this user still runs in `folder`, such as a job that an agent left in the background."""
    folder = folder.resolve()  # as the system names where a process works
    for process in Path("/proc").iterdir():
        if not process.name.isdigit():
            continue
        try:
            if (process / "cwd").readlink().is_relative_to(folder):
                os.kill(int(process.name), signal.SIGKILL)
        except OSError:  # it ended meanwhile, or is another user's
            continue


def listed(folder: Path, *args: str, git_dir: Path | None = None) -> list[str]:
    """Return the paths of `git ls-files` with `args` in `folder`, from its top: of its own repository, or of the
    repository `git_dir` with `folder` as its work tree.
    """
    where = [f"--git-dir={git_dir}", f"--work-tree={folder}"] if git_dir is not None else []
    found = must(git(*where, "ls-files", "-z", *args, cwd=folder), f"list the files of {folder}")
    return [name for name in found.decode(errors="surrogateescape").split("\0") if name]


def since_head(top: Path) -> list[str]:
    """Return the paths of the repository at `top` whose files differ from its last commit, staged or not, deleted
    too; all it tracks when it has no commit yet.
    """
    if git("-C", str(top), "rev-parse", "--verify", "-q", "HEAD").returncode != 0:
        return listed(top, "--cached")
    found = must(git("diff", "-z", "--name-only", "--no-renames", "HEAD", cwd=top), f"compare {top} with its commit")
    return [name for name in found.decode(errors="surrogateescape").split("\0") if name]


def opened(folder: Path, name: str, prefix: str) -> list[str]:
    """Return the file `name` of `folder` as a path from the top with `prefix`; or, for a repository nested there, all
    of its files, as its user sees them: tracked and new, without what it ignores, its own nested ones opened too.
    """
    path = folder / name.rstrip("/")
    if path.is_symlink() or path.is_file():
        return [f"{prefix}{name}"]
    if not path.is_dir() or not (path / ".git").exists():
        return []  # tracked and deleted, or a submodule that is not checked out
    inner = f"{prefix}{name.rstrip('/')}/"
    found = []
    for each in listed(path, "--cached", "--others", "--exclude-standard"):
        found += opened(path, each, inner)
    return found


def make_copy(shared: Path, user: str, workdir: Path) -> tuple[Path, str]:
    """Copy `workdir` for an agent of `user` into the shared folder of copies `shared`, as one repository at its top:
    the repository it is in, history and uncommitted changes and new files with it, else the folder alone; the files
    of the repositories nested in it as plain files of the copy. Return the copy, and where `workdir` is in it.
    """
    if not shared.parent.is_dir():
        raise CopyError(f"The folder of {shared}, the swarm's copies for agents with files, is missing.")
    root = repo_root(workdir)
    top = root if root is not None else workdir
    home = Path.home().resolve()
    if top.resolve() == home or home.is_relative_to(top.resolve()):  # in every mode: an agent's, a run's, a chat's
        where = str(top) if top == workdir else f"{workdir} is in the repository at {top}, which"
        raise CopyError(
            f"{where} holds your home folder: an agent with files works on a copy of its folder, which would be too "
            "large, and readable by the group. Give it the folder of the project instead."
        )
    mine = copies_of(shared, user)
    for folder in (shared, mine):
        if not folder.is_dir():
            folder.mkdir(mode=SHARED_DIR, exist_ok=True)
            with contextlib.suppress(OSError):  # another user's, made a moment ago
                folder.chmod(SHARED_DIR)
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
        if root is not None:
            # Beyond its history: what differs from your last commit, staged or not, what you made, and the nested
            # repositories, tracked as such or not.
            changed = since_head(top)
            names = [*changed, *listed(top, "--others", "--exclude-standard")]
            links = [line.split("\t", 1)[1] for line in listed(top, "-s") if line.startswith("160000 ")]
            gone = [name for name in changed if not (top / name).is_symlink() and not (top / name).exists()]
        else:
            names = listed(top, "--others", "--exclude-standard", git_dir=repo / ".git")
            links, gone = [], []
        files = sorted({path for name in [*names, *links] for path in opened(top, name, "")})
        sizes = [(top / name).lstat().st_size for name in files]
        if len(files) > MAX_FILES or sum(sizes) > MAX_BYTES:
            raise CopyError(
                f"{top} has {len(files)} files to copy of {sum(sizes) / 1e6:.0f} MB, beyond its repository's history: "
                f"too many to copy for an agent (at most {MAX_FILES} files, {MAX_BYTES / 1e6:.0f} MB). Give it a "
                "smaller folder, or keep the large files out with a .gitignore in the folder."
            )
        for name in gone:
            target = repo / name
            if target.is_symlink() or target.is_file():
                target.unlink()
        for name in files:
            target = repo / name
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target)
            elif target.is_symlink() or target.exists():
                target.unlink()
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(top / name, target, follow_symlinks=False)
        if links:  # the nested repositories it tracks: their files are the copy's own now
            must(git("-C", str(repo), "rm", "-r", "-q", "--cached", "--ignore-unmatch", "--", *links), "open them")
        # Everything in the copy, as it was taken: what one repository ignores may be another's, nested in it.
        must(git("-C", str(repo), "add", "-A", "--force"), "take your files")
        if git("-C", str(repo), "diff", "--cached", "--quiet").returncode != 0:
            message = f"{top} as it was, with its uncommitted changes, new files and nested repositories"
            must(git("-C", str(repo), *IDENTITY, "commit", "-q", "--no-verify", "-m", message), "record your files")
        must(git("-C", str(repo), "update-ref", BASE, "HEAD"), "mark the copy's start")
        must(git("-C", str(repo), "config", "core.sharedRepository", "group"), "share the copy")
        (copy / ORIGIN).write_text(json.dumps({"host": socket.gethostname(), "top": str(top)}))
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


def give_back(copy: Path) -> tuple[bool, str] | None:
    """Apply what the agent changed in `copy` to the folder the copy was made from, once, on the machine it was made
    on: your files changed, new ones made and gone ones removed, as changes you commit when you want. Return whether
    they went in, and what became of them, in a line; None when that is not for this machine to do: no changes, or a
    copy of another machine's folder, or of before copies said where they came from. Changes that do not apply as a
    whole, such as to lines you changed since, leave your files as they were.
    """
    patch = copy / PATCH
    try:
        origin = json.loads((copy / ORIGIN).read_text())
    except (OSError, ValueError):
        return None
    if not patch.is_file() or origin.get("host") != socket.gethostname():
        return None
    marker = copy / GIVEN
    try:
        os.close(os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o660))  # once, whoever comes first
    except FileExistsError:
        try:
            kept = json.loads(marker.read_text())
            return bool(kept["given"]), str(kept["said"])
        except (OSError, ValueError, KeyError):
            return False, "Its changes are being applied."
    top = Path(str(origin["top"]))
    if not top.is_dir():
        given, said = False, f"Its changes did not go back: {top} is gone"
    else:
        done = subprocess.run(
            ["git", "apply", "--whitespace=nowarn", str(patch)], cwd=top, capture_output=True, text=True, check=False
        )
        given = done.returncode == 0
        why = done.stderr.strip().splitlines()[0] if done.stderr.strip() else "git apply failed"
        said = (
            f"Its changes are applied in {top}: {', '.join(patched_files(patch))}"
            if given
            else f"Its changes did not apply in {top} ({why}), so your files are as they were"
        )
        taken = subprocess.run(["git", "apply", "--reverse", "--check", str(patch)], cwd=top, capture_output=True)
        if not given and taken.returncode == 0:  # you took them already, such as with git apply
            given, said = True, f"Its changes are in {top} already"
    marker.write_text(json.dumps({"given": given, "said": said, "when": time.time()}))
    return given, said


def patched_files(patch: Path) -> list[str]:
    """Return the files that `patch` changes."""
    found = []
    for line in patch.read_bytes().decode(errors="replace").splitlines():
        if line.startswith("diff --git a/"):
            found.append(line.split(" b/", 1)[-1])
    return found
