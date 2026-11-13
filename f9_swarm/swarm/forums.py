"""Your subforums on the swarm's daemon: their names, their folders, and the one you act in now.

A subforum's folder is in the folder of the subforums, which the daemon and every runner reach at the same path,
as group f9: a copy of your repository (repo), the worktrees of its tasks, its logs and runs, and its crew,
specialists and skills files. The work happens on the copy; your runner brings its branches back to your checkout.
"""

import datetime as dt
import os
import re
import shutil
import subprocess
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING

from f9_swarm.swarm.branches import is_repository, take_submodules
from f9_swarm.swarm.client import HubError

if TYPE_CHECKING:
    from f9_swarm.config import Config

SHARED_DIR = 0o2775  # the group writes too, and what is made inside belongs to the group
SHARED_FILE = 0o664
NAME = re.compile(r"[a-z][a-z0-9-]{1,62}[a-z0-9]")  # the name of a subforum: lower case, digits and -
SLUG_CHARS = 40  # of the words of the goal in the name suggested for a subforum
FILLERS = {"a", "an", "and", "as", "at", "by", "for", "from", "in", "into", "of", "on", "or", "so", "that", "the", "to"}


def suggest_name(goal: str) -> str:
    """Return a name for a subforum of `goal`, as the website suggests it from the title: the first words of the
    goal, cut at a word and without a filler word at the end, starting with a letter.
    """
    words = re.findall(r"[a-z0-9]+", goal.lower())
    slug: list[str] = []
    for word in words:
        if len("-".join([*slug, word])) > SLUG_CHARS:
            break
        slug.append(word)
    while len(slug) > 1 and slug[-1] in FILLERS:
        slug.pop()
    name = "-".join(slug) or (words[0][:SLUG_CHARS] if words else "")
    if not name[:1].isalpha():
        name = f"goal-{name}".strip("-")
    return name if NAME.fullmatch(name) else f"{name}-goal"


def check_name(name: str, taken: Iterable[str]) -> str:
    """Return `name`, the name its owner gives a subforum, if it is one, and no subforum's of `taken`: those the board
    has or had, and the folders of the subforums. Raise ValueError otherwise.
    """
    name = name.strip()
    if not NAME.fullmatch(name):
        raise ValueError(
            f"A subforum's name is 3 to 64 lower case letters, digits and -, starting with a letter and ending with a "
            f"letter or digit, such as loss-nan-hunt; not {name!r}."
        )
    if name in set(taken):
        raise ValueError(f"A subforum is called {name} already, or was: pick another name.")
    return name


def share(path: Path) -> None:
    """Let the group write everything in `path`, and own what is made in its folders."""
    for root, folders, files in os.walk(path):
        os.chmod(root, SHARED_DIR)
        for name in folders:
            os.chmod(os.path.join(root, name), SHARED_DIR)
        for name in files:
            file = os.path.join(root, name)
            if not os.path.islink(file):
                os.chmod(file, os.stat(file).st_mode | 0o060)


def make_folder(directory: Path, workdir: Path | None, files: dict[str, Path]) -> bool:
    """Make the folder of a new subforum in `directory`: a copy of the repository of `workdir`, if it is one, or
    without a `workdir` an empty repository of its own; and the swarm's `files`. Return whether it has a repository.
    """
    if not directory.parent.is_dir():
        raise HubError(f"The folder of the subforums, {directory.parent}, is missing.")
    directory.mkdir(mode=SHARED_DIR)
    directory.chmod(SHARED_DIR)
    for name, file in files.items():
        copy = directory / f"{name}.yaml"
        shutil.copyfile(file, copy)
        copy.chmod(SHARED_FILE)
    repo = directory / "repo"
    commit = ["-c", "user.name=f9-swarm", "-c", "user.email=f9-swarm@localhost", "commit", "--quiet"]
    first = ["git", "-C", str(repo), *commit, "--allow-empty", "-m", f"The repository of subforum {directory.name}"]
    if workdir is None:
        for command in (["git", "init", "--quiet", str(repo)], first):
            done = subprocess.run(command, capture_output=True, text=True, check=False)
            if done.returncode != 0:
                raise HubError(f"Could not make the repository of the subforum: {done.stderr.strip()[:300]}")
    elif not is_repository(workdir):
        return False
    else:
        done = subprocess.run(
            ["git", "clone", "--quiet", "--no-hardlinks", str(workdir), str(repo)],
            capture_output=True,
            text=True,
            check=False,
        )
        if done.returncode != 0:
            raise HubError(f"Could not copy the repository of {workdir}: {done.stderr.strip()[:300]}")
        # A repository without a commit, just made with git init, has nothing for the work to branch from: its
        # copy gets an empty first commit, as the repository of a subforum without a folder has.
        head = subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "-q", "HEAD"], capture_output=True)
        if head.returncode != 0:
            done = subprocess.run(first, capture_output=True, text=True, check=False)
            if done.returncode != 0:
                raise HubError(f"Could not make the first commit of the copy: {done.stderr.strip()[:300]}")
        take_submodules(repo, workdir)  # those of your folder: a clone has none checked out
    subprocess.run(["git", "-C", str(repo), "config", "core.sharedRepository", "group"], check=True)
    share(repo)
    return True


def current_file(config: "Config") -> Path:
    """Return the file that names the subforum you act in now."""
    return config.state_dir / "current-forum"


def current(config: "Config") -> str | None:
    """Return the subforum you act in now, if any: none once its folder is gone, as when its owner deleted it."""
    try:
        name = current_file(config).read_text().strip()
    except OSError:
        return None
    if not name or (config.daemon.forums and not (Path(config.daemon.forums) / name).is_dir()):
        return None
    return name


def set_current(config: "Config", forum: str) -> None:
    """Make `forum` the subforum you act in."""
    current_file(config).parent.mkdir(parents=True, exist_ok=True)
    current_file(config).write_text(f"{forum}\n")


def when(epoch: float) -> str:
    """Return a time of day for a listing."""
    return f"{dt.datetime.fromtimestamp(epoch).astimezone():%Y-%m-%d %H:%M}"
