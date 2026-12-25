"""A task from another user's subforum runs as the user whose runner took it, confined: it sees its work, not
that user's home or AFS.
"""

import getpass
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from conftest import alive

from f9_ai.agents import sandbox
from f9_ai.agents.claude import ClaudeConfig, ClaudeModel, SessionOptions, session_command
from f9_ai.agents.sandbox import HIDE_VARIABLE, SANDBOX_VARIABLE, bubblewrap, claude_settings, hidden
from f9_ai.agents.tools import Tools, ToolsConfig
from f9_ai.config import load_config
from f9_ai.swarm.forums import NAME
from f9_ai.swarm.runner import SCRATCH, Runner

RUNTIME = Path(f"/run/user/{os.getuid()}")  # the user's runtime folder, with the socket of their session's D-Bus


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
def test_a_sandboxed_command_keeps_a_home_in_its_scratch_and_runs_its_users_uv(tmp_path, monkeypatch):
    home, scratch, forum = tmp_path / "home", tmp_path / "scratch", tmp_path / "forum"
    for folder in (home / "bin", scratch, forum):
        folder.mkdir(parents=True)
    (home / "secret").write_text("the key")
    (home / "bin" / "uv").write_text("#!/bin/sh\necho uv of the user\n")  # in the home, which is hidden
    (home / "bin" / "uv").chmod(0o755)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", f"{home / 'bin'}:{os.environ['PATH']}")
    monkeypatch.setenv(SANDBOX_VARIABLE, str(forum))
    monkeypatch.setenv("TMPDIR", str(scratch))
    tools = Tools(forum, "full", ToolsConfig())
    first = tools.call("bash", json.dumps({"command": f"uv; echo cached > ~/cache; echo x > {home}/bin/uv; ls {home}"}))
    assert "uv of the user" in first and "secret" not in first
    assert "cached" in tools.call("bash", json.dumps({"command": "cat ~/cache"}))  # a package cache lasts, say
    assert (scratch / "home" / "cache").is_file() and "uv of the user" in (home / "bin" / "uv").read_text()


def test_the_sandbox_has_the_devices_of_containers_and_gpus(tmp_path, monkeypatch):
    for name in ("fuse", "nvidia0", "nvidiactl", "sda"):
        (tmp_path / name).touch()

    real = Path.glob
    monkeypatch.setattr(Path, "glob", lambda path, pattern: real(tmp_path if path == Path("/dev") else path, pattern))
    command = bubblewrap(["true"], [])
    given = [command[place + 1] for place, word in enumerate(command) if word == "--dev-bind-try"]
    assert given == [str(tmp_path / name) for name in ("fuse", "nvidia0", "nvidiactl")]  # and no disk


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


@pytest.mark.skipif(
    shutil.which("bwrap") is None or not RUNTIME.is_dir() or not any(RUNTIME.iterdir()),
    reason="needs bubblewrap and a runtime folder with something in it",
)
def test_a_sandboxed_command_sees_nothing_of_the_users_runtime_folder(tmp_path, monkeypatch):
    # Through the socket of the session's D-Bus there, `systemd-run --user` would start any command unconfined.
    monkeypatch.setenv(SANDBOX_VARIABLE, str(tmp_path))
    tools = Tools(tmp_path, "full", ToolsConfig())
    out = tools.call("bash", json.dumps({"command": f"echo [$(ls -A {RUNTIME} | wc -l)] [$(ls -A /var/tmp | wc -l)]"}))
    assert "[0] [0]" in out


@pytest.mark.skipif(shutil.which("bwrap") is None, reason="needs bubblewrap")
def test_a_claude_session_of_another_users_task_sees_no_more_than_its_commands(tmp_path, monkeypatch):
    home, login, forum, scratch, install = (tmp_path / name for name in ("home", "claude", "forum", "scratch", "bin"))
    for folder in (home, login, forum / "work", scratch, install):
        folder.mkdir(parents=True)
    (home / "secret").write_text("the key")
    (login / ".credentials.json").write_text("the login")
    ticket = tmp_path / "krb5cc_1234"  # in /tmp, as the Kerberos tickets and the grid proxy of its user are
    ticket.write_text("the ticket")
    (scratch / "notes").write_text("the scratch")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(login))
    monkeypatch.setattr(sandbox, "DATA_ROOTS", ())
    program = install / "2.1.0"  # Claude Code, which shows what it sees: its file tools read anywhere
    program.write_text(
        f"#!/bin/sh\ncat {ticket} || echo no-ticket; cat {home}/secret || echo no-home; cat {scratch}/notes; "
        f"cat {login}/.credentials.json; echo refreshed > {login}/.credentials.json; echo made > made; "
        'echo "[$DISABLE_AUTOUPDATER] [$CLAUDE_CODE_SUBPROCESS_ENV_SCRUB] [$1]"\n'
    )
    program.chmod(0o755)
    (home / "claude").symlink_to(program)  # where its user's PATH finds it, in the home that the sandbox hides
    model = ClaudeModel(name="haiku", family="claude", id="claude-test")
    unconfined = session_command(ClaudeConfig(command=str(home / "claude")), model, "full", None, None, forum / "work")
    assert unconfined[0] == str(home / "claude")  # a task of its user's own
    options = SessionOptions(sandbox=[str(forum), str(scratch)])  # what the runner of another user gives
    command = session_command(ClaudeConfig(command=str(home / "claude")), model, "full", None, options, forum / "work")
    assert command[0] == "bwrap"
    done = subprocess.run(command, cwd=forum / "work", capture_output=True, text=True, timeout=60, check=False)
    assert "the ticket" not in done.stdout and "no-ticket" in done.stdout
    assert "the key" not in done.stdout and "no-home" in done.stdout and "the scratch" in done.stdout
    assert "the login" in done.stdout and (login / ".credentials.json").read_text() == "refreshed\n"  # its own
    assert (forum / "work" / "made").read_text() == "made\n" and "[1] [1] [-p]" in done.stdout


def test_the_scratch_of_a_task_of_a_long_named_subforum_holds_the_sockets_of_claude_codes_sandbox(config_file):
    runner = Runner(load_config(config_file()), None, "")
    runner.scratch = Path(SCRATCH.format(user=getpass.getuser()))  # where a runner has them, unlike a test
    assert runner.scratch_of("hunt/t12") == runner.scratch / "hunt-t12"  # named after its task
    forum = "f" * 64  # as long as the name of a subforum may be
    assert NAME.fullmatch(forum) and not NAME.fullmatch(f"{forum}f")
    first, second = runner.scratch_of(f"{forum}/t1234"), runner.scratch_of(f"{forum}/t1235")
    assert first != second and first.name.startswith("f" * 30)
    # Claude Code's sandbox makes its sockets in TMPDIR, and the path of a socket holds 107 characters at most.
    assert len(str(first / "claude-socks-0123456789abcdef.sock")) <= 107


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
