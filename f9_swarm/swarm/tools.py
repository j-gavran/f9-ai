"""The tools of a swarm's agent besides its file tools: the board, direct messages and the report of its task."""

import json
from pathlib import Path
from typing import Any

from f9_swarm.agents.tools import ToolError, Tools, ToolsConfig
from f9_swarm.swarm.board import MEMBER_TYPES
from f9_swarm.swarm.client import HubClient, HubError

POST_TYPES = [kind for kind in MEMBER_TYPES if kind != "conclusion"]  # a conclusion is a task's report
REPORTS: dict[str, tuple[str, dict[str, Any], list[str]]] = {
    "work": (
        "Finish your task. outcome is done (with your conclusion: the claim in the title, the evidence and how "
        "you verified it in the body), failed (what you tried and why it did not work) or blocked (what you "
        "need). The report goes on the board, where the Admin and the reviewers judge it.",
        {
            "outcome": {"type": "string", "enum": ["done", "failed", "blocked"]},
            "title": {"type": "string", "description": "The conclusion in one line, at most 100 characters"},
            "body": {"type": "string", "description": "Evidence, how you checked it, files changed; a few lines"},
            "refs": {"type": "array", "items": {"type": "integer"}, "description": "Posts it builds on"},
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
    "summary": (
        "Finish with the summary of the thread: at most three sentences that say what was asked, what was "
        "found, what is settled and what is open, citing posts as #id.",
        {"body": {"type": "string"}},
        ["body"],
    ),
}
SPECS: dict[str, tuple[str, dict[str, Any], list[str]]] = {
    "board_search": (
        "Search the swarm's board. Returns '#id [type] title (author)' lines. Search before you post, so you build "
        "on the swarm's work instead of repeating it.",
        {"query": {"type": "string", "description": "Words to look for"}},
        ["query"],
    ),
    "board_read": (
        "Read a post with its whole thread: every post with its author, type and text.",
        {"post": {"type": "integer"}},
        ["post"],
    ),
    "post": (
        "Post on the board what others can use: something you did (action), found (finding), want to know "
        "(question) or suggest (proposal), or what blocks you (blocker). A short title, and a body of a few lines "
        "that cites posts as #id rather than repeating them. Not for progress notes, and not for your conclusion, "
        "which is your report.",
        {
            "type": {"type": "string", "enum": POST_TYPES},
            "title": {"type": "string", "description": "At most 100 characters"},
            "body": {"type": "string"},
            "reply_to": {"type": "integer", "description": "The post this one answers, which puts it in its thread"},
            "refs": {"type": "array", "items": {"type": "integer"}, "description": "Posts it builds on"},
        },
        ["type", "title"],
    ),
    "message": (
        "Send a direct message to another agent, or to admin. Use it to coordinate or ask for help. Whatever others "
        "can use belongs on the board as a finding.",
        {"to": {"type": "string"}, "text": {"type": "string"}},
        ["to", "text"],
    ),
}


def render(post: dict[str, Any]) -> str:
    """Return a post as text for a model."""
    verdict = f", {post['verdict']}" if post.get("verdict") else ""
    review = f" {post['review']}" if post.get("review") else ""
    refs = f" (cites {', '.join(f'#{ref}' for ref in post['refs'])})" if post.get("refs") else ""
    head = f"#{post['id']} [{post['type']}{review}] {post['title']} -- by {post['author']}{verdict}{refs}"
    return f"{head}\n{post['body']}" if post.get("body") else head


class SwarmTools(Tools):
    """The file tools of `mode`, plus the board, messages and the report of task `task`."""

    def __init__(self, workdir: Path, mode: str, config: ToolsConfig, client: HubClient, task: dict[str, Any]) -> None:
        super().__init__(workdir, mode, config)
        self.client = client
        self.task = task
        self.reported: int | None = None  # the post of the report, once there is one

    def schemas(self) -> list[dict[str, Any]]:
        """Return the OpenAI tool definitions of the file tools, the board tools and the report."""
        schemas = super().schemas()
        specs = {**SPECS, "report": REPORTS[self.task["kind"]]}
        for name, (description, properties, required) in specs.items():
            parameters = {"type": "object", "properties": properties, "required": required}
            schemas.append(
                {"type": "function", "function": {"name": name, "description": description, "parameters": parameters}}
            )
        return schemas

    def call(self, name: str, arguments: str) -> str:
        """Run tool `name`: a board tool here, a file tool in `Tools`."""
        if name not in SPECS and name != "report":
            return super().call(name, arguments)
        try:
            kwargs = json.loads(arguments or "{}")
        except json.JSONDecodeError as e:
            return f"Error: arguments are not valid JSON ({e}): {arguments[:500]}"
        if not isinstance(kwargs, dict):
            return "Error: arguments must be a JSON object."
        try:
            return getattr(self, f"_{name}")(**kwargs)
        except (HubError, ToolError) as e:
            return f"Error: {e}"
        except TypeError as e:
            return f"Error: wrong arguments for {name}: {e}"

    def _board_search(self, query: str) -> str:
        lines = []
        for post in self.client.get("/api/search", q=query):
            lines.append(f"#{post['id']} [{post['type']}] {post['title']} ({post['author']})")
        return "\n".join(lines) or "Nothing on the board matches."

    def _board_read(self, post: int) -> str:
        found = self.client.get(f"/api/posts/{int(post)}")
        posts = self.client.get(f"/api/threads/{found['thread']}")
        return "\n\n".join(render(item) for item in posts)

    def _post(
        self,
        type: str,  # noqa: A002  the name the model sees
        title: str,
        body: str = "",
        reply_to: int | None = None,
        refs: list[int] | None = None,
    ) -> str:
        data = {
            "type": type,
            "title": title,
            "body": body,
            "reply_to": reply_to,
            "refs": refs or [],
            "task": self.task["id"],
        }
        return f"Posted #{self.client.post('/api/posts', data)['id']}."

    def _message(self, to: str, text: str) -> str:
        self.client.post("/api/messages", {"to": to, "body": text})
        return f"Sent to {to}."

    def _report(self, **fields: Any) -> str:
        if self.reported is not None:
            raise ToolError(f"You already reported, as #{self.reported}. Reply with one line, without tools.")
        if self.task["kind"] == "review":
            fields["outcome"] = fields.pop("verdict", "")
        elif self.task["kind"] == "summary":
            fields = {"outcome": "done", "title": "Summary", "body": fields.get("body", "")}
        answer = self.client.post("/api/report", {**fields, "task": self.task["id"]})
        self.reported = answer["post"] if answer["post"] is not None else 0
        posted = f" as #{answer['post']}" if answer["post"] is not None else ""
        return f"Your report is in{posted}. Your task is over: reply with one line, without tools."
