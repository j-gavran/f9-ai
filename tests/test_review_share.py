"""Tests of what the agents of reviews may use of a pc: with a systemd and a GPU that the test plays."""

import os
import signal
import subprocess
import threading
from types import SimpleNamespace
from typing import Any

import pytest
from test_daemon import ME, FakeProcess, wait_for

from f9_ai.config import load_config
from f9_ai.review import share
from f9_ai.review.prompts import pc_part
from f9_ai.review.share import environment, keep_off_gpu, within
from f9_ai.swarm.executor import NOT_STARTED
from f9_ai.swarm.runner import Runner
from f9_ai.swarm.subagents import GPU_VARIABLE, REVIEW_VARIABLE

GIB = 2**30


@pytest.fixture
def pc(monkeypatch):
    """Return a pc of 64 GiB and 32 cores, with what its systemd was asked."""
    asked: list[tuple[list[str], dict[str, Any]]] = []
    sizes = {"SC_PHYS_PAGES": 16 * 2**20, "SC_PAGE_SIZE": 4096}
    monkeypatch.setattr(share.os, "sysconf", sizes.__getitem__)
    monkeypatch.setattr(share.os, "cpu_count", lambda: 32)
    monkeypatch.setattr(share, "controllers", lambda: {"cpu", "memory", "pids"})
    monkeypatch.setattr(share.subprocess, "run", lambda command, **how: asked.append((command, how)))
    return asked


def test_all_the_agents_together_have_half_of_the_pc(pc, monkeypatch):
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)  # as for a runner that cron started
    plain, gpu = within(0.5, False), within(0.5, True)
    for command, how in pc:
        assert command[:5] == ["systemctl", "--user", "set-property", "--runtime", "f9reviews.slice"]
        assert command[5:] == [f"MemoryMax={32 * GIB}", "MemorySwapMax=0", "CPUQuota=1600%", "TasksMax=4096"]
        assert how["check"] and how["env"]["XDG_RUNTIME_DIR"] == f"/run/user/{os.getuid()}"
    assert plain[0] == "systemd-run" and "--scope" in plain and plain[-1] == "--"
    assert "--property=OOMPolicy=continue" in plain  # a command that goes over does not end its agent
    assert "--slice=f9reviews.slice" in plain
    assert "--slice=f9reviews-gpu.slice" in gpu  # which is inside the other, so the same limits hold


def test_a_pc_that_cannot_hold_the_limits_runs_no_agent(pc, monkeypatch):
    def fails(command: list[str], **how: Any) -> None:
        raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(share.subprocess, "run", fails)
    with pytest.raises(RuntimeError, match="cannot limit"):
        within(0.5, False)
    monkeypatch.setattr(share.subprocess, "run", lambda command, **how: None)
    monkeypatch.setattr(share, "controllers", lambda: {"pids"})
    with pytest.raises(RuntimeError, match="cannot limit"):
        within(0.5, False)


def test_programs_find_no_gpu_unless_the_review_may_use_it():
    assert environment(False)["CUDA_VISIBLE_DEVICES"] == "" and "CUDA_VISIBLE_DEVICES" not in environment(True)
    assert environment(True)["OMP_NUM_THREADS"] == environment(False)["OMP_NUM_THREADS"] == "4"


def test_only_an_agent_that_may_not_use_the_gpu_is_kept_off_it(monkeypatch):
    base = "0::/user.slice/user-1.slice/user@1.service"
    groups = {
        11: f"{base}/f9reviews.slice/run-1.scope\n",
        12: f"{base}/f9reviews.slice/f9reviews-gpu.slice/run-2.scope\n",
        13: f"{base}/app.slice/training.scope\n",  # the user's own
        14: "",  # gone meanwhile
    }
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(share, "group_of", groups.__getitem__)
    monkeypatch.setattr(share.os, "kill", lambda pid, sign: killed.append((pid, sign)))
    monkeypatch.setattr(share.subprocess, "run", lambda *_, **how: SimpleNamespace(stdout="11\n12\n13\n14\n"))
    assert keep_off_gpu() == [11] and killed == [(11, signal.SIGKILL)]

    def none(*_: Any, **how: Any) -> None:
        raise FileNotFoundError("nvidia-smi")

    monkeypatch.setattr(share.subprocess, "run", none)
    assert keep_off_gpu() == []


@pytest.fixture
def runner(config_file, tmp_path, monkeypatch):
    """Return a runner of this user whose processes the test plays, and what starts a job on it."""
    monkeypatch.setattr("f9_ai.swarm.executor.popen", FakeProcess)
    monkeypatch.setattr(share, "within", lambda part, gpu: ["limited", f"{part}", f"{gpu}"])
    monkeypatch.setattr(Runner, "api", "http://127.0.0.1:1")
    found = Runner(load_config(config_file(review={"pc_share": 0.25})), None, "")
    FakeProcess.started.clear()

    def start(key: str, owner: str, env: dict[str, str]) -> Any:
        """Start an agent of `owner`, and return its process, None if it did not start."""
        before = len(FakeProcess.started)
        found.start({"key": key, "forum": f"~{owner}", "owner": owner, "module": "m", "args": [], "env": env,
                     "log": str(tmp_path / "log")})  # fmt: skip
        return FakeProcess.started[-1] if len(FakeProcess.started) > before else None

    return SimpleNamespace(it=found, start=start)


def test_a_runner_starts_the_agents_of_reviews_within_the_limits(runner):
    allowed = {REVIEW_VARIABLE: "1", GPU_VARIABLE: "1"}
    mine = runner.start("~x/a1", ME, {REVIEW_VARIABLE: "1"})
    assert mine.command[:3] == ["limited", "0.25", "False"] and mine.env["CUDA_VISIBLE_DEVICES"] == ""
    ticked = runner.start("~x/a2", ME, allowed)
    assert ticked.command[:3] == ["limited", "0.25", "True"] and "CUDA_VISIBLE_DEVICES" not in ticked.env
    other = runner.start("~x/a3", "bob", allowed)  # a review of another user never has your GPU
    assert other.command[:3] == ["limited", "0.25", "False"] and other.env["CUDA_VISIBLE_DEVICES"] == ""
    hired = runner.start("~x/a4", ME, {})
    assert "limited" not in hired.command and "OMP_NUM_THREADS" not in hired.env


def test_an_agent_that_cannot_be_limited_does_not_start(runner, monkeypatch):
    def refuse(part: float, gpu: bool) -> list[str]:
        raise RuntimeError("This pc cannot limit what the agents of reviews use: no.")

    monkeypatch.setattr(share, "within", refuse)
    assert runner.start("~x/a1", ME, {REVIEW_VARIABLE: "1"}) is None
    assert runner.it.exits["~x/a1"] == NOT_STARTED


def test_a_runner_looks_at_the_gpu_only_while_it_has_agents_of_reviews(runner, monkeypatch):
    looks: list[int] = []
    monkeypatch.setattr(share, "LOOK_SECONDS", 0.01)
    monkeypatch.setattr(share, "keep_off_gpu", lambda: looks.append(1) or [])

    thread = threading.Thread(target=runner.it.watch_gpu, daemon=True)
    thread.start()
    thread.join(0.2)
    assert not looks
    runner.it.copies["~x/a1"] = runner.it.config.state_dir
    wait_for(lambda: bool(looks))
    runner.it._stopping.set()
    thread.join(5)
    assert not thread.is_alive()


def test_the_agents_are_told_what_they_may_use():
    without, with_gpu = pc_part(0.5, False), pc_part(0.5, True)
    for told in (without, with_gpu):
        assert "50% of its memory" in told and "137" in told
    assert "not for you" in without and "never train a model" in " ".join(without.split())
    assert "You may use its GPU" in with_gpu and "never" not in with_gpu
