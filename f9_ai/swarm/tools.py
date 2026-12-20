"""The tools of a swarm's agent besides its file tools: the board, direct messages and the report of its task."""

import json
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from f9_ai.agents.tools import ToolError, Tools, ToolsConfig, truncate
from f9_ai.atlas.search import McpError, compact
from f9_ai.gitlab import GUIDE as GITLAB_GUIDE
from f9_ai.gitlab import GitLabError
from f9_ai.swarm.board import AGENT_TYPES, BoardError, ref_of
from f9_ai.swarm.cds import GUIDE as CDS_GUIDE
from f9_ai.swarm.cds import CdsError
from f9_ai.swarm.client import HubClient, HubError
from f9_ai.swarm.codebase import TOOLS, tool_specs
from f9_ai.swarm.indico import GUIDE as INDICO_GUIDE
from f9_ai.swarm.indico import IndicoError
from f9_ai.swarm.knowledge import (
    FEW_DOCUMENTS,
    FEWEST_TOPICS,
    ID,
    SEARCH_KINDS,
    SEARCH_SORTS,
    TOPICS,
    added_by,
    import_said,
)
from f9_ai.swarm.services import Service

# A conclusion is a task's report, and a handoff a part of it that release hands on.
MESSAGES = 30  # the latest messages the messages tool shows
LIST_PER = 50  # documents on a page of knowledge_list
ADD_SECONDS = 600.0  # an add of the knowledge base waits this long: a TeX source, Docling, the images, a file of CDS
ARXIV_SECONDS = 180.0  # an arxiv_search waits this long: arXiv is asked one request at a time, a search first
TAGS = 3  # topics that knowledge_search shows of each document
TEXTS_HINT = "Read or grep a document's text.md whole at its path, at once."  # after the paths of the hits
LINKS_SHOWN = 12  # documents of each kind of connection that knowledge_read names, besides how many there are
FILES_SHOWN = 40  # files of a document that knowledge_read names, its top ones and text files first: the rest counted
TEXT_FILES = (".md", ".tex", ".txt", ".bib", ".json", ".py", ".yaml")  # the files of a document that an agent reads
TOPICS_SHOWN = 600  # topics of the knowledge base that knowledge_topics names, the most used first
ABSTRACT_CHARS = 1200  # of an abstract in arxiv_search, at most
ARXIV_ROOM = 24000  # of the abstracts of one arxiv_search together: many papers get shorter ones
# A search in arXiv's query language: a field, a boolean operator, a group or a phrase.
ARXIV_LANGUAGE = re.compile(r"\b(?:ti|au|abs|co|jr|cat|rn|id|all):|\b(?:AND|OR|ANDNOT)\b|[()\"]")
ARXIV_WORD = re.compile(r"[^\W_]+(?:[-.][^\W_]+)*")  # such as ttH, flow-matching or 13.6: H->cc is H and cc
# The words arXiv leaves out of its index: a search that must have one finds nothing.
ARXIV_STOP = frozenset(
    "a an and are as at be but by for if in into is it no not of on or such that the their then there these they "
    "this to was will with".split()
)
ATLAS_RETRY = 2.0  # seconds before the one retry of a call that ATLAS Search's server did not route to its tool
# The connections of a document that knowledge_read names, the closest kinds first: no citations, which are many,
# often wrong, and add noise.
LINK_ORDER = ("similar", "named by", "links")
# The report of a task, which ends it.
REPORT: tuple[str, dict[str, Any], list[str]] = (
    "Finish your task. outcome is done (with your conclusion: the claim in the title, the evidence and how "
    "you verified it in the body), failed (what you tried and why it did not work) or blocked (what you "
    "need). The report goes on the board, where the Admin reads it.",
    {
        "outcome": {"type": "string", "enum": ["done", "failed", "blocked"]},
        "title": {
            "type": "string",
            "description": "The result in plain words, without #ids, at most 100 characters",
        },
        "body": {"type": "string", "description": "Evidence, how you checked it, files changed; a few lines"},
        "test": {
            "type": "string",
            "description": "A test that fails before your change and passes after it: its command, and what it "
            "gave before and after. Empty when there is none",
        },
        "unverified": {"type": "string", "description": "What you did not verify. Empty when you verified it all"},
        "refs": {"type": "array", "items": {"type": "integer"}, "description": "Posts it builds on, such as 12"},
        "topics": {
            "type": "array",
            "items": {"type": "string"},
            "description": "1 to 3 short topics, such as pytorch or data-loading, that help others find it",
        },
    },
    ["outcome", "title", "body"],
)
SPECS: dict[str, tuple[str, dict[str, Any], list[str]]] = {
    "board_search": (
        "Search your swarm's board, by meaning and by words. Returns '#id [type] title (author)' lines, the closest "
        "first. Search before you post, so you build on the swarm's work instead of repeating it. A topic alone lists "
        "the latest posts of that topic.",
        {
            "query": {"type": "string", "description": "What you look for: words, or a question"},
            "topic": {"type": "string", "description": "Only posts of this topic, such as pytorch"},
        },
        [],
    ),
    "board_topics": (
        "List the topics of your swarm's posts, the most used first. Search a topic with board_search.",
        {},
        [],
    ),
    "board_read": (
        "Read a post of your swarm's board with its whole thread: every post with its author, type and text.",
        {"post": {"type": "integer", "description": "The post, 12 for #12"}},
        ["post"],
    ),
    "post": (
        "Post on the board what others can use, as soon as you have it, and often: every fact you establish, "
        "cause you rule out or place you find (finding), what you want to know (question; another agent answers "
        "it) or what blocks you (blocker). Reply with reply_to to answer a question or add to a thread. Write it "
        "for a reader who knows nothing of your task: a title that says the result itself in plain words, without "
        "#ids; a body of a few lines in Markdown with the evidence, such as the file and line or the command and "
        "its output, and why it matters; what it builds on in words, with its #id after it. Tag an agent with "
        "@name when it should see the post: it hears of it, and answers in the thread; @admin reaches the Admin. "
        "Not for notes of what you are about to do, and not for your conclusion, which is your report.",
        {
            "type": {"type": "string", "enum": list(AGENT_TYPES)},
            "title": {"type": "string", "description": "At most 100 characters"},
            "body": {"type": "string"},
            "reply_to": {"type": "integer", "description": "The post this one answers, which puts it in its thread"},
            "refs": {"type": "array", "items": {"type": "integer"}, "description": "Posts it builds on, such as 12"},
            "topics": {
                "type": "array",
                "items": {"type": "string"},
                "description": "1 to 3 short topics, such as pytorch or data-loading, that help others find it",
            },
        },
        ["type", "title"],
    ),
    "message": (
        "Send a direct message to another agent, to admin, or to a task by its number, such as t12, which reaches "
        "its agent: to coordinate with an agent whose task touches yours, or to ask it what it knows. It hears it "
        "between its turns. A message to you waits for your answer, and you report only once you answered: send it "
        "with reply_to, the id of the message. An answer needs no answer, so to ask something back, send a new "
        "message. Whatever others can use belongs on the board.",
        {
            "to": {"type": "string"},
            "text": {"type": "string"},
            "reply_to": {"type": "integer", "description": "The id of the message you answer"},
        },
        ["to", "text"],
    ),
    "messages": (
        "Read your direct messages: those that wait for your answer, and your latest conversations.",
        {},
        [],
    ),
    "knowledge_search": (
        "Search the knowledge base by meaning and words: the papers with their TeX, PDFs, web pages and threads that "
        "every subforum and user keeps; what your swarm found is on its board (board_search). Each hit: its id, date, "
        "kind, title, topics and best passage. Without a query, the documents the filters keep, the newest first.",
        {
            "query": {"type": "string"},
            "k": {"type": "integer", "description": "Documents, 8 by default"},
            "topic": {"type": "string"},
            "since": {"type": "string", "description": "A year, month or day, such as 2024-06"},
            "until": {"type": "string", "description": "A year, month or day, included"},
            "kind": {"type": "string", "enum": list(SEARCH_KINDS), "description": "talk: from Indico"},
            "sort": {"type": "string", "enum": list(SEARCH_SORTS), "description": "relevance by default"},
        },
        [],
    ),
    "knowledge_read": (
        "Read a knowledge-base document: without file, its summary, abstract, files and links; with file, such as "
        "text.md or source/main.tex, that file page by page with offset; with find, its passages that answer it, the "
        "best first, or with file too, that file's lines with find's words.",
        {
            "document": {"type": "string", "description": "Its id, such as arxiv-2401.01234"},
            "file": {"type": "string"},
            "offset": {"type": "integer"},
            "find": {"type": "string"},
        },
        ["document"],
    ),
    "code_list_projects": (
        "List the repositories of the code base, each with its branch, commit, index and folder.",
        {},
        [],
    ),
    "code_read": (
        "Read a file, or list a folder, of a repository: of its selected branch, or of another branch straight from "
        "git. Its first line names the branch and commit.",
        {
            "project": {"type": "string"},
            "path": {"type": "string"},
            "offset": {"type": "integer"},
            "branch": {"type": "string"},
        },
        ["project"],
    ),
    "code_grep": (
        "Search a repository's text with git grep, on its selected branch or another, within path if given.",
        {
            "project": {"type": "string"},
            "pattern": {"type": "string", "description": "An extended regex"},
            "branch": {"type": "string"},
            "path": {"type": "string"},
        },
        ["project", "pattern"],
    ),
    "code_branches": (
        "List a repository's branches, the latest first, and the branch its checkout and index are of.",
        {"project": {"type": "string"}},
        ["project"],
    ),
    **tool_specs(),  # the tools of codebase-memory-mcp that read its index of a repository
}
# The tools that keep the knowledge base, which everyone reads: every agent of a subforum has them.
KEEP_SPECS: dict[str, tuple[str, dict[str, Any], list[str]]] = {
    "arxiv_search": (
        "Search arXiv in its query language: ti: title, abs: abstract, au: author, cat: category such as hep-ex, "
        "joined with AND, OR and ANDNOT; plain words must all match. Each paper: its id, year, title, authors, "
        "abstract, and whether the knowledge base has it.",
        {
            "query": {"type": "string", "description": 'Such as abs:"charm Yukawa" AND cat:hep-ex'},
            "max": {"type": "integer", "description": "Papers, 10 by default, 50 at most"},
        },
        ["query"],
    ),
    "knowledge_add": (
        "Add a source to the knowledge base, which every agent and user reads: an arXiv paper by its id or link, "
        "which comes with its TeX source; a DOI; a record of INSPIRE or CDS by its link, which brings its paper; or "
        "the address of a web page, such as a forum thread or a manual, or of a PDF; or the address of an event of "
        "Indico, which adds every talk of it in the background, with its title, speakers and day. The base keeps "
        "external "
        "sources only: what you learned goes on the board, in your posts and your report. A source that is there "
        "already is fetched again. A site that answers with a bot check is refused: add the paper another way. The "
        "librarian summarizes it.",
        {"source": {"type": "string", "description": "arXiv id or link, DOI, INSPIRE or CDS link, or web address"}},
        ["source"],
    ),
    "knowledge_summarize": (
        "Keep the summary and the conclusions you wrote of a document of the knowledge base, with topics, which it "
        f"gets besides those it has, {TOPICS} in all at most: the topics of the base where one fits, as knowledge_topics "
        "lists them, else new ones of a few words, such as the method, the physics and the data it is about. The "
        "summary has two sections: ## Introduction, the question or problem it takes on, how, and why it matters, "
        "starting with the subject itself, never its title, authors or speakers, event, date or links, which the "
        "base shows above it; and ## Main points, the most important things it does, finds or explains. The "
        "conclusions are its main message. It is as long as the document needs: you decide. The base embeds it, with "
        "the title and the abstract, for search by meaning: name the subject precisely, in the words a reader would "
        "search for, what it is about first. Name other documents as [[id]] to connect them, and write math in LaTeX "
        "between $ signs, as the paper does.",
        {
            "document": {"type": "string", "description": "The document's id"},
            "summary": {
                "type": "string",
                "description": "## Introduction, on the subject itself, then ## Main points, a bullet each: nothing "
                "else, no title, speakers or links. As long as the document needs",
            },
            "conclusions": {"type": "string", "description": "The main message"},
            "topics": {
                "type": "array",
                "items": {"type": "string"},
                "maxItems": TOPICS,
                "description": f"As many as fit it, {TOPICS} at most, such as anomaly-detection or charm-tagging",
            },
        },
        ["document", "summary", "conclusions"],
    ),
    "knowledge_tag": (
        "File a knowledge-base document under more topics, take it off those of drop, or with replace file it under "
        f"these alone; {TOPICS} at most. topics and drop change nothing else of its list, so a write of another agent "
        "since you read it stays. To merge a whole topic into another, use knowledge_merge.",
        {
            "document": {"type": "string"},
            "topics": {"type": "array", "items": {"type": "string"}, "description": "Such as charm-tagging"},
            "drop": {"type": "array", "items": {"type": "string"}, "description": "Topics it is taken off"},
            "replace": {"type": "boolean"},
        },
        ["document"],
    ),
    "knowledge_edit": (
        "Correct a knowledge-base document's title, authors or date that its source gave wrong or lacks, with the "
        "reason, such as its first page: only what you change; it stays when the document is fetched again.",
        {
            "document": {"type": "string"},
            "title": {"type": "string"},
            "authors": {"type": "array", "items": {"type": "string"}, "description": "Each First Last"},
            "date": {"type": "string", "description": "A day such as 2026-11-19, a month or a year"},
            "reason": {"type": "string", "description": "Where the right ones come from"},
        },
        ["document", "reason"],
    ),
    "knowledge_merge": (
        "Merge a topic of the knowledge base into another, for good: every document of old is filed under kept "
        "instead, and from then on every write of old too, so that a topic list read before cannot bring it back. "
        "Merge a near twin into the one the base uses more, or a topic of one or two documents into the closest "
        "broader one; say why.",
        {
            "old": {"type": "string", "description": "The topic that goes, such as zz-to-4l"},
            "kept": {"type": "string", "description": "The topic it goes into, such as zz-production"},
            "reason": {"type": "string", "description": "Why the two are one topic"},
        },
        ["old", "kept", "reason"],
    ),
    "knowledge_topics": (
        "List the topics of the knowledge base, the most used first, with how many documents each has: file what you "
        "summarize under these where one fits, rather than new ones. match lists those whose name has its words, "
        "such as jet, and the topics merged into others that have them.",
        {"match": {"type": "string", "description": "Words of a topic's name: only the topics that have them"}},
        [],
    ),
    "knowledge_list": (
        f"List the documents of the knowledge base, of one topic if given, the latest added first, {LIST_PER} to a "
        "page: each one's id, date, kind, title, topics, and the first line of its summary, or that it has none. Go "
        "through a topic with it.",
        {
            "topic": {"type": "string", "description": "Only the documents of this topic, such as anomaly-detection"},
            "page": {"type": "integer", "description": "The page, 1 by default"},
        },
        [],
    ),
    "knowledge_todo": (
        "What the knowledge base lacks, the most needed first: how many of its documents have no summary, one of an "
        f"earlier version of them, or fewer than {FEWEST_TOPICS} topics, and how many of its topics have "
        f"{FEW_DOCUMENTS} documents at most; the papers that many of its documents cite and it has not, which "
        "knowledge_add brings when the goal needs them; and its documents without a summary, or with one of an "
        "earlier version of them, the most cited first, which knowledge_summarize keeps. Of one topic alone if given.",
        {
            "topic": {"type": "string", "description": "Only the documents of this topic, such as anomaly-detection"},
            "most": {"type": "integer", "description": "How many of each, 20 by default"},
        },
        [],
    ),
    "knowledge_remove": (
        "Remove a document from the knowledge base, with the reason: a duplicate, a withdrawn paper, or one that is "
        "off every goal. It goes to the trash, where a person can take it back.",
        {
            "document": {"type": "string", "description": "The document's id"},
            "reason": {"type": "string", "description": "Why it goes"},
        },
        ["document", "reason"],
    ),
}


# Every agent's tools besides its file tools: the board's, the knowledge base's, the code base's, and its report.
AGENT_TOOLS = {**SPECS, **KEEP_SPECS, "report": REPORT}
CODE_TOOLS = ("code_list_projects", "code_read", "code_grep", "code_branches", *TOOLS)  # every agent's and user's
# What a client of an MCP server is told of its tools at the start of a session, when Claude Code shows it their names
# alone: of the knowledge base, and of the code base.
KNOWLEDGE_GUIDE = (
    "The knowledge base: the papers, PDFs, manuals, web pages and threads the F9 group keeps, most summarized. For what "
    "an outside source says, search it with knowledge_search before the web or your memory; read a document, a file "
    "of it, or the passages that answer a question with knowledge_read, or Read and grep its text.md whole at the "
    "path they give."
)
ARXIV_GUIDE = "arxiv_search searches arXiv itself."  # told only a client that has the tool
CODE_GUIDE = (
    "The code base: the git repositories the users added, indexed by codebase-memory-mcp. A code_ tool's project is a "
    "repository's name, such as atlas/athena, its last part, or a branch added as its own entry, such as "
    "SeeSawML@dev; code_list_projects lists them. Start with code_get_architecture; find symbols with "
    "code_search_graph, text with code_search_code, callers with code_trace_path, and read one with "
    "code_get_code_snippet. These read the index of a repository's selected branch, main unless its users chose "
    "another, at the commit they name; code_read and code_grep read any branch, which code_branches lists. Never "
    "change a repository: they are shared."
)


def document_path(document: str) -> str:
    """Return the daemon's path of knowledge-base document `document`, raising for what is no document's id, such as
    a path, which the address would take elsewhere.
    """
    if not ID.match(document):
        raise ToolError(f"No document {document}: give its id, such as arxiv-2401.00001, as knowledge_search names it.")
    return f"/api/knowledge/documents/{document}"


def files_line(entries: list[dict[str, Any]]) -> str:
    """Return what knowledge_read says of the files of a document, `entries` with the path and the bytes of each:
    those at its top and its text files first, up to FILES_SHOWN, and how many more each folder has, such as the
    hundreds of figures and sources of a paper's TeX.
    """

    def first(entry: dict[str, Any]) -> tuple[bool, bool, int, str]:
        path = str(entry["path"])
        return "/" in path, Path(path).suffix.lower() not in TEXT_FILES, path.count("/"), path

    ordered = sorted(entries, key=first)
    named = ", ".join(f"{entry['path']} ({entry['bytes']} bytes)" for entry in ordered[:FILES_SHOWN])
    rest: dict[str, int] = {}
    for entry in ordered[FILES_SHOWN:]:
        path = str(entry["path"])
        folder = f"{path.split('/', 1)[0]}/" if "/" in path else "its top"
        rest[folder] = rest.get(folder, 0) + 1
    more = "; and " + ", ".join(f"{count} more in {folder}" for folder, count in sorted(rest.items())) if rest else ""
    return f"Files: {named}{more}"


def text_line(found: dict[str, Any]) -> str:
    """Return where a client that reads files by their path reads document `found` whole, as knowledge_read without a
    file gives it: its text.md, else its folder.
    """
    whole = next((entry for entry in found["files"] if entry["path"] == "text.md"), None)
    if whole is None:
        return f"Read or grep its files in its folder, {found['folder']}."
    return f"Its whole text is {found['folder']}/text.md, {whole['bytes']} bytes: read or grep it there, at once."


def connections_text(links: list[dict[str, Any]]) -> str:
    """Return the documents a document connects to, for knowledge_read, of the kinds of LINK_ORDER, the closest
    kinds first, each with how many there are and the first LINKS_SHOWN of them, the most similar first, as a
    document may name hundreds of others; "" when it connects to none of them.
    """
    by_kind: dict[str, list[dict[str, Any]]] = {}
    for link in links:
        if link["kind"] in LINK_ORDER:
            by_kind.setdefault(str(link["kind"]), []).append(link)
    if not by_kind:
        return ""
    parts = []
    for kind in sorted(by_kind, key=LINK_ORDER.index):
        found = sorted(by_kind[kind], key=lambda link: -float(link.get("score") or 0))
        named = "; ".join(
            f"{link['id']}{f' ({link["score"]:.2f})' if 'score' in link else ''} {link['title']}"
            for link in found[:LINKS_SHOWN]
        )
        more = f"; and {len(found) - LINKS_SHOWN} more" if len(found) > LINKS_SHOWN else ""
        parts.append(f"{kind} ({len(found)}): {named}{more}")
    return f"Connects to {sum(len(found) for found in by_kind.values())} document(s). " + ". ".join(parts) + "."


class CodeTools:
    """The tools that read the code base through `client`, a client of the daemon: its repositories, their files,
    and the tools of codebase-memory-mcp on their indexes, each as a method of its name.
    """

    client: Any

    def _code_list_projects(self) -> str:
        lines = [repo_line(found) for found in self.client.get("/api/code")["repos"]]
        return "\n".join(lines) or "The code base has no repository yet: a user adds one on its page of the website."

    def _code_read(self, project: str, path: str = "", offset: int = 0, branch: str = "") -> str:
        return str(self.client.get("/api/code/read", repo=project, file=path, offset=int(offset), branch=branch))

    def _code_grep(self, project: str, pattern: str, branch: str = "", path: str = "") -> str:
        return str(self.client.get("/api/code/grep", repo=project, pattern=pattern, branch=branch, path=path))

    def _code_branches(self, project: str) -> str:
        return str(self.client.get("/api/code/branches", repo=project))

    def _code_tool(self, tool: str, arguments: dict[str, Any]) -> str:
        """Return the answer of codebase-memory-mcp's tool `tool` with `arguments`, through the daemon."""
        return str(self.client.post("/api/code/tool", {"tool": tool, "arguments": arguments}))


def code_method(tool: str) -> Callable[..., str]:
    """Return the method of the agents' tool of codebase-memory-mcp's tool `tool`."""

    def method(self: CodeTools, **arguments: Any) -> str:
        return self._code_tool(tool, arguments)

    return method


for _name, _tool in TOOLS.items():
    setattr(CodeTools, f"_{_name}", code_method(_tool))


def repo_line(found: dict[str, Any]) -> str:
    """Return a repository of the code base in a line, for a model: its name, branch and commit, its index, and where
    it comes from and is.
    """
    graph = found.get("graph") or {}
    index = f"{graph['nodes']} nodes" if graph.get("state") == "ready" else f"index {graph.get('state') or 'not made'}"
    state = "" if found["state"] == "ready" else f", {found['state']}"
    commit = f" at {found['commit'][:8]}: {found['subject']}" if found.get("commit") else ""
    return f"{found['name']} ({found['branch'] or 'default branch'}{commit}; {index}{state}) from {found['url']}, in {found['folder']}"


def render(post: dict[str, Any]) -> str:
    """Return a post as text for a model."""
    verdict = f", {post['verdict']}" if post.get("verdict") else ""
    cited = [f"#{ref}" for ref in post.get("refs") or []]
    refs = f" (cites {', '.join(cited)})" if cited else ""
    topics = f" [topics: {', '.join(post['topics'])}]" if post.get("topics") else ""
    head = f"#{post['id']} [{post['type']}] {post['title']} -- by {post['author']}{verdict}{refs}{topics}"
    text = f"{head}\n{post['body']}" if post.get("body") else head
    named = post.get("named") or {}
    if named:  # what the posts it names by number are, so that the reader need not open them
        text += "\n(" + "; ".join(f"#{number}: {title}" for number, title in named.items()) + ")"
    return text


class SourceTools(CodeTools):
    """The tools that read F9 AI's shared sources, with or without a board: its knowledge base, arXiv and its code
    base, through `client`, a client of the daemon or of a hub, and ATLAS Search, through `atlas`, when the agent may
    read it.
    """

    client: Any
    atlas: Service | None
    indico: Service | None = None  # Indico, as the user whose work it is sees it, when they added a token
    gitlab: Service | None = None  # GitLab, read only, as the user whose work it is sees it, when they added a token
    cds: Service | None = None  # CDS, as the user whose work it is sees it, when they added their CERN login
    config: ToolsConfig
    paths = False  # whether its client reads the base's files by their path, as a Claude Code session over MCP does

    def _relayed(self, service: Service, name: str, arguments: str) -> str:
        """Run tool `name` of `service`, Indico, GitLab or CDS, with `arguments`, a JSON object, as the user of the
        token.
        """
        try:
            kwargs = json.loads(arguments or "{}")
        except json.JSONDecodeError as e:
            return f"Error: arguments are not valid JSON ({e}): {arguments[:500]}"
        if not isinstance(kwargs, dict):
            return "Error: arguments must be a JSON object."
        try:
            return truncate(service.call(name, kwargs), self.config.max_output_chars)
        except (IndicoError, GitLabError, CdsError) as e:
            return f"Error: {e}"

    def _atlas(self, name: str, arguments: str) -> str:
        """Run tool `name` of ATLAS Search with `arguments`, a JSON object, on its server."""
        try:
            kwargs = json.loads(arguments or "{}")
        except json.JSONDecodeError as e:
            return f"Error: arguments are not valid JSON ({e}): {arguments[:500]}"
        if not isinstance(kwargs, dict) or self.atlas is None:
            return "Error: arguments must be a JSON object."
        try:
            text = self.atlas.call(name, kwargs)
        except McpError as e:
            if "Unknown tool" not in str(e):
                return f"Error: {e}"
            time.sleep(ATLAS_RETRY)  # its server lost the tool for a moment, as it does now and then
            try:
                text = self.atlas.call(name, kwargs)
            except McpError as again:
                return f"Error: {again}"
        return truncate(compact(name, text), self.config.max_output_chars)

    def _knowledge_search(
        self, query: str = "", k: int = 8, topic: str = "", since: str = "", until: str = "", kind: str = "",
        sort: str = "",
    ) -> str:  # fmt: skip
        lines = []
        texts = False
        asked = {"q": query, "k": int(k), "topic": topic, "since": since, "until": until, "kind": kind, "sort": sort}
        for found in self.client.get("/api/knowledge/search", **asked):
            when = found.get("date") or found.get("year")
            year = f" {when}" if when else ""
            tags = "".join(f" #{tag}" for tag in (found.get("topics") or [])[:TAGS])
            where = f" ({found['section']})" if found.get("section") else ""
            lines.append(f"{found['id']}{year} [{found['kind']}] {found['title']}{tags}{where}: {found['passage']}")
            if self.paths and found.get("path"):  # its whole text, read at once where it is
                lines.append(f"  {found['path']}")
                texts = True
        of = f" of topic {topic}" if topic.strip() else ""
        if texts:
            lines.append(TEXTS_HINT)
        return "\n".join(lines) or f"Nothing in the knowledge base{of} matches."

    def _knowledge_topics(self, match: str = "") -> str:
        found = self.client.get("/api/knowledge/topics")
        merged = ""
        if match.strip():
            words = match.strip().lower()
            found = [item for item in found if words in str(item["topic"]).lower()]
            aliases = self.client.get("/api/knowledge/aliases")
            gone = [f"{old} -> {kept}" for old, kept in sorted(aliases.items()) if words in old or words in kept]
            if gone:
                merged = f"\nMerged into others, so filed under the kept one: {', '.join(gone[:TOPICS_SHOWN])}."
            if not found:
                return f"No topic of the base has {match.strip()} in its name.{merged}"
        named = ", ".join(f"{item['topic']} ({item['documents']})" for item in found[:TOPICS_SHOWN])
        more = len(found) - TOPICS_SHOWN
        listed = named + (f"; and {more} more, of fewer documents: match narrows them" if more > 0 else "")
        return (listed or "The base has no topics yet.") + merged

    def _knowledge_merge(self, old: str, kept: str, reason: str) -> str:
        found = self.client.post("/api/knowledge/topics/merge", {"old": old, "kept": kept, "reason": reason})
        short = f" These have fewer than 3 topics now: {', '.join(found['short'])}." if found["short"] else ""
        return (
            f"{found['old']} is merged into {found['kept']}: {len(found['moved'])} document(s) moved, and every write "
            f"of {found['old']} files under {found['kept']} from now on.{short}"
        )

    def _knowledge_tag(
        self, document: str, topics: list[str] | None = None, drop: list[str] | None = None, replace: bool = False
    ) -> str:
        if not topics and not drop:
            raise ToolError("Give the topics to file it under, or those to drop.")
        data = {"topics": topics or [], "drop": drop or [], "replace": bool(replace)}
        found = self.client.post(f"{document_path(document)}/topics", data)
        return f"{document} has topics {', '.join(found['topics']) or 'none'}."

    def _knowledge_edit(
        self,
        document: str,
        reason: str,
        title: str | None = None,
        authors: list[str] | None = None,
        date: str | int | None = None,
    ) -> str:
        given = {"title": title, "authors": authors, "date": None if date is None else str(date)}
        data = {key: value for key, value in given.items() if value is not None}
        if not data:
            raise ToolError("Give the title, the authors or the date that you correct.")
        found = self.client.post(f"{document_path(document)}/edit", {**data, "reason": reason})
        names = list(found.get("authors") or [])
        by = f", by {', '.join(names[:3])}{' et al.' if len(names) > 3 else ''}" if names else ""
        when = found.get("date") or found.get("year")
        return f"{found['id']} is now: {found.get('title', '')}{by}{', ' + when if when else ''}."

    def _knowledge_remove(self, document: str, reason: str) -> str:
        return str(self.client.post(f"{document_path(document)}/remove", {"reason": reason}))

    def _knowledge_read(self, document: str, file: str = "", offset: int = 0, find: str = "") -> str:
        if find.strip():
            name = file or "text.md"
            where = f"{file} of {document}" if file else document
            asked = {"q": find, "file": file} if file else {"q": find}
            passages = self.client.get(f"{document_path(document)}/find", **asked)
            if not passages:
                return f"Nothing in {where} matches {find}."
            lines = [f"The passages of {where} that match, the best first:"]
            for number, found in enumerate(passages, 1):
                at = f", at offset {found['offset']} of {name}" if found.get("offset") is not None else ""
                lines.append(f"\n[{number}] {found['section'] or 'start'}{at}:\n{found['text']}")
            path = passages[0].get("path") if self.paths else ""
            lines.append(
                f"\nRead on from a passage in {path}, where grep finds its words, or with knowledge_read, file "
                f"{name} and its offset."
                if path
                else f"\nRead on from a passage with knowledge_read, file {name} and its offset."
            )
            return "\n".join(lines)
        if file:
            return str(self.client.get(f"{document_path(document)}/file", file=file, offset=int(offset)))
        found = self.client.get(document_path(document))
        lines = [f"{found['id']} [{found.get('kind', '')}] {found.get('title', '')}"]
        for key in ("authors", "year", "date", "journal", "url", "source", "topics"):
            value = found.get(key)
            if value:
                lines.append(f"{key}: {', '.join(value) if isinstance(value, list) else value}")
        lines.append(f"added by: {added_by(found)}")
        lines.append(f"folder: {found['folder']}")
        if found.get("abstract"):
            lines.append(f"\nAbstract: {found['abstract']}")
        if found.get("summary_old"):
            lines.append("\nIts summary is of an earlier version of it: its text.md says what it holds now.")
        lines.append(f"\n{found['summary']}" if found.get("summary") else "\nNo summary yet.")
        lines.append(f"\n{files_line(found['files'])}")
        if self.paths:
            lines.append(text_line(found))
        images = found.get("images") or []
        if images:
            pages = sum(1 for name in images if name.startswith("pages/"))
            lines.append(
                f"Images: {len(images) - pages} figure(s) and {pages} page(s), such as {', '.join(images[:4])}: a "
                "Claude agent looks at them with Read, in the folder."
            )
        connections = connections_text(found.get("links") or [])
        if connections:
            lines.append(connections)
        return "\n".join(lines)

    def _arxiv_search(self, query: str, max: int = 10) -> str:  # noqa: A002  the name the model sees
        lines = []
        searched = arxiv_query(query)
        papers = self.client.get("/api/knowledge/arxiv", timeout=ARXIV_SECONDS, q=searched, max=int(max))
        chars = min(ABSTRACT_CHARS, ARXIV_ROOM // (len(papers) or 1))  # of each abstract: max is the parameter
        for paper in papers:
            have = " [in the knowledge base]" if paper.get("in_base") else ""
            authors = ", ".join(paper["authors"][:4]) + (" et al." if len(paper["authors"]) > 4 else "")
            abstract = " ".join(str(paper["abstract"]).split())
            if len(abstract) > chars:
                abstract = abstract[: chars - 3] + "..."
            lines.append(f"arXiv:{paper['id']} ({paper['year']}) {paper['title']}{have}; {authors}\n  {abstract}")
        if lines or searched == query:
            return "\n".join(lines) or "arXiv has nothing for that search."
        return (
            f"No paper on arXiv has all of these words, searched as {searched}: leave some out, or join them with OR "
            "in arXiv's query language."
        )


def arxiv_query(text: str) -> str:
    """Return search `text` in arXiv's query language: as it is when it uses that language, else its words joined
    with AND, as arXiv joins plain words with OR and so finds the papers that have any one of them.
    """
    if ARXIV_LANGUAGE.search(text):
        return text
    words = [word for word in ARXIV_WORD.findall(text) if word.lower() not in ARXIV_STOP]
    return " AND ".join(f"all:{word}" for word in words) or text


class SwarmTools(SourceTools, Tools):
    """The file tools of `mode`, plus the board, messages and the report of task `task`."""

    # Loaded when a Claude session starts; the others when it searches for them.
    upfront: tuple[str, ...] = ("report", "post", "board_search")

    def __init__(
        self,
        workdir: Path,
        mode: str,
        config: ToolsConfig,
        client: HubClient,
        task: dict[str, Any],
        before_report: Callable[[], str | None] | None = None,
        before_post: Callable[[], str | None] | None = None,
        atlas: Service | None = None,
        indico: Service | None = None,
        gitlab: Service | None = None,
        cds: Service | None = None,
    ) -> None:
        super().__init__(workdir, mode, config)
        self.atlas = atlas  # the read-only tools of ATLAS Search, when the owner of its subforum added a token
        self.indico = indico  # the tools of Indico, when the owner of its subforum added a token
        self.gitlab = gitlab  # the read-only tools of GitLab, when the owner of its subforum added a token
        self.cds = cds  # the tools of CDS, when the owner of its subforum added their CERN login
        self.client = client
        self.task = task
        self.before_report = before_report  # run before the report goes in, its line added to the report
        self.before_post = before_post  # run before a post goes in, its line added to the post
        self.reported: int | None = None  # the post of the report, once there is one

    def instructions(self) -> str:
        """Return what a Claude agent of a subforum hears of these tools at the start of its session."""
        return (
            "Your subforum's board: read and search it, post what you find, message the other agents, and hand your "
            f"task in with report, which ends it.\n\n{KNOWLEDGE_GUIDE} {ARXIV_GUIDE}\n\n{CODE_GUIDE}"
            + (f"\n\n{INDICO_GUIDE}" if self.indico is not None else "")
            + (f"\n\n{GITLAB_GUIDE}" if self.gitlab is not None else "")
            + (f"\n\n{CDS_GUIDE}" if self.cds is not None else "")
        )

    def finishes(self, name: str) -> bool:
        """Return whether tool `name` hands the task's report in."""
        return name == "report"

    def at_end(self, name: str) -> bool:
        """Return whether tool `name` may run when the final report is due: the report, and the answers to messages,
        which come first.
        """
        return name in ("report", "message")

    def schemas(self) -> list[dict[str, Any]]:
        """Return the OpenAI tool definitions of the file tools, the board tools and the report."""
        schemas = super().schemas()
        for name, (description, properties, required) in AGENT_TOOLS.items():
            parameters = {"type": "object", "properties": properties, "required": required}
            schemas.append(
                {"type": "function", "function": {"name": name, "description": description, "parameters": parameters}}
            )
        extra = {**(self.atlas.specs if self.atlas is not None else {})}
        extra.update(self.indico.specs if self.indico is not None else {})
        extra.update(self.gitlab.specs if self.gitlab is not None else {})
        extra.update(self.cds.specs if self.cds is not None else {})
        for name, (description, schema) in extra.items():
            schemas.append(
                {"type": "function", "function": {"name": name, "description": description, "parameters": schema}}
            )
        return schemas

    def call(self, name: str, arguments: str) -> str:
        """Run tool `name`: a board tool here, a tool of ATLAS Search on its server, of Indico, of GitLab or of CDS,
        or a file tool in `Tools`.
        """
        if self.atlas is not None and name in self.atlas.specs:
            return self._atlas(name, arguments)
        for service in (self.indico, self.gitlab, self.cds):
            if service is not None and name in service.specs:
                return self._relayed(service, name, arguments)
        if name not in AGENT_TOOLS:
            return super().call(name, arguments)
        try:
            kwargs = json.loads(arguments or "{}")
        except json.JSONDecodeError as e:
            return f"Error: arguments are not valid JSON ({e}): {arguments[:500]}"
        if not isinstance(kwargs, dict):
            return "Error: arguments must be a JSON object."
        try:
            return truncate(str(getattr(self, f"_{name}")(**kwargs)), self.config.max_output_chars)
        except (HubError, ToolError, BoardError) as e:  # BoardError: a reference that names no post, as f/beta/12
            return f"Error: {e}"
        except TypeError as e:
            return f"Error: wrong arguments for {name}: {e}"

    def _board_search(self, query: str = "", topic: str = "") -> str:
        if not query.strip() and not topic.strip():
            raise ToolError("Give words to look for, a topic, or both.")
        params: dict[str, Any] = {"q": query}
        if topic.strip():
            params["topic"] = topic.strip().lower()
        lines = []
        for post in self.client.get("/api/search", **params):
            verdict = f" [{post['verdict']}]" if post.get("verdict") else ""
            lines.append(f"#{post['id']} [{post['type']}]{verdict} {post['title']} ({post['author']})")
        return "\n".join(lines) or "Nothing on the board matches."

    def _knowledge_add(self, source: str) -> str:
        found = self.client.post("/api/knowledge/documents", {"source": source}, timeout=ADD_SECONDS)
        if "import" in found:
            return import_said(found["import"])
        files = ", ".join(entry["path"] for entry in found.get("files", []))
        return f"Kept {found['id']}: {found.get('title', '')}, with {files}. Read it with knowledge_read."

    def _knowledge_summarize(
        self, document: str, summary: str, conclusions: str, topics: list[str] | None = None
    ) -> str:
        data = {"summary": summary, "conclusions": conclusions, "topics": topics or []}
        found = self.client.post(f"{document_path(document)}/summary", data)
        return f"Kept the summary of {found['id']}, with topics {', '.join(found.get('topics') or []) or 'none'}."

    def _knowledge_list(self, topic: str = "", page: int = 1) -> str:
        found = self.client.get("/api/knowledge/documents", topic=topic, page=int(page), per=LIST_PER)
        of = f" of topic {topic}" if topic else ""
        lines = [f"Page {found['page']} of {found['pages']}, of {found['total']} documents{of}:"]
        for entry in found["documents"]:
            year = f"{entry.get('date') or entry['year']}, " if entry.get("date") or entry["year"] else ""
            topics = f" [{', '.join(entry['topics'])}]" if entry["topics"] else ""
            summary = entry["line"] if entry["summarized"] else "no summary yet"
            if entry.get("summary_old"):
                summary = f"{summary} (a summary of an earlier version of it)"
            lines.append(f"  {entry['id']} ({year}{entry['kind']}) {entry['title']}{topics}: {summary}")
        return "\n".join(lines)

    def _knowledge_todo(self, topic: str = "", most: int = 20) -> str:
        found = self.client.get("/api/knowledge/todo", topic=topic, most=int(most))
        of = f" of topic {topic}" if topic else ""
        counts = found["counts"]
        lines = [
            f"Documents{of}: {counts['documents']}; without a summary: {counts['without_summary']}; with one of an "
            f"earlier version of them: {counts['old_summary']}; with fewer than {FEWEST_TOPICS} topics: "
            f"{counts['few_topics']}. Their topics: {counts['topics']}; of {FEW_DOCUMENTS} documents at most: "
            f"{counts['small_topics']}.",
            f"Papers that documents{of} cite and the base has not:",
        ]
        for entry in found["wanted"]:
            title = f" {entry['title']}" if entry["title"] else ""
            lines.append(f"  {entry['ref'].replace('arxiv:', 'arXiv:')} (cited by {entry['cited_by']}){title}")
        lines.append(
            f"Documents{of} without a summary, or with one of an earlier version of them, the most cited first:"
        )
        for entry in found["unsummarized"]:
            year = f"{entry.get('date') or entry['year']}, " if entry.get("date") or entry["year"] else ""
            old = ", its summary of an earlier version" if entry.get("old") else ""
            lines.append(f"  {entry['id']} ({year}cited by {entry['cited_by']}{old}) {entry['title']}")
        return "\n".join(lines)

    def _board_topics(self) -> str:
        found = self.client.get("/api/topics")
        return ", ".join(f"{item['topic']} ({item['posts']})" for item in found) or "No post has a topic yet."

    def _board_read(self, post: int | str) -> str:
        found = self.client.get(f"/api/read/{ref_of(post)}")
        return "\n\n".join(render(item) for item in found["posts"])

    def _post(
        self,
        type: str,  # noqa: A002  the name the model sees
        title: str,
        body: str = "",
        reply_to: int | None = None,
        refs: list[int] | None = None,
        topics: list[str] | None = None,
    ) -> str:
        if self.before_post is not None:
            line = self.before_post()
            if line:
                body = f"{body}\n\n{line}".strip()
        data = {
            "type": type,
            "title": title,
            "body": body,
            "reply_to": reply_to,
            "refs": refs or [],
            "task": self.task["id"],
            "topics": topics or [],
        }
        return f"Posted #{self.client.post('/api/posts', data)['id']}."

    def _message(self, to: str, text: str, reply_to: int | None = None) -> str:
        sent = self.client.post("/api/messages", {"to": to, "body": text, "reply_to": reply_to})["id"]
        return f"Sent message #{sent} to {to}."

    def _messages(self) -> str:
        me = self.task["assignee"]
        lines = []
        for message in reversed(self.client.get("/api/messages", limit=MESSAGES)):
            if message["recipient"] == me and message["kind"] == "message" and not message["reply_to"]:
                waits = "" if message["answer"] else ", waits for your answer"
            else:
                waits = ""
            answers = f", answers #{message['reply_to']}" if message["reply_to"] else ""
            kind = f" {message['kind']}" if message["kind"] != "message" else ""
            body = " ".join(message["body"].split())
            lines.append(
                f"#{message['id']}{kind} {message['sender']} to {message['recipient']}{answers}{waits}: {body}"
            )
        return "\n".join(lines) or "No messages yet."

    def _report(self, **fields: Any) -> str:
        if self.reported is not None:
            raise ToolError(f"You already reported, as #{self.reported}. Reply with one line, without tools.")
        if self.before_report is not None:
            line = self.before_report()
            if line:
                fields["body"] = f"{fields.get('body', '')}\n\n{line}".strip()
        answer = self.client.post("/api/report", {**fields, "task": self.task["id"]})
        self.reported = answer["post"] if answer["post"] is not None else 0
        posted = f" as #{answer['post']}" if answer["post"] is not None else ""
        return f"Your report is in{posted}. Your task is over: reply with one line, without tools."
