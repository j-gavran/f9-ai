import contextlib
import json
import os
import signal
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from f9_ai.compute import hosts
from f9_ai.compute.hosts import HostState
from f9_ai.config import load_config
from f9_ai.log import logger
from f9_ai.swarm import lifecycle
from f9_ai.swarm.client import HubClient
from f9_ai.swarm.hub import Hub
from f9_ai.swarm.quota import QuotaError

# A small config: one local model on hosts a and b, a second one on b only, and a Claude model.
BASE: dict[str, Any] = {
    "server": {"binary": "/opt/llama-server"},
    "models": {
        "m": {
            "family": "f",
            "file": "/m.gguf",
            "port": 8080,
            "hosts": ["a", "b"],
            "args": ["--model", "{model}", "--alias", "{name}", "--port", "{port}"],
        },
        "small": {"family": "g", "file": "/small.gguf", "port": 8081, "hosts": ["b"], "args": [], "vram_mib": 2000},
        "claude": {"backend": "claude", "family": "c", "id": "claude-test", "input_usd": 1.0, "output_usd": 5.0},
    },
    "hosts": [{"name": "a", "ssh": "a.example"}, {"name": "b", "ssh": "b.example"}],
}


REPOSITORY = Path(__file__).resolve().parents[1]


def alive(pid: int, wait: float = 0.0) -> bool:
    """Return whether process `pid` runs, a zombie not counted, after up to `wait` seconds for it to end."""
    deadline = time.monotonic() + wait
    while True:
        try:
            state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        except (FileNotFoundError, ProcessLookupError):  # gone, or reaped while its file was read
            return False
        if state == "Z":
            return False
        if time.monotonic() >= deadline:
            return True
        time.sleep(0.05)


def swarm_refs() -> set[str]:
    """Return the swarm branches and refs of the repository the tests run from."""
    found = subprocess.run(
        ["git", "-C", str(REPOSITORY), "for-each-ref", "--format=%(refname)", "refs/heads/swarm/", "refs/f9-ai/"],
        capture_output=True, text=True,
    )  # fmt: skip
    return set(found.stdout.split())


@pytest.fixture(autouse=True, scope="session")
def repository_untouched() -> Iterator[None]:
    """Fail the run when a test made swarm branches in the repository the tests run from."""
    before = swarm_refs()
    yield
    made = sorted(swarm_refs() - before)
    assert not made, f"Tests made {len(made)} branches in {REPOSITORY}, such as {made[0]}."


@pytest.fixture(autouse=True)
def away_from_the_repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Run every test in its own directory: a swarm started in the current directory works on it, and makes
    branches in its git repository, which must never be the one the tests run from.
    """
    monkeypatch.chdir(tmp_path)


@pytest.fixture(autouse=True)
def no_claude_login(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep every test off your Claude login and off Anthropic: a runner reads its user's quota with the login's
    token. Claude Code counts as logged in, with no token to read a quota with, in a folder outside the test's own;
    a test of the reading sets one.
    """
    login = tmp_path_factory.mktemp("claude-login")
    (login / ".credentials.json").write_text("{}")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(login))
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)

    def refuse(token: str) -> dict[str, Any]:
        raise QuotaError("A test never asks Anthropic.")

    monkeypatch.setattr("f9_ai.swarm.quota.fetch", refuse)


@pytest.fixture(autouse=True)
def no_ticket_renewal(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep every runner of a test off your Kerberos ticket and AFS token: it renews none; a test of the renewal
    gives commands of its own.
    """
    monkeypatch.setattr("f9_ai.swarm.runner.RENEW_COMMANDS", ())


@pytest.fixture(autouse=True)
def packages_away(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep every test off the environments and packages of your reviews: a runner cleans them as an agent ends."""
    monkeypatch.setattr("f9_ai.review.packages.ROOT", tmp_path / "local")


@pytest.fixture(autouse=True)
def no_limits_set(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep every test off your systemd and your GPU: a runner limits the agents of reviews, and kills one that takes
    the GPU. A test of the limits calls them itself.
    """
    monkeypatch.setattr("f9_ai.review.share.within", lambda part, gpu: [])
    monkeypatch.setattr("f9_ai.review.share.keep_off_gpu", list)


@pytest.fixture(autouse=True)
def no_server_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the runs of a test from keeping their servers up: the thread of each would ssh to its pc a minute on, long
    after the test. A test of the keeping calls it itself.
    """
    monkeypatch.setattr("f9_ai.swarm.member.keep", lambda client, run: None)


@pytest.fixture(autouse=True)
def own_log_handlers() -> Iterator[None]:
    """Remove the log handlers a test added, as a command's main does: each writes to pytest's capture of that test,
    which closes with it, and the threads of later tests would log to it.
    """
    kept = list(logger.handlers)
    yield
    for handler in list(logger.handlers):
        if handler not in kept:
            logger.removeHandler(handler)


@pytest.fixture(autouse=True)
def own_ssh_connections(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the ssh connections that a test's commands would open off yours: their sockets in a folder of its own."""
    monkeypatch.setattr("f9_ai.compute.hosts.CONTROL_DIR", str(tmp_path_factory.mktemp("ssh") / "{user}"))


@pytest.fixture(autouse=True)
def own_scratch(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the scratches and the logs of a test's processes out of the folder in /tmp where your runner has them."""
    folder = tmp_path_factory.mktemp("local")
    monkeypatch.setattr("f9_ai.swarm.runner.SCRATCH", str(folder / "{user}" / "scratch"))
    monkeypatch.setattr("f9_ai.swarm.subagents.LOGS", str(folder / "{user}" / "subagents"))


@pytest.fixture(autouse=True)
def no_hub_left(tmp_path: Path) -> Iterator[None]:
    """Stop the hub processes a test started and left running, such as when a check the test relies on is broken:
    one would run on, idle, long after the tests.
    """
    yield
    for found in tmp_path.glob("**/hub.json"):
        try:
            pid = int(json.loads(found.read_text())["pid"])
        except (OSError, ValueError, KeyError):
            continue
        if pid != os.getpid():  # a hub in a thread of the test runs in this process, and stops with the test
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(pid, signal.SIGTERM)


@pytest.fixture
def config_file(tmp_path: Path) -> Callable[..., Path]:
    """Return a function that writes the base config, with top-level keys replaced, and returns its path."""

    def write(**changes: Any) -> Path:
        """Write the config, with `crew`, when given, as its crew file."""
        if "crew" in changes:
            (tmp_path / "crew.yaml").write_text(yaml.safe_dump(changes["crew"], sort_keys=False))
            changes["crew"] = "crew.yaml"
        data: dict[str, Any] = {**BASE, "state_dir": str(tmp_path / "state"), **changes}
        # A private folder of the test's own, never yours: it holds your runner's endpoint, your token and keys.
        data["cern"] = {"private_dir": str(tmp_path / "private"), **(changes.get("cern") or {})}
        path = tmp_path / "config.yaml"
        path.write_text(yaml.safe_dump(data, sort_keys=False))
        return path

    return write


@pytest.fixture
def swarm_config(config_file, tmp_path):
    """Return the path of a config whose swarms live in `tmp_path`."""
    return config_file(swarm={"dir": str(tmp_path / "swarms"), "refresh": 0.2})


@pytest.fixture
def running(swarm_config, monkeypatch):
    """Run the hub of a new swarm in a thread, and return it with an Admin client."""
    monkeypatch.setattr(hosts.Host, "probe", lambda host, with_log=False: HostState(error="no ssh in tests"))
    config = load_config(swarm_config)
    directory = lifecycle.create(
        config.swarm, "Find the NaN", swarm_config.parent, budget_usd=1.0, budget_gpu_hours=2.0
    )
    hub = Hub(config, directory, swarm_config)
    thread = threading.Thread(target=hub.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5
    while not (directory / "hub.json").exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    admin = HubClient.admin(directory)
    admin.post("/api/goal", {"text": "Find the NaN"})
    yield hub, admin, directory
    hub.stop()
    thread.join(timeout=10)


@pytest.fixture
def fake_claude(tmp_path, monkeypatch):
    """Return a `claude` command that runs tests/fake_claude.py, which writes its arguments to the file returned too,
    and the prompt of its input to prompt.txt beside it.
    """
    command = tmp_path / "claude"
    command.write_text(f'#!/bin/sh\nexec {sys.executable} {Path(__file__).with_name("fake_claude.py")} "$@"\n')
    command.chmod(command.stat().st_mode | stat.S_IEXEC)
    arguments = tmp_path / "arguments.json"
    monkeypatch.setenv("FAKE_CLAUDE_ARGS", str(arguments))
    monkeypatch.setenv("FAKE_CLAUDE_PROMPT", str(tmp_path / "prompt.txt"))
    return command, arguments
