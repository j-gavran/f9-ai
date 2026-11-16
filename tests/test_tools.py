import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from conftest import alive

from f9_swarm.agents.tools import MODE_TOOLS, TOOL_SPECS, Tools, ToolsConfig, truncate, wait_reading

KILLED = "[timed out after 1s and was killed, with every process it started]"


@pytest.fixture
def workdir(tmp_path: Path) -> Path:
    (tmp_path / "stats.py").write_text(
        "def mean(xs):\n    return sum(xs) / len(xs)\n\ndef median(xs):\n    return xs\n"
    )
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "notes.txt").write_text("hello\n")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "hidden.txt").write_text("def hidden():\n")
    return tmp_path.resolve()


def call(tools: Tools, tool: str, **arguments: object) -> str:
    return tools.call(tool, json.dumps(arguments))


def test_modes_enable_their_tools(workdir):
    assert Tools(workdir, "none").schemas() == []
    names = [schema["function"]["name"] for schema in Tools(workdir, "full").schemas()]
    assert names == MODE_TOOLS["full"]
    assert "is unknown or disabled" in call(Tools(workdir, "read"), "bash", command="ls")
    assert "is unknown or disabled" in call(Tools(workdir, "read"), "write_file", path="x", content="")
    # The modes without bash check in a sandbox: run, which changes nothing but its scratch.
    assert MODE_TOOLS["read"][-1] == MODE_TOOLS["write"][-1] == "run" and "run" not in MODE_TOOLS["full"]


def test_bad_arguments_are_reported(workdir):
    tools = Tools(workdir, "read")
    assert "not valid JSON" in tools.call("read_file", "{not json")
    assert tools.call("read_file", "[1]") == "Error: arguments must be a JSON object."
    assert call(tools, "read_file", nope="x").startswith("Error: TypeError")


def test_read_file(workdir):
    tools = Tools(workdir, "read")
    out = call(tools, "read_file", path="stats.py", offset=4, limit=1)
    assert out == "     4\tdef median(xs):\n[showing lines 4-4 of 5, use offset and limit for more]"
    assert call(tools, "read_file", path=str(workdir / "stats.py")).endswith("     5\t    return xs")
    assert "past the end" in call(tools, "read_file", path="stats.py", offset=99)
    assert "does not exist" in call(tools, "read_file", path="missing.py")
    assert "is a directory" in call(tools, "read_file", path="sub")
    (workdir / "blob.bin").write_bytes(b"\0\1\2")
    assert call(tools, "read_file", path="blob.bin") == "[binary file, 3 bytes]"


def test_list_dir(workdir):
    (workdir / "dangling").symlink_to(workdir / "nowhere")
    out = call(Tools(workdir, "read"), "list_dir")
    size = (workdir / "stats.py").stat().st_size
    assert out.splitlines()[1:] == [".git/", "sub/", "dangling  (unreadable)", f"stats.py  ({size} B)"]


def test_glob_and_grep_skip_ignored_dirs(workdir):
    tools = Tools(workdir, "read")
    assert call(tools, "glob", pattern="**/*.txt") == "sub/notes.txt"
    assert call(tools, "glob", pattern="*.py") == "stats.py"
    assert call(tools, "glob", pattern="*.rs") == "no matches"
    assert call(tools, "grep", pattern=r"def \w+") == "stats.py:1: def mean(xs):\nstats.py:4: def median(xs):"
    assert call(tools, "grep", pattern="HELLO", ignore_case=True, include="*.txt") == "sub/notes.txt:1: hello"
    assert call(tools, "grep", pattern="def", max_results=1).endswith("[stopped at 1 matches]")
    assert "Invalid regex" in call(tools, "grep", pattern="(")


def test_grep_skips_broken_symlinks(workdir):
    (workdir / "dangling.py").symlink_to(workdir / "nowhere.py")
    assert call(Tools(workdir, "read"), "grep", pattern="def mean") == "stats.py:1: def mean(xs):"


def test_writes_are_confined_to_workdir(workdir, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside")
    (workdir / "link").symlink_to(outside)
    tools = Tools(workdir, "write")
    for path in ("../escape.txt", str(outside / "escape.txt"), "sub/../../escape.txt", "link/escape.txt"):
        assert "is outside the working directory" in call(tools, "write_file", path=path, content="x")
    assert list(outside.iterdir()) == []
    assert call(tools, "write_file", path="a/b.txt", content="x").startswith("created")
    assert (workdir / "a" / "b.txt").read_text() == "x"
    assert tools.changed == {str(workdir / "a" / "b.txt")}
    assert call(Tools(workdir, "write", allow_outside=True), "write_file", path=str(outside / "ok.txt"), content="")


def test_edit_file(workdir):
    tools = Tools(workdir, "write")
    assert "occurs 2 times" in call(tools, "edit_file", path="stats.py", old_string="return", new_string="x")
    assert "was not found" in call(tools, "edit_file", path="stats.py", old_string="nope", new_string="x")
    assert "is empty" in call(tools, "edit_file", path="stats.py", old_string="", new_string="x")
    out = call(tools, "edit_file", path="stats.py", old_string="    return xs\n", new_string="    return sorted(xs)\n")
    assert out.endswith("replaced 1 occurrence(s)")
    assert "return sorted(xs)" in (workdir / "stats.py").read_text()
    out = call(tools, "edit_file", path="stats.py", old_string="xs", new_string="values", replace_all=True)
    assert out.endswith("replaced 5 occurrence(s)")
    assert tools.changed == {str(workdir / "stats.py")}


def test_edit_file_keeps_crlf(workdir):
    (workdir / "crlf.txt").write_bytes(b"a\r\nb\r\n")
    call(Tools(workdir, "write"), "edit_file", path="crlf.txt", old_string="b", new_string="c")
    assert (workdir / "crlf.txt").read_bytes() == b"a\r\nc\r\n"


BLOCKED = [
    "git push origin main", "sudo ls", "cd sub\nsudo ls", "rm -rf /", "rm -rf ~", "rm -rf $HOME/", "reboot",
    "shutdown -h now", "make && poweroff", "ls; halt -p", "systemctl reboot",
]  # fmt: skip


@pytest.mark.parametrize("command", BLOCKED)
def test_bash_guard_blocks(workdir, command):
    assert "blocked by the harness" in call(Tools(workdir, "full"), "bash", command=command)


@pytest.mark.parametrize(
    "command",
    [
        "echo pdflatex -interaction=nonstopmode -halt-on-error talk.tex",  # the flag of LaTeX, no power control
        "echo 'pool.shutdown()'",
        "printf 'shutdown = True\\n' > flags.py && grep -c shutdown flags.py",
        "echo reboot.log halt.txt",
    ],
)
def test_bash_guard_lets_words_of_arguments_through(workdir, command):
    assert call(Tools(workdir, "full"), "bash", command=command).startswith("[exit code 0]")


def test_bash_runs_in_workdir(workdir):
    tools = Tools(workdir, "full")
    assert call(tools, "bash", command="pwd") == f"[exit code 0]\n{workdir}\n"
    assert call(tools, "bash", command=f"rm -rf {workdir}/sub && echo ok") == "[exit code 0]\nok\n"
    assert call(tools, "bash", command="exit 3") == "[exit code 3]"
    assert call(tools, "bash", command="sleep 5", timeout=1) == KILLED
    assert (
        call(Tools(workdir, "full", ToolsConfig(guard=False)), "bash", command="echo sudo") == "[exit code 0]\nsudo\n"
    )


def test_bash_returns_when_bash_ends_and_leaves_its_background_jobs_running(workdir):
    tools = Tools(workdir, "full")
    # `cd && nohup ... &` runs the job in a subshell that holds the output until the job ends: the call used to wait
    # for it until its timeout, which then killed the job, as it did a training of the swarm
    started = time.monotonic()
    command = "cd . && nohup sleep 60 > job.log 2>&1 & echo $! > job.pid; echo started"
    assert call(tools, "bash", command=command, timeout=30) == "[exit code 0]\nstarted\n"
    assert time.monotonic() - started < 10
    job = int((workdir / "job.pid").read_text())
    try:
        assert alive(job)
    finally:
        os.killpg(os.getpgid(job), signal.SIGKILL)
    # what a job in the background writes after bash ended is not waited for
    started = time.monotonic()
    assert call(tools, "bash", command="(sleep 5; echo late) & echo now", timeout=30) == "[exit code 0]\nnow\n"
    assert time.monotonic() - started < 4


def test_bash_reads_a_long_output_whole_and_waits_for_a_command_that_closed_it(workdir):
    tools = Tools(workdir, "full", ToolsConfig(max_output_chars=10**7))
    out = call(tools, "bash", command="seq 1 200000; echo done", timeout=30)  # more than the pipe holds
    assert out.startswith("[exit code 0]\n1\n2\n") and out.endswith("\n199999\n200000\ndone\n")
    assert out.count("\n") == 200002
    closed = "echo before; exec >&- 2>&-; sleep 1; exit 4"
    assert call(tools, "bash", command=closed, timeout=30) == "[exit code 4]\nbefore\n"


def test_what_a_command_wrote_before_it_ended_is_read_after(workdir):
    process = subprocess.Popen(
        ["bash", "-c", "echo done"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True
    )
    process.wait()  # it ended before a look at its output
    assert wait_reading(process, 5) == (b"done\n", True)


def test_a_timeout_kills_the_command_with_every_process_it_started(workdir):
    tools = Tools(workdir, "full")
    command = "nohup sleep 60 > job.log 2>&1 & echo $! > job.pid; echo waiting; sleep 60"
    assert call(tools, "bash", command=command, timeout=1) == f"{KILLED}\nwaiting\n"
    assert not alive(int((workdir / "job.pid").read_text()), wait=5)


def test_the_way_to_leave_a_long_job_running_outlives_the_call_and_its_timeout(workdir):
    assert "`setsid nohup CMD > LOG 2>&1 &`" in TOOL_SPECS["bash"][0]
    # past the task too: its scratch, the TMPDIR of its commands, goes when the task ends
    recipe = "TMPDIR=DIR setsid nohup CMD > LOG 2>&1 &"
    assert f"`{recipe}`" in TOOL_SPECS["bash"][0]
    (workdir / "own").mkdir()
    job = recipe.replace("=DIR", f"={workdir / 'own'}").replace("CMD", "sleep 60").replace("LOG", "job.log")
    assert call(Tools(workdir, "full"), "bash", command=f"{job} echo $! > job.pid; sleep 60", timeout=1) == KILLED
    pid = int((workdir / "job.pid").read_text())
    try:
        assert alive(pid) and os.getsid(pid) == pid
        assert f"TMPDIR={workdir / 'own'}".encode() in Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
    finally:
        os.kill(pid, signal.SIGKILL)


def test_truncate():
    assert truncate("x" * 100, limit=200) == "x" * 100
    out = truncate("a" * 600 + "b" * 400, limit=300)
    assert out.startswith("a" * 200)
    assert out.endswith("b" * 100)
    assert "[... 700 chars omitted ...]" in out


def test_config_limits_apply(workdir):
    tools = Tools(workdir, "full", ToolsConfig(max_output_chars=1000, max_bash_timeout=1, skip_dirs=["sub", ".git"]))
    assert call(tools, "bash", command="sleep 3", timeout=60) == KILLED
    assert "chars omitted" in call(tools, "bash", command="seq 1 2000")
    assert call(tools, "glob", pattern="**/*.txt") == "no matches"
    with pytest.raises(ValueError, match=r"tools\.guard"):
        ToolsConfig(guard="no")


@pytest.mark.parametrize("path", ["/", "..", "~"])
def test_searches_above_the_workdir_are_refused(workdir, path, monkeypatch):
    monkeypatch.setenv("HOME", str(workdir.parent))
    tools = Tools(workdir, "read")
    assert "contains the working directory" in call(tools, "glob", pattern="**/autotuner.py", path=path)
    assert "contains the working directory" in call(tools, "grep", pattern="def", path=path)


def test_focused_searches_outside_the_workdir_still_work(workdir, tmp_path_factory):
    elsewhere = tmp_path_factory.mktemp("site-packages")
    (elsewhere / "plot.py").write_text("def histplot():\n")
    tools = Tools(workdir, "read")
    assert call(tools, "glob", pattern="*.py", path=str(elsewhere)) == str(elsewhere / "plot.py")
    assert call(tools, "grep", pattern="histplot", path=str(elsewhere)).endswith("plot.py:1: def histplot():")


def test_searches_stop_after_the_timeout(workdir):
    for i in range(300):
        (workdir / "sub" / f"f{i}.txt").write_text("needle\n")
    tools = Tools(workdir, "read", ToolsConfig(search_timeout=1e-6))
    assert call(tools, "glob", pattern="*.txt").endswith("[search stopped after 1e-06 s, search a narrower directory]")
    assert call(tools, "grep", pattern="needle").endswith("[search stopped after 1e-06 s, search a narrower directory]")


@pytest.mark.parametrize("command", ["find / -name autotuner.py", "find ~ -name x", "find $HOME -type f"])
def test_bash_guard_blocks_filesystem_wide_find(workdir, command):
    assert "blocked by the harness" in call(Tools(workdir, "full"), "bash", command=command)


def test_bash_allows_a_focused_find(workdir):
    assert call(Tools(workdir, "full"), "bash", command="find . -name stats.py") == "[exit code 0]\n./stats.py\n"


OUTLINED = '''"""A module."""
import os


@dataclass
class Point(Base, metaclass=Meta):
    x: int

    def norm(self, p: float = 2.0) -> float:
        def inner():
            pass
        return 0.0

    @property
    async def later(self):
        pass


def helper(*args, **kwargs):
    pass
'''


def test_outline_python(workdir):
    (workdir / "shapes.py").write_text(OUTLINED)
    assert call(Tools(workdir, "read"), "outline", path="shapes.py").splitlines() == [
        "shapes.py (20 lines)",
        "     5-16     @dataclass class Point(Base, metaclass=Meta)",
        "     9-12       def norm(self, p: float=2.0) -> float",
        "    14-16       @property async def later(self)",
        "    19-20     def helper(*args, **kwargs)",
    ]


def test_outline_markdown_and_errors(workdir):
    (workdir / "notes.md").write_text("# Title\ntext\n```bash\n# not a heading\n```\n## Part\n")
    tools = Tools(workdir, "read")
    assert call(tools, "outline", path="notes.md").splitlines()[1:] == ["     1  # Title", "     6  ## Part"]
    assert "use grep" in call(tools, "outline", path="sub/notes.txt").lower()
    (workdir / "broken.py").write_text("def broken(:\n")
    assert "does not parse as Python" in call(tools, "outline", path="broken.py")
    assert "is not a file" in call(tools, "outline", path="sub")


def test_find_module(workdir):
    tools = Tools(workdir, "read", ToolsConfig(python=sys.executable))
    out = call(tools, "find_module", name="json.decoder")
    assert out.splitlines()[0].endswith(f"{os.sep}json{os.sep}decoder.py")
    assert call(tools, "find_module", name="email").splitlines()[0].endswith(f"email{os.sep}__init__.py")
    assert "installed as pytest " in call(tools, "find_module", name="pytest")
    assert call(tools, "find_module", name="stats").splitlines()[0] == f"stats: {workdir / 'stats.py'}"
    assert "No module named nosuchmodule" in call(tools, "find_module", name="nosuchmodule")
    assert "is not in it" in call(tools, "find_module", name="json.nosuch")
    assert "not a module name" in call(tools, "find_module", name="os; rm -rf x")


def test_find_module_uses_the_project_environment(workdir, monkeypatch):
    monkeypatch.setenv("VIRTUAL_ENV", str(Path(sys.executable).parent.parent))
    assert Tools(workdir, "read")._python() == str(Path(sys.executable).parent / "python")
    monkeypatch.delenv("VIRTUAL_ENV")
    assert Tools(workdir, "read")._python() == "python3"


@pytest.fixture
def repo(workdir):
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x"}
    for command in (["init", "-q", "-b", "main"], ["add", "stats.py"], ["commit", "-q", "-m", "first"]):
        subprocess.run(["git", *command], cwd=workdir, check=True, env={**os.environ, **env})
    (workdir / "stats.py").write_text("changed\n")
    return workdir


def test_git_reads_the_repository(repo):
    tools = Tools(repo, "read")
    assert call(tools, "git", args="status --short").splitlines()[1:] == [" M stats.py", "?? sub/"]
    assert "+changed" in call(tools, "git", args="diff -- stats.py")
    assert call(tools, "git", args="log --format=%s").endswith("first\n")
    assert call(tools, "git", args="show --stat HEAD").startswith("[exit code 0]\ncommit ")
    assert call(tools, "git", args="log nosuchref").startswith("[exit code 128]")
    assert call(tools, "git", args="branch -a").endswith("* main\n")  # it lists branches, to find the work of others
    assert "main" in call(tools, "git", args="branch --list ma*")
    assert "refs/heads/main" in call(tools, "git", args="for-each-ref refs/heads")
    assert call(tools, "git", args="ls-tree -r --name-only main").splitlines() == ["[exit code 0]", "stats.py"]


def test_git_reads_another_repository_with_c(repo, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside").resolve()
    elsewhere = Tools(outside, "read")
    assert call(elsewhere, "git", args=f"-C {repo} log --format=%s").endswith("first\n")  # an absolute path
    relative = f"-C {repo.parent} -C {repo.name} ls-tree --name-only main"  # each -C from the one before
    assert call(elsewhere, "git", args=relative).splitlines()[1:] == ["stats.py"]
    assert "is not a directory" in call(elsewhere, "git", args=f"-C {repo / 'nothing'} status")
    assert "-C needs a directory" in call(elsewhere, "git", args="-C")
    assert "Only these git commands" in call(elsewhere, "git", args=f"-C {repo} commit -m x")


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ("commit -m x", "Only these git commands"),
        ("push", "Only these git commands"),
        ("-c core.pager=sh status", "Only these git commands"),
        ("", "Only these git commands"),
        ("diff --output=/tmp/x", "refused"),
        ("grep -O cat def", "refused"),
        ("diff --ext-diff", "refused"),
        ("log 'unclosed", "Cannot parse"),
        ("branch new-one", "git branch only lists branches"),
        ("branch -D main", "git branch only lists branches"),
        ("branch -m main other", "git branch only lists branches"),
    ],
)
def test_git_refuses_writes_and_programs(repo, args, message):
    assert message in call(Tools(repo, "read"), "git", args=args)
