"""The executor runs the swarm's processes and shell commands, and the hub takes in what they leave."""

import time

import pytest

from f9_swarm.swarm.admin import WAKE
from f9_swarm.swarm.executor import LocalExecutor, task_key, task_of_key

SLEEPER = "import sys, time\ntime.sleep(float(sys.argv[1]))\nsys.exit(int(sys.argv[2]))\n"


@pytest.fixture
def local(tmp_path):
    """Return a local executor, and the environment that finds the module `sleeper`: sleep, then exit with a code."""
    (tmp_path / "sleeper.py").write_text(SLEEPER)
    return LocalExecutor(), {"PYTHONPATH": str(tmp_path)}


def test_processes_run_by_key_until_they_end_and_are_forgotten(local, tmp_path):
    executor, env = local
    executor.start("t1", "sleeper", ["0", "3"], env, tmp_path / "t1.log")
    assert executor.wait("t1", 30) == 3
    assert executor.poll("t1") == 3 and not executor.running("t1") and executor.keys() == ["t1"]
    executor.forget("t1")
    assert executor.keys() == []
    executor.start("t2", "sleeper", ["60", "0"], env, tmp_path / "t2.log")
    assert executor.running("t2") and executor.wait("t2", 0.2) is None
    with pytest.raises(RuntimeError, match="runs already"):
        executor.start("t2", "sleeper", ["0", "0"], env, tmp_path / "t2.log")
    executor.kill("t2")
    assert executor.poll("t2") is not None
    executor.start("t3", "sleeper", ["60", "0"], env, tmp_path / "t3.log")
    executor.terminate("t3")
    assert executor.wait("t3", 30) == -15


def test_shell_commands_pass_fail_and_run_out_of_time(tmp_path):
    executor = LocalExecutor()
    assert executor.run("echo ok", tmp_path, 30) == ("pass", 0, "ok\n")
    status, code, output = executor.run("echo bad >&2; exit 2", tmp_path, 30)
    assert (status, code, output) == ("fail", 2, "bad\n")
    started = time.monotonic()
    status, code, _ = executor.run("sleep 60", tmp_path, 0.5)
    assert (status, code) == ("timeout", None) and time.monotonic() - started < 30


def test_the_key_of_a_task_names_it():
    assert task_key(12) == "t12" and task_of_key("t12") == 12
    assert task_of_key(WAKE) is None and task_of_key("tx") is None
