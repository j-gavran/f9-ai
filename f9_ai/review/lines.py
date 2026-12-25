"""The lines a review is about: its text in parts, each finding with the file and line it names, and the lines of a
merge request's diff that GitLab takes a comment on. With them, a review goes on the merge request as a person's does:
each finding on its line, and the rest in one comment under them.
"""

import re
from collections.abc import Collection
from dataclasses import dataclass
from typing import Any

SECTIONS = ("findings", "code quality")  # of a review, whose parts go on lines
HEADING = re.compile(r"^#{1,6}\s+(.+?)\s*$")
FINDING = re.compile(r"^(?:\*\*\s*\d+[.)]\s*|\d+[.)]\s+\*\*)")  # a finding: **1. high: title** (`file:line`)
BULLET = re.compile(r"^[-*]\s+(?=\S)")
PLACE = re.compile(
    r"(?<![\w./+@-])(?=[\d./+@-]*[A-Za-z_])([\w./+@-]+):(-?)(\d{1,7})(?:\s*[-\u2013]\s*(\d{1,7}))?(?!\d)"
)
HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


@dataclass
class Part:
    """A part of a review's text: a finding or a remark with the place it names, or what is between them."""

    text: str
    body: str = ""  # the finding as a comment of its own, without its number and its place
    path: str = ""  # of the file it names, "" for a part that is about no line
    removed: bool = False  # its lines are those before the change
    first: int = 0
    last: int = 0


def parts_of(final: str) -> list[Part]:
    """Return the review `final` in its parts, whose texts, joined by newlines, are `final` again."""
    groups: list[list[str]] = [[]]
    inside, fenced = False, False  # in a section of SECTIONS, and in a code block
    for line in final.split("\n"):
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
            groups[-1].append(line)
            continue
        if not fenced and (HEADING.match(line) or line.startswith("<details")):
            inside = starts_section(line)
            groups.append([line])
            if inside:
                groups.append([])
        elif inside and not fenced and (FINDING.match(line) or BULLET.match(line)) and not in_finding(groups[-1], line):
            groups.append([line])
        else:
            groups[-1].append(line)
    return [part_of("\n".join(group)) for group in groups if group]


def starts_section(line: str) -> bool:
    """Return whether `line` is the heading of a section whose parts go on lines."""
    heading = HEADING.match(line)
    return heading is not None and heading[1].lower().strip(":* ") in SECTIONS


def in_finding(group: list[str], line: str) -> bool:
    """Return whether `line` is a bullet of the finding that `group` holds, not a part of its own."""
    return bool(group) and FINDING.match(group[0]) is not None and FINDING.match(line) is None


def part_of(text: str) -> Part:
    """Return `text` as a part, with the first place its first line names when it is a finding or a remark."""
    head, _, rest = text.partition("\n")
    start = FINDING.match(head) or BULLET.match(head)
    place = PLACE.search(head) if start else None
    if start is None or place is None:
        return Part(text)
    said = head[start.end() :]
    if FINDING.match(head):
        said = "**" + re.sub(r"\s*\(\s*`?" + re.escape(place[0]) + r"`?\s*\)\s*$", "", said)
    else:
        said = re.sub(r"^`?" + re.escape(place[0]) + r"`?\s*(?:[:,\u2013\u2014-]\s*)?", "", said)
    first = int(place[3])
    return Part(
        text, f"{said}\n{rest}".strip(), place[1].removeprefix("./"), bool(place[2]), first, int(place[4] or first)
    )


def shown(diffs: list[dict[str, Any]]) -> dict[str, dict[tuple[bool, int], dict[str, Any]]]:
    """Return the lines that `diffs` show, as GitLab gives those of a version: by the path of their file, and by whether
    their number is that before the change, and the number; each with its position, as GitLab takes it.
    """
    files: dict[str, dict[tuple[bool, int], dict[str, Any]]] = {}
    for diff in diffs:
        paths = {"old_path": diff["old_path"], "new_path": diff["new_path"]}
        lines = files[diff["new_path"]] = {}
        old = new = 0
        for line in str(diff.get("diff") or "").split("\n"):
            hunk = HUNK.match(line)
            if hunk:
                old, new = int(hunk[1]), int(hunk[2])
            elif line.startswith("+"):
                lines[(False, new)] = {**paths, "new_line": new}
                new += 1
            elif line.startswith("-"):
                lines[(True, old)] = {**paths, "old_line": old}
                old += 1
            elif line.startswith(" "):
                lines[(False, new)] = {**paths, "old_line": old, "new_line": new}
                old, new = old + 1, new + 1
    for diff in diffs:  # a renamed file under its old name too, unless another took that
        files.setdefault(diff["old_path"], files[diff["new_path"]])
    return files


def place_of(part: Part, files: dict[str, dict[tuple[bool, int], dict[str, Any]]]) -> dict[str, Any] | None:
    """Return the position of `part` on the lines `files`: of the lines it names, the first that changed, else the first
    shown; None when the diff shows none of them. A path may be cut at its start, or start above the repository, when
    one file alone fits it.
    """
    named = part.path
    paths = [path for path in files if f"/{path}".endswith(f"/{named}") or named.endswith(f"/{path}")]
    paths = [named] if named in files else paths
    if not named or len(paths) != 1:
        return None
    found: list[tuple[bool, int, dict[str, Any]]] = []
    for (removed, number), position in files[paths[0]].items():
        if removed == part.removed and part.first <= number <= part.last:
            unchanged = "old_line" in position and "new_line" in position
            found.append((unchanged, number, position))
    return min(found, key=lambda line: line[:2])[2] if found else None


def left_of(parts: list[Part], posted: Collection[int]) -> str:
    """Return the review of `parts` without those whose index is in `posted`, which are on their lines, and without the
    headings that lose all they had.
    """
    kept: list[str] = []
    for index, part in enumerate(parts):
        if index in posted:
            continue
        if starts_section(part.text):
            own = []
            for later in range(index + 1, len(parts)):
                if HEADING.match(parts[later].text) or parts[later].text.startswith("<details"):
                    break
                own.append(later)
            if any(number in posted for number in own) and all(
                number in posted or not parts[number].text.strip() for number in own
            ):
                continue
        kept.append(part.text)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip()
