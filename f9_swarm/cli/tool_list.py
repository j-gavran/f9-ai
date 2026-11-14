"""`f9-swarm list-all-tools` and `list-all-mcp-tools`: every tool of the swarm's agents, as their models see it, the
definition that goes with each request, with its size; and every tool of the swarm's MCP servers, as each lists it to
Claude Code and VS Code. Each after how much each kind of agent or client carries, so that the tools can be cut to what
they need.
"""

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from f9_swarm.agents.tools import MODE_TOOLS, TOOL_SPECS, ToolsConfig
from f9_swarm.atlas.search import SERVER as ATLAS_SERVER
from f9_swarm.config import Config, config_path
from f9_swarm.swarm.admin import SPECS as ADMIN_SPECS
from f9_swarm.swarm.admin import AdminTools
from f9_swarm.swarm.board import ADMIN_SERVER
from f9_swarm.swarm.client import HubClient
from f9_swarm.swarm.mcp import BoardServer, ToolSet
from f9_swarm.swarm.resources import (
    ASSISTANT_SPECS,
    SOURCE_SPECS,
    AssistantTools,
    ResourceTools,
    atlas_tools,
    tool_schema,
)
from f9_swarm.swarm.tools import LEADERBOARD, REPORTS, SKILL_SPECS, SPECS, STAFF, SwarmTools, board_tools

CHARS_PER_TOKEN = 4  # a rough count of a definition's tokens: a model's own tokenizer makes it exact
YOURS = "f9-swarm"  # the server of `f9-swarm mcp` in your own Claude Code, as the docs add it, and a Claude subagent's
BOARD = "swarm"  # the board's server in the session of a Claude agent of a subforum, as member.py names it
Groups = list[tuple[str, str, dict[str, dict[str, Any]]]]  # each group's title, who has it, and its tools by name


def add_commands(commands: Any, common: argparse.ArgumentParser) -> None:
    """Add `list-all-tools` and `list-all-mcp-tools` to `commands`."""
    commands.add_parser(
        "list-all-tools", parents=[common], help="every tool of the agents, as their models see it, with its size"
    )
    commands.add_parser(
        "list-all-mcp-tools",
        parents=[common],
        help="every tool of the swarm's MCP servers, as Claude Code and VS Code get it, with its size",
    )


def definitions(specs: dict[str, tuple[str, dict[str, Any], list[str]]]) -> dict[str, dict[str, Any]]:
    """Return the definitions of the tools of `specs`, by name, as an agent's model gets them with each request."""
    found = {}
    for name, (description, properties, required) in specs.items():
        found[name] = tool_schema(name, description, {"type": "object", "properties": properties, "required": required})
    return found


def size(found: dict[str, dict[str, Any]]) -> int:
    """Return the characters of the definitions of `found`, as JSON."""
    return sum(len(json.dumps(definition)) for definition in found.values())


def files_of(mode: str) -> dict[str, dict[str, Any]]:
    """Return the definitions of the file tools of `mode`."""
    return definitions({name: TOOL_SPECS[name] for name in MODE_TOOLS[mode]})


def groups_of(atlas: dict[str, dict[str, Any]]) -> Groups:
    """Return the tools of the agents in groups, by who has them, with ATLAS Search's `atlas`: each group's title,
    who has it, and its tools.
    """
    modes = "; ".join(f"{mode}: {', '.join(names) or 'none'}" for mode, names in MODE_TOOLS.items())
    groups = [
        ("File tools", f"every agent, by the mode of its role: {modes}", files_of("full")),
        (
            "The board's",
            "every agent of a subforum: the board, the knowledge base and the code base",
            definitions(SPECS),
        ),
    ]
    for kind, specs in STAFF.items():
        groups.append((f"Tasks of {kind}", f"an agent on a task of {kind}, besides the board's", definitions(specs)))
    reports = {}
    for kind, spec in REPORTS.items():
        reports[f"report, of a task of {kind}"] = definitions({"report": spec})["report"]
    groups.append(("Reports", "an agent on a task, the report of its kind, which ends it", reports))
    groups.append(("Skills", "an agent whose skills give them, such as research", definitions(SKILL_SPECS)))
    groups.append(("The leaderboard", "the roles that moderate or decide", definitions({"leaderboard": LEADERBOARD})))
    groups.append(("The Admin's", "the Admin of a subforum", definitions(ADMIN_SPECS)))
    groups.append(("Without a board", "f9-swarm run, chat and mcp, when you are logged in", definitions(SOURCE_SPECS)))
    groups.append(
        ("f9-swarm mcp's own", "your own Claude Code and VS Code, besides those", definitions(ASSISTANT_SPECS))
    )
    if atlas:
        groups.append(("ATLAS Search", "every agent of a user who added their ATLAS token", atlas))
    return groups


def carried(atlas: dict[str, dict[str, Any]]) -> list[tuple[str, dict[str, dict[str, Any]]]]:
    """Return what each kind of agent carries with each request, with ATLAS Search's `atlas`: who, and its tools."""
    found = [(f"the file tools of mode {mode}", files_of(mode)) for mode in MODE_TOOLS]
    for kind in REPORTS:
        found.append(
            (
                f"an agent of a subforum on a task of {kind}, besides its file tools",
                definitions(board_tools(kind, [kind])),
            )
        )
    found.append(("the Admin of a subforum", definitions(ADMIN_SPECS)))
    found.append(("f9-swarm run and chat, besides the file tools", definitions(SOURCE_SPECS)))
    found.append(("f9-swarm mcp", definitions({**SOURCE_SPECS, **ASSISTANT_SPECS})))
    if atlas:
        found.append(("ATLAS Search, besides, for a user who added their token", atlas))
    return found


def write(heading: str, intro: str, carrying: str, carried: list[tuple[str, dict[str, Any]]], groups: Groups) -> None:
    """Print `heading` and `intro`, what each of `carried` carries with every request under `carrying`, then the tools
    of `groups`, each written once, by its name.
    """
    out = sys.stdout
    out.write(f"# {heading}\n\n{intro} Tokens are counted at {CHARS_PER_TOKEN} characters each.\n\n## {carrying}\n\n")
    for who, found in carried:
        chars = size(found)
        out.write(f"- {who}: {len(found)} tools, {chars} characters, about {chars // CHARS_PER_TOKEN} tokens\n")
    if not any(title == "ATLAS Search" for title, _, _ in groups):
        out.write("- ATLAS Search's tools are not listed: you added no ATLAS token, or ATLAS Search does not answer\n")
    shown: set[str] = set()  # the definitions written, as JSON: one that several groups have is written once
    for title, who, found in groups:
        out.write(f"\n## {title}: {len(found)} tools, {size(found)} characters\n\nFor {who}.\n")
        same = []
        for name, definition in found.items():
            text = json.dumps(definition)
            if text in shown:
                same.append(name)
                continue
            shown.add(text)
            out.write(f"\n### {name}: {len(text)} characters, about {len(text) // CHARS_PER_TOKEN} tokens\n\n")
            out.write(f"```json\n{json.dumps(definition, indent=2, ensure_ascii=False)}\n```\n")
        if same:
            out.write(f"\nAs above: {', '.join(same)}.\n")


def main(args: argparse.Namespace, config: Config) -> int:
    """Print what each kind of agent carries with each request, then every tool, as the agents' models see it."""
    reads = atlas_tools(config)
    atlas = {name: tool_schema(name, text, schema) for name, (text, schema) in (reads.specs if reads else {}).items()}
    write(
        "The tools of F9 Swarm's agents",
        "Each tool as its definition goes with every request to an agent's model; Claude Code gets the same through "
        "MCP, with its parameters as inputSchema.",
        "What each agent carries with every request",
        carried(atlas),
        groups_of(atlas),
    )
    return 0


def listed(tools: ToolSet, server: str) -> dict[str, dict[str, Any]]:
    """Return what the MCP server of `tools` lists, each tool by the name Claude Code gives it on `server`."""
    return {f"mcp__{server}__{entry['name']}": entry for entry in BoardServer(tools).tool_list()}


def mcp_main(args: argparse.Namespace, config: Config) -> int:
    """Print what each client of the swarm's MCP servers carries with each request, then every tool, as its server
    lists it.
    """
    reads = atlas_tools(config)
    nobody = HubClient(0, "")  # the servers' tools are listed here, never called
    folder = Path.cwd()
    yours = listed(AssistantTools(config, config_path(args.config), nobody, reads, folder), YOURS)
    sources = listed(ResourceTools(folder, "none", ToolsConfig(), nobody), YOURS)
    carried = [("your own Claude Code and VS Code, through f9-swarm mcp", yours), ("a subagent on Claude", sources)]
    groups: Groups = [
        ("f9-swarm mcp", f"your own Claude Code and VS Code, as server {YOURS}", yours),
        ("A subagent's", f"a user's subagent on Claude, as server {YOURS}", sources),
    ]
    for kind in REPORTS:
        tools = SwarmTools(folder, "none", ToolsConfig(), nobody, {"kind": kind, "role_kinds": [kind]})
        board = listed(tools, BOARD)
        carried.append((f"a Claude agent of a subforum on a task of {kind}", board))
        groups.append(
            (f"A task of {kind}", f"a Claude agent of a subforum on a task of {kind}, as server {BOARD}", board)
        )
    admin = listed(AdminTools(nobody), ADMIN_SERVER)
    carried.append(("the Admin of a subforum on Claude", admin))
    groups.append(("The Admin's", f"the Admin of a subforum on Claude, as server {ADMIN_SERVER}", admin))
    if reads is not None:  # its own server, which a Claude session reaches itself
        atlas = {}
        for name, (text, schema) in reads.specs.items():
            atlas[f"mcp__{ATLAS_SERVER}__{name}"] = {"name": name, "description": text, "inputSchema": schema}
        carried.append(("ATLAS Search, besides, in a Claude session of a user who added their token", atlas))
        groups.append(
            ("ATLAS Search", f"a Claude session of a user who added their token, as server {ATLAS_SERVER}", atlas)
        )
    write(
        "The tools of F9 Swarm's MCP servers",
        "Each tool as its MCP server lists it to Claude Code or VS Code, under the name Claude Code gives it: mcp__, "
        "the server's name and the tool's. Your own Claude Code names f9-swarm mcp as you added it, f9-swarm in the docs.",
        "What each client carries with every request",
        carried,
        groups,
    )
    return 0
