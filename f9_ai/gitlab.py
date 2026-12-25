"""CERN's GitLab as its users see it, read only: the merge requests, issues, pipelines with their job logs, files,
commits and search of the projects they may see, with a personal access token of theirs.

Each user who adds GitLab at `f9-ai login` keeps a personal access token of theirs in their private folder, of the
scope read_api: login refuses a token that may do more than read. Their processes send it to GitLab alone, in GET
requests alone, following no redirect, and it serves their work alone: their own sessions, and the agents of their
subforums and their subagents, wherever these run, whose calls go through the daemon to that user's runner, which
makes them with the token. No tool here posts, comments, approves or opens anything. The daemon reads the merge
requests of the code base's repositories the same way, for their reviews: see `f9_ai.review`.

Every agent of a user with a token carries the tools with each request, so their descriptions are a line each, and
their answers are lean: a log without its colours and GitLab's markers, its end first, a pipeline's jobs that did not
succeed listed and the others counted.
"""

import json
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

PER_PAGE = 20  # items a list gives at once
LISTED = 30  # comments a merge request or an issue shows at once
JOBS_LISTED = 30  # jobs a pipeline lists one by one: all when it has no more, else those that did not succeed
READ_CHARS = 20_000  # of a description, a diff, a file or a log, given at once
COMMENT_CHARS = 3000  # of a comment
SNIPPET_CHARS = 300  # of a line of code that a search found
PAGES = 20  # of 100 items each, the most of a merge request's files and comments, or of a pipeline's jobs, read
STATES = {"merge_requests": ("opened", "merged", "closed", "all"), "issues": ("opened", "closed", "all")}
SCOPES = {"code": "blobs", "issues": "issues", "merge_requests": "merge_requests", "commits": "commits", "projects": "projects"}  # fmt: skip
NOUNS = {"merge_requests": ("merge request", "!"), "issues": ("issue", "#"), "pipelines": ("pipeline", ""), "jobs": ("job", "")}  # fmt: skip
PROJECT = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+")  # a project's path, such as atlas/athena
ADDRESS = re.compile(r"/(?P<project>[^?#]+?)/-/(?P<kind>[a-z_]+)/(?P<rest>[^?#]*)")  # such as .../-/jobs/12
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")  # the colours of a log
SECTION = re.compile(r"section_(?:start|end):\d+:[^\r\n]*\r")  # GitLab's markers of the sections of a log
# The time and the stream that a runner stamps a line of a log with, such as 2026-11-27T15:58:24.880875Z 00O.
STAMP = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z [0-9a-f]{2}[OE]\+? ?", re.MULTILINE)
GUIDE = (
    "CERN's GitLab, as your user sees it, read only: merge requests (gitlab_merge_requests, gitlab_merge_request, "
    "gitlab_merge_request_diff), issues (gitlab_issue), pipelines and their job logs (gitlab_pipeline, gitlab_job_log), "
    "files (gitlab_file), commits (gitlab_commits) and search (gitlab_search). A project is its path, such as "
    "atlas/athena, or its address. None of them changes GitLab."
)
# For the daemon alone, which no agent is offered: a page of the merge requests of a project, and what a review of one
# starts from, both as JSON.
REQUESTS_PAGE = "merge_requests_page"
REQUEST_DETAILS = "merge_request_details"
DESCRIPTION_CHARS = 8000  # of a description that a review starts from
PROJECT_ARG = {"type": "string"}  # its path or address, as GUIDE says once
MR_ARG = {"type": "string", "description": "Address, or number with project"}
ID_ARG = {"type": "string", "description": "Address, or id with project"}
REF_ARG = {"type": "string", "description": "Branch, tag or commit"}
PAGE_ARG = {"type": "integer"}
OFFSET_ARG = {"type": "integer"}
WORDS_ARG = {"type": "string"}


def spec(text: str, required: list[str], **arguments: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Return a tool's description `text` and the JSON schema of its `arguments`, of which `required`."""
    return text, {"type": "object", "properties": arguments, "required": required}


SPECS: dict[str, tuple[str, dict[str, Any]]] = {
    "gitlab_merge_requests": spec(
        "List the merge requests of a project, or of all you can see, the last updated first.", [],
        project=PROJECT_ARG, state={"type": "string", "enum": list(STATES["merge_requests"])}, search=WORDS_ARG,
        author={"type": "string", "description": "Its author's username"}, page=PAGE_ARG,
    ),
    "gitlab_merge_request": spec(
        "Read a merge request: its state, branches, pipeline, description, changed files and comments.",
        ["merge_request"], merge_request=MR_ARG, project=PROJECT_ARG, page=PAGE_ARG,
    ),
    "gitlab_merge_request_diff": spec(
        "Read the diff of a merge request, of every file or of one.", ["merge_request"], merge_request=MR_ARG,
        project=PROJECT_ARG, file={"type": "string"}, offset=OFFSET_ARG,
    ),
    "gitlab_pipeline": spec(
        "Read a CI pipeline and its jobs: a merge request's, a branch's or tag's latest (ref), or one by id.", [],
        project=PROJECT_ARG, merge_request=MR_ARG, ref=REF_ARG, pipeline=ID_ARG,
    ),
    "gitlab_job_log": spec(
        "Read a CI job's log: its end, where a failure shows, or from offset on.", ["job"], job=ID_ARG,
        project=PROJECT_ARG, offset=OFFSET_ARG,
    ),
    "gitlab_issue": spec(
        "Read an issue with its comments; without one, list the issues of a project, or of all you can see.", [],
        issue=MR_ARG, project=PROJECT_ARG, state={"type": "string", "enum": list(STATES["issues"])},
        search=WORDS_ARG, page=PAGE_ARG,
    ),
    "gitlab_search": spec(
        "Search a project's code, issues, merge requests or commits; without project, the projects, issues or "
        "merge requests of all you can see.", ["query"], query={"type": "string"}, project=PROJECT_ARG,
        scope={"type": "string", "enum": list(SCOPES)}, page=PAGE_ARG,
    ),
    "gitlab_file": spec(
        "Read a file, or list a folder, of a project at a branch, tag or commit (its default branch by default).",
        ["project"], project={"type": "string", "description": "Path or address, also of a file or folder"},
        path={"type": "string"}, ref=REF_ARG, offset=OFFSET_ARG,
    ),
    "gitlab_commits": spec(
        "List the commits of a branch or tag, of a file, or of a merge request, the newest first.", [],
        project=PROJECT_ARG, ref=REF_ARG, path={"type": "string"}, merge_request=MR_ARG, page=PAGE_ARG,
    ),
}  # fmt: skip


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


def get(
    settings: GitLabConfig, token: str, path: str, params: dict[str, Any] | None = None, raw: bool = False
) -> tuple[Any, Any]:
    """Return what GitLab's API answers to a GET of `path` with `params`, as the user of `token` sees it: its JSON, or
    its text when `raw`, and its headers. A GET alone, which changes nothing on GitLab; the token goes to GitLab alone,
    as no redirect is followed.
    """
    try:
        with httpx.Client(timeout=settings.timeout, follow_redirects=False) as client:
            answer = client.get(
                f"{settings.url}/api/v4{path}",
                params=params or {},
                headers={"PRIVATE-TOKEN": token, "Accept": "*/*" if raw else "application/json"},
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
    if raw:
        return answer.text, answer.headers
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


def epoch(text: Any) -> float:
    """Return the time `text`, as GitLab writes it, such as 2026-11-27T09:30:00.000Z, in seconds; 0 for none."""
    return datetime.fromisoformat(str(text)).timestamp() if text else 0.0


def request_row(item: dict[str, Any]) -> dict[str, Any]:
    """Return merge request `item` of GitLab's API as the website lists it."""
    author = item.get("author") or {}
    return {
        "iid": int(item["iid"]), "title": str(item.get("title") or ""), "state": str(item.get("state") or ""),
        "draft": bool(item.get("draft")), "author": str(author.get("username") or ""),
        "author_name": str(author.get("name") or ""), "source": str(item.get("source_branch") or ""),
        "target": str(item.get("target_branch") or ""), "created": epoch(item.get("created_at")),
        "updated": epoch(item.get("updated_at")), "url": str(item.get("web_url") or ""),
    }  # fmt: skip


class GitLabTools:
    """The GitLab tools, with the token of a user: what they may see of it, nothing they could change."""

    specs = SPECS

    def __init__(self, settings: GitLabConfig, token: str) -> None:
        self.settings = settings
        self.token = token

    def call(self, name: str, arguments: dict[str, Any]) -> str:
        """Run tool `name` with `arguments`; a GitLabError says what GitLab did not give."""
        project, page = text_of(arguments, "project"), int(arguments.get("page") or 1)
        if name == "gitlab_merge_requests":
            state, words, author = (text_of(arguments, key) for key in ("state", "search", "author"))
            return self.listing("merge_requests", project, state or "opened", words, author, page)
        if name in ("gitlab_merge_request", "gitlab_merge_request_diff"):
            repo, number = self.numbered(text_of(arguments, "merge_request"), project, "merge_requests")
            if name == "gitlab_merge_request":
                return self.merge_request(repo, number, page)
            return self.diff(repo, number, text_of(arguments, "file"), int(arguments.get("offset") or 0))
        if name == "gitlab_pipeline":
            which = (text_of(arguments, key) for key in ("merge_request", "ref", "pipeline"))
            return self.pipeline(project, *which)
        if name == "gitlab_job_log":
            repo, number = self.numbered(text_of(arguments, "job"), project, "jobs")
            offset = arguments.get("offset")
            return self.job_log(repo, number, None if offset is None else int(offset))
        if name == "gitlab_issue":
            if text_of(arguments, "issue"):
                repo, number = self.numbered(text_of(arguments, "issue"), project, "issues")
                return self.issue(repo, number, page)
            state, words = text_of(arguments, "state"), text_of(arguments, "search")
            return self.listing("issues", project, state or "opened", words, "", page)
        if name == "gitlab_search":
            return self.search(text_of(arguments, "query"), project, text_of(arguments, "scope"), page)
        if name == "gitlab_file":
            path, ref = text_of(arguments, "path"), text_of(arguments, "ref")
            return self.file(project, path, ref, int(arguments.get("offset") or 0))
        if name == REQUESTS_PAGE:
            since, state = text_of(arguments, "created_after"), text_of(arguments, "state")
            updated = text_of(arguments, "updated_after")
            return json.dumps(self.requests_page(project, page, updated, since, state or "all"))
        if name == REQUEST_DETAILS:
            return json.dumps(self.request_details(project, int(text_of(arguments, "merge_request"))))
        if name == "gitlab_commits":
            ref, path, request = (text_of(arguments, key) for key in ("ref", "path", "merge_request"))
            return self.commits(project, ref, path, request, page)
        raise GitLabError(f"No GitLab tool {name}.")

    def get(self, path: str, params: dict[str, Any] | None = None, raw: bool = False) -> tuple[Any, Any]:
        """Return what GitLab answers to a GET of `path`, as the user of the token sees it: see `get`."""
        return get(self.settings, self.token, path, params, raw)

    def project_of(self, project: str) -> str:
        """Return the path of `project`, given by its path or by an address of it, such as atlas/athena."""
        path = urlsplit(project).path.split("/-/")[0] if self.settings.owns(project) else project
        path = path.strip().strip("/").removesuffix(".git")
        if not PROJECT.fullmatch(path):
            raise GitLabError(
                f"{project or 'Nothing'} names no project of GitLab: give its path, such as atlas/athena, or its "
                "address."
            )
        return path

    def numbered(self, text: str, project: str, kind: str) -> tuple[str, int]:
        """Return the project's path and the number of `text`, an address of GitLab of `kind`, such as
        merge_requests, or a number in `project`.
        """
        noun, mark = NOUNS[kind]
        if self.settings.owns(text):
            found = ADDRESS.search(urlsplit(text).path)
            if found is None or found["kind"] != kind or not found["rest"].split("/")[0].isdigit():
                raise GitLabError(f"{text} is the address of no {noun}.")
            return self.project_of(found["project"]), int(found["rest"].split("/")[0])
        number = text.removeprefix(mark) if mark else text
        if not number.isdigit():
            raise GitLabError(f"{text or 'Nothing'} names no {noun}: give its address, or its number.")
        if not project:
            raise GitLabError(f"Give the project of {noun} {mark}{number} too, or its address.")
        return self.project_of(project), int(number)

    def every(self, path: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """Return every item of the list at `path`, 100 a page, PAGES pages at most."""
        items: list[dict[str, Any]] = []
        for page in range(1, PAGES + 1):
            found, headers = self.get(path, {**(params or {}), "per_page": 100, "page": page})
            items += [item for item in found if isinstance(item, dict)] if isinstance(found, list) else []
            if not headers.get("x-next-page"):
                break
        return items

    def listing(self, kind: str, project: str, state: str, search: str, author: str, page: int) -> str:
        """Return the merge requests or the issues, by `kind`, of `project`, or of every project its user may see
        without it, in `state`, with the words `search`, of `author`, the last updated first: page `page` of them.
        """
        if state not in STATES[kind]:
            raise GitLabError(f"Give the state as {', '.join(STATES[kind])}, not {state}.")
        page = max(1, page)
        params: dict[str, Any] = {"order_by": "updated_at", "sort": "desc", "per_page": PER_PAGE, "page": page}
        if state != "all":
            params["state"] = state
        if search:
            params["search"] = search
        if author:
            params["author_username"] = author.removeprefix("@")
        if project:
            of = self.project_of(project)
            found, headers = self.get(f"/projects/{quote(of, safe='')}/{kind}", params)
        else:
            of = "the projects you can see"
            found, headers = self.get(f"/{kind}", {**params, "scope": "all"})
        items = [item for item in found if isinstance(item, dict)] if isinstance(found, list) else []
        noun, which = NOUNS[kind][0], "" if state == "all" else f"{state} "
        if not items:
            return f"GitLab has no {which}{noun} of {of}" + (" on that page." if page > 1 else " that matches.")
        pages = f" of {headers['x-total-pages']}" if headers.get("x-total-pages") else ""
        lines = [f"The {which}{noun}s of {of}, the last updated first, page {page}{pages}:"]
        lines += [item_line(item, not project) for item in items]
        if headers.get("x-next-page"):
            lines.append(f"[page {page + 1} has the next]")
        return "\n".join(lines)

    def requests_page(
        self, project: str, page: int, updated_after: str = "", created_after: str = "", state: str = "all"
    ) -> dict[str, Any]:
        """Return page `page` of the merge requests of `project` in `state`, 100 a page, the oldest change first, so
        that one changed meanwhile moves to a later page; and the number of the next page, None after the last.
        """
        params: dict[str, Any] = {"order_by": "updated_at", "sort": "asc", "per_page": 100, "page": max(1, page)}
        if state != "all":
            params["state"] = state
        if updated_after:
            params["updated_after"] = updated_after
        if created_after:
            params["created_after"] = created_after
        found, headers = self.get(f"/projects/{quote(self.project_of(project), safe='')}/merge_requests", params)
        items = [request_row(item) for item in found if isinstance(item, dict)] if isinstance(found, list) else []
        return {"items": items, "next": int(headers["x-next-page"]) if headers.get("x-next-page") else None}

    def request_details(self, project: str, number: int) -> dict[str, Any]:
        """Return what a review of merge request `number` of `project` starts from: the request, its description, and
        the commits of its two sides, empty while GitLab still prepares its diff. Its agents read the rest, such as
        its comments, with the tools above.
        """
        found, _ = self.get(f"/projects/{quote(self.project_of(project), safe='')}/merge_requests/{number}")
        refs = found.get("diff_refs") or {}
        return {
            **request_row(found), "description": str(found.get("description") or "")[:DESCRIPTION_CHARS],
            "base": str(refs.get("base_sha") or ""), "head": str(refs.get("head_sha") or ""),
        }  # fmt: skip

    def discussion(self, base: str, page: int) -> list[str]:
        """Return the lines of the discussion of the merge request or the issue at `base`: page `page` of its
        comments, LISTED each, without GitLab's own notes, such as "added 1 commit".
        """
        notes = [note for note in self.every(f"{base}/notes", {"sort": "asc"}) if not note.get("system")]
        if not notes:
            return ["", "Its discussion: no comment."]
        page = max(1, page)
        start = (page - 1) * LISTED
        of = f", page {page} of {-(-len(notes) // LISTED)}" if len(notes) > LISTED else ""
        lines = ["", f"Its discussion, {len(notes)} comment(s){of}:"]
        lines += [comment_line(place, note) for place, note in enumerate(notes[start : start + LISTED], start + 1)]
        if start + LISTED < len(notes):
            lines.append(f"[page {page + 1} has the next comments]")
        return lines

    def merge_request(self, project: str, number: int, page: int = 1) -> str:
        """Return merge request `number` of `project`: what it is, its description, the files it changes, and page
        `page` of its discussion.
        """
        base = f"/projects/{quote(project, safe='')}/merge_requests/{number}"
        found, _ = self.get(base)
        if not isinstance(found, dict):
            raise GitLabError(f"GitLab's answer about !{number} of {project} is no object.")
        lines = [f"!{number} of {project}: {found.get('title')}", *facts(found), *described(found)]
        files = self.every(f"{base}/diffs")
        lines += ["", f"The files it changes, {len(files)}:", *(f"  {file_line(item)}" for item in files)]
        return "\n".join([*lines, *self.discussion(base, page)])

    def diff(self, project: str, number: int, file: str = "", offset: int = 0) -> str:
        """Return the changes of merge request `number` of `project` as a unified diff, of file `file` alone if given,
        READ_CHARS of it from character `offset` on.
        """
        files = self.every(f"/projects/{quote(project, safe='')}/merge_requests/{number}/diffs")
        if file:
            files = [item for item in files if file in (item.get("new_path"), item.get("old_path"))]
            if not files:
                raise GitLabError(
                    f"!{number} of {project} changes no file {file}: gitlab_merge_request lists the files it changes."
                )
        text = "".join(unified(item) for item in files)
        if not text:
            return f"!{number} of {project} changes no file."
        return paged(f"The changes of !{number} of {project}" + (f", in {file}" if file else ""), text, offset)

    def pipeline(self, project: str, merge_request: str = "", ref: str = "", pipeline: str = "") -> str:
        """Return a pipeline and its jobs: pipeline `pipeline`, or the head pipeline of `merge_request`, or the latest
        of `ref` in `project`, or of the project.
        """
        if pipeline:
            repo, number = self.numbered(pipeline, project, "pipelines")
        elif merge_request:
            repo, request = self.numbered(merge_request, project, "merge_requests")
            found, _ = self.get(f"/projects/{quote(repo, safe='')}/merge_requests/{request}")
            head = (found.get("head_pipeline") or found.get("pipeline") or {}) if isinstance(found, dict) else {}
            if not head.get("id"):
                return f"!{request} of {repo} has no pipeline."
            number = int(head["id"])
        else:
            repo = self.project_of(project)
            found, _ = self.get(
                f"/projects/{quote(repo, safe='')}/pipelines", {"per_page": 1, **({"ref": ref} if ref else {})}
            )
            if not isinstance(found, list) or not found or not isinstance(found[0], dict):
                return f"{repo} has no pipeline" + (f" of {ref}" if ref else "") + "."
            number = int(found[0]["id"])
        base = f"/projects/{quote(repo, safe='')}/pipelines/{number}"
        details, _ = self.get(base)
        details = details if isinstance(details, dict) else {}
        jobs = self.every(f"{base}/jobs")
        lines = [
            f"Pipeline {number} of {repo}: {details.get('status')}, of {details.get('ref')} at "
            f"{str(details.get('sha') or '')[:8]}, {day(details.get('created_at'))}, {details.get('web_url')}"
        ]
        counts = ", ".join(
            f"{count} {status}" for status, count in Counter(str(job.get("status")) for job in jobs).items()
        )
        lines.append(f"Its jobs, {len(jobs)}: {counts or 'none'}")
        shown = jobs if len(jobs) <= JOBS_LISTED else [job for job in jobs if job.get("status") != "success"]
        lines += [job_line(job) for job in shown[:JOBS_LISTED]]
        if len(jobs) > len(shown[:JOBS_LISTED]):
            lines.append(f"[{len(jobs) - len(shown[:JOBS_LISTED])} more jobs, counted above]")
        if jobs:
            lines.append("[gitlab_job_log reads a job's log by its id]")
        return "\n".join(lines)

    def job_log(self, project: str, number: int, offset: int | None = None) -> str:
        """Return the log of job `number` of `project` as plain text, READ_CHARS of it: its end, where a failure
        shows, or from character `offset` on.
        """
        base = f"/projects/{quote(project, safe='')}/jobs/{number}"
        found, _ = self.get(base)
        found = found if isinstance(found, dict) else {}
        log, _ = self.get(f"{base}/trace", raw=True)
        log = clean_log(str(log))
        why = f", {found['failure_reason']}" if found.get("failure_reason") else ""
        lines = [
            f"Job {number} of {project}, {found.get('stage')}/{found.get('name')}: {found.get('status')}{why}, "
            f"{found.get('web_url')}"
        ]
        start = max(0, len(log) - READ_CHARS) if offset is None else max(0, offset)
        piece = log[start : start + READ_CHARS]
        if start > 0:
            lines.append(f"[{start} characters before: pass offset {max(0, start - READ_CHARS)}]")
        lines.append(piece or "(an empty log)")
        rest = len(log) - start - len(piece)
        if rest > 0:
            lines.append(f"[{rest} more characters: pass offset {start + len(piece)}]")
        return "\n".join(lines)

    def issue(self, project: str, number: int, page: int = 1) -> str:
        """Return issue `number` of `project`: what it is, its description, and page `page` of its discussion."""
        base = f"/projects/{quote(project, safe='')}/issues/{number}"
        found, _ = self.get(base)
        if not isinstance(found, dict):
            raise GitLabError(f"GitLab's answer about #{number} of {project} is no object.")
        author = found.get("author") or {}
        days = f"opened {day(found.get('created_at'))}, updated {day(found.get('updated_at'))}"
        if found.get("closed_at"):
            days += f", closed {day(found['closed_at'])}"
        lines = [
            f"#{number} of {project}: {found.get('title')}",
            f"State: {found.get('state')}; by {author.get('name') or '?'} ({author.get('username') or '?'}); {days}",
        ]
        labels = ", ".join(str(label) for label in found.get("labels") or [])
        assignees = ", ".join(str(person.get("username")) for person in found.get("assignees") or [])
        if labels or assignees:
            lines.append(f"Labels: {labels or 'none'}" + (f"; assigned to {assignees}" if assignees else ""))
        lines.append(f"Address: {found.get('web_url')}")
        return "\n".join([*lines, *described(found), *self.discussion(base, page)])

    def search(self, query: str, project: str = "", scope: str = "", page: int = 1) -> str:
        """Return what GitLab finds for `query` in `scope`: in `project`, or without it in every project its user may
        see, page `page` of it.
        """
        if not query:
            raise GitLabError("Give the words to search for.")
        scope = scope or ("code" if project else "projects")
        if scope not in SCOPES:
            raise GitLabError(f"Search {', '.join(SCOPES)}, not {scope}.")
        page = max(1, page)
        params = {"scope": SCOPES[scope], "search": query, "per_page": PER_PAGE, "page": page}
        what = scope.replace("_", " ")
        if project:
            if scope == "projects":
                raise GitLabError("Search the projects without project.")
            of = self.project_of(project)
            found, headers = self.get(f"/projects/{quote(of, safe='')}/search", params)
        else:
            if scope in ("code", "commits"):
                raise GitLabError(f"Search {what} in a project: give project.")
            of = "the projects you can see"
            found, headers = self.get("/search", params)
        hits = [hit for hit in found if isinstance(hit, dict)] if isinstance(found, list) else []
        about = "projects you can see" if scope == "projects" else f"{what} of {of}"
        if not hits:
            return f"GitLab finds no {about} for {query!r}" + (" on that page." if page > 1 else ".")
        lines = [f"The {about} that match {query!r}, page {page}:"]
        lines += [hit_line(scope, hit, not project) for hit in hits]
        if headers.get("x-next-page"):
            lines.append(f"[page {page + 1} has the next]")
        return "\n".join(lines)

    def file(self, project: str, path: str = "", ref: str = "", offset: int = 0) -> str:
        """Return file `path` of `project` at `ref`, READ_CHARS of it from character `offset` on, or the list of a
        folder: at the project's default branch without `ref`. `project` may be the address of a file or a folder.
        """
        found = ADDRESS.search(urlsplit(project).path) if self.settings.owns(project) else None
        if found is not None and found["kind"] in ("blob", "tree"):  # such as .../-/blob/main/src/fit.py
            at, _, rest = found["rest"].partition("/")
            project, ref, path = found["project"], ref or at, path or rest
        repo = self.project_of(project)
        base = f"/projects/{quote(repo, safe='')}"
        if not ref:
            details, _ = self.get(base)
            ref = str((details.get("default_branch") if isinstance(details, dict) else None) or "HEAD")
        path = path.strip("/")
        if path:
            try:
                text, _ = self.get(f"{base}/repository/files/{quote(path, safe='')}/raw", {"ref": ref}, raw=True)
            except GitLabError:
                text = None  # a folder, or nothing there: its list says which
            if text is not None:
                if "\x00" in str(text):
                    return f"{path} of {repo} at {ref} is a binary file."
                return paged(f"{path} of {repo} at {ref}", str(text), offset)
        entries = self.every(f"{base}/repository/tree", {"path": path, "ref": ref})
        if not entries:
            raise GitLabError(f"{repo} has no file or folder {path or '/'} at {ref}.")
        names = [f"  {entry.get('name')}{'/' if entry.get('type') == 'tree' else ''}" for entry in entries]
        return "\n".join([f"The folder {path or '/'} of {repo} at {ref}:", *names])

    def commits(self, project: str, ref: str = "", path: str = "", merge_request: str = "", page: int = 1) -> str:
        """Return the commits of `merge_request`, or of `ref` and `path` in `project`, the newest first: page `page`."""
        page = max(1, page)
        params: dict[str, Any] = {"per_page": PER_PAGE, "page": page}
        if merge_request:
            repo, number = self.numbered(merge_request, project, "merge_requests")
            found, headers = self.get(f"/projects/{quote(repo, safe='')}/merge_requests/{number}/commits", params)
            of = f"!{number} of {repo}"
        else:
            repo = self.project_of(project)
            params.update({"ref_name": ref} if ref else {})
            params.update({"path": path} if path else {})
            found, headers = self.get(f"/projects/{quote(repo, safe='')}/repository/commits", params)
            of = repo + (f" at {ref}" if ref else "") + (f", of {path}" if path else "")
        commits = [commit for commit in found if isinstance(commit, dict)] if isinstance(found, list) else []
        if not commits:
            return f"GitLab has no commit of {of}" + (" on that page." if page > 1 else ".")
        lines = [f"The commits of {of}, the newest first, page {page}:", *(commit_line(commit) for commit in commits)]
        if headers.get("x-next-page"):
            lines.append(f"[page {page + 1} has the next]")
        return "\n".join(lines)


def text_of(arguments: dict[str, Any], key: str) -> str:
    """Return argument `key` of a tool's `arguments` as text, without the spaces around it."""
    return str(arguments.get(key) or "").strip()


def day(value: Any) -> str:
    """Return the day of a time GitLab gives, such as 2026-11-27T09:30:00Z."""
    return str(value or "")[:10]


def paged(title: str, text: str, offset: int) -> str:
    """Return `text` under `title`, READ_CHARS of it from character `offset` on, saying how to read on."""
    offset = max(0, offset)
    piece = text[offset : offset + READ_CHARS]
    rest = len(text) - offset - len(piece)
    more = f"\n[{rest} more characters: pass offset {offset + len(piece)}]" if rest > 0 else ""
    return f"{title}:\n{piece}{more}"


def item_line(item: dict[str, Any], full: bool) -> str:
    """Return a merge request or an issue of a list in a line: its number, with its project when `full`, its title
    and state, its author, a merge request's branches, the day of its last change, and its address.
    """
    request = "source_branch" in item
    references = item.get("references") if isinstance(item.get("references"), dict) else None
    number = str((references or {}).get("full" if full else "short") or f"{'!' if request else '#'}{item.get('iid')}")
    draft = " (draft)" if item.get("draft") else ""
    author = (item.get("author") or {}).get("username") or "?"
    branches = f", {item.get('source_branch')} -> {item.get('target_branch')}" if request else ""
    return (
        f"{number}{draft} [{item.get('state')}] {item.get('title')}: by {author}{branches}, "
        f"updated {day(item.get('updated_at'))}, {item.get('web_url')}"
    )


def facts(found: dict[str, Any]) -> list[str]:
    """Return the facts of a merge request, a line each: its state, author, branches, days, labels and pipeline."""
    state = f"{found.get('state')}{' (draft)' if found.get('draft') else ''}"
    if found.get("state") == "opened" and found.get("detailed_merge_status"):
        state += f", {str(found['detailed_merge_status']).replace('_', ' ')}"
    author = found.get("author") or {}
    days = f"opened {day(found.get('created_at'))}, updated {day(found.get('updated_at'))}"
    if found.get("merged_at"):
        merger = (found.get("merged_by") or found.get("merge_user") or {}).get("username")
        days += f", merged {day(found['merged_at'])}" + (f" by {merger}" if merger else "")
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


def described(found: dict[str, Any]) -> list[str]:
    """Return the lines of the description of a merge request or an issue, READ_CHARS of it at most."""
    text = str(found.get("description") or "").strip()
    lines = ["", "Description:", text[:READ_CHARS] or "(none)"]
    if len(text) > READ_CHARS:
        lines.append(f"[{len(text) - READ_CHARS} more characters of it cut]")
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
    who = f"{author.get('name') or '?'} ({author.get('username') or '?'})"
    return f"[{place}] {who}, {when}{where}:\n{body[:COMMENT_CHARS]}{cut}"


def unified(item: dict[str, Any]) -> str:
    """Return the change of one file, as GitLab gives it, as a unified diff with its header."""
    old, new = item.get("old_path"), item.get("new_path")
    before = "/dev/null" if item.get("new_file") else f"a/{old}"
    after = "/dev/null" if item.get("deleted_file") else f"b/{new}"
    body = str(item.get("diff") or "") or "(no diff: a binary file, or one too large for GitLab to show)\n"
    return f"diff --git a/{old} b/{new}\n--- {before}\n+++ {after}\n{body}" + ("" if body.endswith("\n") else "\n")


def job_line(job: dict[str, Any]) -> str:
    """Return a job of a pipeline in a line: its stage and name, its status and why it failed, and its id."""
    why = f", {job['failure_reason']}" if job.get("failure_reason") else ""
    return f"  {job.get('stage')}/{job.get('name')} [{job.get('status')}{why}] id {job.get('id')}"


def clean_log(text: str) -> str:
    """Return a job's log as plain text: without its colours, the time and stream a runner stamps each line with,
    GitLab's markers of its sections, and what a line wrote over with a carriage return, such as a progress bar's steps.
    """
    text = ANSI.sub("", SECTION.sub("", STAMP.sub("", text)))
    return "\n".join(line.rstrip("\r").rsplit("\r", 1)[-1] for line in text.split("\n"))


def hit_line(scope: str, hit: dict[str, Any], full: bool) -> str:
    """Return a hit of a search of `scope` in a line: where a line of code is, with its first lines; a merge
    request's or an issue's line; a commit's; or a project's path, its description and its address.
    """
    if scope == "code":
        lines = [line.strip() for line in str(hit.get("data") or "").splitlines() if line.strip()]
        return f"{hit.get('path')}:{hit.get('startline')}: {' | '.join(lines)[:SNIPPET_CHARS]}"
    if scope in ("issues", "merge_requests"):
        return item_line(hit, full)
    if scope == "commits":
        return commit_line(hit)
    description = str(hit.get("description") or "").strip()[:150]
    return f"{hit.get('path_with_namespace')}: {description} (active {day(hit.get('last_activity_at'))}), {hit.get('web_url')}"


def commit_line(commit: dict[str, Any]) -> str:
    """Return a commit in a line: its short id, its day, its author and its title."""
    when = day(commit.get("committed_date") or commit.get("created_at"))
    return f"{commit.get('short_id')} {when} {commit.get('author_name')}: {commit.get('title')}"
