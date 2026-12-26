"""The sandbox of a task from another user's subforum, which runs as the user whose runner took it; or from a
subforum opened without a folder, on its owner's runner too.

Its commands see the system, its work and its scratch, but none of what is that user's own: their home, AFS,
where the private folder with the CERN key is, their Claude login wherever Claude Code keeps it
($CLAUDE_CONFIG_DIR), their folders on local disk, such as /data0/USER, and what their other programs keep in /tmp,
/var/tmp and their runtime folder. A Claude agent's session runs in the same sandbox, its file tools too. The runner
sets $F9_AI_SANDBOX to the folders the task may write in besides its working directory and scratch, such as its
subforum's folder with the repository, and $F9_AI_HIDE to more folders it must not see; without $F9_AI_SANDBOX, a
task runs as its owner's, unconfined.
"""

import getpass
import json
import os
import shutil
from pathlib import Path
from typing import Any

SANDBOX_VARIABLE = "F9_AI_SANDBOX"  # the folders a sandboxed task may write in, separated by colons
HIDE_VARIABLE = "F9_AI_HIDE"  # more folders a sandboxed task must not see, separated by colons
# For the MCP server of a Claude session in read or write mode: the session's working directory, where its run starts.
RUN_VARIABLE = "F9_AI_RUN_DIR"
BASH_VARIABLE = "F9_AI_RUN_BASH"  # set for a session in full mode in the sandbox: its commands change the work too
HIDDEN = ("/afs",)  # besides the home: where the users' private folders are
DATA_ROOTS = ("/data0",)  # the local disks of the pcs, with a folder per user
# Empty in the sandbox: what the user's other programs keep there, such as their Kerberos tickets and grid proxy in
# /tmp, and in their runtime folder the socket of their session's D-Bus, through which a command starts any other.
EMPTIED = ("/tmp", "/var/tmp", f"/run/user/{os.getuid()}")  # noqa: S108  hidden, not written
# The devices a sandboxed command has besides the harmless ones: of FUSE, with which apptainer mounts a container's
# image, and of the machine's GPUs.
DEVICES = ("fuse", "nvidia*")
# Programs that users install in their home, which is hidden, shown read-only: uv, which makes Python environments.
PROGRAMS = ("uv", "uvx")
# Claude Code in the sandbox: no update of its program, which it sees read-only, and no Anthropic key of its user's
# in the environment of what it runs, its commands and MCP servers.
CLAUDE_ENV = ("DISABLE_AUTOUPDATER=1", "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1")


def sandbox_dirs() -> list[str] | None:
    """Return the folders the task may write in besides its own, or None when it runs unconfined."""
    value = os.environ.get(SANDBOX_VARIABLE)
    if value is None:
        return None
    return [path for path in value.split(":") if path]


def hidden() -> list[str]:
    """Return what a sandboxed command does not see: AFS, the home, the Claude login, the user's folders on local
    disk, and the folders of $F9_AI_HIDE, each one that exists and is not inside another already.
    """
    found = list(HIDDEN)
    candidates = [str(Path.home()), os.environ.get("CLAUDE_CONFIG_DIR", "")]
    candidates += [f"{root}/{getpass.getuser()}" for root in DATA_ROOTS]
    candidates += os.environ.get(HIDE_VARIABLE, "").split(":")
    for path in candidates:
        path = path.rstrip("/")
        if not path or not Path(path).exists():
            continue
        if not any(path == shown or path.startswith(f"{shown}/") for shown in found):
            found.append(path)
    return found


def bubblewrap(argv: list[str], writable: list[str], readable: list[str] | None = None) -> list[str]:
    """Return `argv` run in bubblewrap: the system read-only with DEVICES and PROGRAMS, the home, AFS and the folders
    of EMPTIED empty, `writable` as they are, and `readable` seen read-only, even inside a folder that is hidden or
    writable, such as a working directory in the home that a command only reads.

    Start it in a session of its own, as the tools do, which cuts it off any terminal: the command stays in that
    session's process group, so a timeout kills every process it started, as without the sandbox.
    """
    command = ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc"]
    for pattern in DEVICES:
        for device in sorted(Path("/dev").glob(pattern)):
            command += ["--dev-bind-try", str(device), str(device)]
    for path in EMPTIED:
        if Path(path).is_dir():
            command += ["--tmpfs", path]
    for path in hidden():
        command += ["--tmpfs", path]
    for path in writable:
        if Path(path).exists():
            command += ["--bind", path, path]
    programs = [found for found in map(shutil.which, PROGRAMS) if found is not None]
    for path in [*programs, *(readable or [])]:
        if Path(path).exists():
            command += ["--ro-bind", path, path]
    return [*command, "--die-with-parent", "--", *argv]


def with_home(argv: list[str], scratch: str | None) -> list[str]:
    """Return `argv` with a home in `scratch`, for a command in the sandbox: the user's is hidden, and the empty one in
    its place is new for each command, so a package cache or a program's settings would last one command.
    """
    if not scratch:
        return argv
    home = Path(scratch) / "home"
    home.mkdir(parents=True, exist_ok=True)
    return ["env", f"HOME={home}", *argv]


def claude_command(command: list[str], writable: list[str]) -> list[str]:
    """Return the command line `command` of Claude Code run in bubblewrap, for a session of a task of another user's
    subforum: its file tools, which read anywhere, see no more than its commands. It writes in `writable` and in its
    login's folder, which it reads and refreshes and `claude_settings` denies its tools; its program, wherever its
    user installed it, it sees read-only.
    """
    found = shutil.which(command[0])
    if found is None:
        raise RuntimeError(f"Claude Code ({command[0]}) is not installed here.")
    program = str(Path(found).resolve())  # the home that holds it, or the link to it, is hidden
    login = os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude")
    return bubblewrap(["env", *CLAUDE_ENV, program, *command[1:]], [*writable, login], [program])


def run_env(workdir: Path | str, scratch: Path | str | None, bash_seconds: int = 0) -> dict[str, str]:
    """Return what the MCP server of a Claude session in read or write mode needs, in its environment, to give the
    session run as a local agent has it: the session's working directory, its scratch, and the folders it must not
    see; Claude Code gives a server little of its own environment. With `bash_seconds`, the longest a command may
    take, it gives the session bash as a local agent in full mode has it in the sandbox: Claude Code's own Bash
    there reaches no network and starts no container.
    """
    env = {RUN_VARIABLE: str(workdir)}
    if bash_seconds:
        env[BASH_VARIABLE] = str(bash_seconds)
        env[SANDBOX_VARIABLE] = ":".join(sandbox_dirs() or [])
    if scratch:
        env["TMPDIR"] = str(scratch)
    for name in (HIDE_VARIABLE, "CLAUDE_CONFIG_DIR"):
        if os.environ.get(name):
            env[name] = os.environ[name]
    return env


def claude_settings(workdir: Path, writable: list[str]) -> dict[str, Any]:
    """Return the settings that confine a Claude Code session the same way: its Bash in Claude Code's sandbox,
    which refuses to start unconfined, and its file tools kept out of the home and AFS, and of its login, which
    `claude_command` shows the session.
    """
    readable = [str(workdir), *writable]
    secret = hidden()
    return {
        "sandbox": {
            "enabled": True,
            "failIfUnavailable": True,
            "allowUnsandboxedCommands": False,
            "filesystem": {
                "denyRead": ["~/", *(f"{path}/" for path in secret)],
                "allowRead": readable,
                "allowWrite": writable,
            },
        },
        # Claude Code itself still reads its login: its tools do not.
        "permissions": {"deny": ["Read(~/**)", *(f"Read(/{path}/**)" for path in secret)]},
    }


def write_settings(path: Path, workdir: Path, writable: list[str] | None, hooks: dict[str, Any] | None = None) -> Path:
    """Write the settings of `claude_settings`, unless `writable` is None, and `hooks` to `path`, for `--settings`, and
    return it.
    """
    path.unlink(missing_ok=True)  # an earlier attempt's, of another runner's user
    confined = claude_settings(workdir, writable) if writable is not None else {}
    path.write_text(json.dumps({**confined, **(hooks or {})}))
    path.chmod(0o600)
    return path
