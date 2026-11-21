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
        subprocess.run(
            ["git", "-C", str(repo), "update-ref", START, "HEAD"], check=True
        )  # its work goes back from here
    subprocess.run(["git", "-C", str(repo), "config", "core.sharedRepository", "group"], check=True)
    share(repo)
    return True


START = "refs/f9-swarm/start"  # in a subforum's copy: the commit of its owner's it started from
GIVEN = "refs/f9-swarm/given"  # in it: its accepted work that went into its owner's checkout last


def give_back(checkout: Path, repo: Path, forum: str) -> tuple[bool, str]:
    """Apply the accepted work of subforum `forum`, on the integration branch of its copy `repo`, to the checkout it
    came from, `checkout`: what the branch has that the checkout did not get yet, as changes to its files, which its
    owner commits when they want. Return whether it went in, and what became of it, in a line. Work that does not
    apply as a whole, such as to lines its owner changed since, leaves their files as they were.
    """
    branch = f"refs/heads/swarm/{forum}/integration"

    def commit(name: str) -> str:
        found = subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "-q", name], capture_output=True)
        return found.stdout.decode().strip() if found.returncode == 0 else ""

    head = commit(branch)
    base = commit(GIVEN) or commit(START)
    if not base and head:  # a copy of before it kept where it started: where its branch left the copy's own
        found = subprocess.run(["git", "-C", str(repo), "merge-base", "HEAD", head], capture_output=True)
        base = found.stdout.decode().strip()
    if not head or not base:
        return False, f"Its accepted work did not go back: its copy {repo} has no integration branch"
    diff = subprocess.run(["git", "-C", str(repo), "diff", "--binary", base, head], capture_output=True)
    if diff.returncode != 0:
        return False, f"Its accepted work did not go back: {diff.stderr.decode(errors='replace').strip()[:300]}"
    if not diff.stdout:
        return True, "It has no accepted work your folder did not get yet"
    if not (checkout / ".git").exists():
        return False, f"Its accepted work did not go back: {checkout} is no checkout any more"
    patch = repo.parent / "given.patch"
    patch.write_bytes(diff.stdout)
    done = subprocess.run(
        ["git", "apply", "--whitespace=nowarn", str(patch)], cwd=checkout, capture_output=True, text=True, check=False
    )
    if done.returncode != 0:
        taken = subprocess.run(["git", "apply", "--reverse", "--check", str(patch)], cwd=checkout, capture_output=True)
        if taken.returncode == 0:  # its owner took it already, such as with a merge of its branch
            subprocess.run(["git", "-C", str(repo), "update-ref", GIVEN, head], check=False)
            return True, f"Its accepted work is in {checkout} already"
        why = done.stderr.strip().splitlines()[0] if done.stderr.strip() else "git apply failed"
        return False, (
            f"Its accepted work did not apply in {checkout} ({why}), so your files are as they were: it is on the "
            f"branch swarm/{forum}/integration, and in {patch}"
        )
    subprocess.run(["git", "-C", str(repo), "update-ref", GIVEN, head], check=False)
    files = []
    for line in diff.stdout.decode(errors="replace").splitlines():
        if line.startswith("diff --git a/"):
            files.append(line.split(" b/", 1)[-1])
    return True, f"Its accepted work is applied in {checkout}: {', '.join(files)}"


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
