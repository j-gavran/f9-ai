"""Where the swarm's work runs: the processes of the agents and of the Admin's wakes, the shell commands of the
hub's checks, and the probes of the GPU hosts.

The hub decides what runs and an `Executor` runs it. `LocalExecutor` runs everything on this machine, as the hub's
own processes.
"""

import contextlib
import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

from f9_swarm.compute.hosts import Host, HostState, probe_all


def task_key(task_id: int) -> str:
    """Return the key of the process of task `task_id`."""
    return f"t{task_id}"


def task_of_key(key: str) -> int | None:
    """Return the task whose process has key `key`, or None for another process, such as the Admin's wake."""
    return int(key[1:]) if key.startswith("t") and key[1:].isdigit() else None


def popen(command: list[str], **options: Any) -> subprocess.Popen[bytes]:
    """Start the process of an agent or of a wake. Tests put fakes in its place; checks run for real."""
    return subprocess.Popen(command, **options)


class Executor:
    """Run the swarm's processes, each by a key such as t12, the agent of task 12, and its shell commands."""

    shared = False  # whether it runs the work of many subforums, on the runners of their users

    def admits(self, model: str, slots: int | None) -> bool | None:
        """Return whether a process on `model` may start now, with the `slots` of a local model's servers free for
        the swarm; None leaves it to the crew, which counts its own tasks.
        """
        return None

    def where(self, key: str) -> str:
        """Return the user whose pledge pays for process `key`, "" when none does."""
        return ""

    def can_run(self) -> bool:
        """Return whether shell commands, such as checks, run now on the machine of the swarm's owner."""
        return True

    def embed(self, texts: list[str], query: bool = False) -> list[bytes] | None:
        """Return the vectors of `texts` from the swarm's embedding model, as a runner that reaches the GPU pcs makes
        them; of searches if `query`. None when the work runs on the owner's machine, which embeds itself.
        """
        return None

    def supply(self) -> dict[str, dict[str, Any]] | None:
        """Return what the swarm has of each model, as its users pledged them, for picking a crew; None when the work
        runs on the accounts of the swarm's owner alone.
        """
        return None

    def taken_out(self) -> dict[str, list[str]]:
        """Return the pcs the swarm's masters took out of models, each with those models: none on a swarm of your
        own.
        """
        return {}

    def sharers(self, model: str) -> int:
        """Return how many subforums share the slots of local model `model` now, this one with them: a swarm of your
        own has them to itself.
        """
        return 1

    def atlas(self) -> bool | None:
        """Return whether the swarm's owner added ATLAS Search; None on a swarm of your own, whose hub runs as its
        owner and looks itself.
        """
        return None

    def start(
        self,
        key: str,
        module: str,
        args: list[str],
        env: dict[str, str],
        log: Path,
        model: str = "",
        owner: bool = False,
    ) -> None:
        """Start `python -m module args` as process `key`, with `env` added to its environment and its output in
        `log`. It works on `model`; `owner` keeps it on the machine of the swarm's owner.
        """
        raise NotImplementedError

    def poll(self, key: str) -> int | None:
        """Return the exit code of process `key`, or None while it runs."""
        raise NotImplementedError

    def keys(self) -> list[str]:
        """Return the keys of the processes started and not forgotten yet."""
        raise NotImplementedError

    def running(self, key: str) -> bool:
        """Return whether process `key` runs."""
        return key in self.keys() and self.poll(key) is None

    def kill(self, key: str) -> None:
        """Kill process `key` and wait for it."""
        raise NotImplementedError

    def wait(self, key: str, timeout: float) -> int | None:
        """Wait at most `timeout` seconds for process `key` to end, and return its exit code, None if it runs on."""
        raise NotImplementedError

    def forget(self, key: str) -> None:
        """Forget process `key`, which ended and was dealt with."""
        raise NotImplementedError

    def terminate(self, key: str) -> None:
        """Ask process `key` to stop."""
        raise NotImplementedError

    def run(self, command: str, cwd: Path, timeout: float) -> tuple[str, int | None, str]:
        """Run shell `command` in `cwd` on the machine of the swarm's owner, and return how it ended: pass, fail or
        timeout, its exit code and its output.
        """
        raise NotImplementedError

    def stop_runs(self) -> None:
        """Kill the shell command that runs, with all it started."""
        raise NotImplementedError

    def probe(self, hosts: list[Host]) -> list[HostState]:
        """Return the state of each of `hosts`: its GPUs, servers and users."""
        raise NotImplementedError


class LocalExecutor(Executor):
    """Run everything on this machine."""

    def __init__(self) -> None:
        self._processes: dict[str, subprocess.Popen[bytes]] = {}
        self._run: subprocess.Popen[str] | None = None

    def start(
        self,
        key: str,
        module: str,
        args: list[str],
        env: dict[str, str],
        log: Path,
        model: str = "",
        owner: bool = False,
    ) -> None:
        if self.running(key):
            raise RuntimeError(f"Process {key} runs already.")
        with log.open("ab") as output:
            # A new session keeps the process apart from the hub's terminal and signals.
            self._processes[key] = popen(
                [sys.executable, "-m", module, *args], stdin=subprocess.DEVNULL, stdout=output, stderr=output,
                env={**os.environ, **env}, start_new_session=True,
            )  # fmt: skip

    def poll(self, key: str) -> int | None:
        return self._processes[key].poll()

    def keys(self) -> list[str]:
        return list(self._processes)

    def kill(self, key: str) -> None:
        process = self._processes[key]
        process.kill()
        process.wait()

    def wait(self, key: str, timeout: float) -> int | None:
        try:
            return self._processes[key].wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return None

    def forget(self, key: str) -> None:
        self._processes.pop(key, None)

    def terminate(self, key: str) -> None:
        self._processes[key].terminate()

    def run(self, command: str, cwd: Path, timeout: float) -> tuple[str, int | None, str]:
        process = subprocess.Popen(
            ["/bin/sh", "-c", command], cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, errors="replace", start_new_session=True,
        )  # fmt: skip
        self._run = process
        try:
            output, _ = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)  # the whole build, not just its shell
            output, _ = process.communicate()
            return "timeout", None, output
        finally:
            self._run = None
        return ("pass" if process.returncode == 0 else "fail"), process.returncode, output

    def stop_runs(self) -> None:
        process = self._run
        if process is not None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)

    def probe(self, hosts: list[Host]) -> list[HostState]:
        return probe_all(hosts)
