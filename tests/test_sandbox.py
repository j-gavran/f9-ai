"""A task from another user's subforum runs as the user whose runner took it, confined: it sees its work, not
that user's home or AFS.
"""

import getpass
import json
import shutil

import pytest
from conftest import alive

from f9_swarm.agents import sandbox
from f9_swarm.agents.sandbox import HIDE_VARIABLE, SANDBOX_VARIABLE, bubblewrap, claude_settings, hidden
from f9_swarm.agents.tools import Tools, ToolsConfig


@pytest.mark.skipif(shutil.which("bwrap") is None, reason="needs bubblewrap")
def test_a_sandboxed_command_sees_its_work_and_not_the_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    (home / "secret").write_text("the key")
    monkeypatch.setenv("HOME", str(home))
    login = tmp_path / "claude"  # a Claude login outside the home, as $CLAUDE_CONFIG_DIR may put it
    login.mkdir()
    (login / ".credentials.json").write_text("the login")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(login))
    data = tmp_path / "data0"
    (data / getpass.getuser()).mkdir(parents=True)
    (data / getpass.getuser() / "notes").write_text("the data")
    monkeypatch.setattr(sandbox, "DATA_ROOTS", (str(data),))
    work = tmp_path / "work"
    work.mkdir()
    (work / "file").write_text("data\n")
    forum = tmp_path / "forum"
    forum.mkdir()
    monkeypatch.setenv(SANDBOX_VARIABLE, str(forum))
    tools = Tools(work, "full", ToolsConfig())
    command = (
        f"cat file; cat {home}/secret || echo hidden; cat {login}/.credentials.json || echo no-login; "
        f"cat {data}/{getpass.getuser()}/notes || echo no-data; echo made > {forum}/made; echo mine > new; "
        f"echo out > {tmp_path}/outside; echo again > {home}/planted"
    )
    out = tools.call("bash", json.dumps({"command": command}))
    assert "data\n" in out and "the key" not in out and "hidden" in out
    assert "the login" not in out and "no-login" in out and "the data" not in out and "no-data" in out
    assert (forum / "made").read_text() == "made\n" and (work / "new").read_text() == "mine\n"
    assert not (tmp_path / "outside").exists() and not (home / "planted").exists()  # written in its own tmpfs


@pytest.mark.skipif(shutil.which("bwrap") is None, reason="needs bubblewrap")
def test_run_checks_the_work_in_a_sandbox_that_changes_nothing_but_its_scratch(tmp_path, monkeypatch):
    monkeypatch.delenv(SANDBOX_VARIABLE, raising=False)  # of its owner's own subforum: confined all the same
    home = tmp_path / "home"
    home.mkdir()
    (home / "secret").write_text("the key")
    monkeypatch.setenv("HOME", str(home))
    work = home / "proj"  # a working directory in the home, which run hides: the work shows all the same
    work.mkdir()
    (work / "inventory.json").write_text('[{"id": 1}, {"id": 2}, {"id": 3}]')
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setenv("TMPDIR", str(scratch))
    tools = Tools(work, "read", ToolsConfig())
    count = 'python3 -c \'import json; print(len(json.load(open("inventory.json"))), "entries")\''
    assert "3 entries" in tools.call("run", json.dumps({"command": count}))  # what an inspector recounts
    command = (
        f"cat {home}/secret || echo hidden; echo changed > inventory.json; echo kept > $TMPDIR/sum; "
        f"echo out > {tmp_path}/outside; pwd"
    )
    out = tools.call("run", json.dumps({"command": command}))
    assert "the key" not in out and "hidden" in out and "Read-only file system" in out and str(work) in out
    assert (work / "inventory.json").read_text().startswith('[{"id": 1}') and (scratch / "sum").read_text() == "kept\n"
    assert not (tmp_path / "outside").exists()
    assert "Command blocked by the harness (git push)" in tools.call("run", json.dumps({"command": "git push"}))
    monkeypatch.setattr(shutil, "which", lambda name: None)  # no bubblewrap here: nothing runs unconfined
    assert "run needs bubblewrap" in tools.call("run", json.dumps({"command": "true"}))


@pytest.mark.skipif(shutil.which("bwrap") is None, reason="needs bubblewrap")
@pytest.mark.parametrize("tool", ["bash", "run"])
def test_a_timeout_in_the_sandbox_kills_every_process_the_command_started(tmp_path, monkeypatch, tool):
    work, forum, scratch = tmp_path / "work", tmp_path / "forum", tmp_path / "scratch"
    for folder in (work, forum, scratch):
        folder.mkdir()
    monkeypatch.setenv(SANDBOX_VARIABLE, str(forum))
    monkeypatch.setenv("TMPDIR", str(scratch))
    tools = Tools(work, "full" if tool == "bash" else "read", ToolsConfig())
    command = "nohup sleep 60 > $TMPDIR/job.log 2>&1 & echo $! > $TMPDIR/job.pid; sleep 60"
    answer = tools.call(tool, json.dumps({"command": command, "timeout": 1}))
    assert answer == "[timed out after 1s and was killed, with every process it started]"
    assert not alive(int((scratch / "job.pid").read_text()), wait=5)  # a session of the sandbox's own kept it alive


def test_without_the_variable_a_command_runs_unconfined(tmp_path, monkeypatch):
    monkeypatch.delenv(SANDBOX_VARIABLE, raising=False)
    (tmp_path / "home").mkdir()
    (tmp_path / "home" / "notes").write_text("mine")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    tools = Tools(tmp_path, "full", ToolsConfig())
    assert "mine" in tools.call("bash", json.dumps({"command": f"cat {tmp_path}/home/notes"}))


def test_the_sandbox_hides_what_is_the_users_own_and_binds_what_it_writes(tmp_path, monkeypatch):
    home, login, private = tmp_path / "home", tmp_path / "claude", tmp_path / "private"
    data = tmp_path / "data0"
    for folder in (home, login, private, data / getpass.getuser(), home / ".config"):
        folder.mkdir(parents=True)
    monkeypatch.setattr(sandbox, "DATA_ROOTS", (str(data),))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(login))
    monkeypatch.setenv(HIDE_VARIABLE, f"{private}:{home}/.config:/does/not/exist")
    assert hidden() == ["/afs", str(home), str(login), str(data / getpass.getuser()), str(private)]
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    monkeypatch.delenv(HIDE_VARIABLE)
    monkeypatch.setenv("HOME", "/afs")  # a home on AFS goes with AFS
    assert hidden() == ["/afs", str(data / getpass.getuser())]
    work = tmp_path / "work"
    work.mkdir()
    argv = bubblewrap(["bash", "-c", "true"], [str(work), "/does/not/exist"])
    assert argv[:3] == ["bwrap", "--ro-bind", "/"] and argv[-4:] == ["--", "bash", "-c", "true"]
    assert argv[argv.index("--bind") : argv.index("--bind") + 3] == ["--bind", str(work), str(work)]
    assert "/does/not/exist" not in argv
    seen = bubblewrap(["true"], [str(tmp_path)], [str(work)])  # read-only inside what it writes: bound last
    end = seen.index("--die-with-parent")
    assert seen[end - 3 : end] == ["--ro-bind", str(work), str(work)] and seen.index("--bind") < end - 3


def test_a_claude_session_is_confined_the_same_way(tmp_path, monkeypatch):
    login = tmp_path / "claude"
    login.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(login))
    monkeypatch.setenv("HOME", "/afs")
    monkeypatch.setattr(sandbox, "DATA_ROOTS", ())
    settings = claude_settings(tmp_path / "work", [str(tmp_path / "forum")])
    confined = settings["sandbox"]
    assert confined["enabled"] and confined["failIfUnavailable"] and not confined["allowUnsandboxedCommands"]
    assert confined["filesystem"]["denyRead"] == ["~/", "/afs/", f"{login}/"]  # the login, for its tools
    assert confined["filesystem"]["allowRead"] == [str(tmp_path / "work"), str(tmp_path / "forum")]
    assert confined["filesystem"]["allowWrite"] == [str(tmp_path / "forum")]
    assert settings["permissions"]["deny"] == ["Read(~/**)", "Read(//afs/**)", f"Read(/{login}/**)"]
