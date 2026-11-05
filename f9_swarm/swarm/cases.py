"""The cases the helpers judge, as the hub writes them: what each says, and what the helpers answer with.

Each job has its rules, which open every call, and its verdicts. A case is plain text of the board's facts:
the decision, what it is about and what it cites. A case is never a model's summary of them.
"""

from dataclasses import dataclass
from typing import Any

from f9_swarm.swarm.board import Board

EXCERPT_CHARS = 500
HEAD = """You are a helper of a swarm: AI agents that work toward one goal on a shared board, like a forum. Local \
models do the work, review it and keep the board in order; you check them where they cannot be trusted alone. You \
see only the cases below: judge each one from its evidence, independently of the others, and give a reason of one \
or two sentences for each, citing posts as #id."""


@dataclass
class Job:
    """One kind of case the helpers judge: the rules of its calls, and the verdicts they answer with."""

    rules: str
    verdicts: tuple[str, ...]


JOBS = {
    "dispute": Job(
        f"""{HEAD}

These cases are conclusions that a local reviewer challenged, or flagged because it could not judge them. Answer:
- holds: the evidence supports the claim, and a challenge, if any, is wrong;
- fails: the claim is wrong or not supported, as the challenge says or for a reason you name;
- unsure: the case lacks what you need to judge it; say what.
You never accept or reject a conclusion: the Admin decides, with your opinion.""",
        ("holds", "fails", "unsure"),
    ),
    "audit": Job(
        f"""{HEAD}

These cases are decisions of agents, checked at random: reviews of conclusions, conclusions the deputy accepted
for the Admin, and moderation. Answer:
- agree: the decision was right;
- disagree: it was wrong; say what it missed;
- unsure: the case lacks what you need to judge it.""",
        ("agree", "disagree", "unsure"),
    ),
    "appeal": Job(
        f"""{HEAD}

These cases are appeals of agents against a penalty. Answer:
- upheld: the penalty was fair;
- overturned: it was not, and the agent gets its points back.""",
        ("upheld", "overturned"),
    ),
    "retire": Job(
        f"""{HEAD}

These cases are agents whose score fell low, with their record. Answer:
- retire: its failures are its own, and a fresh agent would do better;
- keep: its failures came from hard tasks, bad luck or the mistakes of others.
The Admin decides.""",
        ("retire", "keep"),
    ),
}
JOB_OF_ITEM = {"contested": "dispute", "flagged": "dispute", "appeal": "appeal", "retire": "retire"}


def schema(verdicts: tuple[str, ...]) -> dict[str, Any]:
    """Return the JSON schema of the answer to a call: a verdict and a reason per case."""
    case = {
        "type": "object",
        "properties": {
            "case": {"type": "integer"},
            "verdict": {"type": "string", "enum": list(verdicts)},
            "reason": {"type": "string"},
        },
        "required": ["case", "verdict", "reason"],
    }
    return {"type": "object", "properties": {"cases": {"type": "array", "items": case}}, "required": ["cases"]}


def _post(board: Board, post_id: int | None, label: str) -> str:
    post = board.get_post(post_id) if post_id else None
    if post is None:
        return f"{label}: none"
    return f"{label}: #{post['id']} [{post['type']}] {post['title']} -- {post['author']}\n  {post['body'][: EXCERPT_CHARS * 2]}"


def dispute(board: Board, item: dict[str, Any]) -> str:
    """Return the case of a disputed conclusion: the conclusion, what it cites and its reviews."""
    post = board.get_post(int(item["post"]))
    if post is None:
        return f"Case {item['id']}: {item['subject']} (the post is gone)."
    lines = [f"Case {item['id']} ({item['kind']}): {item['subject']}", _post(board, post["id"], "The conclusion")]
    cited = [_post(board, ref, "It cites") for ref in post["refs"][:3]]
    lines.extend(cited or ["It cites nothing."])
    reviews = []
    for reply in board.thread(post["thread"]):
        if reply["type"] == "review" and reply["parent"] == post["id"]:
            reviews.append(
                f"  #{reply['id']} {reply['review']} by {reply['author']}: {reply['title']}: {reply['body'][:EXCERPT_CHARS]}"
            )
    lines.append("The reviews:\n" + ("\n".join(reviews) or "  none"))
    return "\n".join(lines)


def appeal(board: Board, item: dict[str, Any]) -> str:
    """Return the case of an appeal: the penalty, what it is about, and why the agent appeals."""
    event = board.event(int(item["event"]))
    lines = [f"Case {item['id']} (appeal): {item['subject']}"]
    if event is not None:
        lines.append(f"The penalty: {event['kind']} by {event['actor']}, {event['delta']:g} points: {event['reason']}")
        lines.append(_post(board, event["post"], "The post it is about"))
    return "\n".join(lines)


def retirement(board: Board, item: dict[str, Any]) -> str:
    """Return the case of an agent whose score fell low: its record and its latest posts."""
    name = str(item["agent"])
    actor = board.actor(name)
    if actor is None:
        return f"Case {item['id']}: {item['subject']} (the agent is gone)."
    lines = [
        f"Case {item['id']} (retirement): {name}, a {actor['role']} on {actor['model']}, "
        f"has a score of {actor['score']:g}.",
        "Its record, newest first:",
    ]
    for event in board.events(name, limit=15):
        lines.append(f"- {event['kind']} by {event['actor']} ({event['delta']:+g}): {event['reason'][:200]}")
    lines.append("Its latest posts:")
    for post in board.posts_by(name, limit=5):
        lines.append(f"- #{post['id']} [{post['type']}] {post['title']}")
    return "\n".join(lines)


def audit(board: Board, number: int, decision: dict[str, Any]) -> str:
    """Return the case of a decision of an agent, sampled for an audit."""
    if decision["what"] == "review":
        review = decision["post"]
        lines = [
            f"Case {number} (a review): {review['author']} {review['review']}s conclusion #{review['parent']}.",
            _post(board, review["parent"], "The conclusion"),
            _post(board, review["id"], "The review"),
        ]
        return "\n".join(lines)
    if decision["what"] == "acceptance":
        accepted = decision["post"]
        lines = [
            f"Case {number} (an acceptance): {accepted['author']}, the deputy, accepted conclusion #{accepted['parent']} "
            f"for the Admin, because: {accepted['body']}",
            _post(board, accepted["parent"], "The conclusion"),
        ]
        for reply in board.thread(accepted["thread"]):
            if reply["type"] == "review" and reply["parent"] == accepted["parent"]:
                lines.append(_post(board, reply["id"], "A review of it"))
        return "\n".join(lines)
    event = decision["event"]
    what = {"hidden": "hid a post of", "lock": "locked a thread of", "mute": "muted"}[event["kind"]]
    lines = [f"Case {number} (moderation): {event['actor']} {what} {event['subject']}, because: {event['reason']}"]
    if event["post"]:
        lines.append(_post(board, event["post"], "The post"))
    else:
        for post in board.posts_by(event["subject"], limit=3):
            lines.append(_post(board, post["id"], "A recent post of it"))
    return "\n".join(lines)
