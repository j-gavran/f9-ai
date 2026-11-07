"""A task from another user's subforum runs as the user whose runner took it, confined: it sees its work, not
that user's home or AFS.
"""

import json
import shutil

import pytest

from f9_swarm.agents.sandbox import SANDBOX_VARIABLE, bubblewrap, claude_settings, hidden
from f9_swarm.agents.tools import Tools, ToolsConfig


@pytest.mark.skipif(shutil.which("bwrap") is None, reason="needs bubblewrap")
def test_a_sandboxed_command_sees_its_work_and_not_the_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    (home / "secret").write_text("the key")
    monkeypatch.setenv("HOME", str(home))
    work = tmp_path / "work"
    work.mkdir()
    (work / "file").write_text("data\n")
    forum = tmp_path / "forum"
    forum.mkdir()
    monkeypatch.setenv(SANDBOX_VARIABLE, str(forum))
    tools = Tools(work, "full", ToolsConfig())
    command = (
        f"cat file; cat {home}/secret || echo hidden; echo made > {forum}/made; echo mine > new; "
        f"echo out > {tmp_path}/outside; echo again > {home}/planted"
    )
    out = tools.call("bash", json.dumps({"command": command}))
    assert "data" in out and "the key" not in out and "hidden" in out
    assert (forum / "made").read_text() == "made\n" and (work / "new").read_text() == "mine\n"
    assert not (tmp_path / "outside").exists() and not (home / "planted").exists()  # written in its own tmpfs


def test_without_the_variable_a_command_runs_unconfined(tmp_path, monkeypatch):
    monkeypatch.delenv(SANDBOX_VARIABLE, raising=False)
    (tmp_path / "home").mkdir()
    (tmp_path / "home" / "notes").write_text("mine")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    tools = Tools(tmp_path, "full", ToolsConfig())
    assert "mine" in tools.call("bash", json.dumps({"command": f"cat {tmp_path}/home/notes"}))


def test_the_sandbox_hides_the_home_and_afs_and_binds_what_it_writes(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", "/afs/f9.ijs.si/home/someone")
    assert hidden() == ["/afs"]  # a home on AFS goes with AFS
    monkeypatch.setenv("HOME", "/home/someone")
    assert hidden() == ["/afs", "/home/someone"]
    argv = bubblewrap(["bash", "-c", "true"], [str(tmp_path), "/does/not/exist"])
    assert argv[:3] == ["bwrap", "--ro-bind", "/"] and argv[-4:] == ["--", "bash", "-c", "true"]
    assert ["--tmpfs", "/home/someone"] == argv[argv.index("/home/someone") - 1 : argv.index("/home/someone") + 1]
    assert ["--bind", str(tmp_path), str(tmp_path)] == argv[argv.index("--bind") : argv.index("--bind") + 3]
    assert "/does/not/exist" not in argv


def test_a_claude_session_is_confined_the_same_way(tmp_path):
    settings = claude_settings(tmp_path / "work", [str(tmp_path / "forum")])
    sandbox = settings["sandbox"]
    assert sandbox["enabled"] and sandbox["failIfUnavailable"] and not sandbox["allowUnsandboxedCommands"]
    assert sandbox["filesystem"]["denyRead"] == ["~/", "/afs/"]
    assert sandbox["filesystem"]["allowRead"] == [str(tmp_path / "work"), str(tmp_path / "forum")]
    assert sandbox["filesystem"]["allowWrite"] == [str(tmp_path / "forum")]
    assert settings["permissions"]["deny"] == ["Read(~/**)", "Read(//afs/**)"]
