"""`f9-swarm list-all-tools`: every tool of the agents, as their models see it, with its size, after what each kind of
agent carries.
"""

import json
from types import SimpleNamespace

from f9_swarm.agents.tools import MODE_TOOLS, ToolsConfig
from f9_swarm.cli import main as cli
from f9_swarm.cli import tool_list
from f9_swarm.swarm.admin import SPECS as ADMIN_SPECS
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
