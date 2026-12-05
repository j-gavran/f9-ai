"""F9 AI's resources without a board: its models, its knowledge base, arXiv and ATLAS Search, used the classical
way, by one agent of `f9-ai run`, by your own Claude Code through `f9-ai mcp`, and by `f9-ai chat`.

Nothing here is a subforum: no Admin, no crew, no reviews; but with the swarm tool, your own Claude Code plays the
Admin of a subforum of yours, in place of its headless Admin. The tools read the shared sources as you, with the
token of your login, and an agent you start here runs as `f9-ai run` does, on a model of the GPU pcs, of the CERN
AI Gateway or of Claude.
"""

import base64
import datetime as dt
import getpass
import json
import shutil
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from f9_ai.agents.claude import EFFORTS, ClaudeModel
from f9_ai.agents.tools import MODE_TOOLS, ToolError, Tools, ToolsConfig, truncate
from f9_ai.atlas.search import AtlasTools, McpError
from f9_ai.cern.gateway import CernModel, ready
from f9_ai.compute import docling
from f9_ai.compute.hosts import HostUnavailable, LocalModel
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
from f9_ai.swarm.knowledge import FEWEST_TOPICS, MAX_BYTES, TOPICS, KnowledgeError, check_date, import_said
from f9_ai.swarm.link import FORUM_HEADER, DaemonLink, token_path
from f9_ai.swarm.reservations import AHEAD_DAYS, COMPLAINT_MINUTES, Reservation, reserved_lines, span_text
from f9_ai.swarm.services import Service
from f9_ai.swarm.tools import (
    ADD_SECONDS,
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
        "Search the F9 knowledge base by meaning and words: the papers with their TeX, PDFs, web pages and threads the "
        "group keeps, most summarized. Each hit: its id, date, kind, title, topics and best passage. Without a query, "
        "the documents the filters keep, the newest first.",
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
    "ATLAS Search, with your ATLAS token: ATLAS's internal notes, twiki, Indico meetings, papers, GitLab code and JIRA. "
    "For anything about ATLAS, search it before the web: aos_describe to pick a scope, aos_search, then aos_inspect a "
    "hit before you cite it; aos_aggregate counts."
)
AGENTS_GUIDE = (
    "Agents of the F9 group: hire_agent hires one for a task, local, CERN or Claude from the pledge, as the masters' "
    "agent budget allows, and fire_agent fires one. models lists them: of each, how many the masters allow at once, "
    "how many are online, run and are free now, and its efforts. Before you hire, ask the user how many agents of "
    "which kinds they want, at which effort, one of the model's or auto, and show them those numbers: they decide, "
    "and you give each its task as you hire it; with auto, you pick the effort each task needs. A local agent is free and runs on the GPU pcs, but needs a minute or two to start "
    "when no server of its model runs; a CERN one is free when the CERN AI Gateway answers, which it may not; a "
    "Claude one comes from the pledges of the group. agent_status waits for their reports; an agent's changes come "
    "into your folder once it is done. reserve_pc and release_pc keep F9 AI off a GPU pc the user needs."
)
# What the user does when their runner does not run, which only they can: Claude Code hears it from a tool.
START_RUNNER = (
    "Tell the user to start it with `f9-ai runner start` in a terminal, first `kinit && aklog` if their Kerberos ticket "
    "or AFS token expired."
)
USER_STEPS_GUIDE = (
    "When a tool's answer says what the user must run, such as `f9-ai login`, `kinit && aklog` or `f9-ai runner "
    "start`, tell them: only they can, and these tools work again by themselves once they did."
)
OCR_HEAD = 2000  # characters of the Markdown that ocr_pdf gives back, of the file it writes
OCR_GUIDE = "ocr_pdf turns a PDF or an image of this machine into a Markdown file, with OCR on the GPU pcs."
# What your own Claude Code keeps in the knowledge base, as you: it removes what you added, or as a master any.
YOUR_KNOWLEDGE: dict[str, tuple[str, dict[str, Any], list[str]]] = {
    "knowledge_add": (
        "Add to the knowledge base, as you: a source, such as an arXiv id, a DOI, an INSPIRE or CDS link, the address "
        "of a page or a PDF, or an Indico event, every talk of it; or with file, a file of yours, which added again "
        "under its name replaces its document. Always give with it, not the entry alone, its summary and conclusions, "
        "its topics, and its authors and year, from what you read in it.",
        {
            "source": {"type": "string", "description": "With file: an address it links to, or the DOI it is"},
            "file": {"type": "string", "description": "Its path here, such as notes/fit.md"},
            "title": {"type": "string"},
            "summary": SKILL_SPECS["knowledge_summarize"][1]["summary"],
            "conclusions": SKILL_SPECS["knowledge_summarize"][1]["conclusions"],
            "topics": {
                "type": "array",
                "items": {"type": "string"},
                "minItems": FEWEST_TOPICS,
                "maxItems": TOPICS,
                "description": f"{FEWEST_TOPICS} to {TOPICS}: the topics of the base where they fit, as knowledge_topics "
                "lists them; new ones of a few words only where none does",
            },
            "authors": SKILL_SPECS["knowledge_edit"][1]["authors"],
            "date": {"type": "string", "description": "Its year, or its month or day, such as 2026 or 2026-11-19"},
        },
        [],
    ),
    "knowledge_topics": SKILL_SPECS["knowledge_topics"],
    "knowledge_edit": SKILL_SPECS["knowledge_edit"],
    "knowledge_tag": SKILL_SPECS["knowledge_tag"],
    "knowledge_merge": SKILL_SPECS["knowledge_merge"],
    "knowledge_remove": (
        "Remove a document you added from the knowledge base, with the reason: it goes to the trash, where it can be "
        "taken back.",
        {"document": {"type": "string"}, "reason": {"type": "string"}},
        ["document", "reason"],
    ),
}
YOUR_KNOWLEDGE_GUIDE = (
    "As you, knowledge_add adds a source or a file of yours to the knowledge base, always with its summary, "
    f"conclusions, {FEWEST_TOPICS} to {TOPICS} topics, those of the base first, as knowledge_topics lists them, "
    "authors and year; knowledge_edit and knowledge_tag correct a document's title, authors, date and topics, "
    "knowledge_merge merges one topic into another for good, and knowledge_remove removes one you added."
)
SWARM_GUIDE = (
    "Your subforums: with swarm you stand in for the user watching one of theirs: open it, which they confirm first, "
    "pick its crew, and play its Admin in place of the headless one: read its manual and briefing, act with the "
    "Admin's tools, wait for what comes in, and release the seat when you are done."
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


def page_range(pages: str) -> tuple[int, int]:
    """Return the first and the last page that `pages` names, such as 3-7 or 5: 1 and 0, every page, when empty."""
    given = pages.replace(" ", "")
    if not given:
        return 1, 0
    start, _, end = given.partition("-")
    try:
        first, last = int(start), int(end or start)
    except ValueError:
        first, last = 0, 0
    if not 1 <= first <= last:
        raise ToolError(f"pages names a page or a range of them, such as 3-7, not {pages}.")
    return first, last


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
        "List the models agents may run on: the GPU pcs' (free, local), the CERN AI Gateway's (free; the data goes to "
        "CERN) and Claude's (paid).",
        {},
        [],
    ),
    "hire_agent": (
        "Hire an agent of the F9 group for a task, in the background, and return its id: local, CERN or Claude from "
        "the pledge, on a model the masters' agent budget allows, local by default, with its mode's tools and the "
        "shared sources. Ask the user first how many agents of which kinds to hire, with what models shows of each: "
        "how many the masters allow, are online and are free now, and at which effort, or auto: then you pick the "
        "effort each task needs. A local "
        "agent needs a minute or two to start when no server of its model runs; a CERN one may be unavailable. With "
        "files it works on a copy of workdir, and its changes come into that folder once it is done, as a patch for "
        "you if they no longer apply. It sees only the task and the files it reads: give one goal, the files, what "
        "done means and how to check it; check what it reports. Its hire ends with its report: hire again for more "
        "work. Size its run to the task: a long one, such as reading through a large repository, needs more turns "
        "and handoff notes than F9 AI's own, or a split among agents by area.",
        {
            "task": {"type": "string"},
            "model": {"type": "string", "description": "From models; empty for the default local one"},
            "mode": {
                "type": "string",
                "enum": list(MODE_TOOLS),
                "description": "none, read (the default), write (its copy) or full (also bash)",
            },
            "workdir": {
                "type": "string",
                "description": "Full path of the folder it copies: the workspace's by default",
            },
            "effort": {
                "type": "string",
                "description": "One of the model's efforts, as models lists them: the user's, or yours when they "
                "chose auto; empty for the model's own",
            },
            "max_turns": {
                "type": "integer",
                "description": "The most model turns it takes, such as 200 for a long task; empty for F9 AI's own",
            },
            "max_compactions": {
                "type": "integer",
                "description": "Of a local or CERN agent: the handoff notes it may write as its context fills, after "
                "which it must report; empty for F9 AI's own",
            },
            "compact_at": {
                "type": "number",
                "description": "Of a local or CERN agent: how full its context gets before it writes them, such as "
                "0.9; empty for F9 AI's own",
            },
        },
        ["task"],
    ),
    "agent_status": (
        "Show your agents: without ids, a line each, the newest first; with ids, each one's state, or its report with "
        "its cost and what became of its changes. With wait, wait up to that many seconds, 600 at most, for them to "
        "end.",
        {"ids": {"type": "array", "items": {"type": "string"}}, "wait": {"type": "number"}},
        [],
    ),
    "fire_agent": (
        "Fire an agent you hired whose work is no longer needed: it stops at once, and its transcript stays.",
        {"id": {"type": "string"}},
        ["id"],
    ),
    "reserve_pc": (
        f"Keep F9 AI off a GPU pc for the user: for {COMPLAINT_MINUTES:g} minutes from now by default, as `f9-ai "
        f"complain` does, or longer, up to a week, or from a later time, up to {AHEAD_DAYS} days ahead. F9 AI's servers "
        "there stop, and their agents go on elsewhere.",
        {
            "pc": {"type": "string", "description": "Such as 12 or pc12"},
            "minutes": {"type": "number"},
            "start": {"type": "string", "description": "YYYY-MM-DD HH:MM, local; empty for now"},
            "end": {"type": "string", "description": "YYYY-MM-DD HH:MM, local; empty to end after minutes"},
        },
        ["pc"],
    ),
    "release_pc": (
        "End the user's reservation of a pc now, or cancel their next one.",
        {"pc": {"type": "string", "description": "Such as 12 or pc12"}},
        ["pc"],
    ),
    "ocr_pdf": (
        "OCR a PDF or an image of this machine on the GPU pcs into a Markdown file, with its tables and formulas. "
        f"Gives the file and its first {OCR_HEAD:,} characters.",
        {
            "file": {"type": "string", "description": "Its path here, such as papers/fit.pdf"},
            "pages": {"type": "string", "description": "The pages to read, such as 3-7 or 5; empty for every page"},
            "out": {"type": "string", "description": "The file for the Markdown; empty for the PDF's name with .md"},
        },
        ["file"],
    ),
    "swarm": (
        "Stand in for the user watching a subforum of theirs: play its Admin from here, in place of the headless one, "
        "which the hub wakes no more. Actions: subforums lists theirs; open opens one, which the user confirms first, "
        "with arguments title and goal (what done means), and as needed name, workdir, crew, budget_usd, "
        "budget_gpu_hours, time_limit_hours, wrap_up_percent, my_runner_alone, external, optimized_prompts and seat; "
        "take takes the Admin's seat of forum and gives its briefing; briefing gives what a wake would read now; wait "
        f"waits up to arguments.seconds, {WAIT_MOST:.0f} at most, for news; pick_crew shows the crew and its choices, "
        "or sets arguments.crew; release gives the seat back; manual gives the Admin's manual, which you follow; tools "
        "lists the Admin's tools. Any other action is an Admin's tool, such as hire, add_task, plan, accept, reject, "
        "post or write_report, with its arguments. The seat stays yours until you release it.",
        {
            "action": {"type": "string", "description": f"{', '.join(SWARM_ACTIONS)}, or an Admin's tool"},
            "forum": {"type": "string", "description": "The subforum, by its name; for all but subforums"},
            "arguments": {"type": "object"},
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
        f"Folder: {data['workdir'] or 'none: a new, empty repository, whose agents run sandboxed on your runner too'}",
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

    upfront: tuple[str, ...] = (*ResourceTools.upfront, "hire_agent")
    paths = True  # your Claude Code, or VS Code, reads the base's files where they are, on a pc that has ceph
    intro = (
        "F9 AI: the group's shared sources, models and agents, for its papers and documents, its code, ATLAS's internal "
        "sources, and agents on its GPU models."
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
        self.cancelled: Callable[[], bool] = lambda: False  # whether the client cancelled the call that runs

    def instructions(self) -> str:
        """Return what your Claude Code hears of these tools at the start of its session: the agents and your
        subforums too.
        """
        written = f"\n\n{YOUR_KNOWLEDGE_GUIDE}" if self.client is not None else ""
        guides = f"{AGENTS_GUIDE}\n\n{OCR_GUIDE}\n\n{SWARM_GUIDE}\n\n{USER_STEPS_GUIDE}"
        return f"{super().instructions()}{written}\n\n{guides}"

    def sources(self) -> dict[str, tuple[str, dict[str, Any], list[str]]]:
        """Return the shared sources but arXiv's search, as your Claude Code searches the web itself, and what it keeps
        in the knowledge base, as you.
        """
        found = {name: spec for name, spec in super().sources().items() if name != "arxiv_search"}
        return {**found, **YOUR_KNOWLEDGE} if found else found

    def _knowledge_add(
        self,
        source: str = "",
        file: str = "",
        title: str = "",
        summary: str = "",
        conclusions: str = "",
        topics: list[str] | None = None,
        authors: list[str] | None = None,
        date: str | int | None = None,
    ) -> str:
        try:  # checked before it is added, so that nothing is left half done
            day = check_date(str(date or ""))
        except KnowledgeError as e:
            raise ToolError(str(e)) from e
        if bool(summary.strip()) != bool(conclusions.strip()):
            raise ToolError("Give both a summary and the conclusions.")
        data: dict[str, Any] = {"source": source, "title": title, "topics": topics or []}
        if file:  # of this machine, read here: the daemon reads no one's files
            path = self.here(file)
            if not path.is_file():
                raise ToolError(f"No file {path}.")
            if path.stat().st_size > MAX_BYTES:
                raise ToolError(f"{path} is larger than {MAX_BYTES // 1_000_000} MB.")
            data.update(content=base64.b64encode(path.read_bytes()).decode(), filename=path.name)
        elif not source:
            raise ToolError("Give a source, or a file.")
        found = self.client.post("/api/knowledge/documents", data, timeout=ADD_SECONDS)
        if "import" in found:
            left = " Its talks got none of the summary, authors and date given: each is a document of its own."
            return import_said(found["import"]) + (left if summary.strip() or authors or day else "")
        doc = str(found["id"])
        kept = ""
        if summary.strip() and found.get("summary") and not found.get("summary_old"):
            kept = ", with the summary it had"  # such as the librarian's of a paper there already
        elif summary.strip():
            given = {"summary": summary, "conclusions": conclusions}
            found = self.client.post(f"/api/knowledge/documents/{doc}/summary", given)
            kept = ", with your summary"
        lacking: dict[str, Any] = {}  # what its source names stays: such as an arXiv paper's authors
        if authors and not found.get("authors"):
            lacking["authors"] = authors
        if day and not found.get("year"):
            lacking["date"] = day
        if lacking:
            found = self.client.post(
                f"/api/knowledge/documents/{doc}/edit", {**lacking, "reason": "Given when it was added."}
            )
        names = list(found.get("authors") or [])
        by = f", by {', '.join(names[:3])}{' et al.' if len(names) > 3 else ''}" if names else ""
        when = found.get("date") or found.get("year")
        dated = f", {when}" if when else ""
        under = f", under {', '.join(found['topics'])}" if found.get("topics") else ""
        return f"Kept {doc}: {found.get('title', '')}{by}{dated}{under}{kept}. Read it with knowledge_read."

    def here(self, name: str) -> Path:
        """Return file `name` of this machine: as it is when absolute, else in the folder of `folder`."""
        path = Path(name).expanduser()
        return path if path.is_absolute() else self.folder("") / path

    def _ocr_pdf(self, file: str, pages: str = "", out: str = "") -> str:
        if self.client is None:
            raise ToolError("Log in first, with f9-ai login.")
        if not self.swarm.docling.enabled:
            raise ToolError("F9 AI reads no PDF with OCR: docling is off in its config.")
        path = self.here(file)
        if not path.is_file():
            raise ToolError(f"No file {path}.")
        if not docling.by_model(path.name):
            raise ToolError(f"{path.name} is no PDF or image.")
        first, last = page_range(pages)
        target = self.here(out) if out else path.with_suffix(".md")
        if not out and target.exists():
            raise ToolError(f"{target} exists: give out, the file for the Markdown.")
        try:
            found = dict(self.client.get("/api/out").get("out") or {})  # the pcs out of the model now
        except HubError:
            found = {}  # the daemon does not answer, such as while it restarts: none is known out
        try:
            text = docling.markdown(self.swarm, path, found, first, last)
        except HostUnavailable as e:
            raise ToolError(f"No GPU pc reads it now: {e}") from e
        except Exception as e:  # Docling fails in many ways, each said to the client
            raise ToolError(f"{type(e).__name__}: {e}") from e
        target.write_text(f"{text}\n")
        read = f"pages {first} to {last}" if last else "every page"
        head = text[:OCR_HEAD]
        more = f"\n\n[... {len(text) - len(head):,} characters more in the file]" if len(text) > len(head) else ""
        return (
            f"Read {read} of {path.name} with OCR into {target}: {len(text):,} characters of Markdown.\n\n{head}{more}"
        )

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
        except (ToolError, ValueError, OSError, HubError) as e:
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
        return client.acting(client.token, {**client.headers, FORUM_HEADER: forum})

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
            raise ToolError(f"The user's runner, which makes the subforum's folder, does not run. {START_RUNNER}")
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
        seat = AdminTools(cast(HubClient, self.client).acting(str(found["token"]), {}))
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
            if self.cancelled():
                return "Cancelled."  # never sent: the client gave the call up
            time.sleep(max(0.0, min(WAIT_POLL, deadline - time.monotonic())))
        if not new:
            return f"Nothing new for the Admin of {forum} in {seconds:.0f} s: its crew works on. Wait again."
        lines = [f"[{item['id']}] stakes {item['stakes']} {item['kind']}: {item['subject']}" for item in new]
        return f"New for the Admin of {forum}:\n" + "\n".join(lines) + "\nRead the briefing for all of it."

    def _front(self) -> dict[str, Any]:
        """Return what the daemon's front page shows you, such as the runners and what the pool runs now: {} when you
        are not logged in, or it does not answer.
        """
        if self.client is None:
            return {}
        try:
            return dict(self.client.get("/api/front"))
        except HubError:
            return {}

    def _models(self) -> str:
        front = self._front()  # what the pool runs now: the masters' budget may give a model no agent
        text = models_text(self.swarm, front.get("supply"))
        local = [name for name, model in self.swarm.models.items() if isinstance(model, LocalModel)]
        note = runner_note(front, local)
        return f"{text}\n\n{note}" if note else text

    def _hire_agent(
        self,
        task: str,
        model: str = "",
        mode: str = "read",
        workdir: str = "",
        effort: str = "",
        max_turns: int | None = None,
        max_compactions: int | None = None,
        compact_at: float | None = None,
    ) -> str:
        if self.client is None:
            raise ToolError("Log in first, with f9-ai login: your agents come from F9 AI's pledge.")
        if mode not in MODE_TOOLS:
            raise ToolError(f"The mode is one of {', '.join(MODE_TOOLS)}, not {mode}.")
        folder = self.folder(workdir) if mode != "none" else None
        given = {"max_turns": max_turns, "max_compactions": max_compactions, "compact_at": compact_at}
        limits = {key: value for key, value in given.items() if value is not None}
        try:
            agent = start_subagent(self.swarm, self.client, task, model, mode, folder, effort, self.asker(), limits)
        except (HubError, CopyError) as e:
            raise ToolError(str(e)) from e
        place = f"on a copy of {folder}" if folder else "with no files"
        note = runner_note(self._front(), [str(agent["model"])]) if agent["status"] == "waiting" else ""
        own = self.swarm.agent  # F9 AI's, where the hire gave none
        if isinstance(self.swarm.models.get(str(agent["model"])), ClaudeModel):
            parts = [f"up to {max_turns} turns"] if max_turns else []  # and no cap of dollars
        else:
            turns, notes = (
                max_turns or own.max_turns,
                own.max_compactions if max_compactions is None else max_compactions,
            )
            parts = [f"up to {turns} turns and {notes} handoff notes"]
        bounds = f", {' and '.join(parts)}" if parts else ""
        hired = (
            f"Hired agent {agent['id']} on {agent['model']}, mode {mode}, {place}{bounds}: {agent['status']}. "
            "agent_status shows it."
        )
        return f"{hired}\n\n{note}" if note else hired

    def _agent_status(self, ids: list[str] | None = None, wait: float = 0) -> str:
        if self.client is None:
            raise ToolError("Log in first, with f9-ai login.")
        wanted = [str(agent) for agent in ids or []]
        deadline = time.time() + min(max(float(wait), 0.0), WAIT_MAX)
        while True:
            agents = [agent for agent in self.client.get("/api/subagents") if not wanted or agent["id"] in wanted]
            if not any(agent["status"] in ("waiting", "running") for agent in agents) or time.time() >= deadline:
                break
            if self.cancelled():
                return "Cancelled."  # never sent, and what the agents changed comes at the next call
            time.sleep(POLL)
        given = {}  # what a done agent changed, in the folder it worked on a copy of: here, once
        for agent in agents:
            if agent["status"] == "done" and agent.get("copy"):
                given[agent["id"]] = give_back(Path(str(agent["copy"])))
        waiting = [str(agent["model"]) for agent in agents if agent["status"] == "waiting"]
        note = runner_note(self._front(), waiting) if waiting else ""
        if not wanted:
            newest = sorted(agents, key=lambda agent: -float(agent.get("created") or 0))
            lines = [summary(agent) for agent in newest]
            if not lines:
                return "You hired no agent."
            lines.append("agent_status with ids gives their reports.")
            if note:
                lines.append(note)
            return "\n".join(lines)
        missing = [agent for agent in wanted if agent not in {found["id"] for found in agents}]
        lines = [describe(agent, fetch_patch(self.swarm, agent), given.get(agent["id"])) for agent in agents]
        lines += [f"Agent {agent}: no agent of yours, or over for long." for agent in missing]
        if note:
            lines.append(note)
        return "\n\n".join(lines) or "You hired no agent."

    def _fire_agent(self, id: str) -> str:  # noqa: A002  the name the model sees
        if self.client is None:
            raise ToolError("Log in first, with f9-ai login.")
        try:
            agent = self.client.post(f"/api/subagents/{id}/stop", {})
        except HubError as e:
            raise ToolError(str(e)) from e
        return f"Agent {id} is fired, {agent['status']}: its transcript stays where it ran."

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
    config: Config,
    client: HubClient,
    task: str,
    model: str,
    mode: str,
    folder: Path | None,
    effort: str,
    asker: str,
    limits: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Start a subagent of yours on F9 AI's pledge, on a copy of `folder` in the shared folder when it has files,
    for client `asker`, such as VS Code, with the `limits` of its run its hirer gave; return it as the daemon has it.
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
        "copy": str(copy) if copy else "", "subdir": subdir, "effort": effort, "client": asker, **(limits or {}),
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
        return f"{head}: waiting for a runner and its turn in your fair share. Task: {agent['task']}"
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


def runner_note(front: dict[str, Any], models: list[str]) -> str:
    """Return what the user must do when, as the daemon's front page `front` says, no runner runs some of `models` now
    for want of a runner, not of the masters' budget or a pledge, and theirs does not run either: '' otherwise, or
    without the daemon's word.
    """
    if not front or any(found.get("user") == front.get("user") for found in front.get("runners") or []):
        return ""
    supply = front.get("supply") or {}
    lacking = []
    for name in dict.fromkeys(models):
        have = supply.get(name)
        if have is not None and not have.get("online") and not have.get("why"):
            lacking.append(name)
    if not lacking:
        return ""
    return f"No runner runs {', '.join(lacking)} now, and the user's runner does not run. {START_RUNNER}"


def agents_text(have: dict[str, Any]) -> str:
    """Return how many agents of a model run at once, as the daemon's supply `have` says: what the masters allow,
    how many are online, through whose runners for a model of the pledges, how many run and how many are free now.
    """
    if "hosts" in have:  # a local model: as many as its pcs take, or the masters' cap
        cap = "the masters allow" if have.get("budget") is not None else "its pcs take"
        pcs = len(have["hosts"])
        online = f"online on {pcs} pc{'s' if pcs != 1 else ''}" if have.get("online") else "no runner reaches its pcs"
        return f"{cap} {have['agents']} at once, {online}, {have['running']} running, {have['free']} free now"
    givers = have.get("givers") or []
    through = f" through the runners of {', '.join(givers)}" if givers else ""
    return (
        f"the masters allow {have['agents']} at once, {have['online']} online{through}, {have['running']} running, "
        f"{have['free']} free now"
    )


def efforts_text(model: Any) -> str:
    """Return the efforts `model` takes, lowest first, and its own, as the list of models shows them."""
    if isinstance(model, ClaudeModel):
        levels: tuple[str, ...] | list[str] = EFFORTS
    elif isinstance(model, CernModel):
        levels = model.efforts
    else:
        levels = model.efforts if model.effort is not None else ()  # a template that reads one, else none
    if not levels:
        return "no effort levels"
    own = f", {model.effort} by default" if model.effort else ""
    return f"efforts {', '.join(levels)}{own}"


def models_text(config: Config, supply: dict[str, Any] | None = None) -> str:
    """Return the models of F9 AI, a line each: where each runs, what it costs, and, as the daemon's `supply` says,
    how many of its agents are free now, or why none runs on it, such as the masters' budget giving it none.
    """
    lines = []
    for model in config.models.values():
        have = (supply or {}).get(model.name) or {}
        state = f"unusable now: {have['why']}" if have.get("why") else ""
        if not state and "free" in have:
            state = agents_text(have)
        if isinstance(model, LocalModel) and model.kind == "chat":
            hosts = ", ".join(model.hosts)
            where = state or f"starts on a free GPU of {hosts}"
            lines.append(f"- {model.name} (local, free, family {model.family}, {efforts_text(model)}): {where}")
        elif isinstance(model, CernModel):
            why = ready(config.cern, model) if supply is None else None  # your own key, without the daemon's word
            state = state or (f"unusable now: {why}" if why else "")
            lines.append(
                f"- {model.name} (CERN AI Gateway, free, family {model.family}, {efforts_text(model)}"
                f"{f'; {state}' if state else ''})"
            )
        elif isinstance(model, ClaudeModel):
            lines.append(
                f"- {model.name} (Claude from the pledges, ${model.input_usd:g} and ${model.output_usd:g} per million "
                f"tokens in and out, {efforts_text(model)}{f'; {state}' if state else ''})"
            )
    agents = ", ".join(config.agent.models) or "none"
    return "\n".join(
        [*lines, f"An agent without a model gets the first of {agents} the pool runs now, else a local one."]
    )
