"""CERN's GitLab as its users see it, read only: the merge requests of the projects they may see, with a personal
access token of theirs.

Each user who adds GitLab at `f9-ai login` keeps a personal access token of theirs in their private folder, of the
scope read_api: login refuses a token that may do more than read. Their processes send it to GitLab alone, in GET
requests alone, following no redirect, and it serves their work alone: their own sessions, and the agents of their
subforums and their subagents, wherever these run, whose calls go through the daemon to that user's runner, which
makes them with the token. No tool here posts, comments, approves or opens a merge request.
"""

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

PER_PAGE = 20  # merge requests that gitlab_merge_requests lists at once
LISTED = 30  # comments that gitlab_merge_request shows at once: the rest by offset
READ_CHARS = 20_000  # of a description, or of a diff, given at once
COMMENT_CHARS = 3000  # of a comment, in gitlab_merge_request
PAGES = 20  # of 100 files or comments each, the most of a merge request that is read
STATES = ("opened", "merged", "closed", "all")
PROJECT = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+")  # a project's path, such as atlas/athena
MERGE_REQUEST = re.compile(r"/(?P<project>[^?#]+?)/-/merge_requests/(?P<number>\d+)")  # in its address
GUIDE = (
    "CERN's GitLab, as your user sees it, read only: gitlab_merge_requests lists the merge requests of a project, or "
    "of every project you can see; gitlab_merge_request reads one, with its description, the files it changes and its "
    "discussion; gitlab_merge_request_diff reads its changes as a diff. No tool changes GitLab: none posts, comments, "
    "approves or opens a merge request."
)
WHICH = {
    "merge_request": {
        "type": "string",
        "description": "Its address, or its number, such as 303 or !303, with project",
    },
    "project": {"type": "string", "description": "The project's path or address, such as atlas/athena"},
}
SPECS: dict[str, tuple[str, dict[str, Any]]] = {
    "gitlab_merge_requests": (
        "List the merge requests of a project of CERN's GitLab, as your user sees it, or without project those of "
        f"every project you can see: the last updated first, {PER_PAGE} a page, each with its number, title, state, "
        "author, branches, day and address. Narrow it by state (opened, the default; merged, closed or all), by "
        "words of its title or description, or by its author's username.",
        {
            "type": "object",
            "properties": {
                "project": WHICH["project"],
                "state": {"type": "string", "enum": list(STATES), "description": "Which (default opened)"},
                "search": {"type": "string", "description": "Words of its title or description"},
                "author": {"type": "string", "description": "Its author's username"},
                "page": {"type": "integer", "description": "The page, from 1 (default 1)"},
            },
            "required": [],
        },
    ),
    "gitlab_merge_request": (
        "Read a merge request of CERN's GitLab, as your user sees it: its title, state, author, branches, labels, "
        "days, pipeline and description, the files it changes with the lines added and removed, and its discussion, "
        f"the comments in order. Give its address, or its project and number. {LISTED} comments at a time: pass "
        "offset for the next.",
        {
            "type": "object",
            "properties": {
                **WHICH,
                "offset": {"type": "integer", "description": "First comment to show, from 0 (default 0)"},
            },
            "required": ["merge_request"],
        },
    ),
    "gitlab_merge_request_diff": (
        "Read the changes of a merge request of CERN's GitLab as a unified diff: of every file it changes, or of one "
        f"with file. Give its address, or its project and number. {READ_CHARS} characters at a time: pass offset for "
        "the next.",
        {
            "type": "object",
            "properties": {
                **WHICH,
                "file": {"type": "string", "description": "A file it changes, by its path, such as src/fit.py"},
                "offset": {"type": "integer", "description": "First character to read, from 0 (default 0)"},
            },
            "required": ["merge_request"],
        },
    ),
}


@dataclass
class GitLabConfig:
    """CERN's GitLab, from the `gitlab` section of the config."""

    url: str = "https://gitlab.cern.ch"  # the GitLab its users' tokens are of: the only site a token is sent to
    tokens: str = "https://gitlab.cern.ch/-/user_settings/personal_access_tokens"  # where a user makes a token
    token_file: str = "gitlab.token"  # noqa: S105  the name of the token's file in cern.private_dir
    timeout: float = 60.0  # seconds a request may take

    def __post_init__(self) -> None:
        self.url = str(self.url).rstrip("/")
        self.tokens = str(self.tokens)
        self.token_file = str(self.token_file)
        if not self.token_file or "/" in self.token_file:
            raise ValueError(f"gitlab.token_file must be a file name, in cern.private_dir, got {self.token_file!r}.")
        if not self.url.startswith("https://") or not self.host:
            raise ValueError(f"gitlab.url must be an https URL, got {self.url!r}.")
        self.timeout = float(self.timeout)
        if self.timeout <= 0:
            raise ValueError("gitlab.timeout must be positive.")

    @property
    def host(self) -> str:
        """Return the host of GitLab, the one its token goes to."""
        return (urlsplit(self.url).hostname or "").lower()

    def token_path(self, private: Path) -> Path:
        """Return the path of the token in the private folder `private`."""
        return private / self.token_file

    def token(self, private: Path) -> str | None:
        """Return the token of the user this runs as, None when they did not add GitLab."""
        path = self.token_path(private)
        try:
            found = path.read_text().strip() if path.is_file() else ""
        except OSError:  # such as AFS without its tokens
            return None
        return found or None

    def owns(self, url: str) -> bool:
        """Return whether `url` is an address of GitLab."""
        parts = urlsplit(url)
        return parts.scheme == "https" and (parts.hostname or "").lower() == self.host


class GitLabError(RuntimeError):
    """GitLab did not give what a tool asked for, with why."""


def gitlab_tools(settings: GitLabConfig, private: Path) -> "GitLabTools | None":
    """Return the GitLab tools with the token of the user this runs as, in their private folder `private`, for their
    own session or their runner: None when they added none.
    """
    token = settings.token(private)
    return GitLabTools(settings, token) if token is not None else None


def get(settings: GitLabConfig, token: str, path: str, params: dict[str, Any] | None = None) -> tuple[Any, Any]:
    """Return what GitLab's API answers to a GET of `path` with `params`, as the user of `token` sees it: its JSON, and
    its headers. A GET alone, which changes nothing on GitLab; the token goes to GitLab alone, as no redirect is
    followed.
    """
    try:
        with httpx.Client(timeout=settings.timeout, follow_redirects=False) as client:
            answer = client.get(
                f"{settings.url}/api/v4{path}",
                params=params or {},
                headers={"PRIVATE-TOKEN": token, "Accept": "application/json"},
            )
    except httpx.HTTPError as e:
        raise GitLabError(f"GitLab did not answer at {path}: {type(e).__name__}: {e}") from None
    if answer.status_code == 401:
        raise GitLabError(
            f"GitLab does not take the token: it expired, or was revoked. Make one at {settings.tokens}, of the "
            "scope read_api."
        )
    if answer.status_code in (403, 404):
        raise GitLabError(f"GitLab has nothing at {path} that your token may see.")
    if answer.status_code != 200:
        raise GitLabError(f"GitLab answered HTTP {answer.status_code} at {path}.")
    try:
        return answer.json(), answer.headers
    except ValueError:
        raise GitLabError(f"GitLab's answer at {path} is no JSON.") from None


def whoami(settings: GitLabConfig, token: str) -> str:
    """Return the name of the user whom GitLab knows `token` as: a GitLabError when GitLab does not take it, or when it
    may do more than read, as F9 AI keeps a token of the scope read_api alone.
    """
    found, _ = get(settings, token, "/personal_access_tokens/self")
    scopes = sorted(str(scope) for scope in (found.get("scopes") or [] if isinstance(found, dict) else []))
    if "read_api" not in scopes or any(not scope.startswith("read_") for scope in scopes):
        raise GitLabError(
            f"The token's scopes are {', '.join(scopes) or 'none'}, and F9 AI keeps a token that reads alone: make one "
            f"at {settings.tokens} with the scope read_api."
        )
    user, _ = get(settings, token, "/user")
    named = (user.get("name") or user.get("username")) if isinstance(user, dict) else None
    return str(named or "a user of GitLab")


class GitLabTools:
    """The GitLab tools, with the token of a user: the merge requests they may see, nothing they could change."""

    specs = SPECS

    def __init__(self, settings: GitLabConfig, token: str) -> None:
        self.settings = settings
        self.token = token

    def call(self, name: str, arguments: dict[str, Any]) -> str:
        """Run tool `name` with `arguments`; a GitLabError says what GitLab did not give."""
        if name == "gitlab_merge_requests":
            return self.merge_requests(
                str(arguments.get("project") or ""), str(arguments.get("state") or "opened"),
                str(arguments.get("search") or ""), str(arguments.get("author") or ""),
                int(arguments.get("page") or 1),
            )  # fmt: skip
        if name in ("gitlab_merge_request", "gitlab_merge_request_diff"):
            project, number = self.merge_request_of(
                str(arguments.get("merge_request") or ""), str(arguments.get("project") or "")
            )
            if name == "gitlab_merge_request":
                return self.merge_request(project, number, int(arguments.get("offset") or 0))
            return self.diff(project, number, str(arguments.get("file") or ""), int(arguments.get("offset") or 0))
        raise GitLabError(f"No GitLab tool {name}.")

    def project_of(self, project: str) -> str:
        """Return the path of `project`, given by its path or its address, such as atlas/athena."""
        path = urlsplit(project.strip()).path.split("/-/")[0] if self.settings.owns(project.strip()) else project
        path = path.strip().strip("/").removesuffix(".git")
        if not PROJECT.fullmatch(path):
            raise GitLabError(
                f"{project.strip() or 'Nothing'} names no project of GitLab: give its path, such as atlas/athena, or "
                "its address."
            )
        return path

    def merge_request_of(self, merge_request: str, project: str) -> tuple[str, int]:
        """Return the project's path and the number of `merge_request`, given by its address, or by its number in
        `project`.
        """
        merge_request = merge_request.strip()
        if self.settings.owns(merge_request):
            found = MERGE_REQUEST.search(urlsplit(merge_request).path)
            if found is None:
                raise GitLabError(f"{merge_request} is the address of no merge request.")
            return self.project_of(found["project"]), int(found["number"])
        number = merge_request.removeprefix("!")
        if not number.isdigit():
            raise GitLabError(f"{merge_request or 'Nothing'} names no merge request: give its address, or its number.")
        if not project.strip():
            raise GitLabError(f"Give the project of merge request !{number} too, or its address.")
        return self.project_of(project), int(number)

    def every(self, path: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """Return every item of the list at `path`, 100 a page, PAGES pages at most."""
        items: list[dict[str, Any]] = []
        for page in range(1, PAGES + 1):
            found, headers = get(self.settings, self.token, path, {**(params or {}), "per_page": 100, "page": page})
            items += [item for item in found if isinstance(item, dict)] if isinstance(found, list) else []
            if not headers.get("x-next-page"):
                break
        return items

    def merge_requests(
        self, project: str = "", state: str = "opened", search: str = "", author: str = "", page: int = 1
    ) -> str:
        """Return the merge requests of `project`, or of every project its user may see without it, in `state`, with
        the words `search`, of `author`, the last updated first: page `page` of them.
        """
        if state not in STATES:
            raise GitLabError(f"Give the state as {', '.join(STATES)}, not {state}.")
        page = max(1, page)
        params: dict[str, Any] = {"order_by": "updated_at", "sort": "desc", "per_page": PER_PAGE, "page": page}
        if state != "all":
            params["state"] = state
        if search.strip():
            params["search"] = search.strip()
        if author.strip():
            params["author_username"] = author.strip().removeprefix("@")
        if project.strip():
            of = self.project_of(project)
            found, headers = get(self.settings, self.token, f"/projects/{quote(of, safe='')}/merge_requests", params)
        else:
            of = "the projects you can see"
            found, headers = get(self.settings, self.token, "/merge_requests", {**params, "scope": "all"})
        items = [item for item in found if isinstance(item, dict)] if isinstance(found, list) else []
        which = "" if state == "all" else f"{state} "
        if not items:
            return f"GitLab has no {which}merge request of {of}" + (" on that page." if page > 1 else " that matches.")
        pages = f" of {headers['x-total-pages']}" if headers.get("x-total-pages") else ""
        lines = [f"The {which}merge requests of {of}, the last updated first, page {page}{pages}:"]
        lines += [request_line(item, not project.strip()) for item in items]
        if headers.get("x-next-page"):
            lines.append(f"[page {page + 1} has the next]")
        return "\n".join(lines)

    def merge_request(self, project: str, number: int, offset: int = 0) -> str:
        """Return merge request `number` of `project`: what it is, its description, the files it changes, and its
        discussion from comment `offset` on, LISTED comments of it.
        """
        base = f"/projects/{quote(project, safe='')}/merge_requests/{number}"
        found, _ = get(self.settings, self.token, base)
        if not isinstance(found, dict):
            raise GitLabError(f"GitLab's answer about !{number} of {project} is no object.")
        lines = [f"!{number} of {project}: {found.get('title')}", *facts(found)]
        description = str(found.get("description") or "").strip()
        rest = len(description) - READ_CHARS
        lines += ["", "Description:", description[:READ_CHARS] or "(none)"]
        if rest > 0:
            lines.append(f"[{rest} more characters of it cut]")
        files = self.every(f"{base}/diffs")
        lines += ["", f"The files it changes, {len(files)}:"]
        lines += [f"  {file_line(item)}" for item in files]
        notes = [
            note
            for note in self.every(f"{base}/notes", {"sort": "asc", "order_by": "created_at"})
            if not note.get("system")  # GitLab's own notes, such as "added 1 commit"
        ]
        offset = max(0, offset)
        shown = notes[offset : offset + LISTED]
        start = f", from {offset + 1}" if offset else ""
        lines += ["", f"Its discussion, {len(notes)} comment(s){start}:" if notes else "Its discussion: no comment."]
        for place, note in enumerate(shown, offset + 1):
            lines.append(comment_line(place, note))
        if offset + LISTED < len(notes):
            lines.append(f"[comments from {offset + LISTED + 1} on: pass offset {offset + LISTED}]")
        return "\n".join(lines)

    def diff(self, project: str, number: int, file: str = "", offset: int = 0) -> str:
        """Return the changes of merge request `number` of `project` as a unified diff, of file `file` alone if given,
        READ_CHARS of it from character `offset` on.
        """
        files = self.every(f"/projects/{quote(project, safe='')}/merge_requests/{number}/diffs")
        if file.strip():
            files = [item for item in files if file.strip() in (item.get("new_path"), item.get("old_path"))]
            if not files:
                raise GitLabError(
                    f"!{number} of {project} changes no file {file.strip()}: gitlab_merge_request lists the files it "
                    "changes."
                )
        text = "".join(unified(item) for item in files)
        if not text:
            return f"!{number} of {project} changes no file."
        offset = max(0, offset)
        piece = text[offset : offset + READ_CHARS]
        rest = len(text) - offset - len(piece)
        more = f"\n[{rest} more characters: pass offset {offset + len(piece)}]" if rest > 0 else ""
        of = f", in {file.strip()}" if file.strip() else ""
        return f"The changes of !{number} of {project}{of}:\n{piece}{more}"


def request_line(item: dict[str, Any], full: bool) -> str:
    """Return a merge request of a list in a line: its number, with its project when `full`, its title and state, its
    author, branches, the day of its last change and its address.
    """
    references = item.get("references") if isinstance(item.get("references"), dict) else {}
    number = str((references or {}).get("full" if full else "short") or f"!{item.get('iid')}")
    draft = " (draft)" if item.get("draft") else ""
    author = (item.get("author") or {}).get("username") or "?"
    return (
        f"{number}{draft} [{item.get('state')}] {item.get('title')}: by {author}, {item.get('source_branch')} -> "
        f"{item.get('target_branch')}, updated {str(item.get('updated_at') or '')[:10]}, {item.get('web_url')}"
    )


def facts(found: dict[str, Any]) -> list[str]:
    """Return the facts of a merge request, a line each: its state, author, branches, days, labels and pipeline."""
    state = f"{found.get('state')}{' (draft)' if found.get('draft') else ''}"
    if found.get("state") == "opened" and found.get("detailed_merge_status"):
        state += f", {str(found['detailed_merge_status']).replace('_', ' ')}"
    author = found.get("author") or {}
    days = f"opened {str(found.get('created_at') or '')[:10]}, updated {str(found.get('updated_at') or '')[:10]}"
    if found.get("merged_at"):
        merger = (found.get("merged_by") or found.get("merge_user") or {}).get("username")
        days += f", merged {str(found['merged_at'])[:10]}" + (f" by {merger}" if merger else "")
    lines = [
        f"State: {state}",
        f"Author: {author.get('name') or '?'} ({author.get('username') or '?'}); {days}",
        f"Branches: {found.get('source_branch')} -> {found.get('target_branch')}",
    ]
    labels = ", ".join(str(label) for label in found.get("labels") or [])
    milestone = (found.get("milestone") or {}).get("title")
    if labels or milestone:
        lines.append(f"Labels: {labels or 'none'}" + (f"; milestone: {milestone}" if milestone else ""))
    pipeline = found.get("head_pipeline") or found.get("pipeline") or {}
    if pipeline.get("status"):
        lines.append(f"Pipeline: {pipeline['status']}, {pipeline.get('web_url') or ''}".rstrip(", "))
    lines.append(f"Address: {found.get('web_url')}")
    return lines


def file_line(item: dict[str, Any]) -> str:
    """Return a file that a merge request changes in a line: how, its path, and the lines added and removed."""
    old, new = item.get("old_path"), item.get("new_path")
    body = str(item.get("diff") or "").splitlines()
    added = sum(1 for line in body if line.startswith("+"))
    removed = sum(1 for line in body if line.startswith("-"))
    counts = f" (+{added} -{removed})" if body else ""
    if item.get("new_file"):
        return f"added    {new}{counts}"
    if item.get("deleted_file"):
        return f"deleted  {old}{counts}"
    if item.get("renamed_file"):
        return f"renamed  {old} -> {new}{counts}"
    return f"modified {new}{counts}"


def comment_line(place: int, note: dict[str, Any]) -> str:
    """Return comment number `place` of a discussion: who wrote it, when, where in the changes if it is on a line,
    and what it says, COMMENT_CHARS at most.
    """
    author = note.get("author") or {}
    when = str(note.get("created_at") or "")[:16].replace("T", " ")
    position = note.get("position") or {}
    line = position.get("new_line") or position.get("old_line")
    path = position.get("new_path") or position.get("old_path")
    where = f", on {path}" + (f" line {line}" if line else "") if path else ""
    body = str(note.get("body") or "").strip()
    cut = " [...]" if len(body) > COMMENT_CHARS else ""
    return f"[{place}] {author.get('name') or '?'} ({author.get('username') or '?'}), {when}{where}:\n{body[:COMMENT_CHARS]}{cut}"


def unified(item: dict[str, Any]) -> str:
    """Return the change of one file, as GitLab gives it, as a unified diff with its header."""
    old, new = item.get("old_path"), item.get("new_path")
    before = "/dev/null" if item.get("new_file") else f"a/{old}"
    after = "/dev/null" if item.get("deleted_file") else f"b/{new}"
    body = str(item.get("diff") or "") or "(no diff: a binary file, or one too large for GitLab to show)\n"
    return f"diff --git a/{old} b/{new}\n--- {before}\n+++ {after}\n{body}" + ("" if body.endswith("\n") else "\n")
