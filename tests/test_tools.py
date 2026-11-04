import json
from pathlib import Path

import pytest

from local_agents.tools import MODE_TOOLS, Tools, ToolsConfig, truncate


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


def call(tools: Tools, name: str, **arguments: object) -> str:
    return tools.call(name, json.dumps(arguments))


def test_modes_enable_their_tools(workdir):
    assert Tools(workdir, "none").schemas() == []
    names = [schema["function"]["name"] for schema in Tools(workdir, "full").schemas()]
    assert names == MODE_TOOLS["full"]
    assert "is unknown or disabled" in call(Tools(workdir, "read"), "bash", command="ls")
    assert "is unknown or disabled" in call(Tools(workdir, "read"), "write_file", path="x", content="")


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


@pytest.mark.parametrize("command", ["git push origin main", "sudo ls", "rm -rf /", "rm -rf ~", "rm -rf $HOME/"])
def test_bash_guard_blocks(workdir, command):
    assert "blocked by the harness" in call(Tools(workdir, "full"), "bash", command=command)


def test_bash_runs_in_workdir(workdir):
    tools = Tools(workdir, "full")
    assert call(tools, "bash", command="pwd") == f"[exit code 0]\n{workdir}\n"
    assert call(tools, "bash", command=f"rm -rf {workdir}/sub && echo ok") == "[exit code 0]\nok\n"
    assert call(tools, "bash", command="exit 3") == "[exit code 3]"
    assert call(tools, "bash", command="sleep 5", timeout=1) == "[timed out after 1s and was killed]"
    assert (
        call(Tools(workdir, "full", ToolsConfig(guard=False)), "bash", command="echo sudo") == "[exit code 0]\nsudo\n"
    )


def test_truncate():
    assert truncate("x" * 100, limit=200) == "x" * 100
    out = truncate("a" * 600 + "b" * 400, limit=300)
    assert out.startswith("a" * 200)
    assert out.endswith("b" * 100)
    assert "[... 700 chars omitted ...]" in out


def test_config_limits_apply(workdir):
    tools = Tools(workdir, "full", ToolsConfig(max_output_chars=1000, max_bash_timeout=1, skip_dirs=["sub", ".git"]))
    assert call(tools, "bash", command="sleep 3", timeout=60) == "[timed out after 1s and was killed]"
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
