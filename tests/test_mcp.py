import io
import json
import shutil
import subprocess

import pytest

from f9_ai.agents.sandbox import RUN_VARIABLE, SANDBOX_VARIABLE, run_env
from f9_ai.agents.tools import ToolsConfig
from f9_ai.swarm import branches, mcp
from f9_ai.swarm.admin import TOOLS, AdminTools
from f9_ai.swarm.client import HubClient
from f9_ai.swarm.mcp import BoardServer
from f9_ai.swarm.tools import AGENT_TOOLS, ARXIV_GUIDE, CODE_GUIDE, KNOWLEDGE_GUIDE, SwarmTools


class FakeHub:
    """Stand-in for the hub client: answers a search, records posts and reports."""

    def __init__(self):
        self.posted = []

    def get(self, path, **params):
        if path == "/api/search":
            return [{"id": 3, "type": "finding", "title": "log(0) in the loss", "author": "worker-2"}]
        raise AssertionError(path)

    def post(self, path, data):
        self.posted.append((path, data))
        if path == "/api/decide":
            return {"decisions": [11]}
        return {"id": 9} if path == "/api/posts" else {"post": 10, "status": "review"}


def serve(lines, tmp_path):
    hub = FakeHub()
    tools = SwarmTools(tmp_path, "none", ToolsConfig(), hub, {"id": 1})
    out = io.StringIO()
    BoardServer(tools).serve(io.StringIO("".join(json.dumps(line) + "\n" for line in lines)), out)
    return [json.loads(line) for line in out.getvalue().splitlines()], hub


def test_code_grep_within_a_folder_reaches_the_daemon_with_the_folder(tmp_path, monkeypatch):
    client = HubClient(0, "token", base="http://127.0.0.1:1")
    asked = []

    def answer(method, path, params=None, data=None, timeout=0.0):
        asked.append((method, path, params))
        return "org/tool, main at 1234abcd, 1 matching line:\nsrc/fit.py:2:    return 1"

    monkeypatch.setattr(client, "_call", answer)
    tools = SwarmTools(tmp_path, "none", ToolsConfig(), client, {"id": 1})
    found = tools.call("code_grep", json.dumps({"project": "org/tool", "pattern": "return", "path": "src"}))
    assert found.endswith("src/fit.py:2:    return 1")  # not a clash with the client's own path
    assert asked[-1] == (
        "GET",
        "/api/code/grep",
        {"repo": "org/tool", "pattern": "return", "branch": "", "path": "src"},
    )


def test_the_board_tools_are_served_over_mcp(tmp_path):
    answers, hub = serve(
        [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "board_search", "arguments": {"query": "log"}},
            },
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "report", "arguments": {"outcome": "done", "title": "Clamp", "body": "Checked"}},
            },
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "read_file", "arguments": {"path": "x"}},
            },
            {"jsonrpc": "2.0", "id": 6, "method": "resources/list"},
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {"name": "post", "arguments": {"type": "finding", "title": "Clamp at 1e-7"}},
            },
        ],
        tmp_path,
    )
    assert [answer["id"] for answer in answers] == [1, 2, 3, 4, 5, 6, 7]  # the notification gets no answer
    assert answers[0]["result"]["protocolVersion"] == "2025-03-26"
    told = answers[0]["result"]["instructions"]  # what Claude Code shows of the server when a session starts
    assert (
        told.startswith("Your subforum's board:") and f"{KNOWLEDGE_GUIDE} {ARXIV_GUIDE}" in told and CODE_GUIDE in told
    )
    upfront = {
        tool["name"] for tool in answers[1]["result"]["tools"] if tool.get("_meta") == {"anthropic/alwaysLoad": True}
    }
    assert upfront == {"report", "post", "board_search"}  # loaded at once; the others when Claude searches for them
    assert {tool["name"] for tool in answers[1]["result"]["tools"]} == set(AGENT_TOOLS)  # every agent's, all of them
    assert answers[2]["result"] == {
        "content": [{"type": "text", "text": "#3 [finding] log(0) in the loss (worker-2)"}],
        "isError": False,
    }
    assert answers[3]["result"]["content"][0]["text"].startswith("Your report is in as #10.")
    assert hub.posted[0] == ("/api/report", {"outcome": "done", "title": "Clamp", "body": "Checked", "task": 1})
    assert answers[4]["result"]["isError"] is True  # mode none has no file tools
    assert answers[5]["error"]["code"] == -32601
    assert answers[6]["result"]["content"][0]["text"] == "Posted #9."
    assert hub.posted[1] == (
        "/api/posts",
        {
            "type": "finding",
            "title": "Clamp at 1e-7",
            "body": "",
            "reply_to": None,
            "refs": [],
            "task": 1,
            "topics": [],
        },
    )


def test_the_admin_tools_are_served_over_mcp():
    hub = FakeHub()
    call = {"name": "accept", "arguments": {"posts": [4], "reason": "Verified by a rerun"}}
    lines = [
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": call},
    ]
    out = io.StringIO()
    BoardServer(AdminTools(hub)).serve(io.StringIO("".join(json.dumps(line) + "\n" for line in lines)), out)
    answers = [json.loads(line) for line in out.getvalue().splitlines()]
    assert [tool["name"] for tool in answers[0]["result"]["tools"]] == list(TOOLS)
    upfront = {
        tool["name"] for tool in answers[0]["result"]["tools"] if tool.get("_meta") == {"anthropic/alwaysLoad": True}
    }
    assert upfront == {"start", "wait", "post", "message"}  # loaded at once; the others when Claude searches for them
    assert answers[1]["result"]["content"][0]["text"] == "Accepted; the decisions are posts #11."
    assert hub.posted == [("/api/decide", {"posts": [4], "verdict": "accepted", "reason": "Verified by a rerun"})]


def test_the_work_of_a_claude_worker_is_committed_before_its_report(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "calc.py").write_text("x = 1\n")
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "Start"], check=True)
    directory = tmp_path / "swarm"
    task = {"id": 4, "title": "Make x two"}
    path, branch = branches.worktree(repo, directory, task, "sonnet-1")
    (path / "calc.py").write_text("x = 2\n")  # as Claude Code's Edit leaves it

    class Hub(FakeHub):
        def get(self, path, **params):
            if path.startswith("/api/relay/"):
                return {"tools": {}}  # its owner added no token
            return {"/api/tasks/4": task, "/api/state": {"workdir": str(repo)}, "/api/me": {"name": "sonnet-1"}}[path]

    hub = Hub()
    tools = mcp.tools_of(directory, ["4", str(path), branch], hub)
    assert tools.paths and mcp.sources_of(hub).paths  # a Claude session reads the base's texts where they are
    tools.call("report", json.dumps({"outcome": "done", "title": "x is two", "body": "Set it."}))
    body = hub.posted[-1][1]["body"]
    assert body.startswith("Set it.\n\nChanges: commit ") and f"on branch {branch}" in body
    shown = subprocess.run([*git, "show", f"{branch}:calc.py"], capture_output=True, text=True).stdout
    assert shown == "x = 2\n"  # on its branch, for its review and the Admin's acceptance
    assert mcp.tools_of(directory, ["4"], hub).before_report is None  # a task without a worktree keeps nothing


@pytest.mark.skipif(shutil.which("bwrap") is None, reason="needs bubblewrap")
def test_a_claude_session_in_read_or_write_mode_gets_run_from_its_server(tmp_path, monkeypatch):
    hub = FakeHub()
    tools = SwarmTools(tmp_path, "none", ToolsConfig(), hub, {"id": 1})
    monkeypatch.delenv(RUN_VARIABLE, raising=False)
    assert mcp.checking(tools) is tools  # in full mode its Bash runs the commands: no run
    work = tmp_path / "work"
    work.mkdir()
    (work / "entries.txt").write_text("a\nb\nc\n")
    monkeypatch.setenv(RUN_VARIABLE, str(work))  # the session's working directory, as its config gives it
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    served = mcp.checking(tools)
    names = [schema["function"]["name"] for schema in served.schemas()]
    assert names[-1] == "run" and "report" in names and "run" in served.upfront  # it sees it at once
    lines = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "run", "arguments": {"command": "wc -l < entries.txt; echo x > entries.txt"}}},
    ]  # fmt: skip
    out = io.StringIO()
    BoardServer(served).serve(io.StringIO("".join(json.dumps(line) + "\n" for line in lines)), out)
    text = [json.loads(line) for line in out.getvalue().splitlines()][-1]["result"]["content"][0]["text"]
    assert "3" in text and "Read-only file system" in text and (work / "entries.txt").read_text() == "a\nb\nc\n"
    assert hub.posted == []  # the board heard nothing of it


@pytest.mark.skipif(shutil.which("bwrap") is None, reason="needs bubblewrap")
def test_a_claude_session_in_full_mode_in_the_sandbox_gets_bash_from_its_server(tmp_path, monkeypatch):
    work, scratch, home = tmp_path / "work", tmp_path / "scratch", tmp_path / "home"
    for folder in (work, scratch, home):
        folder.mkdir()
    (home / "secret").write_text("the key")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv(SANDBOX_VARIABLE, str(work))
    for name, value in run_env(work, scratch, bash_seconds=2).items():  # as the session's config gives it
        monkeypatch.setenv(name, value)
    served = mcp.checking(SwarmTools(tmp_path, "none", ToolsConfig(), FakeHub(), {"id": 1}))
    names = [schema["function"]["name"] for schema in served.schemas()]
    assert names[-1] == "bash" and "run" not in names and "bash" in served.upfront
    assert mcp.RUN_GUIDE not in served.instructions()  # the session's own instructions tell it of bash
    said = served.call("bash", json.dumps({"command": f"echo built > out; cat out; cat {home}/secret || echo hidden"}))
    assert "built" in said and "hidden" in said and "the key" not in said and (work / "out").is_file()
    slow = served.call("bash", json.dumps({"command": "sleep 60", "timeout": 600}))
    assert "timed out after 2s" in slow  # the longest a command may take, as its user set it
