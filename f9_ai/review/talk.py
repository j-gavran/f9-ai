"""The tools with which an agent of a review writes and reads in the subforum of the review, where its agents talk, and
shares the work with the others, and those with which its lead gives them their roles and stops them.
"""

import os
import tempfile
import time
from pathlib import Path
from typing import Any

from f9_ai.agents.tools import ToolError
from f9_ai.swarm.board import AGENT_TYPES, ref_of
from f9_ai.swarm.resources import ResourceTools
from f9_ai.swarm.subagents import FORUM_VARIABLE, LEAD_VARIABLE
from f9_ai.swarm.tools import render

WAIT_MOST = 600.0  # seconds that wait waits at most
WAIT_POLL = 5.0  # seconds between its looks at what came
ROLE = {
    "type": "string",
    "description": "In a few words what it is to find out, such as: the weights after the new cut",
}
FILES = {
    "type": "array",
    "items": {"type": "string"},
    "description": "The files of the change it is about, or folders of them",
}
FORUM_SPECS: dict[str, tuple[str, dict[str, Any], list[str]]] = {
    "post": (
        "Post in the forum of your review, for every agent of it: a finding, one at a time and as soon as you have it, "
        "a question or a blocker. With reply_to it answers a post, in its thread, such as to confirm or refute a "
        "finding: never confirm one with a finding of your own. The title says the result itself in plain words. The body, a few lines of Markdown, has the evidence: "
        "the file and line, or the command and its output. An agent you name with @ is told so.",
        {
            "type": {"type": "string", "enum": list(AGENT_TYPES)},
            "title": {"type": "string"},
            "body": {"type": "string"},
            "reply_to": {"type": "integer", "description": "The post this one answers, 12 for #12"},
            "differs_from": {
                "type": "integer",
                "description": "Only for a finding that was held back as a repeat of this post, and is another one",
            },
        },
        ["type", "title"],
    ),
    "message": (
        "Write to one agent of your review alone, by its name. It answers before it reports, as you do. Whatever the "
        "others can use too belongs in a post.",
        {
            "to": {"type": "string"},
            "text": {"type": "string"},
            "reply_to": {"type": "integer", "description": "The id of the message you answer"},
        },
        ["to", "text"],
    ),
    "board_read": (
        "Read a post of the forum of your review with its whole thread, or, without one, the titles of every post.",
        {"post": {"type": "integer", "description": "12 for #12"}},
        [],
    ),
    "board_search": (
        "Search the forum of your review by meaning and by words, before you look into what another may have.",
        {"query": {"type": "string"}},
        ["query"],
    ),
    "wait": (
        f"Wait up to seconds, {WAIT_MOST:.0f} at most, for the next post or message in the forum of your review. Only "
        "when you have nothing left to do but need an answer. It returns at once when nobody else works any more.",
        {"seconds": {"type": "number"}},
        ["seconds"],
    ),
    "start_agent": (
        "Start another agent of your review, on a copy of the repository of its own: one of those that its user put up "
        "for hire, each of which starts once, or one in place of one that ended without a report. Only when it is "
        "needed, for what nobody there can take on. It gets the change, what was said in the forum so far, and your "
        "task, which everyone reads there. It has started when it posts: that takes a minute or more.",
        {
            "role": ROLE,
            "task": {"type": "string", "description": "What it finds out or checks, and with what: in a few lines"},
            "files": FILES,
            "model": {"type": "string", "description": "Of one that may still start; empty for the first of them"},
        },
        ["role", "task"],
    ),
    "wake_agent": (
        "Have an agent that has reported go on, with a question or a task: it knows all it did, and its copy of the "
        "repository is as it left it. It answers in the forum with another report. Not one that ended without a "
        "report, nor one on a Claude model.",
        {
            "name": {"type": "string"},
            "task": {"type": "string", "description": "What you ask of it, or what it checks next: in a few lines"},
        },
        ["name", "task"],
    ),
}
TALK_SPECS: dict[str, tuple[str, dict[str, Any], list[str]]] = {
    **FORUM_SPECS,
    "claim": (
        "Take on a part of the change, before you work on it: when the lead gave you no role, or once you are done with "
        "yours. Each file is one agent's. You are told who has what you name, and what nobody has. Everyone reads what "
        "you take on, so post nothing about it. What the lead gave you is yours already.",
        {"role": ROLE, "files": FILES},
        ["role", "files"],
    ),
}
LEAD_SPECS: dict[str, tuple[str, dict[str, Any], list[str]]] = {
    **FORUM_SPECS,
    "assign": (
        "Give an agent of your review its role: one question about the change, which no other agent has. Everyone reads "
        "it. Call it once for each agent, all of them in one go. One that has a role already gets this one after it.",
        {
            "name": {"type": "string"},
            "role": ROLE,
            "task": {
                "type": "string",
                "description": "What to find out, where to look and what to run: in a few lines",
            },
            "files": FILES,
            "partner": {"type": "string", "description": "Another agent, whose role touches this one"},
            "settle": {
                "type": "string",
                "description": "The question that it settles with that agent, by message: where their parts meet, such "
                "as what one writes and the other reads",
            },
        },
        ["name", "role", "task", "files", "partner", "settle"],
    ),
    "stop_agent": (
        "Stop an agent of your review: it finishes the step it is on, writes its report from what it has, and ends. "
        "That it is quiet is no reason: wait says what each does. Everyone reads the reason.",
        {"name": {"type": "string"}, "reason": {"type": "string"}},
        ["name", "reason"],
    ),
}


def gate_file() -> Path:
    """Return the file, in the scratch of an agent, with what its tools say while it owes an answer."""
    return Path(os.environ.get("TMPDIR") or tempfile.gettempdir()) / "answer-first.txt"


def gate(text: str) -> None:
    """Have the tools of this agent do nothing and say `text`, all but message, or work again when it is empty."""
    if text:
        gate_file().write_text(text)
    else:
        gate_file().unlink(missing_ok=True)


def line_of(post: dict[str, Any]) -> str:
    """Return the line of `post` in a list."""
    answers = f" to #{post['parent']}" if post["parent"] else ""
    return f"#{post['id']} [{post['type']}{answers}] {post['title']} ({post['author']})"


class TalkTools(ResourceTools):
    """The tools of a user's agent, with those of the forum of its review: what is new there comes with the answer of
    each of them.
    """

    forum = TALK_SPECS
    upfront = (*ResourceTools.upfront, *TALK_SPECS)

    def sources(self) -> dict[str, tuple[str, dict[str, Any], list[str]]]:
        """Return the specs of the shared sources and of the forum."""
        return {**super().sources(), **self.forum}

    def call(self, name: str, arguments: str) -> str:
        """Run tool `name`, and add to the answer of one of the forum what is new there. While the agent owes an answer
        that it was often reminded of, message alone runs.
        """
        if name != "message" and gate_file().exists():
            return f"Error: {gate_file().read_text()}"
        answer = super().call(name, arguments)
        if name not in self.forum or name == "wait" or answer.startswith("Error: "):
            return answer
        news = self._news(False)["messages"]
        return "\n\n".join([answer, "New in the forum:", *news]) if news else answer

    def _news(self, waiting: bool) -> dict[str, Any]:
        found = dict(self.client.post("/api/subagents/news", {"waiting": waiting}))
        gate(found["gate"])
        return found

    def _post(
        self,
        type: str,  # noqa: A002
        title: str,
        body: str = "",
        reply_to: int | None = None,
        differs_from: int | None = None,
    ) -> str:
        data = {"type": type, "title": title, "body": body, "reply_to": reply_to, "differs_from": differs_from}
        done = self.client.post("/api/subagents/posts", data)
        if "id" in done:
            return f"Posted #{done['id']}."
        like = done["like"]
        return (
            f"Not posted: #{like['id']} by {like['author']} says the same: {like['title']}\n{like['body']}\n\n"
            f"Answer it with reply_to={like['id']}: does it hold, what did you see, and what does yours add? If yours is "
            f"another finding, post it again with differs_from={like['id']}."
        )

    def _message(self, to: str, text: str, reply_to: int | None = None) -> str:
        if to in ("admin", "all"):
            raise ToolError("Write to one agent by its name, such as the lead, or post for all of them.")
        sent = self.client.post("/api/messages", {"to": to, "body": text, "reply_to": reply_to})["id"]
        return f"Sent message #{sent} to {to}."

    def _board_read(self, post: int | str | None = None) -> str:
        if post is None:
            posts = self.client.get("/api/posts", limit=200)
            return "\n".join(line_of(found) for found in reversed(posts))
        return "\n\n".join(render(found) for found in self.client.get(f"/api/read/{ref_of(post)}")["posts"])

    def _board_search(self, query: str) -> str:
        return "\n".join(line_of(post) for post in self.client.get("/api/search", q=query)) or "Nothing matches."

    def _wait(self, seconds: float) -> str:
        seconds = float(seconds)
        if not 0 < seconds <= WAIT_MOST:
            raise ToolError(f"Wait more than 0 and at most {WAIT_MOST:.0f} seconds, not {seconds:g}.")
        deadline = time.monotonic() + seconds
        while True:
            left = deadline - time.monotonic()
            found = self._news(left > 0)
            if found["messages"]:
                return "\n\n".join(found["messages"])
            if found["idle"]:
                return str(found["idle"])
            if left <= 0:
                said = f"Nothing new in {seconds:.0f} s: {found['working']} other agent(s) work."
                return "\n".join([said, *(found.get("crew") or [])])
            time.sleep(min(WAIT_POLL, left))

    def _claim(self, role: str, files: list[str]) -> str:
        done = self.client.post("/api/subagents/crew", {"claim": True, "role": role, "files": files})
        if done.get("wait"):
            return (
                "Not yet: the lead reads the change, and gives you your role in a post that names you. Read on. Once you "
                "have read the change, call wait, with seconds=300."
            )
        if "yours" in done:
            free = f" Nobody has these yet: {done['free']}." if done["free"] else ""
            return f"You have that already: {done['yours']}. Go on with it.{free}"
        said, taken = [f"It is yours: {role}."], done["taken"]
        if done["files"]:
            said.append(f"Your files: {done['files']}.")
        if taken and done["files"]:
            said.append(f"Leave these to who has them: {taken}.")
        elif taken:
            said.append(f"Every file has somebody by now ({taken}): look for what they miss, and check what they find.")
        if done["free"]:
            said.append(f"Nobody has these yet: {done['free']}.")
        return " ".join(said)

    def _start_agent(self, role: str, task: str, files: list[str] | None = None, model: str = "") -> str:
        data = {"role": role, "task": task, "files": files or [], "model": model}
        name = self.client.post("/api/subagents/crew", data)["name"]
        return f"{name} starts, and posts in the forum once it works."

    def _wake_agent(self, name: str, task: str) -> str:
        self.client.post("/api/subagents/crew", {"wake": name, "task": task})
        return f"{name} goes on, and answers in the forum."


class LeadTools(TalkTools):
    """The tools of the lead of a review whose agents talk: it gives the others their roles, and stops them."""

    forum = LEAD_SPECS
    upfront = (*ResourceTools.upfront, *LEAD_SPECS)

    def _assign(
        self, name: str, role: str, task: str, files: list[str] | None = None, partner: str = "", settle: str = ""
    ) -> str:
        data = {
            "assign": name, "role": role, "task": task, "files": files or [], "partner": partner, "settle": settle,
        }  # fmt: skip
        done = self.client.post("/api/subagents/crew", data)
        said = [f"{name} has it."]
        if done["left"]:
            said.append(f"No role yet: {', '.join(done['left'])}.")
        elif done["free"]:
            said.append(
                f"Everyone has a role, and nobody has these files: {done['free']}. Give them out too, with assign: a "
                "folder stands for all its files."
            )
        return " ".join(said)

    def _stop_agent(self, name: str, reason: str) -> str:
        if self.client.post("/api/subagents/crew", {"stop": name, "reason": reason})["reports"]:
            return f"{name} was asked for its report, and is reminded until it is in: wait for it."
        return f"{name} is stopped."


def tools_here() -> type[ResourceTools]:
    """Return the tools of the agent whose process this is: the lead's or another's of a review whose agents talk, or
    the shared sources alone.
    """
    if LEAD_VARIABLE in os.environ:
        return LeadTools
    return TalkTools if FORUM_VARIABLE in os.environ else ResourceTools
