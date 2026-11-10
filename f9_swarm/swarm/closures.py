"""The ledger of the review comments a swarm closes, for goals such as answering the comments of a review.

Each comment has a label, such as EB1:M2. The Admin registers the comments with their text, tasks name the labels
of the comments they close, and when a conclusion of such a task is accepted, the hub records which comment it
closed, who accepted it and the commit that merged its work. The closure table, one row per comment, then comes
from the ledger: for the Admin, for the scribe's final report, and for the report the swarm leaves.

Plain code, no model.
"""

import re
from pathlib import Path
from typing import Any

from f9_swarm.swarm.board import Board, BoardError, task_ref

LABEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9:._/-]{0,39}$")
LIVE = ("open", "assigned", "working", "review")  # tasks still on their way to a conclusion
TEXT_CHARS = 120  # of a comment's text in the table


def labels_of(value: Any) -> list[str]:
    """Return the comment labels of `value`, a list or a comma-separated string, checked and without repeats."""
    if value is None or value == "":
        return []
    items = value.split(",") if isinstance(value, str) else value
    if not isinstance(items, list):
        raise BoardError(f"closes is a list of comment labels, not {value!r}.")
    labels: list[str] = []
    for item in items:
        label = str(item).strip()
        if not LABEL.match(label):
            raise BoardError(
                f"{label or 'An empty label'} is no comment label: letters and digits, then also : . _ / -, at most 40."
            )
        if label not in labels:
            labels.append(label)
    return labels


def register(board: Board, labels: list[str]) -> None:
    """Make sure the comments of `labels` are known. Once the Admin registered the comments of the review, a
    label it did not register is refused, as a typo would be; before that, a new label is registered as it comes.
    """
    known = {comment["label"] for comment in board.comments()}
    unknown = [label for label in labels if label not in known]
    if unknown and board.get("comments_strict"):
        listed = ", ".join(sorted(known)[:30])
        raise BoardError(f"No review comment {', '.join(unknown)}: the comments are {listed}.")
    for label in unknown:
        board.add_comment(label)


def read_file(path: Path) -> list[tuple[str, str]]:
    """Return the comments of the file at `path`, one per line as `LABEL: text`; blank lines and # lines skipped."""
    found = []
    for number, line in enumerate(path.read_text().splitlines(), start=1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        label, colon, text = line.partition(": ")
        if not colon or not LABEL.match(label.strip()):
            raise BoardError(f"{path}:{number}: a comment line is `LABEL: text`, not {line.strip()[:60]!r}.")
        found.append((label.strip(), text.strip()))
    return found


def status(board: Board) -> list[dict[str, Any]]:
    """Return each review comment with its state: closed, by the conclusions of the ledger; in progress, by the
    tasks still on their way; or open.
    """
    closed: dict[str, list[dict[str, Any]]] = {}
    for closure in board.closures():
        post = board.get_post(closure["post"])
        if post is not None and post["verdict"] == "accepted":
            closed.setdefault(closure["label"], []).append(
                {**closure, "title": post["title"], "author": post["author"]}
            )
    working: dict[str, list[int]] = {}
    for task in board.tasks():
        if task["status"] in LIVE:
            for label in task["closes"]:
                working.setdefault(label, []).append(task["id"])
    rows = []
    for comment in board.comments():
        label = comment["label"]
        state = "closed" if label in closed else "in progress" if label in working else "open"
        rows.append({**comment, "state": state, "closures": closed.get(label, []), "tasks": working.get(label, [])})
    return rows


def _cell(text: str) -> str:
    return " ".join(str(text).split()).replace("|", "\\|")


def table(board: Board) -> str:
    """Return the closure table in Markdown: a row per comment, with how it was closed; empty without comments."""
    rows = status(board)
    if not rows:
        return ""
    lines = ["| Comment | Text | State | Closed by | Commit |", "|---|---|---|---|---|"]
    for row in rows:
        text = _cell(row["text"])
        text = text if len(text) <= TEXT_CHARS else text[: TEXT_CHARS - 3] + "..."
        if row["closures"]:
            by = "; ".join(
                f"#{closure['post']} {_cell(closure['title'])} ({closure['author']}, accepted by {closure['decider']})"
                for closure in row["closures"]
            )
            commits = ", ".join(closure["merge"][:10] for closure in row["closures"] if closure["merge"]) or "-"
        else:
            by = f"tasks {', '.join(task_ref(task) for task in row['tasks'])}" if row["tasks"] else "-"
            commits = "-"
        lines.append(f"| {_cell(row['label'])} | {text} | {row['state']} | {by} | {commits} |")
    return "\n".join(lines)


def summary(board: Board) -> str | None:
    """Return how many review comments are closed, in progress and open, in a line; None without comments."""
    rows = status(board)
    if not rows:
        return None
    count = {state: sum(1 for row in rows if row["state"] == state) for state in ("closed", "in progress", "open")}
    still = [row["label"] for row in rows if row["state"] == "open"]
    listed = f": {', '.join(still[:15])}{' ...' if len(still) > 15 else ''}" if still else ""
    return (
        f"Review comments: {count['closed']} of {len(rows)} closed, {count['in progress']} in progress, "
        f"{count['open']} open{listed} (`f9-swarm closures` shows the table)."
    )
