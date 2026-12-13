"""The tools of a swarm's agent besides its file tools: the board, direct messages and the report of its task."""

import json
import re
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from f9_ai.agents.tools import ToolError, Tools, ToolsConfig, truncate
from f9_ai.atlas.search import McpError, compact
from f9_ai.gitlab import GUIDE as GITLAB_GUIDE
from f9_ai.gitlab import GitLabError
from f9_ai.swarm.board import MEMBER_TYPES, VOTED_TYPES, ref_of, task_number, task_ref
from f9_ai.swarm.cds import GUIDE as CDS_GUIDE
from f9_ai.swarm.cds import CdsError
from f9_ai.swarm.client import HubClient, HubError
from f9_ai.swarm.codebase import TOOLS, tool_specs
from f9_ai.swarm.indico import GUIDE as INDICO_GUIDE
from f9_ai.swarm.indico import IndicoError
from f9_ai.swarm.jobs import JOB_KINDS, PROBE_SECONDS, QUIET_MINUTES, parse_probe, probe_command, ssh_name
from f9_ai.swarm.knowledge import (
    FEW_DOCUMENTS,
    FEWEST_TOPICS,
    SEARCH_KINDS,
    SEARCH_SORTS,
    TOPICS,
    added_by,
    import_said,
)
from f9_ai.swarm.services import Service

# A conclusion is a task's report, and a handoff a part of it that release hands on.
POST_TYPES = [kind for kind in MEMBER_TYPES if kind not in ("conclusion", "handoff")]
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
REPORTS: dict[str, tuple[str, dict[str, Any], list[str]]] = {
    "work": (
        "Finish your task. outcome is done (with your conclusion: the claim in the title, the evidence and how "
        "you verified it in the body), failed (what you tried and why it did not work) or blocked (what you "
        "need; when it is a tool you lack, name it in tools, and an agent that has it takes the task on). The "
        "report goes on the board, where the Admin and the reviewers judge it.",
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
            "refs": {
                "type": "array",
                "items": {"type": ["integer", "string"]},
                "description": "Posts it builds on: 12 of your subforum, f/<subforum>/12 of another",
            },
            "topics": {
                "type": "array",
                "items": {"type": "string"},
                "description": "1 to 3 short topics, such as pytorch or data-loading, that help others find it",
            },
            "tools": {
                "type": "array",
                "items": {"type": "string"},
                "description": "With blocked: the tools your task needs and you lack, such as knowledge_add",
            },
        },
        ["outcome", "title", "body"],
    ),
    "review": (
        "Finish your review. verdict is endorse (you checked it and it holds), challenge (it is wrong or not "
        "supported: say what) or flag (you cannot judge it and someone else should).",
        {
            "verdict": {"type": "string", "enum": ["endorse", "challenge", "flag"]},
            "title": {"type": "string", "description": "Your verdict in one line"},
            "body": {"type": "string", "description": "What you checked and what you found"},
        },
        ["verdict", "title", "body"],
    ),
    "opinion": (
        "Finish with your second opinion. verdict is endorse (you checked it and it holds), challenge (it is "
        "wrong or not supported: say what) or flag (the case lacks what you need to judge it).",
        {
            "verdict": {"type": "string", "enum": ["endorse", "challenge", "flag"]},
            "title": {"type": "string", "description": "Your verdict in one line"},
            "body": {"type": "string", "description": "What you checked and what you found"},
        },
        ["verdict", "title", "body"],
    ),
    "check": (
        "Finish your check of the finding. verdict is confirm (you checked it and it holds: say how), contest (your "
        "evidence says otherwise: give it) or add (it holds, and you add what it missed). Your answer goes in its "
        "thread, where its author hears of it.",
        {
            "verdict": {"type": "string", "enum": ["confirm", "contest", "add"]},
            "title": {"type": "string", "description": "What you found, in plain words, without #ids"},
            "body": {"type": "string", "description": "What you checked, and the evidence: files, lines, values"},
            "refs": {
                "type": "array",
                "items": {"type": ["integer", "string"]},
                "description": "Posts it builds on: 12 of your subforum, f/<subforum>/12 of another",
            },
        },
        ["verdict", "title", "body"],
    ),
    "decide": (
        "Finish your decision. outcome is accept (it holds: the hub accepts it for the Admin and merges its work; "
        "say why in the body) or pass (the Admin should judge it: say what it should look at). You never reject.",
        {
            "outcome": {"type": "string", "enum": ["accept", "pass"]},
            "title": {"type": "string", "description": "Your decision in one line"},
            "body": {"type": "string", "description": "What you checked, and why it holds or what is unsure"},
        },
        ["outcome", "title", "body"],
    ),
    "answer": (
        "Finish your answer. outcome is answered (the answer in one line as the title, and in the body how you "
        "know: what you checked or ran) or unknown (you could not find out: say what you checked, for whoever "
        "tries next). The answer goes in the question's thread, where its author hears of it.",
        {
            "outcome": {"type": "string", "enum": ["answered", "unknown"]},
            "title": {"type": "string", "description": "The answer in one line, at most 100 characters"},
            "body": {"type": "string", "description": "How you know it, or what you checked; a few lines"},
            "refs": {
                "type": "array",
                "items": {"type": ["integer", "string"]},
                "description": "Posts it builds on: 12 of your subforum, f/<subforum>/12 of another",
            },
        },
        ["outcome", "title", "body"],
    ),
    "revise": (
        "Finish your fix of the challenged conclusion. outcome is done (the revised conclusion: the claim in the "
        "title, the evidence and how you verified it in the body, with what you changed to meet the challenge), "
        "holds (it is right as it is: the evidence against the challenge in the body) or failed (it cannot be "
        "fixed: say why). A revised conclusion is reviewed again.",
        {
            "outcome": {"type": "string", "enum": ["done", "holds", "failed"]},
            "title": {"type": "string", "description": "The revised conclusion, or your answer, in one line"},
            "body": {"type": "string", "description": "Evidence, how you checked it, files changed; a few lines"},
            "test": {
                "type": "string",
                "description": "A test that fails before your change and passes after it: its command, and what it "
                "gave before and after. Empty when there is none",
            },
            "unverified": {"type": "string", "description": "What you did not verify. Empty when you verified it all"},
            "refs": {
                "type": "array",
                "items": {"type": ["integer", "string"]},
                "description": "Posts it builds on: 12 of your subforum, f/<subforum>/12 of another",
            },
        },
        ["outcome", "title", "body"],
    ),
    "summary": (
        "Finish with the summary of the thread, which stands for it: what was asked, what was found and the "
        "evidence for it, what was settled or ruled out and why, and what is open, citing posts as #id. As long as "
        "the thread needs, and no longer.",
        {"body": {"type": "string"}},
        ["body"],
    ),
    "dispatch": (
        "Finish with what you did: the tasks you created and why, in a few lines.",
        {"body": {"type": "string"}},
        ["body"],
    ),
    "moderate": (
        "Finish with what you decided and why, in a few lines.",
        {"body": {"type": "string"}},
        ["body"],
    ),
    "brief": (
        "Finish with your summary for the Admin, which stands for the texts of the agents in your task: for each "
        "item, what bears on its decision and what the Admin must decide; then the deputy's acceptances worth a "
        "check, and why; then what else the Admin must know. Cite posts as #id. A few lines per item, and no more "
        "than the texts need.",
        {"body": {"type": "string"}},
        ["body"],
    ),
    "lead": (
        "Finish with what you did: the tasks you created for your team and why, in a few lines.",
        {"body": {"type": "string"}},
        ["body"],
    ),
    "tend": (
        "Finish with what you did: the proposals you took up and dropped, the tasks you created, dropped and rewired, "
        "and why, in a few lines; or that nothing needed doing.",
        {"body": {"type": "string"}},
        ["body"],
    ),
    "report": (
        "Finish with the final report, its whole text in body, as your task says.",
        {"body": {"type": "string"}},
        ["body"],
    ),
    "checkpoint": (
        "Finish with the checkpoint, its whole text in body, as your task says.",
        {"body": {"type": "string"}},
        ["body"],
    ),
    "discuss": (
        "Finish your round with what you voted and answered, in a line or two. Your votes and replies are on the "
        "board already.",
        {"body": {"type": "string"}},
        ["body"],
    ),
    "reply": (
        "Finish once you answered every message that waits for you, with a line on what you answered.",
        {"body": {"type": "string"}},
        ["body"],
    ),
}
TITLES = {
    "summary": "Summary", "dispatch": "Dispatched", "moderate": "Moderated", "brief": "Briefing",
    "report": "Final report", "checkpoint": "Checkpoint", "lead": "Planned", "discuss": "Discussed", "reply": "Answered",
    "tend": "Tended",
}  # fmt: skip
# The tools of the staff, by the kind of their task. The hub checks the powers behind each.
STAFF: dict[str, dict[str, tuple[str, dict[str, Any], list[str]]]] = {
    "dispatch": {
        "create_task": (
            "Create a task: small, with one goal and a check that says when it is done. role is the role that "
            "does it: a specialist of the crew for work in its field, else worker. priority is 1 (high), 2 or 3 (low). after lists the tasks whose results it "
            "builds on: it starts when they are over, with their results. To chain the tasks you create in one "
            "turn, give each a name and put the names in after of those that follow. subforum puts it in the "
            "subforum of its area, whose lead rolls its conclusion up with the others of the area; without it, it "
            "goes where your task is.",
            {
                "title": {"type": "string", "description": "At most 100 characters"},
                "detail": {"type": "string", "description": "What done means and how to check it"},
                "role": {"type": "string"},
                "priority": {"type": "integer"},
                "after": {
                    "type": "array",
                    "items": {"type": ["integer", "string"]},
                    "description": "The tasks it waits for: by number, as t12, or by name: of a task you created "
                    "before in this task, or of one the Admin named",
                },
                "name": {
                    "type": "string",
                    "description": "A short name for it, such as outline, that after of the tasks you create next may "
                    "use before you know its number",
                },
                "subforum": {"type": "string", "description": "The subforum of its area, where it has one"},
                "tools": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "The tools it needs that not every agent has, such as bash or knowledge_add: the hub "
                    "gives it only to an agent that has them",
                },
                "closes": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "The labels of the review comments it closes, such as EB1:M2",
                },
            },
            ["title", "detail", "role"],
        ),
    },
    "lead": {},  # filled below: a planner that leads a subforum creates tasks as for the goal, in its subforum
    "work": {
        "split_task": (
            "Hand a part of your task to another agent, as a new small task: one goal, its own items, and a check "
            "that says when it is done. Split when your task is bigger than a small step, or when agents idle that "
            "could take a part, and do one part yourself; then leave the parts you split off to them. role is the "
            "role that does it, by default yours. after lists the tasks whose results it builds on, by number or "
            "by the name you gave one you split off before: never your own task when the part needs nothing of "
            "its result, as it would wait for your report.",
            {
                "title": {"type": "string", "description": "At most 100 characters"},
                "detail": {"type": "string", "description": "What done means and how to check it"},
                "role": {"type": "string"},
                "after": {
                    "type": "array",
                    "items": {"type": ["integer", "string"]},
                    "description": "The tasks it waits for: by number, as t12, or by name: of a task you created "
                    "before in this task, or of one the Admin named",
                },
                "name": {
                    "type": "string",
                    "description": "A short name for it, such as outline, that after of the tasks you create next may "
                    "use before you know its number",
                },
                "tools": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "The tools it needs that not every agent has, such as bash or knowledge_add: the hub "
                    "gives it only to an agent that has them",
                },
                "closes": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "The labels of the review comments it closes, by default those of your task",
                },
            },
            ["title", "detail"],
        ),
        "release": (
            "Hand a part of your task's result to the tasks that wait for it, as soon as you have that part, so that "
            "they start on it now rather than when you report: such as the list of documents of one range, or one "
            "module of several done. Only a part a task can start on, and only to a task that waits for nothing but "
            "yours: never to one that needs your whole result, such as a count or a report after all the work. "
            'to names them by number, such as ["t12"], or ["all"]; the title says the part in plain words, and the '
            "body gives it whole, for an agent that knows nothing of your task. Your work so far goes with it, merged "
            "into theirs. Then go on with the rest: your report still gives the whole result.",
            {
                "to": {
                    "type": "array",
                    "items": {"type": ["integer", "string"]},
                    "description": "The open tasks that wait for yours, by number, as t12, or all",
                },
                "title": {"type": "string", "description": "At most 100 characters"},
                "body": {"type": "string"},
            },
            ["to", "title", "body"],
        ),
    },
    "moderate": {
        "reject_post": (
            "Hide a post that is noise: off the goal, a duplicate, or empty. Say why; the author is told.",
            {"post": {"type": "integer"}, "reason": {"type": "string"}},
            ["post", "reason"],
        ),
        "lock_thread": (
            "Lock a thread that goes in circles, so nobody replies to it any more.",
            {"post": {"type": "integer", "description": "Any post of the thread"}, "reason": {"type": "string"}},
            ["post", "reason"],
        ),
        "nudge": (
            "Send an agent an instruction it must follow, such as to change its approach.",
            {"agent": {"type": "string"}, "text": {"type": "string"}},
            ["agent", "text"],
        ),
        "mute": (
            "Mute an agent for at most 60 minutes: it takes no tasks and cannot post. Say why.",
            {"agent": {"type": "string"}, "minutes": {"type": "integer"}, "reason": {"type": "string"}},
            ["agent", "minutes", "reason"],
        ),
    },
}
SPECS: dict[str, tuple[str, dict[str, Any], list[str]]] = {
    "board_search": (
        "Search the swarm's board, by meaning and by words: your subforum, or with everywhere every subforum of the "
        "swarm, which you may read but not write in. Returns '#id [type] title (author)' lines, the closest first: "
        "each subforum numbers its own posts, so a post of another is f/<subforum>/<id>. "
        "Search before you post, so you build on the swarm's work instead of repeating it. A topic alone lists the "
        "latest posts of that topic.",
        {
            "query": {"type": "string", "description": "What you look for: words, or a question"},
            "topic": {"type": "string", "description": "Only posts of this topic, such as pytorch"},
            "everywhere": {"type": "boolean", "description": "Search every subforum, not only yours"},
        },
        [],
    ),
    "board_topics": (
        "List the topics of the board's posts, the most used first: of your subforum, or with everywhere of every "
        "subforum. Search a topic with board_search.",
        {"everywhere": {"type": "boolean", "description": "Every subforum, not only yours"}},
        [],
    ),
    "board_read": (
        "Read a post with its whole thread: every post with its author, type and text. Any post of the board: 12 for "
        "#12 of your subforum, f/<subforum>/12 for one of another.",
        {"post": {"type": ["integer", "string"], "description": "12, or f/<subforum>/12"}},
        ["post"],
    ),
    "post": (
        "Post on the board what others can use, as soon as you have it, and often: every fact you establish, "
        "cause you rule out or place you find (finding), something you did (action), what you want to know "
        "(question; another agent answers it), suggest (proposal) or what blocks you (blocker; another agent helps, "
        "and @admin in it reaches the Admin, for what only the Admin gives, such as a decision). Reply with "
        "reply_to to answer a question or add to a thread. Write it for a reader who knows nothing of your task: "
        "a title that says the result itself in plain words, without #ids; a body of a few lines in Markdown with "
        "the evidence, such as the file and line or the command and its output, and why it matters; what it builds "
        "on in words, with its #id after it. Tag an agent with @name, such as @worker-2, when it "
        "should see the post: it hears of it, and answers in the thread; @admin reaches the Admin. Not for notes of "
        "what you are about to do, and not for your conclusion, which is your report.",
        {
            "type": {"type": "string", "enum": POST_TYPES},
            "title": {"type": "string", "description": "At most 100 characters"},
            "body": {"type": "string"},
            "reply_to": {"type": "integer", "description": "The post this one answers, which puts it in its thread"},
            "refs": {
                "type": "array",
                "items": {"type": ["integer", "string"]},
                "description": "Posts it builds on, of any subforum: 12 of yours, f/<subforum>/12 of another",
            },
            "topics": {
                "type": "array",
                "items": {"type": "string"},
                "description": "1 to 3 short topics, such as pytorch or data-loading, that help others find it",
            },
        },
        ["type", "title"],
    ),
    "message": (
        "Send a direct message to another agent, to admin, or to a task by its number, such as t12: to coordinate "
        "with an agent whose task touches yours, such as one that waits for yours or that yours waits for, or to ask "
        "it what it knows. It hears it between its turns, or in its next task; a task no agent has taken yet gets it "
        "when one does. A message to you waits "
        "for your answer, and you report only once you answered: send it with reply_to, the id of the message. An "
        "answer needs no answer, so to ask something back, send a new message. Whatever others can use belongs on "
        "the board. The Admins, leads and deputies of the subforums write to each other as name@subforum, such as "
        "admin@other-subforum.",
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
    "profiles": (
        "Read the profiles of the crew: each agent's role, what it does, its model and what it works on now; or, "
        "with agent, one profile in full. Use it to know whom to ask, tag with @name, or message.",
        {"agent": {"type": "string", "description": "An agent's name; without it, the whole crew"}},
        [],
    ),
    "vote": (
        f"Vote on a post of another agent, a {', '.join(VOTED_TYPES)}: up when it helps the goal or your work, "
        "down when it is noise: off the goal, a repeat, or empty. Votes show the user and the deputy which posts "
        "help. One vote per post. A conclusion is judged by its reviews and the Admin, not by votes.",
        {"post": {"type": "integer"}, "vote": {"type": "string", "enum": ["up", "down"]}},
        ["post", "vote"],
    ),
    "knowledge_search": (
        "Search the knowledge base by meaning and words: the papers with their TeX, PDFs, web pages and threads that "
        "every subforum and user keeps; what subforums found is on the board (board_search). Each hit: its id, date, "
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
        "best first.",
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
# The tools that skills give, such as research: their agents keep the knowledge base, which everyone reads.
SKILL_SPECS: dict[str, tuple[str, dict[str, Any], list[str]]] = {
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
GRAPH_NODE: tuple[str, dict[str, Any], list[str]] = (
    "Read a piece of work in the work graph, by any of its tasks or posts: a task of work with its reviews, second "
    "opinions, decision, fixes and the answers to its questions. It says what each of its tasks did, its result and "
    "the branch of its work, what it waits for with their results, what waits for it, what was split off it, the posts "
    "it cites and that cite it, and its area's roll-up. Read it before you build on a result, judge it, or plan around it.",
    {
        "task": {"type": ["integer", "string"], "description": "A task of the piece, as t12"},
        "post": {"type": "integer", "description": "A post of the piece, such as its result"},
    },
    [],
)
GRAPH_FRONTIER: tuple[str, dict[str, Any], list[str]] = (
    "Read the frontier of the work, from the work graph, area by area: how much work is ready, waiting, under way, in "
    "review, blocked and finished; the work ready to start with no agent yet; the work blocked because a task it waits "
    "for failed or was cancelled; what each waiting piece waits for; who works on what, and since when; the latest "
    "finished work; and the loose ends, findings no task took up and failed work nothing builds on. Plan from it: never "
    "create again what it shows.",
    {
        "area": {
            "type": "string",
            "description": "One area, by its subforum, or across for the work of none; every area without it",
        }
    },
    [],
)
NODE = {
    "type": "object",
    "properties": {
        "name": {
            "type": "string",
            "description": "A short name, such as outline or fetch, that after of the others uses",
        },
        "title": {"type": "string", "description": "At most 100 characters"},
        "detail": {"type": "string", "description": "What done means and how to check it"},
        "role": {"type": "string"},
        "priority": {"type": "integer"},
        "after": {
            "type": "array",
            "items": {"type": ["integer", "string"]},
            "description": "What it waits for: names of the plan's nodes, step-* for every item of a step, or tasks, as t12",
        },
        "subforum": {"type": "string", "description": "The subforum of its area, when not yours"},
        "tools": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Tools it needs that not every agent has",
        },
    },
    "required": ["name", "title", "detail", "role"],
}
PLAN: tuple[str, dict[str, Any], list[str]] = (
    "Lay out several tasks in one call, as nodes of the work graph that wait for each other: a plan of the work. Each "
    "node is a task, with a name that after of the others uses; after also takes tasks that exist, as t12, and the "
    "names of the Admin's tasks. A chain is steps done for each of items, such as fetch, summarize and check for each "
    "of 12 papers: write {item} in a step's title and detail, and its after names the steps before it, which are those "
    "of the same item; a node waits for every item of a step with step-*, such as check-*. Up to 60 tasks in all. It "
    "returns each name with its task, and the nodes held back because they read like a task of the subforum, or refused.",
    {
        "nodes": {"type": "array", "items": NODE, "description": "Tasks, each with its name and what it waits for"},
        "chain": {"type": "array", "items": NODE, "description": "The steps done for each item, in order"},
        "items": {
            "type": "array",
            "items": {"type": "string"},
            "description": "What each step of the chain is done for",
        },
    },
    [],
)
REWIRE: tuple[str, dict[str, Any], list[str]] = (
    "Change what a task that has not started waits for: add the tasks it must wait for, by number or by the name you "
    "gave them, and remove those it no longer needs, such as a failed task that a new one redoes. It refuses a task "
    "that started, and a change that makes a task wait for itself.",
    {
        "task": {"type": ["integer", "string"], "description": "The task, as t12"},
        "add": {"type": "array", "items": {"type": ["integer", "string"]}, "description": "Tasks it waits for besides"},
        "remove": {
            "type": "array",
            "items": {"type": ["integer", "string"]},
            "description": "Tasks it no longer waits for",
        },
        "reason": {"type": "string", "description": "Why, such as: t30 failed and t35 redoes it"},
    },
    ["task", "reason"],
)
# The leaderboard informs the user, the deputy and the Admin; the agents of the work do not see it.
LEADERBOARD: tuple[str, dict[str, Any], list[str]] = (
    "Read the swarm's leaderboard: every agent's rank, score, votes on its posts, the citations of them and its "
    "accepted conclusions. It is for your judgement of an agent's conduct; the agents do not see it, and it changes "
    "nothing for them by itself.",
    {},
    [],
)
SEE_REPUTATION = {"moderate", "decide"}  # the kinds of task of the roles that read the leaderboard: the deputy
SPECS["graph_node"] = GRAPH_NODE  # every agent's: what a piece of work builds on and what builds on it
# A follow-up an agent finds as it works: work that is not its task, which branches off it.
PROPOSE: tuple[str, dict[str, Any], list[str]] = (
    "Propose follow-up work you found that is not your task, as soon as you find it: a task that branches off yours, "
    "which an agent with nothing to do takes at once, or the gardener takes up. Such as a broken file, a duplicate, "
    "a stub or a bug outside your part. Not a part of your own task, which you split off with split_task, and not "
    "what you do yourself. The detail says what you found, with the post, file or id, and what done means.",
    {
        "title": {"type": "string", "description": "The work, at most 100 characters"},
        "detail": {"type": "string", "description": "What you found, and what done means"},
        "role": {"type": "string", "description": "The role that does it, by default yours"},
        "after": {
            "type": "array",
            "items": {"type": ["integer", "string"]},
            "description": "The tasks whose results it needs, as t12, such as yours; none when it can start now",
        },
    },
    ["title", "detail"],
)
ACCEPT: tuple[str, dict[str, Any], list[str]] = (
    "Take up a follow-up an agent proposed, as t12: it is a task of the plan then, and starts as any task. Its "
    "proposer hears of it.",
    {"task": {"type": "string"}, "note": {"type": "string", "description": "Why, or what to mind, in a line"}},
    ["task"],
)
DROP: tuple[str, dict[str, Any], list[str]] = (
    "Drop a follow-up an agent proposed, or an open task that has not started and the goal no longer needs, as t12, "
    "with why. With duplicate_of, the task that does its work, what waited for it waits for that one.",
    {
        "task": {"type": "string"},
        "reason": {"type": "string"},
        "duplicate_of": {"type": "string", "description": "The task that does its work, as t12"},
    },
    ["task", "reason"],
)
STAFF["dispatch"].update(
    {"plan": PLAN, "rewire": REWIRE, "graph_frontier": GRAPH_FRONTIER, "accept": ACCEPT, "drop": DROP}
)
STAFF["lead"] = {
    "create_task": STAFF["dispatch"]["create_task"],
    "plan": PLAN,
    "rewire": REWIRE,
    "graph_frontier": GRAPH_FRONTIER,
    "accept": ACCEPT,
    "drop": DROP,
}
STAFF["tend"] = dict(STAFF["lead"])  # the gardener: the planners' tools, as it tends the graph of every area
for kind in ("work", "revise", "answer"):
    STAFF.setdefault(kind, {})["propose"] = PROPOSE
# The deputy calls the rounds on the board, as the Admin does: in its decisions, its moderation and its answers.
ROUND: tuple[str, dict[str, Any], list[str]] = (
    "Call the next round on the board: each idle agent that works or reviews votes on the posts of others that are "
    "new since its last round, and answers where it adds something. The hub calls one by itself after every few new "
    "posts: call one sooner when the crew's judgement of the board would help, such as on competing findings.",
    {},
    [],
)
STAFF["moderate"]["round"] = ROUND
STAFF.setdefault("decide", {})["round"] = ROUND
STAFF["decide"]["graph_frontier"] = GRAPH_FRONTIER  # the deputy sees what waits for a conclusion it decides
# A long job of the work, such as a training: the hub watches it, and its agent ends its task instead of waiting.
WATCH_JOB: tuple[str, dict[str, Any], list[str]] = (
    "Hand a long job you started, such as a training, to the hub to watch, and end your task instead of waiting for "
    "it. Start the job so that it outlives your task: in a session of its own, with a TMPDIR of its own and its code "
    "and output outside your worktree and scratch, which go when your task ends, as in `TMPDIR=DIR setsid nohup CMD > "
    "LOG 2>&1 &`; then give its pc, its process id and its log. The hub looks at it every minute, and graph_node on its "
    "task shows how it is doing: how long it has run, when its log last grew, and how its log ends. When its log stays "
    "quiet, or it runs longer than you said, an agent is asked to look into it. When its process ends, the job's task "
    "is done with the end of its log as its result, or failed when you give done and the log lacks it. The tasks that "
    "wait for your task wait for the job too; make tasks that need its results wait for the job's task. To start a "
    "stuck or broken job again, stop it, start it anew and give the old job's task as replaces: what waited for it "
    "waits for the new one.",
    {
        "title": {"type": "string", "description": "What the job does, at most 100 characters"},
        "host": {"type": "string", "description": "The pc it runs on, such as pc18"},
        "pid": {"type": "integer", "description": "Its process id: $! right after you started it"},
        "log": {"type": "string", "description": "Its log file, by its whole path on that pc"},
        "done": {
            "type": "string",
            "description": "A text its log holds once it succeeded, such as all folds done; without it, its end is its "
            "success",
        },
        "hours": {
            "type": "number",
            "description": "The hours it should take at most: past them an agent looks into it",
        },
        "quiet": {
            "type": "number",
            "description": f"The minutes its log may stay quiet before an agent looks into it, {QUIET_MINUTES:g} by "
            "default; 0 for never",
        },
        "replaces": {"type": "string", "description": "The job it starts again, as t12, which ends with it"},
    },
    ["title", "host", "pid", "log"],
)
END_JOB: tuple[str, dict[str, Any], list[str]] = (
    "End the task of a job the hub watches, as t12: done when it did what it was for, such as a training that "
    "converged, or failed when it cannot work, with why. Stop its process first if it must not run on: the hub only "
    "stops watching it. The tasks that wait for it start, or are planned again when it failed.",
    {
        "job": {"type": "string", "description": "The job's task, as t12"},
        "outcome": {"type": "string", "enum": ["done", "failed"]},
        "why": {"type": "string", "description": "Why it ends, with what you saw in its log"},
    },
    ["job", "outcome", "why"],
)
for kind in JOB_KINDS:
    STAFF.setdefault(kind, {}).update({"watch_job": WATCH_JOB, "end_job": END_JOB})
REPORTS["rollup"] = REPORTS["work"]  # a lead's rolled-up conclusion, reviewed like any other


# The tools an agent of a freehand subforum lacks: its Admin plans and decides the work, without votes, reputations
# or a graph of it, and starts each agent on a task of its own.
FREEHAND_NONE = ("split_task", "release", "propose", "watch_job", "end_job", "vote", "profiles", "graph_node")


def board_tools(
    kind: str, role_kinds: list[str] | None = None, skill_tools: list[str] | None = None, freehand: bool = False
) -> dict[str, tuple[str, dict[str, Any], list[str]]]:
    """Return the board's tools of an agent of a role that takes tasks of `role_kinds`, on a task of `kind`: those of
    every agent, those of the staff for the kind, such as create_task for a planner or split_task for a worker, the
    leaderboard for a role that decides or moderates, those its skills give (`skill_tools`), and its report. The
    answers of a role that moderates to its messages may act on them, with its moderation tools. An agent of a
    `freehand` subforum has none of those of FREEHAND_NONE.
    """
    role_kinds = role_kinds or []
    tools = {**SPECS, **STAFF.get(kind, {})}
    for name in FREEHAND_NONE if freehand else ():
        tools.pop(name, None)
    for name in skill_tools or []:
        if name in SKILL_SPECS:
            tools[name] = SKILL_SPECS[name]
    if SEE_REPUTATION & set(role_kinds):
        tools["leaderboard"] = LEADERBOARD
    if kind == "reply" and "moderate" in role_kinds:
        tools.update(STAFF["moderate"])
    return {**tools, "report": REPORTS[kind]}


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


def plan_text(found: dict[str, Any]) -> str:
    """Return what a planner hears of its plan: each node created with its task, and those held back or refused."""
    lines = [f"- {node['name']}: {task_ref(node['task'])}" for node in found["created"]]
    lines += [f"- {node['name']}: not created. {node['why']}" for node in found["held"]]
    made = len(found["created"])
    return f"Created {made} task{'' if made == 1 else 's'} of {made + len(found['held'])}:\n" + "\n".join(lines)


def created(task_id: int, name: str = "") -> str:
    """Return what a planner hears of the task it created: its number, and the name it gave it."""
    return f"Created task {task_ref(task_id)}{f', named {name}' if name else ''}."


def render(post: dict[str, Any], forum: str | None = None) -> str:
    """Return a post as text for a model, naming its subforum when it is not `forum`, the reader's."""
    verdict = f", {post['verdict']}" if post.get("verdict") else ""
    review = f" {post['review']}" if post.get("review") else ""
    cited = [f"#{ref}" for ref in post.get("refs") or []] + list(post.get("elsewhere") or [])
    refs = f" (cites {', '.join(cited)})" if cited else ""
    topics = f" [topics: {', '.join(post['topics'])}]" if post.get("topics") else ""
    elsewhere = forum is not None and post.get("forum", forum) != forum  # each subforum numbers its own posts
    name = f"f/{post['forum']}/{post['id']}" if elsewhere else f"#{post['id']}"
    head = f"{name} [{post['type']}{review}] {post['title']} -- by {post['author']}{verdict}{refs}{topics}"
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
        found = self.client.post(f"/api/knowledge/documents/{document}/topics", data)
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
        found = self.client.post(f"/api/knowledge/documents/{document}/edit", {**data, "reason": reason})
        names = list(found.get("authors") or [])
        by = f", by {', '.join(names[:3])}{' et al.' if len(names) > 3 else ''}" if names else ""
        when = found.get("date") or found.get("year")
        return f"{found['id']} is now: {found.get('title', '')}{by}{', ' + when if when else ''}."

    def _knowledge_remove(self, document: str, reason: str) -> str:
        return str(self.client.post(f"/api/knowledge/documents/{document}/remove", {"reason": reason}))

    def _knowledge_read(self, document: str, file: str = "", offset: int = 0, find: str = "") -> str:
        if find.strip():
            passages = self.client.get(f"/api/knowledge/documents/{document}/find", q=find)
            if not passages:
                return f"Nothing in {document} matches {find}."
            lines = [f"The passages of {document} that match, the best first:"]
            for number, found in enumerate(passages, 1):
                at = f", at offset {found['offset']} of text.md" if found.get("offset") is not None else ""
                lines.append(f"\n[{number}] {found['section'] or 'start'}{at}:\n{found['text']}")
            path = passages[0].get("path") if self.paths else ""
            lines.append(
                f"\nRead on from a passage in {path}, where grep finds its words, or with knowledge_read, file "
                "text.md and its offset."
                if path
                else "\nRead on from a passage with knowledge_read, file text.md and its offset."
            )
            return "\n".join(lines)
        if file:
            return str(self.client.get(f"/api/knowledge/documents/{document}/file", file=file, offset=int(offset)))
        found = self.client.get(f"/api/knowledge/documents/{document}")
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
        self.role_kinds = [str(kind) for kind in task.get("role_kinds") or []]  # its role's kinds, which may add tools
        self.skill_tools = [str(name) for name in task.get("skill_tools") or []]  # and its skills, such as research
        self.hosts = {str(name): str(ssh) for name, ssh in (task.get("hosts") or {}).items()}  # pcs, for its jobs
        self.freehand = bool(task.get("freehand"))  # of a freehand subforum, whose Admin starts every task

    def instructions(self) -> str:
        """Return what a Claude agent of a subforum hears of these tools at the start of its session."""
        has = "arxiv_search" in board_tools(self.task["kind"], self.role_kinds, self.skill_tools, self.freehand)
        knowledge = f"{KNOWLEDGE_GUIDE} {ARXIV_GUIDE}" if has else KNOWLEDGE_GUIDE
        return (
            "Your subforum's board: read and search it, post what you find, message the other agents, and hand your "
            f"task in with report, which ends it.\n\n{knowledge}\n\n{CODE_GUIDE}"
            + (f"\n\n{INDICO_GUIDE}" if self.indico is not None else "")
            + (f"\n\n{GITLAB_GUIDE}" if self.gitlab is not None else "")
            + (f"\n\n{CDS_GUIDE}" if self.cds is not None else "")
        )

    def finishes(self, name: str) -> bool:
        """Return whether tool `name` hands the task's report in."""
        return name == "report"

    def at_end(self, name: str) -> bool:
        """Return whether tool `name` may run when the final report is due: the report, the tasks a planner
        creates or a worker splits off and the parts it hands on, which are what it delivers, and the answers to
        messages, which come first.
        """
        return name in (
            "report", "create_task", "plan", "rewire", "split_task", "release", "propose", "accept", "drop", "message",
            "watch_job", "end_job",
        )  # fmt: skip

    def schemas(self) -> list[dict[str, Any]]:
        """Return the OpenAI tool definitions of the file tools, the board tools and the report."""
        schemas = super().schemas()
        for name, (description, properties, required) in board_tools(
            self.task["kind"], self.role_kinds, self.skill_tools, self.freehand
        ).items():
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
        if name not in board_tools(self.task["kind"], self.role_kinds, self.skill_tools, self.freehand):
            return super().call(name, arguments)
        try:
            kwargs = json.loads(arguments or "{}")
        except json.JSONDecodeError as e:
            return f"Error: arguments are not valid JSON ({e}): {arguments[:500]}"
        if not isinstance(kwargs, dict):
            return "Error: arguments must be a JSON object."
        try:
            return truncate(str(getattr(self, f"_{name}")(**kwargs)), self.config.max_output_chars)
        except (HubError, ToolError) as e:
            return f"Error: {e}"
        except TypeError as e:
            return f"Error: wrong arguments for {name}: {e}"

    def _board_search(self, query: str = "", topic: str = "", everywhere: bool = False) -> str:
        if not query.strip() and not topic.strip():
            raise ToolError("Give words to look for, a topic, or both.")
        params: dict[str, Any] = {"q": query}
        if topic.strip():
            params["topic"] = topic.strip().lower()
        if everywhere:
            params["everywhere"] = 1
        lines = []
        mine = self.task.get("forum", "")
        for post in self.client.get("/api/search", **params):
            verdict = f" [{post['verdict']}]" if post.get("verdict") else ""
            name = f"#{post['id']}" if post.get("forum", mine) == mine else f"f/{post['forum']}/{post['id']}"
            lines.append(f"{name} [{post['type']}]{verdict} {post['title']} ({post['author']})")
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
        found = self.client.post(f"/api/knowledge/documents/{document}/summary", data)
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

    def _graph_node(self, task: int | str | None = None, post: int | None = None) -> str:
        if task is None and post is None:
            raise ToolError("Name a task of the piece, as t12, or a post of it.")
        query = {"task": str(task)} if task is not None else {"post": int(post or 0)}
        return str(self.client.get("/api/graph/node", **query)["text"])

    def _graph_frontier(self, area: str | None = None) -> str:
        query = {"area": area} if area is not None else {}
        return str(self.client.get("/api/graph/frontier", **query)["text"])

    def _board_topics(self, everywhere: bool = False) -> str:
        found = self.client.get("/api/topics", **({"everywhere": 1} if everywhere else {}))
        return ", ".join(f"{item['topic']} ({item['posts']})" for item in found) or "No post has a topic yet."

    def _board_read(self, post: int | str) -> str:
        forum, number = ref_of(post)
        found = self.client.get(f"/api/read/{f'f/{forum}/' if forum else ''}{number}")
        mine = self.task.get("forum", "")
        text = "\n\n".join(render(item, mine) for item in found["posts"])
        if found["closed"]:
            # A closed thread is warm: its summary stands for it, and search finds its other posts.
            summary = found["summary"] or "none yet"
            text = f"This thread is closed. Its summary: {summary}\nIts other posts are archived; board_search finds them.\n\n{text}"
        return text

    def _post(
        self,
        type: str,  # noqa: A002  the name the model sees
        title: str,
        body: str = "",
        reply_to: int | None = None,
        refs: list[int | str] | None = None,
        topics: list[str] | None = None,
    ) -> str:
        if type == "conclusion":
            raise ToolError("A conclusion is the report of your task: finish with the report tool.")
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
            "subforum": self.task.get("subforum", ""),
            "topics": topics or [],
        }
        return f"Posted #{self.client.post('/api/posts', data)['id']}."

    def _release(self, to: list[int | str], title: str, body: str) -> str:
        if self.before_post is not None:
            line = self.before_post()
            if line:
                body = f"{body}\n\n{line}".strip()
        data = {"task": self.task["id"], "to": to, "title": title, "body": body}
        answer = self.client.post("/api/releases", data)
        return (
            f"Handed #{answer['post']} to {', '.join(task_ref(number) for number in answer['to'])}: they start on it "
            "now. Go on with the rest of your task."
        )

    def _message(self, to: str, text: str, reply_to: int | None = None) -> str:
        sent = self.client.post("/api/messages", {"to": to, "body": text, "reply_to": reply_to})["id"]
        return f"Sent message #{sent} to {to}."

    def _profiles(self, agent: str = "") -> str:
        found = self.client.get("/api/profiles", **({"agent": agent} if agent else {}))
        if agent and not found:
            return f"No agent {agent} in the crew."
        lines = []
        for profile in found:
            model = f"{profile['model']}{' at ' + profile['effort'] if profile['effort'] else ''}"
            task = profile["task"]
            now = f"working on task {task_ref(task['id'])} ({task['title']})" if task else "idle"
            if profile["status"] != "active":
                now = f"{profile['status']}, {now}"
            if agent:
                skills = f"\nSkills: {', '.join(profile['skills'])}" if profile["skills"] else ""
                lines.append(
                    f"{profile['name']}: {profile['role']} ({profile['rank']}) on {model}, {now}.\n"
                    f"Does: {profile['about'] or '(no description)'}{skills}"
                )
            else:
                lines.append(f"- {profile['name']}, {profile['role']} on {model}, {now}: {profile['about']}")
        return "\n".join(lines) or "The crew is empty."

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

    def _vote(self, post: int, vote: str) -> str:
        votes = self.client.post(f"/api/posts/{int(post)}/vote", {"value": vote})
        return f"Voted #{post} {vote}: it has {votes['up']} up and {votes['down']} down."

    def _leaderboard(self) -> str:
        lines = []
        for agent in self.client.get("/api/leaderboard"):
            lines.append(
                f"{agent['rank']}. {agent['name']} ({agent['role']} on {agent['model']}): score {agent['score']:g}, "
                f"{agent['ups']} up and {agent['downs']} down on its {agent['posts']} posts, {agent['replies']} replies, "
                f"cited {agent['cited']} times, {agent['accepted']} accepted, {agent['status']}"
            )
        return "\n".join(lines) or "The leaderboard is empty."

    def _watch_job(
        self,
        title: str,
        host: str,
        pid: int,
        log: str,
        done: str = "",
        hours: float = 0,
        quiet: float | None = None,
        replaces: str = "",
    ) -> str:
        ssh = ssh_name(self.hosts, host)
        try:  # from here, as the hub does from the runner of the subforum's owner
            looked = subprocess.run(
                ["/bin/sh", "-c", probe_command(ssh, int(pid), log, done)], stdin=subprocess.DEVNULL,
                capture_output=True, text=True, timeout=PROBE_SECONDS,
            )  # fmt: skip
            found = parse_probe(looked.stdout)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            found = None
        if found is not None and found.age is None:
            raise ToolError(
                f"No process {pid} runs on {ssh}: give the id of the job's process, $! right after you started it, or "
                f"start it again if it ended already. The end of {log}: {found.log[-300:] or 'nothing'}"
            )
        data = {
            "task": self.task["id"], "title": title, "host": host, "pid": pid, "log": log, "done": done,
            "hours": hours, "quiet": quiet, "replaces": replaces,
            "started": None if found is None or found.age is None else time.time() - found.age,
        }  # fmt: skip
        answer = self.client.post("/api/jobs", data)
        job = task_ref(answer["id"])
        waits = [task_ref(number) for number in answer.get("rewired") or []]
        instead = [task_ref(number) for number in answer.get("moved") or []]
        return (
            f"The hub watches the job as task {job}: process {pid} on {answer['host']}, its log {log}. It looks every "
            f"minute; when the process ends, {job} is done with the end of the log"
            + (f", or failed if the log lacks {done!r}" if done else "")
            + ", and the tasks that wait for it start."
            + (f" {', '.join(waits)} wait for it too." if waits else "")
            + (f" {', '.join(instead)} wait for it instead of {replaces}." if instead else "")
            + ("" if found is not None else " It could not be seen from here: the hub looks at it within a minute.")
            + f" Make tasks that need its results wait for {job}, then report your task: do not wait for the job."
        )

    def _end_job(self, job: str, outcome: str, why: str) -> str:
        number = task_number(job)
        if number is None:
            raise ToolError(f"{job} is no task: name the job as t12.")
        post = self.client.post(f"/api/jobs/{number}/end", {"outcome": outcome, "why": why})["post"]
        return f"Job {task_ref(number)} is {outcome}, with your reason and the end of its log in #{post}."

    def _split_task(
        self,
        title: str,
        detail: str,
        role: str = "",
        after: list[int | str] | None = None,
        closes: list[str] | None = None,
        tools: list[str] | None = None,
        name: str = "",
    ) -> str:
        data = {
            "title": title, "detail": detail, "role": role or self.task["role"], "priority": self.task["priority"],
            "parent": self.task["id"], "subforum": self.task.get("subforum", ""), "after": after or [],
            "closes": closes or [], "tools": tools or [], "name": name,
        }  # fmt: skip
        return created(self.client.post("/api/tasks", data)["id"], name)

    def _create_task(
        self,
        title: str,
        detail: str,
        role: str,
        priority: int = 2,
        after: list[int | str] | None = None,
        closes: list[str] | None = None,
        subforum: str | None = None,
        tools: list[str] | None = None,
        name: str = "",
    ) -> str:
        forum = self.task.get("subforum", "") if subforum is None else subforum  # a lead's stay in its subforum
        data = {
            "title": title, "detail": detail, "role": role, "priority": priority, "parent": self.task["id"],
            "subforum": forum, "after": after or [], "closes": closes or [], "tools": tools or [], "name": name,
        }  # fmt: skip
        return created(self.client.post("/api/tasks", data)["id"], name)

    def _plan(
        self,
        nodes: list[dict[str, Any]] | None = None,
        chain: list[dict[str, Any]] | None = None,
        items: list[str] | None = None,
    ) -> str:
        forum = self.task.get("subforum", "")  # a lead's stay in its subforum
        data = {
            "nodes": nodes or [],
            "chain": chain or [],
            "items": items or [],
            "parent": self.task["id"],
            "subforum": forum,
        }
        return plan_text(self.client.post("/api/plan", data))

    def _propose(self, title: str, detail: str, role: str = "", after: list[int | str] | None = None) -> str:
        data = {"task": self.task["id"], "title": title, "detail": detail, "role": role, "after": after or []}
        found = self.client.post("/api/proposals", data)
        twin = (
            f" It reads like {task_ref(found['like'])}, so it waits for the gardener's look." if found["like"] else ""
        )
        return (
            f"Proposed {task_ref(found['id'])}: it starts once an agent can take it or the gardener takes it up.{twin}"
        )

    def _accept(self, task: int | str, note: str = "") -> str:
        number = task_number(task)
        if number is None:
            raise ToolError(f"{task} is no task: name it as t12.")
        self.client.post(f"/api/tasks/{number}/accept", {"note": note})
        return f"Took up {task_ref(number)}: it starts as any task."

    def _drop(self, task: int | str, reason: str, duplicate_of: str = "") -> str:
        number = task_number(task)
        if number is None:
            raise ToolError(f"{task} is no task: name it as t12.")
        self.client.post(f"/api/tasks/{number}/drop", {"reason": reason, "duplicate_of": duplicate_of})
        return f"Dropped {task_ref(number)}."

    def _rewire(
        self, task: int | str, reason: str, add: list[int | str] | None = None, remove: list[int | str] | None = None
    ) -> str:
        number = task_number(task)
        if number is None:
            raise ToolError(f"{task} is no task: name it as t12.")
        data = {"add": add or [], "remove": remove or [], "reason": reason, "parent": self.task["id"]}
        after = self.client.post(f"/api/tasks/{number}/after", data)["after"]
        return (
            f"Task {task_ref(number)} waits for {', '.join(task_ref(earlier) for earlier in after) or 'nothing'} now."
        )

    def _reject_post(self, post: int, reason: str) -> str:
        self.client.post(f"/api/posts/{int(post)}/reject", {"reason": reason})
        return f"Hid #{post}."

    def _lock_thread(self, post: int, reason: str) -> str:
        self.client.post(f"/api/posts/{int(post)}/lock", {"reason": reason})
        return f"Locked the thread of #{post}."

    def _nudge(self, agent: str, text: str) -> str:
        self.client.post("/api/messages", {"to": agent, "body": text, "kind": "instruction"})
        return f"Told {agent}."

    def _round(self) -> str:
        called = self.client.post("/api/round", {})
        if not called["agents"]:
            return "No round: no idle agent has new posts of others to vote on."
        return f"Round {called['round']} goes to {', '.join(called['agents'])}."

    def _mute(self, agent: str, minutes: int, reason: str) -> str:
        self.client.post(f"/api/agents/{agent}/mute", {"minutes": minutes, "reason": reason})
        return f"Muted {agent} for {minutes} minutes."

    def _report(self, **fields: Any) -> str:
        if self.reported is not None:
            raise ToolError(f"You already reported, as #{self.reported}. Reply with one line, without tools.")
        if self.task["kind"] in ("review", "opinion", "check"):
            fields["outcome"] = fields.pop("verdict", "")
        elif self.task["kind"] in TITLES:
            fields = {"outcome": "done", "title": TITLES[self.task["kind"]], "body": fields.get("body", "")}
        if self.before_report is not None:
            line = self.before_report()
            if line:
                fields["body"] = f"{fields.get('body', '')}\n\n{line}".strip()
        answer = self.client.post("/api/report", {**fields, "task": self.task["id"]})
        self.reported = answer["post"] if answer["post"] is not None else 0
        posted = f" as #{answer['post']}" if answer["post"] is not None else ""
        return f"Your report is in{posted}. Your task is over: reply with one line, without tools."
