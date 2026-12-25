"""Where the agents of reviews make their Python environments and keep the packages they download: on the disk of the
pc they run on. On ceph, the tens of thousands of small files of one environment take up to a minute, here a second.

Each agent has a folder for its environments, which goes as it ends. The cache is one for all the agents of reviews
that this user's runner starts here, so that what one downloaded, the next has: uv clones it into an environment, and
what an agent changes there does not change the cache. A sandboxed agent has the cache of the sandboxed ones, where the
code of a merge request leaves nothing for an agent that sees the user's home. A cache begins anew each week.
"""

import getpass
import os
import time
from pathlib import Path

from f9_ai.agents.sandbox import SANDBOX_VARIABLE
from f9_ai.swarm.copies import discard

ROOT = Path(f"/var/tmp/f9-ai-{getpass.getuser()}-reviews")  # noqa: S108  its user's alone
ENVIRONMENT = "UV_PROJECT_ENVIRONMENT"  # where `uv sync` makes a project's environment, and `uv run` looks for it
CACHES = {
    "XDG_CACHE_HOME": ".", "UV_CACHE_DIR": "uv", "UV_PYTHON_INSTALL_DIR": "python", "PIP_CACHE_DIR": "pip",
    "APPTAINER_CACHEDIR": "apptainer",
}  # fmt: skip
VARIABLES = (*CACHES, ENVIRONMENT, "UV_COMPILE_BYTECODE")  # what `prepare` sets


def week() -> str:
    """Return the name of this week's cache."""
    return time.strftime("%G-W%V")


def prepare(copy: str) -> None:
    """Have the commands of this process, an agent's on the copy `copy`, make their environment and keep their
    packages in ROOT, and give its sandbox, if it has one, those two folders of it. The environment's programs stay
    off the PATH: this process, outside the sandbox, would take a merge request's git for its own.
    """
    confined = SANDBOX_VARIABLE in os.environ
    mine, cache = ROOT / copy, ROOT / f"{week()}{'-sandbox' if confined else ''}"
    for folder in (ROOT, mine, cache):
        folder.mkdir(mode=0o700, exist_ok=True)
    for name, place in CACHES.items():
        os.environ[name] = str(cache / place)
    os.environ[ENVIRONMENT] = str(mine / "venv")
    os.environ["UV_COMPILE_BYTECODE"] = "1"  # once: each command is a process of its own, which would compile it again
    if confined:
        os.environ[SANDBOX_VARIABLE] += f":{mine}:{cache}"


def clean(running: set[str]) -> None:
    """Delete the environments of the agents that ended, all but those on the copies `running`, and the caches of the
    weeks before, once no agent runs that may use them.
    """
    for folder in ROOT.glob("*"):
        cache = "-W" in folder.name
        if folder.name in running or (cache and (running or folder.name.startswith(week()))):
            continue
        discard(folder)
