import io
import json

from f9_swarm.agents.tools import ToolsConfig
from f9_swarm.swarm.admin import SPECS, AdminTools
from f9_swarm.swarm.mcp import BoardServer
from f9_swarm.swarm.tools import SwarmTools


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


def serve(lines, tmp_path, kind="work"):
    hub = FakeHub()
    tools = SwarmTools(tmp_path, "none", ToolsConfig(), hub, {"id": 1, "kind": kind})
    out = io.StringIO()
    BoardServer(tools).serve(io.StringIO("".join(json.dumps(line) + "\n" for line in lines)), out)
    return [json.loads(line) for line in out.getvalue().splitlines()], hub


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
                "params": {"name": "post", "arguments": {"type": "conclusion", "title": "Clamp"}},
            },
        ],
        tmp_path,
    )
    assert [answer["id"] for answer in answers] == [1, 2, 3, 4, 5, 6, 7]  # the notification gets no answer
    assert answers[0]["result"]["protocolVersion"] == "2025-03-26"
    assert {tool["name"] for tool in answers[1]["result"]["tools"]} == {
        "board_search",
        "board_read",
        "post",
        "message",
        "vote",
        "leaderboard",
        "appeal",
        "split_task",
        "report",
    }
    assert answers[2]["result"] == {
        "content": [{"type": "text", "text": "#3 [finding] log(0) in the loss (worker-2)"}],
        "isError": False,
    }
    assert answers[3]["result"]["content"][0]["text"].startswith("Your report is in as #10.")
    assert hub.posted == [("/api/report", {"outcome": "done", "title": "Clamp", "body": "Checked", "task": 1})]
    assert answers[4]["result"]["isError"] is True  # mode none has no file tools
    assert answers[5]["error"]["code"] == -32601
    assert answers[6]["result"]["content"][0]["text"] == (
        "Error: A conclusion is the report of your task: finish with the report tool."
    )  # it comes with a review, through the report


def test_a_review_reports_a_verdict(tmp_path):
    answers, hub = serve(
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "report", "arguments": {"verdict": "endorse", "title": "Holds", "body": "Reran it"}},
            }
        ],
        tmp_path,
        kind="review",
    )
    assert hub.posted[0][1]["outcome"] == "endorse"
    assert not answers[0]["result"]["isError"]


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
    assert [tool["name"] for tool in answers[0]["result"]["tools"]] == list(SPECS)
    assert answers[1]["result"]["content"][0]["text"] == "Accepted; the decisions are posts #11."
    assert hub.posted == [("/api/decide", {"posts": [4], "verdict": "accepted", "reason": "Verified by a rerun"})]
