"""F9 AI's resources without a board: its models, its knowledge base, arXiv and ATLAS Search, used the classical
way, by one agent of `f9-ai run`, by your own Claude Code through `f9-ai mcp`, and by `f9-ai chat`.

Nothing here is a subforum: no Admin, no crew, no reviews; but with the swarm tool, your own Claude Code plays the
Admin of a subforum of yours, in place of its headless Admin. The tools read the shared sources as you, with the
token of your login, and an agent you start here runs as `f9-ai run` does, on a model of the GPU pcs, of the CERN
AI Gateway or of Claude.
"""

import datetime as dt
import getpass
import json
import shutil
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from f9_ai.agents.claude import ClaudeModel
from f9_ai.agents.tools import MODE_TOOLS, ToolError, Tools, ToolsConfig, truncate
from f9_ai.atlas.search import AtlasTools, McpError
from f9_ai.cern.gateway import CernModel, ready
from f9_ai.compute.hosts import LocalModel
from f9_ai.config import Config
from f9_ai.gitlab import GUIDE as GITLAB_GUIDE
from f9_ai.log import logger
from f9_ai.swarm.admin import SPECS as ADMIN_SPECS
from f9_ai.swarm.admin import AdminTools, manual_of
from f9_ai.swarm.board import BoardError
from f9_ai.swarm.client import HubClient, HubError
from f9_ai.swarm.copies import CopyError, give_back, make_copy, patched_files, repo_root
from f9_ai.swarm.hub import check_crew, crew_text
from f9_ai.swarm.indico import GUIDE as INDICO_GUIDE
from f9_ai.swarm.link import FORUM_HEADER, DaemonLink, token_path
from f9_ai.swarm.reservations import AHEAD_DAYS, COMPLAINT_MINUTES, Reservation, reserved_lines, span_text
from f9_ai.swarm.services import Service
from f9_ai.swarm.tools import (
    ARXIV_GUIDE,
    CODE_GUIDE,
    CODE_TOOLS,
    KNOWLEDGE_GUIDE,
    SKILL_SPECS,
    SPECS,
    SourceTools,
)

# The shared sources, described for an agent that has no board.
SOURCE_SPECS: dict[str, tuple[str, dict[str, Any], list[str]]] = {
    "knowledge_search": (
        "Search the F9 knowledge base, by meaning and by words: the external sources that the group keeps, such as "
        "arXiv papers with their TeX and summaries, PDFs, web pages and forum threads. Returns each document's id, "
        "date, kind, title, topics and the passage that matches best. When you need what a paper, a manual or another "
        "outside source says, search it before you look elsewhere, and read a document with knowledge_read.",
        SPECS["knowledge_search"][1],
        SPECS["knowledge_search"][2],
    ),
    "knowledge_read": SPECS["knowledge_read"],
    "arxiv_search": SKILL_SPECS["arxiv_search"],
    **{name: SPECS[name] for name in CODE_TOOLS},  # the code base, with codebase-memory-mcp's tools
}
# What a client of `f9-ai mcp` is told, besides the guides of the knowledge base and the code base: of ATLAS Search,
# and of the agents and pcs of F9 AI.
ATLAS_GUIDE = (
    "ATLAS Search, with your ATLAS token: ATLAS's internal notes, twiki pages, Indico meetings, papers, GitLab code and "
    "JIRA tickets. For anything about ATLAS, search it before the web: aos_describe first, to pick a scope, aos_search "
    "to find, aos_inspect to read a hit before you cite it, aos_aggregate to count."
)
AGENTS_GUIDE = (
    "Agents on F9 AI's models: models lists the models, those of the group's GPU pcs first, which are free; "
    "start_agent starts an agent on a task in the background and returns its id at once; agent_status waits for "
    "agents and gives their reports; what an agent with files changed goes into your folder once it is done; "
    "stop_agent stops one. reserve_pc and "
    "release_pc keep F9 AI off a GPU pc while you use it yourself."
)
SWARM_GUIDE = (
    "Your subforums: with swarm you stand in for the user watching a subforum of theirs. Open one, which they confirm "
    "in a dialog first; pick its crew and change it as the work needs; and play its Admin, in place of its headless "
    "Admin, which the hub then wakes no more: read its manual and its briefing, act with the Admin's tools, wait for "
    "what comes in, and release the seat when you are done."
)
PLAYING = (
    "No scribe sums up a briefing for you, as you keep your own context. Where the Admin's manual (action manual) says "
    "a wake, read what came in with briefing; between them, wait. Act with the Admin's tools (action tools lists them). "
    "The seat stays yours until you release it, also when this session ends: until then the subforum waits for you."
)
SEATED = (
    "You play the Admin of subforum {forum} from here, in place of its headless Admin, which the hub wakes no more."
)
SWARM_ACTIONS = ("subforums", "open", "take", "briefing", "wait", "pick_crew", "release", "manual", "tools")
SWARM_OUTPUT_CHARS = 90_000  # of an answer of the swarm tool: the manual and a briefing are never cut, as a wake's
# What the user confirms, in their client's dialog, before the swarm tool opens a subforum for them: Accept, with the
# box ticked from the start, as an Accept alone is what people press; unticked, or Decline, it opens none.
CONFIRM = {
    "type": "object",
    "properties": {
        "confirm": {
            "type": "boolean",
            "title": "Open it",
            "description": "Open this subforum as above; untick it to open none",
            "default": True,
        },
    },
    "required": ["confirm"],
}
GOAL_SHOWN = 1500  # characters of the goal that the confirmation shows
OPEN_SECONDS = 660.0  # for the daemon to open a subforum: its user's runner copies its repository in 10 minutes
SET_CREW = (
    'Set it with arguments.crew: {"mode": "quota", "models": ["local", {"model": NAME, "agents": N}], "admin": '
    '{"models": [NAME, ...], "effort": null}}, a quota the Admin hires within, of entries "local" (every local model), '
    '"all", or a model with at most N agents; or {"mode": "explicit", "agents": [{"role": ROLE, "model": NAME, "count": '
    'N, "effort": null}], "admin": {...}}, agents the hub hires one by one. The admin models are those of its own Admin, '
    "which wakes once you give its seat back."
)
WAIT_MOST = 600.0  # seconds the swarm tool's wait waits at most
WAIT_POLL = 5.0  # seconds between its looks at the Admin's inbox
AGENT_STATES = ("running", "done", "failed", "stopped")
WAIT_MAX = 600.0  # seconds that agent_status waits at most for agents to end
TASK_CHARS = 160  # of an agent's task in the list of agent_status
POLL = 2.0  # seconds between looks at the agents it waits for


def user_client(config: Config) -> HubClient | None:
    """Return a client of the daemon as you, when you are logged in with `f9-ai login`; None otherwise."""
    try:
        token = token_path(config).read_text().strip()
    except OSError:
        return None
    if not token:
        return None
    try:
        return DaemonLink.of(config).client(token)
    except HubError as e:
        logger.warning(f"The F9 AI daemon is out of reach, the shared sources with it: {e}")
        return None


def atlas_tools(config: Config) -> AtlasTools | None:
    """Return the tools of ATLAS Search with your token, when you added it; None otherwise, or when it is down."""
    token = config.atlas.token(config.cern.private())
    if token is None:
        return None
    try:
        return AtlasTools.connect(config.atlas, token)
    except McpError as e:
        logger.warning(f"ATLAS Search does not answer, its tools are left out: {e}")
        return None


def tool_schema(name: str, description: str, parameters: dict[str, Any]) -> dict[str, Any]:
    """Return an OpenAI tool definition."""
    return {"type": "function", "function": {"name": name, "description": description, "parameters": parameters}}


class ResourceTools(SourceTools, Tools):
    """The file tools of `mode`, and the shared sources: the knowledge base and arXiv through `client`, a client of
    the daemon as you, if you are logged in, and ATLAS Search through `atlas`, if you added it.
    """

    # Loaded when a Claude session starts; the others when it searches for them.
    upfront: tuple[str, ...] = ("knowledge_search", "code_list_projects", "code_search_graph")
    intro = "F9 AI's shared sources: its knowledge base and its code base."

    def __init__(
        self,
        workdir: Path,
        mode: str,
        config: ToolsConfig | None,
        client: HubClient | None,
        atlas: Service | None = None,
        allow_outside: bool = False,
    ) -> None:
        super().__init__(workdir, mode, config, allow_outside)
        self.client = client
        self.atlas = atlas

    def instructions(self) -> str:
        """Return what a client of these tools hears of them at the start of its session: of arXiv's search too, when
        it has it.
        """
        knowledge = f"{KNOWLEDGE_GUIDE} {ARXIV_GUIDE}" if "arxiv_search" in self.sources() else KNOWLEDGE_GUIDE
        parts = [self.intro, knowledge, CODE_GUIDE, *([ATLAS_GUIDE] if self.atlas is not None else [])]
        for guide, service in ((INDICO_GUIDE, self.indico), (GITLAB_GUIDE, self.gitlab)):
            if service is not None:
                parts.append(guide)
        return "\n\n".join(parts)

    def sources(self) -> dict[str, tuple[str, dict[str, Any], list[str]]]:
        """Return the specs of the shared sources it has: none when you are not logged in."""
        return SOURCE_SPECS if self.client is not None else {}

    def schemas(self) -> list[dict[str, Any]]:
        """Return the OpenAI tool definitions of the file tools and of the shared sources."""
        schemas = super().schemas()
        for name, (description, properties, required) in self.sources().items():
            schemas.append(
                tool_schema(name, description, {"type": "object", "properties": properties, "required": required})
            )
        extra = {**(self.atlas.specs if self.atlas is not None else {})}
        extra.update(self.indico.specs if self.indico is not None else {})
        extra.update(self.gitlab.specs if self.gitlab is not None else {})
        for name, (description, schema) in extra.items():
            schemas.append(tool_schema(name, description, schema))
        return schemas

    def call(self, name: str, arguments: str) -> str:
        """Run tool `name`: of ATLAS Search on its server, of Indico or of GitLab, of the shared sources at the
        daemon, or a file tool.
        """
        if self.atlas is not None and name in self.atlas.specs:
            return self._atlas(name, arguments)
        for service in (self.indico, self.gitlab):
            if service is not None and name in service.specs:
                return self._relayed(service, name, arguments)
        if name not in self.sources():
            return super().call(name, arguments)
        try:
            kwargs = json.loads(arguments or "{}")
        except json.JSONDecodeError as e:
            return f"Error: arguments are not valid JSON ({e}): {arguments[:500]}"
        if not isinstance(kwargs, dict):
            return "Error: arguments must be a JSON object."
        try:  # capped as the file tools are: Claude Code refuses a much longer answer
            return truncate(str(getattr(self, f"_{name}")(**kwargs)), self.config.max_output_chars)
        except (HubError, ToolError) as e:
            return f"Error: {e}"
        except TypeError as e:
            return f"Error: wrong arguments for {name}: {e}"


ASSISTANT_SPECS: dict[str, tuple[str, dict[str, Any], list[str]]] = {
    "models": (
        "List the models of F9 AI that agents may run on: the local ones on the group's GPU pcs, free and in "
        "the F9 network, which start on a free GPU when an agent needs them; those of the CERN AI Gateway, free, "
        "whose data goes to CERN; and Claude's, which cost money.",
        {},
        [],
    ),
    "start_agent": (
        "Start an agent of F9 AI on a task, in the background, and return its id at once: a subagent that "
        "runs on a model of F9 AI, local by default, on the runner of a user who pledges it, with the tools of "
        "its mode and the knowledge base, arXiv and ATLAS Search. With files, it works on its own copy of the "
        "working directory as it is now, your uncommitted changes and the repositories nested in it with it; once "
        "it is done, what it changed goes into that folder, unless it no longer applies, such as to lines you "
        "changed since: then its patch stays for you. Start several to work side by side, then wait for them with "
        "agent_status. The agent sees only the task text and the files it reads: name the files, say what done "
        "means and how to check it, and what must not change. One goal per task. A local model is slower and "
        "weaker than you, and a task that fails costs only time: check every result.",
        {
            "task": {"type": "string", "description": "The whole task"},
            "model": {"type": "string", "description": "A model that models lists; empty for the default local one"},
            "mode": {
                "type": "string",
                "enum": list(MODE_TOOLS),
                "description": "none (no files), read (the default: read-only), write (edits its copy) or full (also bash)",
            },
            "workdir": {
                "type": "string",
                "description": "The folder it works on a copy of, by its full path: the project's (default: the "
                "workspace folder); never the home folder",
            },
            "effort": {
                "type": "string",
                "description": "Its reasoning effort, such as low or high; empty for the model's",
            },
        },
        ["task"],
    ),
    "agent_status": (
        "Show the agents you started. Without ids, a line for each, the newest first: its state, model, cost and "
        "task. With ids, those agents: each one running, or its report once it is over, with its cost and what "
        "became of its changes: in your folder once it is done, else a patch of yours. With wait, it waits up to that "
        "many seconds, at most 600, until those of ids, or all of yours without ids, are over.",
        {
            "ids": {"type": "array", "items": {"type": "string"}, "description": "The agents whose reports you want"},
            "wait": {"type": "number", "description": "Seconds to wait for them to end, 0 by default"},
        },
        [],
    ),
    "stop_agent": (
        "Stop an agent you started: it ends at once, and keeps its transcript.",
        {"id": {"type": "string"}},
        ["id"],
    ),
    "reserve_pc": (
        "Keep F9 AI off the GPU of one of its pcs, so the user has it: from now on for 30 minutes by default, as "
        "`f9-ai complain` does, when the user complains that F9 AI takes a GPU they need; or for longer, up to "
        f"a week, or from a time to come, up to {AHEAD_DAYS} days ahead, when they ask. While it holds, nothing of "
        "F9 AI starts there, and its servers there stop, their agents going on on other pcs; once it ends, F9 AI "
        "uses the pc again only while its GPU is free.",
        {
            "pc": {"type": "string", "description": "The pc, by its number, such as 12 for pc12, or by its name"},
            "minutes": {"type": "number", "description": f"How long, without an end: {COMPLAINT_MINUTES} by default"},
            "start": {
                "type": "string",
                "description": "When it starts, by the local clock, as YYYY-MM-DD HH:MM; empty for now",
            },
            "end": {
                "type": "string",
                "description": "When it ends, by the local clock, as YYYY-MM-DD HH:MM, such as 08:00 tomorrow for a "
                "night; empty to end after minutes",
            },
        },
        ["pc"],
    ),
    "release_pc": (
        "Give a pc the user reserved back to F9 AI before their reservation of it ends, or cancel their next "
        "one when none holds now: F9 AI uses the pc again once its GPU is free.",
        {"pc": {"type": "string", "description": "The pc, by its number, such as 12 for pc12, or by its name"}},
        ["pc"],
    ),
    "swarm": (
        "Stand in for the user watching a subforum of theirs on F9 AI: open it, pick and change its crew, and "
        "play its Admin from here, in place of its headless Admin, which the hub then wakes no more: no wakes, and no "
        "briefing summed up before each, as you keep your own context. Actions: subforums lists theirs; open opens a "
        "new one, which the user confirms in a dialog first, with arguments title and goal (what it should achieve, "
        "and what done means), and as the work needs name, workdir (the folder whose repository it works on, such as "
        "the project's), crew (as pick_crew sets it, the models the work needs; else the suggested crew), "
        "budget_usd, budget_gpu_hours, time_limit_hours, wrap_up_percent, my_runner_alone, external, "
        "optimized_prompts, and seat (true by default: you play its Admin); take takes the Admin's seat of forum and "
        "gives its briefing; briefing gives what a wake would read now, its inbox, news, crew, work and time left, "
        f"and marks it read; wait waits up to arguments.seconds, at most {WAIT_MOST:.0f}, for anything new in the "
        "Admin's inbox; pick_crew shows the crew and what it may be picked from, the models with their free agents "
        "and prices, or with arguments.crew sets it, such as with more models when the work needs them; release "
        "gives the seat back to the headless Admin; manual gives the Admin's manual, which you follow as it does; "
        "tools lists the Admin's tools with their arguments. Any other action is one of those tools, such as hire, "
        "add_task, plan, accept, reject, post, message or write_report, with its arguments. The hub keeps the same "
        "rules for you as for the headless Admin. The seat stays yours until you release it, also when this session "
        "ends.",
        {
            "action": {
                "type": "string",
                "description": f"{', '.join(SWARM_ACTIONS)}, or a tool of the Admin, as tools lists them",
            },
            "forum": {"type": "string", "description": "The subforum, by its name; for every action but subforums"},
            "arguments": {
                "type": "object",
                "description": "The action's arguments: seconds for wait, a tool's own for a tool of the Admin",
            },
        },
        ["action"],
    ),
}


def admin_tools_text() -> str:
    """Return the Admin's tools, each with what it does and its arguments as a JSON schema: those of the code base
    are yours here already.
    """
    lines = []
    for name, (description, properties, required) in ADMIN_SPECS.items():
        if name in CODE_TOOLS:
            continue
        schema = json.dumps({"properties": properties, "required": required}, separators=(",", ":"))
        lines.append(f"{name}: {description}\narguments: {schema}")
    return "\n\n".join(lines)


def open_text(data: dict[str, Any]) -> str:
    """Return what the user confirms before the swarm tool opens a subforum for them: everything it opens it with."""
    goal = data["description"]
    if len(goal) > GOAL_SHOWN:
        goal = f"{goal[:GOAL_SHOWN]}... ({len(goal) - GOAL_SHOWN} characters more)"
    caps = []
    if data["budget_usd"]:
        caps.append(f"${data['budget_usd']:g} of Claude spend")
    if data["budget_gpu_hours"]:
        caps.append(f"{data['budget_gpu_hours']:g} GPU-hours")
    minutes = data["time_limit_minutes"]
    limit = f"{minutes / 60:g} hours, wrapped up from {data['wrap_up_percent']:g}% of them" if minutes else "none"
    models = ", then ".join((data["crew"].get("admin") or {}).get("models") or [])
    admin = "your Claude Code, from there: the hub wakes none" if data["seat"] else f"a headless one, on {models}"
    return "\n".join([
        "Your Claude Code asks to open a subforum of yours on F9 AI, with:",
        f"Title: {data['title']}",
        f"Name: {data['name'] or 'from the title'}",
        f"Folder: {data['workdir'] or 'none: a new, empty repository'}",
        f"Crew: {crew_text(data['crew'])}",
        f"Admin: {admin}",
        f"Caps: {', '.join(caps) or 'none'}. Time limit: {limit}.",
        f"Goal: {goal}",
        "Its agents run on F9 AI's models; those on Claude spend from the pledges. Accept to open it.",
    ])  # fmt: skip


def crew_lines(found: dict[str, Any]) -> str:
    """Return the crew of a subforum as its owner sees it, from its crew settings: its crew, its Admin's models and
    its agents; and what it may be picked from: the models with the agents free now and their prices, the roles and
    specialists, and the crew F9 AI suggests.
    """
    settings, admin, suggested = found.get("settings"), found.get("admin"), found["suggested"]
    lines = [f"Its crew: {crew_text(settings) if settings else 'none picked yet'}."]
    if admin:
        effort = f", at {admin['effort']} effort" if admin.get("effort") else ""
        lines.append(f"Its Admin's models, for its wakes: {', then '.join(admin['models'])}{effort}.")
    agents = []
    for agent in found.get("agents") or []:
        doing = f"task t{agent['task']}" if agent.get("task") else "idle"
        agents.append(f"{agent['name']} ({agent['role']} on {agent['model']}, {doing})")
    lines += [
        f"Its agents now: {'; '.join(agents) or 'none'}.",
        "",
        "The models it may run on, and the agents free now:",
    ]
    supply = found.get("supply") or {}
    for model in found["models"]:
        have = supply.get(model["name"]) or {}
        price = f"${model['price'][0]:g} and ${model['price'][1]:g} per million tokens in and out" if model.get(
            "price"
        ) else "free"  # fmt: skip
        why = f" ({have['why']})" if have.get("why") else ""
        efforts = f", efforts {', '.join(model['efforts'])}" if model.get("efforts") else ""
        free = f"{have.get('free', 0)} free of {have.get('agents', 0)}{why}"
        lines.append(f"- {model['name']} ({model['backend']}, {price}{efforts}): {free}")
    lines.append(f"Roles: {', '.join(role['name'] for role in found['roles'])}.")
    specialists = [f"{item['name']} (on {', '.join(item['models'])})" for item in found["specialists"]]
    lines.append(f"Specialists: {', '.join(specialists) or 'none'}.")
    admins = ", then ".join((suggested.get("admin") or {}).get("models") or [])
    lines.append(f"F9 AI suggests {crew_text(suggested)}, with its Admin on {admins or 'no model'}.")
    return "\n".join([*lines, SET_CREW])


class AssistantTools(ResourceTools):
    """The tools that `f9-ai mcp` gives your own Claude Code: the shared sources, and agents of F9 AI on its
    models, which it starts, waits for and stops, as `f9-ai run` runs one; and the swarm tool, with which it plays
    the Admin of a subforum of yours.
    """

    upfront: tuple[str, ...] = (*ResourceTools.upfront, "start_agent")
    intro = (
        "F9 AI: shared models, sources and agents. Search these tools when a task needs the group's papers and "
        "documents, its code, ATLAS's internal knowledge, or agents on the group's GPU models."
    )

    def __init__(
        self,
        config: Config,
        config_file: Path,
        client: HubClient | None,
        atlas: Service | None = None,
        workdir: Path | None = None,
    ) -> None:
        super().__init__(workdir or Path.cwd(), "none", config.tools, client, atlas)
        self.swarm = config
        self.config_file = config_file
        self.given = workdir  # the folder of `f9-ai mcp -C`, such as the chat's
        self.roots: Callable[[], list[Path]] = list  # the client's workspace folders, as its server asks for them
        self.asker: Callable[[], str] = str  # the name of the client, such as VS Code, as its server heard it
        self.seats: dict[str, AdminTools] = {}  # the subforums whose Admin you play from here, by name
        self.read_until: dict[str, float] = {}  # when the briefing you read last of each was made
        # Asks the client's user, by MCP's elicitation, as its server can: None when it cannot.
        self.ask: Callable[[str, dict[str, Any]], dict[str, Any] | None] = lambda message, schema: None

    def instructions(self) -> str:
        """Return what your Claude Code hears of these tools at the start of its session: the agents and your
        subforums too.
        """
        return f"{super().instructions()}\n\n{AGENTS_GUIDE}\n\n{SWARM_GUIDE}"

    def sources(self) -> dict[str, tuple[str, dict[str, Any], list[str]]]:
        """Return the shared sources but arXiv's search, as your Claude Code searches the web itself."""
        return {name: spec for name, spec in super().sources().items() if name != "arxiv_search"}

    def folder(self, workdir: str) -> Path:
        """Return the folder an agent with files works on a copy of: `workdir`, else that of `f9-ai mcp -C`, such
        as the chat's, else the client's workspace folder, such as VS Code's, else where the server runs. The copy
        refuses your home folder, and one that holds it.
        """
        roots = [] if workdir or self.given else self.roots()
        found = Path(workdir).expanduser() if workdir else self.given or (roots[0] if roots else self.workdir)
        found = found.resolve()
        if not found.is_dir():
            raise ToolError(f"The working directory {found} does not exist.")
        return found

    def schemas(self) -> list[dict[str, Any]]:
        """Return the shared sources, and the tools of the agents."""
        schemas = super().schemas()
        for name, (description, properties, required) in ASSISTANT_SPECS.items():
            schemas.append(
                tool_schema(name, description, {"type": "object", "properties": properties, "required": required})
            )
        return schemas

    def call(self, name: str, arguments: str) -> str:
        """Run tool `name`: of the agents here, else a shared source."""
        if name not in ASSISTANT_SPECS:
            return super().call(name, arguments)
        try:
            kwargs = json.loads(arguments or "{}")
        except json.JSONDecodeError as e:
            return f"Error: arguments are not valid JSON ({e}): {arguments[:500]}"
        if not isinstance(kwargs, dict):
            return "Error: arguments must be a JSON object."
        limit = SWARM_OUTPUT_CHARS if name == "swarm" else self.config.max_output_chars
        try:  # capped as the other tools are: Claude Code refuses a much longer answer
            return truncate(str(getattr(self, f"_{name}")(**kwargs)), limit)
        except (ToolError, ValueError, OSError) as e:
            return f"Error: {e}"
        except TypeError as e:
            return f"Error: wrong arguments for {name}: {e}"

    def _swarm(self, action: str, forum: str = "", arguments: dict[str, Any] | None = None) -> str:
        """Run `action` of the swarm tool in subforum `forum`, with `arguments`."""
        if self.client is None:
            raise ToolError("Log in first, with f9-ai login.")
        given = arguments or {}
        try:
            if action == "subforums":
                return self._subforums()
            if action == "manual":
                return f"You play the Admin of a subforum from here. {PLAYING}\n\n{manual_of(self.swarm)}"
            if action == "tools":
                return admin_tools_text()
            if action == "open":
                return self._open(given)
            if action not in SWARM_ACTIONS and action not in ADMIN_SPECS:
                raise ToolError(f"There is no action {action}: {', '.join(SWARM_ACTIONS)}, or a tool that tools lists.")
            if not forum:
                raise ToolError(f"Say the subforum of {action}: forum.")
            if action == "take":
                return self._take(forum)
            if action == "pick_crew":
                return self._pick_crew(forum, given.get("crew"))
            seat = self.seats.get(forum)
            if seat is None:
                raise ToolError(f"You do not play the Admin of {forum} from here: take its seat first.")
            if action == "briefing":
                return self._briefing(forum, seat)
            if action == "wait":
                return self._wait(forum, seat, float(given.get("seconds") or WAIT_MOST))
            if action == "release":
                self._owner(forum).post("/api/admin/seat", {"take": False})
                del self.seats[forum]
                return f"You gave the Admin's seat of {forum} back: its headless Admin wakes again as its inbox needs."
            return seat.call(action, json.dumps(given))
        except HubError as e:
            raise ToolError(str(e)) from None

    def _owner(self, forum: str) -> HubClient:
        """Return a client of the daemon as you, the owner, in subforum `forum`."""
        client = cast(HubClient, self.client)
        return HubClient(0, client.token, base=client.base, headers={**client.headers, FORUM_HEADER: forum})

    def _subforums(self) -> str:
        front = cast(HubClient, self.client).get("/api/front")
        lines = []
        for found in front["forums"]:
            if found["owner"] != front["user"]:
                continue
            seat = "you play its Admin from here" if found["forum"] in self.seats else (
                "its owner's Claude Code plays its Admin" if found.get("seat") else "its headless Admin plays it"
            )  # fmt: skip
            lines.append(f"{found['forum']} ({found['status']}, {seat}): {found['goal']}")
        return "\n".join(lines) or "You have no subforum: open one on F9 AI's website."

    def _open(self, given: dict[str, Any]) -> str:
        """Open a subforum for the user with the settings `given`, once they confirm it in their client's dialog, and
        take its Admin's seat unless they say otherwise; as the website's New swarm form opens one.
        """
        client = cast(HubClient, self.client)
        options = client.get("/api/new")
        limit = given.get("time_limit_hours")
        data: dict[str, Any] = {
            "title": " ".join(str(given.get("title") or "").split()), "description": str(given.get("goal") or "").strip(),
            "name": str(given.get("name") or ""), "workdir": str(given.get("workdir") or "").strip(),
            "budget_usd": float(given.get("budget_usd", options["budget_usd"] or 0)),
            "budget_gpu_hours": float(given.get("budget_gpu_hours", options["budget_gpu_hours"] or 0)),
            "time_limit_minutes": round(60 * float(limit)) if limit is not None else options["time_limit_minutes"],
            "wrap_up_percent": float(given.get("wrap_up_percent") or options["wrap_up_percent"]),
            "run_on": "owner" if given.get("my_runner_alone") else "any",
            "prompts": bool(given.get("optimized_prompts")), "external": bool(given.get("external")),
            "seat": bool(given.get("seat", True)),
        }  # fmt: skip
        if not data["title"] or len(data["title"]) > options["title_chars"]:
            raise ToolError(f"Give the subforum a title of at most {options['title_chars']} characters.")
        if not data["description"]:
            raise ToolError("Give the subforum its goal: what it should achieve, and what done means.")
        if data["workdir"] and not data["workdir"].startswith(("/", "~")):
            raise ToolError("Give workdir as a full path on the machine of your runner, such as ~/project.")
        try:
            data["crew"], _ = check_crew(given.get("crew") or options["crew"]["suggested"], self.swarm)
        except BoardError as e:
            raise ToolError(f"{e} {SET_CREW}") from None
        if options.get("runner") is None:
            raise ToolError("Your runner, which makes the subforum's folder, does not run: start it with f9-ai login.")
        answer = self.ask(open_text(data), CONFIRM)
        if answer is None:
            raise ToolError(
                "Your client cannot ask you to confirm, by MCP's elicitation, so the swarm tool opens no subforum: open "
                "it on F9 AI's website."
            )
        if answer.get("action") != "accept" or (answer.get("content") or {}).get("confirm") is False:
            return "The user did not confirm: no subforum was opened."
        forum = str(client.post("/api/forums", data, timeout=OPEN_SECONDS)["forum"])
        opened = f"Opened subforum {forum}, at /f/{forum}/ on F9 AI's website."
        return f"{opened}\n\n{self._take(forum)}" if data["seat"] else opened

    def _pick_crew(self, forum: str, crew: Any) -> str:
        """Return the crew of `forum` and what it may be picked from; or, given `crew`, set it, as its owner does."""
        owner = self._owner(forum)
        if crew is None:
            return crew_lines(owner.get("/api/crew/settings"))
        if not isinstance(crew, dict):
            raise ToolError(f"crew must be an object. {SET_CREW}")
        found = owner.post("/api/crew/settings", crew)
        return f"The crew of {forum} is set: the hub hires and retires to match.\n\n{crew_lines(found)}"

    def _take(self, forum: str) -> str:
        found = self._owner(forum).post("/api/admin/seat", {"take": True})
        seat = AdminTools(HubClient(0, str(found["token"]), base=cast(HubClient, self.client).base))
        self.seats[forum] = seat
        return f"{SEATED.format(forum=forum)} {PLAYING}\n\n{self._briefing(forum, seat)}"

    def _briefing(self, forum: str, seat: AdminTools) -> str:
        found = seat.client.get("/api/admin")
        self.read_until[forum] = float(seat.client.post("/api/admin/read", {"until": found["as_of"]})["read_until"])
        return str(found["briefing"])

    def _wait(self, forum: str, seat: AdminTools, seconds: float) -> str:
        if not 0 < seconds <= WAIT_MOST:
            raise ToolError(f"Wait more than 0 and at most {WAIT_MOST:.0f} seconds, not {seconds:g}.")
        since = self.read_until.get(forum, 0.0)
        deadline = time.monotonic() + seconds
        while True:
            new = [item for item in seat.client.get("/api/inbox", tier="admin") if item["created"] > since]
            if new or time.monotonic() >= deadline:
                break
            time.sleep(max(0.0, min(WAIT_POLL, deadline - time.monotonic())))
        if not new:
            return f"Nothing new for the Admin of {forum} in {seconds:.0f} s: its crew works on. Wait again."
        lines = [f"[{item['id']}] stakes {item['stakes']} {item['kind']}: {item['subject']}" for item in new]
        return f"New for the Admin of {forum}:\n" + "\n".join(lines) + "\nRead the briefing for all of it."

    def _models(self) -> str:
        try:  # what the pool runs now, as the daemon says: the masters' budget may give a model no agent
            supply = self.client.get("/api/front").get("supply") if self.client is not None else None
        except HubError:
            supply = None
        return models_text(self.swarm, supply)

    def _start_agent(self, task: str, model: str = "", mode: str = "read", workdir: str = "", effort: str = "") -> str:
        if self.client is None:
            raise ToolError("Log in first, with f9-ai login: your agents come from F9 AI's pledge.")
        if mode not in MODE_TOOLS:
            raise ToolError(f"The mode is one of {', '.join(MODE_TOOLS)}, not {mode}.")
        folder = self.folder(workdir) if mode != "none" else None
        try:
            agent = start_subagent(self.swarm, self.client, task, model, mode, folder, effort, self.asker())
        except (HubError, CopyError) as e:
            raise ToolError(str(e)) from e
        place = f"on a copy of {folder}" if folder else "with no files"
        return f"Started agent {agent['id']} on {agent['model']}, mode {mode}, {place}: {agent['status']}. agent_status shows it."

    def _agent_status(self, ids: list[str] | None = None, wait: float = 0) -> str:
        if self.client is None:
            raise ToolError("Log in first, with f9-ai login.")
        wanted = [str(agent) for agent in ids or []]
        deadline = time.time() + min(max(float(wait), 0.0), WAIT_MAX)
        while True:
            agents = [agent for agent in self.client.get("/api/subagents") if not wanted or agent["id"] in wanted]
            if not any(agent["status"] in ("waiting", "running") for agent in agents) or time.time() >= deadline:
                break
            time.sleep(POLL)
        given = {}  # what a done agent changed, in the folder it worked on a copy of: here, once
        for agent in agents:
            if agent["status"] == "done" and agent.get("copy"):
                given[agent["id"]] = give_back(Path(str(agent["copy"])))
        if not wanted:
            newest = sorted(agents, key=lambda agent: -float(agent.get("created") or 0))
            lines = [summary(agent) for agent in newest]
            return (
                "\n".join([*lines, "agent_status with ids gives their reports."]) if lines else "You started no agent."
            )
        missing = [agent for agent in wanted if agent not in {found["id"] for found in agents}]
        lines = [describe(agent, fetch_patch(self.swarm, agent), given.get(agent["id"])) for agent in agents]
        lines += [f"Agent {agent}: no agent of yours, or over for long." for agent in missing]
        return "\n\n".join(lines) or "You started no agent."

    def _stop_agent(self, id: str) -> str:  # noqa: A002  the name the model sees
        if self.client is None:
            raise ToolError("Log in first, with f9-ai login.")
        try:
            agent = self.client.post(f"/api/subagents/{id}/stop", {})
        except HubError as e:
            raise ToolError(str(e)) from e
        return f"Agent {id} is {agent['status']}: its transcript stays where it ran."

    def _reserve_pc(self, pc: str, minutes: float = COMPLAINT_MINUTES, start: str = "", end: str = "") -> str:
        if self.client is None:
            raise ToolError("Log in first, with f9-ai login.")
        times = {}
        for name, text in (("start", start), ("end", end)):
            try:
                times[name] = dt.datetime.fromisoformat(text.strip()).timestamp() if text.strip() else None
            except ValueError:
                raise ToolError(f"The {name} is a time as YYYY-MM-DD HH:MM, not {text!r}.") from None
        try:
            found = self.client.post("/api/reservations", {"pc": str(pc), "minutes": minutes, **times})
        except HubError as e:
            raise ToolError(str(e)) from e
        return " ".join([*reserved_lines(found), "release_pc gives it back early, or cancels it."])

    def _release_pc(self, pc: str) -> str:
        if self.client is None:
            raise ToolError("Log in first, with f9-ai login.")
        try:
            found = self.client.post("/api/reservations/release", {"pc": str(pc)})
        except HubError as e:
            raise ToolError(str(e)) from e
        reservation = Reservation(**found["reservation"])
        if reservation.since > time.time():
            return f"Your reservation of {reservation.pc} {span_text(reservation)} is cancelled."
        return f"{reservation.pc} is F9 AI's again: it uses it once its GPU is free."


def start_subagent(
    config: Config, client: HubClient, task: str, model: str, mode: str, folder: Path | None, effort: str, asker: str
) -> dict[str, Any]:
    """Start a subagent of yours on F9 AI's pledge, on a copy of `folder` in the shared folder when it has files,
    for client `asker`, such as VS Code; return it as the daemon has it.
    """
    copy, subdir = None, ""
    if mode != "none":
        assert folder is not None  # noqa: S101  an agent with files has its folder
        if not config.daemon.subagents:
            raise CopyError(
                "F9 AI has no shared folder of copies (daemon.subagents): an agent with files works on a copy there."
            )
        copy, subdir = make_copy(Path(config.daemon.subagents), getpass.getuser(), folder)
    data = {
        "task": task, "model": model, "mode": mode, "workdir": str(folder) if folder else "",
        "copy": str(copy) if copy else "", "subdir": subdir, "effort": effort, "client": asker,
    }  # fmt: skip
    try:
        return dict(client.post("/api/subagents", data))
    except HubError:
        if copy is not None:
            shutil.rmtree(copy, ignore_errors=True)
        raise


def fetch_patch(config: Config, agent: dict[str, Any]) -> Path | None:
    """Return the patch of what `agent` changed, kept among your files once it is over; None when it changed nothing,
    or is not over.
    """
    found = str((agent.get("result") or {}).get("patch") or "")
    if not found:
        return None
    mine = config.state_dir / "subagents" / f"{agent['id']}.patch"
    if not mine.is_file():
        mine.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            shutil.copyfile(found, mine)
        except OSError as e:
            logger.warning(f"The patch of agent {agent['id']} is out of reach: {e}")
            return None
    return mine


def summary(agent: dict[str, Any]) -> str:
    """Return a subagent in a line, as agent_status lists them: its id, state, model, cost and the start of its task."""
    found = agent.get("result") or {}
    state = str(agent["status"])
    if state == "running":
        state += f" for {(time.time() - float(agent['started'])) / 60:.0f} min"
    elif agent.get("ended"):
        state += f" {(time.time() - float(agent['ended'])) / 60:.0f} min ago"
    cost = f", ${float(found['cost_usd']):.3f}" if found.get("cost_usd") else ""
    patch = ", with a patch" if found.get("patch") else ""
    task = " ".join(str(agent["task"]).split())
    task = f"{task[: TASK_CHARS - 3]}..." if len(task) > TASK_CHARS else task
    return f"- {agent['id']} {state}, on {agent['model']}, mode {agent['mode']}{cost}{patch}: {task}"


def describe(agent: dict[str, Any], patch: Path | None = None, given: tuple[bool, str] | None = None) -> str:
    """Return a subagent as agent_status shows it: waiting, running, or its report, with its `patch` and what became
    of it, `given`: in its folder, or not, and why.
    """
    where = f"on a copy of {agent['workdir']}" if agent.get("workdir") else "with no files"
    runner = f", on the runner of {agent['runner']}" if agent.get("runner") else ""
    head = f"Agent {agent['id']} on {agent['model']}, mode {agent['mode']}, {where}{runner}"
    if agent["status"] == "waiting":
        return f"{head}: waiting for its turn in your fair share. Task: {agent['task']}"
    if agent["status"] == "running":
        minutes = (time.time() - float(agent["started"])) / 60
        return f"{head}: running for {minutes:.0f} minutes. Task: {agent['task']}"
    found = agent.get("result") or {}
    cost = f", ${float(found['cost_usd']):.3f}" if found.get("cost_usd") else ""
    run = f", run {found['id']}" if found.get("id") else ""
    changes = "It changed nothing."
    if given is not None:
        changes = f"{given[1]}." if given[0] else f"{given[1]}: its changes are in {patch or found.get('patch')}."
    elif patch is not None:
        top = repo_root(Path(agent["workdir"])) or agent["workdir"]
        changes = (
            f"Its changes, to {', '.join(patched_files(patch))}: the patch {patch}. Review it, and apply it in {top} "
            f"with `git apply {patch}` when you want them."
        )
    elif found.get("patch"):
        changes = f"Its patch, {found['patch']}, is out of reach here."
    text = f"{head}: {agent['status']}{run}{cost}."
    if agent.get("workdir"):
        text += f" {changes}"
    final = str(found.get("final") or "")
    return f"{text}\n{final}" if final else text


def models_text(config: Config, supply: dict[str, Any] | None = None) -> str:
    """Return the models of F9 AI, a line each: where each runs, what it costs, and, as the daemon's `supply` says,
    how many of its agents are free now, or why none runs on it, such as the masters' budget giving it none.
    """
    lines = []
    for model in config.models.values():
        have = (supply or {}).get(model.name) or {}
        state = f"unusable now: {have['why']}" if have.get("why") else ""
        if not state and "free" in have:
            state = f"{have['free']} of its {have['agents']} agents free now"
        if isinstance(model, LocalModel) and model.kind == "chat":
            hosts = ", ".join(model.hosts)
            where = state or f"starts on a free GPU of {hosts}"
            lines.append(f"- {model.name} (local, free, family {model.family}): {where}")
        elif isinstance(model, CernModel):
            why = ready(config.cern, model) if supply is None else None  # your own key, without the daemon's word
            state = state or (f"unusable now: {why}" if why else "")
            lines.append(
                f"- {model.name} (CERN AI Gateway, free, family {model.family}{f', {state}' if state else ''})"
            )
        elif isinstance(model, ClaudeModel):
            lines.append(
                f"- {model.name} (Claude, ${model.input_usd:g} and ${model.output_usd:g} per million tokens in and out"
                f"{f', {state}' if state else ''})"
            )
    agents = ", ".join(config.agent.models) or "none"
    return "\n".join(
        [*lines, f"An agent without a model gets the first of {agents} the pool runs now, else a local one."]
    )
