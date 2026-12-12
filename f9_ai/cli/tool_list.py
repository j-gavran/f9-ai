"""`f9-ai list-all-tools` and `list-all-mcp-tools`: what F9 AI's agents, and the clients of its MCP servers, carry
with every request, then each tool in a line under who has it; a tool's whole definition, as its model or client gets
it, when asked by its name, or every one with --full.
"""

import argparse
import json
import sys
import textwrap
from pathlib import Path
from typing import Any

from f9_ai.agents.tools import MODE_TOOLS, TOOL_SPECS, ToolsConfig
from f9_ai.config import Config, config_path
from f9_ai.gitlab import gitlab_tools
from f9_ai.swarm.admin import SPECS as ADMIN_SPECS
from f9_ai.swarm.admin import AdminTools
from f9_ai.swarm.board import ADMIN_SERVER
from f9_ai.swarm.cds import cds_tools
from f9_ai.swarm.client import HubClient
from f9_ai.swarm.indico import indico_tools
from f9_ai.swarm.mcp import BoardServer, ToolSet
from f9_ai.swarm.resources import (
    ASSISTANT_SPECS,
    SOURCE_SPECS,
    AssistantTools,
    ResourceTools,
    atlas_tools,
    tool_schema,
)
from f9_ai.swarm.tools import LEADERBOARD, REPORTS, SKILL_SPECS, SPECS, STAFF, SwarmTools, board_tools

CHARS_PER_TOKEN = 4  # a rough count of a definition's tokens: a model's own tokenizer makes it exact
WIDTH = 120  # of a line of the lists
NAMES = 32  # the column of the tools' names
UPFRONT = {"anthropic/alwaysLoad": True}  # the mark of a tool that a Claude session loads at its start
YOURS = "f9-ai"  # the server of `f9-ai mcp` in your own Claude Code, as the docs add it, and a Claude subagent's
BOARD = "swarm"  # the board's server in the session of a Claude agent of a subforum, as member.py names it
NO_GITLAB = "  GitLab's tools are not listed: you added no GitLab token at f9-ai login.\n"
NO_CDS = "  CDS's tools are not listed: you added no CERN login at f9-ai login.\n"
Tools = dict[str, dict[str, Any]]  # tools by name: each one's definition, as its model or client gets it
Group = tuple[str, Tools, str]  # who has the tools, the tools, and what a client reads of them at a session's start


def add_commands(commands: Any, common: argparse.ArgumentParser) -> None:
    """Add `list-all-tools` and `list-all-mcp-tools` to `commands`."""
    for name, text in (
        ("list-all-tools", "every tool of the agents, as their models see it, with its size"),
        (
            "list-all-mcp-tools",
            "every tool of F9 AI's MCP servers, as Claude Code and VS Code get it, with its size",
        ),
    ):
        command = commands.add_parser(name, parents=[common], help=text)
        command.add_argument("names", nargs="*", help="tools to show whole, as their model gets them: code_trace_path")
        command.add_argument("--full", action="store_true", help="show every tool whole")


def definitions(specs: dict[str, tuple[str, dict[str, Any], list[str]]]) -> Tools:
    """Return the definitions of the tools of `specs`, by name, as an agent's model gets them with each request."""
    found = {}
    for name, (description, properties, required) in specs.items():
        found[name] = tool_schema(name, description, {"type": "object", "properties": properties, "required": required})
    return found


def size(found: Tools) -> int:
    """Return the characters of the definitions of `found`, as JSON."""
    return sum(len(json.dumps(definition)) for definition in found.values())


def files_of(mode: str) -> Tools:
    """Return the definitions of the file tools of `mode`."""
    return definitions({name: TOOL_SPECS[name] for name in MODE_TOOLS[mode]})


def groups_of(atlas: Tools, indico: Tools, gitlab: Tools, cds: Tools) -> list[Group]:
    """Return the tools of the agents in groups, by who has them, with ATLAS Search's `atlas`, Indico's `indico`,
    GitLab's `gitlab` and CDS's `cds`.
    """
    modes: list[str] = []
    before: set[str] = set()
    for mode, names in MODE_TOOLS.items():  # each mode has those of the one before, and more
        more = [name for name in names if name not in before]
        if more:
            modes.append(f"{mode} {'adds' if before else 'has'} {', '.join(more)}")
        before.update(names)
    groups: list[Group] = [
        (f"File tools: every agent, by the mode of its role ({'; '.join(modes)})", files_of("full"), ""),
        ("The board's: every agent of a subforum, with the knowledge base and the code base", definitions(SPECS), ""),
    ]
    for kind, specs in STAFF.items():
        groups.append((f"Tasks of {kind}: an agent on a task of {kind}, besides the board's", definitions(specs), ""))
    reports = {}
    for kind, spec in REPORTS.items():
        reports[f"report ({kind})"] = definitions({"report": spec})["report"]
    groups.append(("Reports: an agent on a task, the report of its kind, which ends it", reports, ""))
    groups.append(("Skills: an agent whose skills give them, such as research", definitions(SKILL_SPECS), ""))
    leaderboard = definitions({"leaderboard": LEADERBOARD})
    groups.append(("The leaderboard: the roles that moderate or decide", leaderboard, ""))
    groups.append(("The Admin's: the Admin of a subforum", definitions(ADMIN_SPECS), ""))
    groups.append(("Without a board: f9-ai run, chat and mcp, when you are logged in", definitions(SOURCE_SPECS), ""))
    groups.append(("f9-ai mcp's own: your Claude Code and VS Code, besides those", definitions(ASSISTANT_SPECS), ""))
    if atlas:
        groups.append(("ATLAS Search: the agents and subagents of a user who added their ATLAS token", atlas, ""))
    if indico:
        groups.append(("Indico: the agents and subagents of a user who added their Indico API token", indico, ""))
    if gitlab:
        groups.append(
            ("GitLab, read only: the agents and subagents of a user who added their GitLab token", gitlab, "")
        )
    if cds:
        groups.append(("CDS: the agents and subagents of a user who added their CERN login", cds, ""))
    return groups


def carried(atlas: Tools, indico: Tools, gitlab: Tools, cds: Tools) -> list[tuple[str, Tools]]:
    """Return what each kind of agent carries with each request, with ATLAS Search's `atlas`, Indico's `indico`,
    GitLab's `gitlab` and CDS's `cds`: who, and its tools.
    """
    found = [(f"file tools of mode {mode}", files_of(mode)) for mode in MODE_TOOLS]
    for kind in REPORTS:
        found.append(
            (f"a subforum's agent on a task of {kind}, besides its file tools", definitions(board_tools(kind, [kind])))
        )
    found.append(("the Admin of a subforum", definitions(ADMIN_SPECS)))
    found.append(("f9-ai run and chat, besides the file tools", definitions(SOURCE_SPECS)))
    found.append(("f9-ai mcp", definitions({**SOURCE_SPECS, **ASSISTANT_SPECS})))
    if atlas:
        found.append(("ATLAS Search, besides, for a user who added their token", atlas))
    if indico:
        found.append(("Indico, besides, for a user who added their API token", indico))
    if gitlab:
        found.append(("GitLab, besides, for a user who added their token", gitlab))
    if cds:
        found.append(("CDS, besides, for a user who added their CERN login", cds))
    return found


def described(definition: dict[str, Any]) -> str:
    """Return the description of `definition`, of an agent's tool or of an MCP server's."""
    return str(definition.get("function", definition).get("description") or "")


def line(text: str, width: int) -> str:
    """Return the first sentence of `text`, on one line of at most `width` characters."""
    text = " ".join(text.split())
    end = text.find(". ")
    first = text[: end + 1] if end >= 0 else text
    return first if len(first) <= width else f"{first[: width - 1].rstrip()}…"


def table(head: str, rows: list[tuple[str, int, int, int | None]], start: str = "") -> None:
    """Print table `rows` under `head`: who, their tools, their tokens, and with `start` the tokens that a session reads
    at its start.
    """
    out = sys.stdout
    out.write(f"{head:<76} {'tools':>5} {'tokens':>8}{f' {start:>13}' if start else ''}\n")
    for who, count, chars, first in rows:
        out.write(f"  {who:<74} {count:>5} {chars // CHARS_PER_TOKEN:>8,}")
        out.write(f" {first // CHARS_PER_TOKEN:>13,}\n" if first is not None else "\n")


def catalog(groups: list[Group], upfront: bool = False) -> None:
    """Print the tools of `groups` in a line each, under who has them, with what a client reads of a group at a
    session's start; a tool that groups before had, as it is, by its name alone. With `upfront`, mark the tools that
    load at a session's start.
    """
    out = sys.stdout
    shown: set[str] = set()  # the definitions written, as JSON
    told: set[str] = set()  # the instructions written
    named: dict[tuple[str, ...], str] = {}  # the lists of tools as above written, with who had them first
    for who, found, instructions in groups:
        head = f"{who}: {len(found)} tools, about {size(found) // CHARS_PER_TOKEN:,} tokens"
        out.write(f"\n{textwrap.fill(head, WIDTH, subsequent_indent='  ')}\n")
        if instructions and instructions not in told:
            told.add(instructions)
            out.write(f"  What Claude reads of it when a session starts ({len(instructions):,} characters):\n")
            for paragraph in instructions.split("\n\n"):
                wrapped = textwrap.wrap(paragraph, WIDTH - 6)
                out.write("".join(f"    | {text}\n" for text in wrapped) + "    |\n")
        same = []
        for name, definition in found.items():
            text = json.dumps(definition)
            if text in shown:
                same.append(name)
                continue
            shown.add(text)
            mark = "* " if upfront and definition.get("_meta") == UPFRONT else "  "
            tokens = len(text) // CHARS_PER_TOKEN
            out.write(f"  {mark}{name:<{NAMES}} {tokens:>5}  {line(described(definition), WIDTH - NAMES - 12)}\n")
        if tuple(same) in named:
            out.write(f"    As above: the same {len(same)} tools as for {named[tuple(same)]}.\n")
        elif same:
            named[tuple(same)] = who
            out.write(
                textwrap.fill(f"As above: {', '.join(same)}.", WIDTH, initial_indent="    ", subsequent_indent="    ")
            )
            out.write("\n")


def whole(groups: list[Group], names: list[str]) -> int:
    """Print the whole definitions of the tools of `groups` named `names`, or of every one without names, each once;
    1 when a name is no tool. A name may be one that Claude Code gives a tool, such as mcp__swarm__report.
    """
    out = sys.stdout
    asked = {name: name.split("__", 2)[-1] if name.startswith("mcp__") else name for name in names}
    shown: set[str] = set()
    found: set[str] = set()
    for who, tools, _ in groups:
        for name, definition in tools.items():
            bare = str(definition.get("function", definition).get("name") or name)
            if names and name not in asked.values() and bare not in asked.values():
                continue
            found.update((name, bare))
            text = json.dumps(definition)
            if text in shown:
                continue
            shown.add(text)
            out.write(f"\n{name}, for {who.split(':')[0]}: {len(text):,} characters, about ")
            out.write(
                f"{len(text) // CHARS_PER_TOKEN:,} tokens\n{json.dumps(definition, indent=2, ensure_ascii=False)}\n"
            )
    missing = [name for name in names if asked[name] not in found]
    if missing:
        sys.stderr.write(f"No tool {', '.join(missing)}.\n")
        return 1
    return 0


def main(args: argparse.Namespace, config: Config) -> int:
    """Print what each kind of agent carries with each request, then every tool in a line, or whole on asking."""
    reads = atlas_tools(config)
    atlas = {name: tool_schema(name, text, schema) for name, (text, schema) in (reads.specs if reads else {}).items()}
    sees = indico_tools(config.indico, config.cern.private())  # with your Indico API token alone
    indico = {name: tool_schema(name, text, schema) for name, (text, schema) in (sees.specs if sees else {}).items()}
    reviews = gitlab_tools(config.gitlab, config.cern.private())  # with your GitLab token alone
    gitlab = {
        name: tool_schema(name, text, schema) for name, (text, schema) in (reviews.specs if reviews else {}).items()
    }
    found = cds_tools(config.cds, config.cern)  # with the ticket of your CERN account alone
    cds = {name: tool_schema(name, text, schema) for name, (text, schema) in (found.specs if found else {}).items()}
    groups = groups_of(atlas, indico, gitlab, cds)
    if args.names or args.full:
        return whole(groups, args.names)
    intro = (
        f"What an agent's model gets with every request, at about {CHARS_PER_TOKEN} characters a token. A tool's "
        "whole definition, as the model gets it: f9-ai list-all-tools NAME, or every one with --full."
    )
    sys.stdout.write(f"The tools of F9 AI's agents\n\n{textwrap.fill(intro, WIDTH)}\n\n")
    rows: list[tuple[str, int, int, int | None]] = [
        (who, len(tools), size(tools), None) for who, tools in carried(atlas, indico, gitlab, cds)
    ]
    table("What each agent carries", rows)
    if not atlas:
        sys.stdout.write(
            "  ATLAS Search's tools are not listed: you added no ATLAS token, or ATLAS Search does not answer.\n"
        )
    if not indico:
        sys.stdout.write("  Indico's tools are not listed: you added no Indico API token at f9-ai login.\n")
    if not gitlab:
        sys.stdout.write(NO_GITLAB)
    if not cds:
        sys.stdout.write(NO_CDS)
    catalog(groups)
    return 0


def listed(tools: ToolSet) -> Tools:
    """Return what the MCP server of `tools` lists, by name."""
    return {entry["name"]: entry for entry in BoardServer(tools).tool_list()}


def at_start(found: Tools, instructions: str) -> int:
    """Return the characters a Claude session reads of the server of `found` at its start: its instructions, the
    tools that load upfront, and the names of the others.
    """
    upfront = {name: entry for name, entry in found.items() if entry.get("_meta") == UPFRONT}
    return len(instructions) + size(upfront) + sum(len(name) for name in found if name not in upfront)


def mcp_main(args: argparse.Namespace, config: Config) -> int:
    """Print what each client of F9 AI's MCP servers carries, then every tool in a line under its server, with
    what Claude reads of the server when a session starts; or tools whole on asking.
    """
    reads = atlas_tools(config)
    sees = indico_tools(config.indico, config.cern.private())  # with your Indico API token alone
    reviews = gitlab_tools(config.gitlab, config.cern.private())  # with your GitLab token alone
    nobody = HubClient(0, "")  # the servers' tools are listed here, never called
    folder = Path.cwd()
    yours_tools = AssistantTools(config, config_path(args.config), nobody, reads, folder)
    yours_tools.indico = sees  # f9-ai mcp lists them when you added a token, as it does
    yours_tools.gitlab = reviews
    yours_tools.cds = cds_tools(config.cds, config.cern)  # with the ticket of your CERN account
    sources_tools = ResourceTools(folder, "none", ToolsConfig(), nobody)
    admin_tools = AdminTools(nobody)
    groups: list[Group] = [
        (
            f"f9-ai mcp, server {YOURS}: your own Claude Code and VS Code",
            listed(yours_tools),
            yours_tools.instructions(),
        ),
        (f"Server {YOURS} of a subagent on Claude", listed(sources_tools), sources_tools.instructions()),
    ]
    rows = [("your own Claude Code and VS Code: f9-ai mcp", groups[0]), ("a subagent on Claude", groups[1])]
    for kind in REPORTS:
        tools = SwarmTools(folder, "none", ToolsConfig(), nobody, {"kind": kind, "role_kinds": [kind]})
        group = (
            f"Server {BOARD} of a Claude agent of a subforum, on a task of {kind}",
            listed(tools),
            tools.instructions(),
        )
        groups.append(group)
        rows.append((f"a subforum's Claude agent on a task of {kind}", group))
    groups.append(
        (f"Server {ADMIN_SERVER} of the Admin of a subforum on Claude", listed(admin_tools), admin_tools.instructions())
    )
    rows.append(("the Admin of a subforum on Claude", groups[-1]))
    # On the board's server of a Claude agent, and a subagent's, whose subforum's owner or user added a token: their
    # calls go to that user's runner, with their token.
    for title, service in (("ATLAS Search", reads), ("Indico", sees), ("GitLab", reviews)):
        if service is not None:
            served = {
                name: {"name": name, "description": text, "inputSchema": schema}
                for name, (text, schema) in service.specs.items()
            }
            groups.append(
                (f"{title}'s, on the servers of agents and subagents, for a user who added their token", served, "")
            )
            rows.append((f"{title}'s, besides, for a user who added their token", groups[-1]))
    if args.names or args.full:
        return whole(groups, args.names)
    intro = (
        "At the start of a session, Claude Code shows Claude a server's instructions and the names of its tools alone, "
        "and loads a tool's description and parameters when Claude searches for it; a tool marked * loads at once. "
        f"Claude Code names a tool mcp__SERVER__NAME. About {CHARS_PER_TOKEN} characters a token. A tool's whole "
        "tools/list entry: f9-ai list-all-mcp-tools NAME, or every one with --full."
    )
    sys.stdout.write(f"The tools of F9 AI's MCP servers\n\n{textwrap.fill(intro, WIDTH)}\n\n")
    lines: list[tuple[str, int, int, int | None]] = []
    for who, (_, found, instructions) in rows:
        lines.append((who, len(found), size(found), at_start(found, instructions)))
    table("What each client carries", lines, "at its start")
    if reads is None:
        sys.stdout.write(
            "  ATLAS Search's tools are not listed: you added no ATLAS token, or ATLAS Search does not answer.\n"
        )
    if sees is None:
        sys.stdout.write("  Indico's tools are not listed: you added no Indico API token at f9-ai login.\n")
    if reviews is None:
        sys.stdout.write(NO_GITLAB)
    if yours_tools.cds is None:
        sys.stdout.write(NO_CDS)
    catalog(groups, upfront=True)
    return 0
