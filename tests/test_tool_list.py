"""`f9-ai list-all-tools` and `list-all-mcp-tools`: what the agents and the clients of the MCP servers carry with
every request, each tool in a line under who has it, and a tool whole, as its model or client gets it, on asking.
"""

import json
from types import SimpleNamespace

from f9_ai.agents.tools import MODE_TOOLS, ToolsConfig
from f9_ai.cli import main as cli
from f9_ai.cli import tool_list
from f9_ai.config import load_config
from f9_ai.swarm.client import HubClient
from f9_ai.swarm.mcp import BoardServer
from f9_ai.swarm.member import FINISHING
from f9_ai.swarm.resources import AssistantTools
from f9_ai.swarm.tools import SPECS, SwarmTools

FAKE_ATLAS = SimpleNamespace(specs={"aos_search": ("Search ATLAS. More.", {"type": "object", "properties": {}})})


def row(who: str, count: int, chars: int) -> str:
    """Return a line of the table of what each agent or client carries."""
    return f"  {who:<74} {count:>5} {chars // 4:>8,}"


def test_every_agents_tool_shows_in_a_line_under_who_has_it_and_whole_on_asking(
    config_file, monkeypatch, capsys, tmp_path
):
    monkeypatch.setattr(tool_list, "atlas_tools", lambda config: None)  # no ATLAS token
    path = str(config_file())
    assert cli.main(["list-all-tools", "--config", path]) == 0
    out = capsys.readouterr().out
    board = SwarmTools(tmp_path, "read", ToolsConfig(), None, {}).schemas()[len(MODE_TOOLS["read"]) :]
    chars = sum(len(json.dumps(schema)) for schema in board)
    assert row("a subforum's agent, besides its file tools", len(board), chars) + "\n" in out  # every agent the same
    assert "the Admin" not in out  # a Claude Code session: its tools are those of its MCP server
    assert "ATLAS Search's tools are not listed: you added no ATLAS token" in out
    files = " ".join(out[out.index("\nFile tools:") : out.index("tokens\n", out.index("\nFile tools:"))].split())
    assert "by its mode (read has read_file," in files and "write adds write_file, edit_file;" in files
    board_part = out[out.index("\nThe board's:") : out.index("\nThe knowledge base's, to keep it:")]
    for name in SPECS:  # every agent's tools, each in a line, once
        assert board_part.count(f"\n    {name} ") == 1, name
    sent = SwarmTools(tmp_path, "read", ToolsConfig(), None, {}).schemas()
    trace = next(schema for schema in sent if schema["function"]["name"] == "code_trace_path")
    tokens = len(json.dumps(trace)) // 4
    assert (
        f"\n    {'code_trace_path':<32} {tokens:>5}  Trace callers/callees, data flow, or cross-service paths.\n" in out
    )
    assert "\n    report " in out and "\n    knowledge_add " in out
    assert len(max(out.splitlines(), key=len)) <= tool_list.WIDTH  # lines a terminal shows whole
    assert cli.main(["list-all-tools", "--config", path, "code_trace_path"]) == 0
    whole = capsys.readouterr().out
    assert whole.startswith(f"\ncode_trace_path, for The board's: {len(json.dumps(trace)):,} characters")
    assert json.loads(whole[whole.index("{") :]) == trace  # as the agent's model gets it
    assert cli.main(["list-all-tools", "--config", path, "nothing_such"]) == 1
    assert capsys.readouterr().err == "No tool nothing_such.\n"
    assert cli.main(["list-all-tools", "--config", path, "--full"]) == 0
    full = capsys.readouterr().out
    assert full.count("characters, about") > len(SPECS) and "code_trace_path, for The board's" in full
    monkeypatch.setattr(tool_list, "atlas_tools", lambda config: FAKE_ATLAS)  # a user who added their ATLAS token
    assert cli.main(["list-all-tools", "--config", path]) == 0
    out = capsys.readouterr().out
    assert "\nATLAS Search: the agents and subagents of a user who added their ATLAS token: 1 tools" in out
    assert "\n    aos_search " in out and "Search ATLAS.\n" in out and "ATLAS Search's tools are not listed" not in out


def test_every_mcp_tool_shows_under_its_server_with_what_claude_reads_when_a_session_starts(
    config_file, monkeypatch, capsys, tmp_path
):
    monkeypatch.setattr(tool_list, "atlas_tools", lambda config: None)  # no ATLAS token
    path = config_file()
    assert cli.main(["list-all-mcp-tools", "--config", str(path)]) == 0
    out = capsys.readouterr().out
    nobody = HubClient(0, "")
    tools = AssistantTools(load_config(path), path, nobody, None, tmp_path)
    yours = BoardServer(tools).tool_list()
    instructions = tools.instructions()
    upfront = [entry for entry in yours if entry.get("_meta") == {"anthropic/alwaysLoad": True}]
    start = len(instructions) + sum(len(json.dumps(entry)) for entry in upfront)
    start += sum(len(entry["name"]) for entry in yours if entry not in upfront)
    chars = sum(len(json.dumps(entry)) for entry in yours)
    assert row("your own Claude Code and VS Code: f9-ai mcp", len(yours), chars) + f" {start // 4:>13,}\n" in out
    assert "tools   tokens  at its start\n" in out and "the Admin of a subforum on Claude" in out
    assert f"What Claude reads of it when a session starts ({len(instructions):,} characters):" in out
    assert "    | F9 AI: the group's shared sources, models and agents" in out  # its instructions, as Claude reads them
    for name in ("knowledge_search", "code_list_projects", "code_search_graph", "hire_agent"):
        assert f"\n  * {name} " in out, name  # marked: they load at once
    assert "\n    code_trace_path " in out and "\n  * report " in out  # the board's server for a Claude agent
    assert "\n  * start " in out and "\n  * wait " in out  # the Admin's, loaded at once
    assert "As above: knowledge_search, knowledge_read." in out  # the Admin's, as the agents' server had them
    assert "mcp__SERVER__NAME" in out and "mcp__swarm__report" in FINISHING  # as member.py names the board's server
    assert cli.main(["list-all-mcp-tools", "--config", str(path), "mcp__swarm__report"]) == 0  # by Claude Code's name
    whole = capsys.readouterr().out
    board = BoardServer(SwarmTools(tmp_path, "none", ToolsConfig(), nobody, {})).tool_list()
    report = next(entry for entry in board if entry["name"] == "report")
    first = whole[whole.index("{") : whole.index("\n}\n") + 2]
    assert json.loads(first) == report and report["_meta"] == {"anthropic/alwaysLoad": True}
    assert whole.count("report, for Server swarm") == 1
    monkeypatch.setattr(tool_list, "atlas_tools", lambda config: FAKE_ATLAS)  # its own server, and f9-ai mcp's too
    assert cli.main(["list-all-mcp-tools", "--config", str(path)]) == 0
    out = capsys.readouterr().out
    assert (
        "\nATLAS Search's, on the servers of agents and subagents, for a user who added their token: 1 tools" in out
        and "ATLAS Search's tools are not listed" not in out
    )
    assert "aos_describe to pick a scope" in out  # the instructions of f9-ai mcp tell of it
