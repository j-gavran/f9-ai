"""`f9-swarm list-all-tools` and `list-all-mcp-tools`: every tool of the agents, as their models see it, and of the
swarm's MCP servers, as each lists it, with its size, after what each kind of agent or client carries.
"""

import json
from types import SimpleNamespace

from f9_swarm.agents.tools import MODE_TOOLS, ToolsConfig
from f9_swarm.cli import main as cli
from f9_swarm.cli import tool_list
from f9_swarm.config import load_config
from f9_swarm.swarm.admin import SPECS as ADMIN_SPECS
from f9_swarm.swarm.client import HubClient
from f9_swarm.swarm.mcp import BoardServer
from f9_swarm.swarm.member import FINISHING
from f9_swarm.swarm.resources import AssistantTools
from f9_swarm.swarm.tools import SPECS, SwarmTools


def test_every_tool_shows_as_its_definition_goes_to_the_model_after_what_each_agent_carries(
    config_file, monkeypatch, capsys, tmp_path
):
    monkeypatch.setattr(tool_list, "atlas_tools", lambda config: None)  # no ATLAS token
    assert cli.main(["list-all-tools", "--config", str(config_file())]) == 0
    out = capsys.readouterr().out
    summary = out[: out.index("\n## File tools")]
    for kind in ("work", "moderate"):  # as an agent of a role of that kind gets them, its file tools aside
        task = {"kind": kind, "role_kinds": [kind]}
        sent = SwarmTools(tmp_path, "read", ToolsConfig(), None, task).schemas()
        board = sent[len(MODE_TOOLS["read"]) :]
        chars = sum(len(json.dumps(schema)) for schema in board)
        assert (
            f"- an agent of a subforum on a task of {kind}, besides its file tools: {len(board)} tools, {chars} "
            f"characters, about {chars // 4} tokens\n"
        ) in summary
    admin = tool_list.size(tool_list.definitions(ADMIN_SPECS))
    assert f"- the Admin of a subforum: {len(ADMIN_SPECS)} tools, {admin} characters" in summary
    assert "- the file tools of mode none: 0 tools, 0 characters" in summary
    assert "ATLAS Search's tools are not listed: you added no ATLAS token" in summary
    board = out[out.index("\n## The board's") : out.index("\n## ", out.index("\n## The board's") + 1)]
    for name in SPECS:  # every agent's tools, each once in its group; the Admin's post, of its own, in the Admin's
        assert board.count(f"\n### {name}: ") == 1, name
    start = out.index("\n### code_trace_path: ")
    shown = out[out.index("```json\n", start) + len("```json\n") : out.index("\n```\n", start)]
    task = {"kind": "work", "role_kinds": ["work"]}
    sent = SwarmTools(tmp_path, "read", ToolsConfig(), None, task).schemas()
    definition = next(schema for schema in sent if schema["function"]["name"] == "code_trace_path")
    assert json.loads(shown) == definition  # as the agent's model gets it
    text = json.dumps(definition)
    assert out[start:].startswith(f"\n### code_trace_path: {len(text)} characters, about {len(text) // 4} tokens\n")
    assert "\n### report, of a task of work: " in out and "report, of a task of rollup" in out  # the same as work's
    assert "\nAs above: " in out and "code_read" in out[out.index("## The Admin's") :]  # named, not written again
    monkeypatch.setattr(
        tool_list,
        "atlas_tools",
        lambda config: SimpleNamespace(specs={"aos_search": ("Search ATLAS.", {"type": "object", "properties": {}})}),
    )  # a user who added their ATLAS token
    assert cli.main(["list-all-tools", "--config", str(config_file())]) == 0
    out = capsys.readouterr().out
    assert "- ATLAS Search, besides, for a user who added their token: 1 tools" in out
    assert "\n## ATLAS Search: 1 tools" in out and "\n### aos_search: " in out and "not listed" not in out


def test_every_tool_of_the_mcp_servers_shows_as_its_server_lists_it_by_the_name_claude_code_gives_it(
    config_file, monkeypatch, capsys, tmp_path
):
    monkeypatch.setattr(tool_list, "atlas_tools", lambda config: None)  # no ATLAS token
    path = config_file()
    assert cli.main(["list-all-mcp-tools", "--config", str(path)]) == 0
    out = capsys.readouterr().out
    summary = out[: out.index("\n## f9-swarm mcp")]
    nobody = HubClient(0, "")
    config = load_config(path)
    yours = BoardServer(AssistantTools(config, path, nobody, None, tmp_path)).tool_list()
    task = {"kind": "work", "role_kinds": ["work"]}
    board = BoardServer(SwarmTools(tmp_path, "none", ToolsConfig(), nobody, task)).tool_list()
    deputy = {"kind": "moderate", "role_kinds": ["moderate"]}  # a role that moderates reads the leaderboard too
    moderating = BoardServer(SwarmTools(tmp_path, "none", ToolsConfig(), nobody, deputy)).tool_list()
    for who, listed in (
        ("a Claude agent of a subforum on a task of moderate", moderating),
        ("your own Claude Code and VS Code, through f9-swarm mcp", yours),
        ("a Claude agent of a subforum on a task of work", board),
    ):
        chars = sum(len(json.dumps(entry)) for entry in listed)
        assert f"- {who}: {len(listed)} tools, {chars} characters, about {chars // 4} tokens\n" in summary, who
    assert "- the Admin of a subforum on Claude: " in summary and "ATLAS Search's tools are not listed" in summary
    start = out.index("\n### mcp__swarm__report: ")  # as member.py names the board's server: mcp__swarm__report
    shown = out[out.index("```json\n", start) + len("```json\n") : out.index("\n```\n", start)]
    assert (
        json.loads(shown) == next(entry for entry in board if entry["name"] == "report")
        and "mcp__swarm__report" in FINISHING
    )
    for name in ("mcp__f9-swarm__start_agent", "mcp__f9-swarm__code_trace_path", "mcp__admin__hire"):
        assert f"\n### {name}: " in out, name
    subagent = out[out.index("\n## A subagent's") : out.index("\n## A task of")]
    assert "\n### " not in subagent and "mcp__f9-swarm__knowledge_read" in subagent  # as f9-swarm mcp lists them
    monkeypatch.setattr(
        tool_list,
        "atlas_tools",
        lambda config: SimpleNamespace(specs={"aos_search": ("Search ATLAS.", {"type": "object", "properties": {}})}),
    )  # a user who added their ATLAS token: its own server, and f9-swarm mcp serves it too
    assert cli.main(["list-all-mcp-tools", "--config", str(path)]) == 0
    out = capsys.readouterr().out
    assert "\n## ATLAS Search: 1 tools" in out and "mcp__atlas__aos_search" in out and "not listed" not in out
    assert "\n### mcp__f9-swarm__aos_search: " in out
