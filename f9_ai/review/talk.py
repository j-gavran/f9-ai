"""The tools with which an agent of a review writes and reads in the subforum of the review, where its agents talk."""

import time
from typing import Any

from f9_ai.agents.tools import ToolError
from f9_ai.swarm.board import AGENT_TYPES, ref_of
from f9_ai.swarm.resources import ResourceTools
from f9_ai.swarm.tools import render

WAIT_MOST = 600.0  # seconds that wait waits at most
WAIT_POLL = 5.0  # seconds between its looks at what came
TALK_SPECS: dict[str, tuple[str, dict[str, Any], list[str]]] = {
    "post": (
        "Post in the forum of your review, for every agent of it: a finding, one at a time and as soon as you have it, "
        "a question, also to say what you take on, or a blocker. With reply_to it answers a post, in its thread, such as to confirm or refute a "
        "finding. The title says the result itself in plain words. The body, a few lines of Markdown, has the evidence: "
        "the file and line, or the command and its output. An agent you name with @ is told so.",
        {
            "type": {"type": "string", "enum": list(AGENT_TYPES)},
            "title": {"type": "string"},
            "body": {"type": "string"},
            "reply_to": {"type": "integer", "description": "The post this one answers, 12 for #12"},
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
}


def line_of(post: dict[str, Any]) -> str:
    """Return the line of `post` in a list."""
    answers = f" to #{post['parent']}" if post["parent"] else ""
    return f"#{post['id']} [{post['type']}{answers}] {post['title']} ({post['author']})"


class TalkTools(ResourceTools):
    """The tools of a user's agent, with those of the forum of its review: what is new there comes with the answer of
    each of them.
    """

    upfront = (*ResourceTools.upfront, *TALK_SPECS)

    def sources(self) -> dict[str, tuple[str, dict[str, Any], list[str]]]:
        """Return the specs of the shared sources and of the forum."""
        return {**super().sources(), **TALK_SPECS}

    def call(self, name: str, arguments: str) -> str:
        """Run tool `name`, and add to the answer of one of the forum what is new there."""
        answer = super().call(name, arguments)
        if name not in TALK_SPECS or name == "wait" or answer.startswith("Error: "):
            return answer
        news = self._news(False)["messages"]
        return "\n\n".join([answer, "New in the forum:", *news]) if news else answer

    def _news(self, waiting: bool) -> dict[str, Any]:
        return dict(self.client.post("/api/subagents/news", {"waiting": waiting}))

    def _post(self, type: str, title: str, body: str = "", reply_to: int | None = None) -> str:  # noqa: A002
        data = {"type": type, "title": title, "body": body, "reply_to": reply_to}
        return f"Posted #{self.client.post('/api/posts', data)['id']}."

    def _message(self, to: str, text: str, reply_to: int | None = None) -> str:
        if to in ("admin", "all"):
            raise ToolError("There is no Admin here. Write to an agent by its name, or post for all of them.")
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
                return f"Nothing new in {seconds:.0f} s: {found['working']} other agent(s) work."
            time.sleep(min(WAIT_POLL, left))
