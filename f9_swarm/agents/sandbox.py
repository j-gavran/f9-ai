"""The sandbox of a task from another user's subforum, which runs as the user whose runner took it.

Its commands see the system, its work and its scratch, but neither the home of that user nor AFS, where the
private folder with the CERN key and the Claude login are. The runner sets $F9_SWARM_SANDBOX to the folders the
task may write in besides its working directory and scratch, such as its subforum's folder with the repository;
without it, a task runs as its owner's, unconfined.
"""

import json
import os
from pathlib import Path
from typing import Any

SANDBOX_VARIABLE = "F9_SWARM_SANDBOX"  # the folders a sandboxed task may write in, separated by colons
HIDDEN = ("/afs",)  # besides the home: where the users' private folders are


def sandbox_dirs() -> list[str] | None:
    """Return the folders the task may write in besides its own, or None when it runs unconfined."""
    value = os.environ.get(SANDBOX_VARIABLE)
    if value is None:
        return None
    return [path for path in value.split(":") if path]


def hidden() -> list[str]:
    """Return what a sandboxed command does not see: the home, and AFS."""
    home = str(Path.home())
    found = list(HIDDEN)
    if not any(home == path or home.startswith(f"{path}/") for path in HIDDEN):
        found.append(home)
    return found


def bubblewrap(argv: list[str], writable: list[str]) -> list[str]:
    """Return `argv` run in bubblewrap: the system read-only, the home and AFS empty, `writable` as they are."""
    command = ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"]  # noqa: S108  a /tmp of its own
    for path in hidden():
        command += ["--tmpfs", path]
    for path in writable:
        if Path(path).exists():
            command += ["--bind", path, path]
    return [*command, "--die-with-parent", "--new-session", "--", *argv]


def claude_settings(workdir: Path, writable: list[str]) -> dict[str, Any]:
    """Return the settings that confine a Claude Code session the same way: its Bash in Claude Code's sandbox,
    which refuses to start unconfined, and its file tools kept out of the home and AFS.
    """
    readable = [str(workdir), *writable]
    return {
        "sandbox": {
            "enabled": True,
            "failIfUnavailable": True,
            "allowUnsandboxedCommands": False,
            "filesystem": {
                "denyRead": ["~/", *(f"{path}/" for path in HIDDEN)],
                "allowRead": readable,
                "allowWrite": writable,
            },
        },
        "permissions": {"deny": ["Read(~/**)", *(f"Read(/{path}/**)" for path in HIDDEN)]},
    }


def write_settings(path: Path, workdir: Path, writable: list[str]) -> Path:
    """Write the settings of `claude_settings` to `path`, for `--settings`, and return it."""
    path.unlink(missing_ok=True)  # an earlier attempt's, of another runner's user
    path.write_text(json.dumps(claude_settings(workdir, writable)))
    path.chmod(0o600)
    return path
