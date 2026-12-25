"""The service account of F9 AI on CERN's GitLab, which posts the reviews of merge requests as comments.

A master adds its access token, of the scope api, on the Master page or with `f9-ai master service-account add`. The
daemon keeps it in a file of its own folder that nobody else reads, never on the board, whose backups leave the
machine, and sends it to GitLab alone, following no redirect. No agent and no user sees it: what it writes is the
comments of reviews, and nothing else here writes to GitLab.
"""

import json
import os
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from f9_ai.gitlab import GitLabConfig, GitLabError, GitLabTools, get

FILE = "gitlab-service.json"  # in the daemon's folder: the token, whose it is and who added it
SCOPE = "api"  # which a comment needs
NOTE_CHARS = 900_000  # of a comment: GitLab takes a million


def request_path(project: str, number: int) -> str:
    """Return where GitLab's API has merge request `number` of `project`."""
    return f"/projects/{quote(project, safe='')}/merge_requests/{number}"


class ServiceAccount:
    """The account whose token is in file `path`, if a master added one."""

    def __init__(self, settings: GitLabConfig, path: Path) -> None:
        self.settings = settings
        self.path = path

    def _kept(self) -> dict[str, Any]:
        """Return what the file holds, nothing without one."""
        return dict(json.loads(self.path.read_text())) if self.path.is_file() else {}

    def state(self) -> dict[str, Any] | None:
        """Return the account as the website shows it, without its token; None when no master added one."""
        kept = self._kept()
        kept.pop("token", None)
        return kept or None

    def reader(self) -> GitLabTools | None:
        """Return the tools that read GitLab as the account sees it, None without one."""
        token = self._kept().get("token")
        return GitLabTools(self.settings, str(token)) if token else None

    def add(self, token: str, master: str) -> dict[str, Any]:
        """Keep `token`, which `master` gives, once GitLab took it and it may comment; return the account."""
        token = token.strip()
        if not token:
            raise GitLabError("Give the access token of the service account.")
        found, _ = get(self.settings, token, "/personal_access_tokens/self")
        scopes = sorted(str(scope) for scope in found.get("scopes") or [])
        if SCOPE not in scopes:
            raise GitLabError(f"The token's scopes are {', '.join(scopes) or 'none'}: a comment needs {SCOPE}.")
        user, _ = get(self.settings, token, "/user")
        kept = {
            "token": token, "username": str(user.get("username") or ""), "name": str(user.get("name") or ""),
            "expires": str(found.get("expires_at") or ""), "added_by": master, "added": time.time(),
        }  # fmt: skip
        part = self.path.with_suffix(".part")
        part.unlink(missing_ok=True)
        with os.fdopen(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as file:
            file.write(json.dumps(kept))
        part.replace(self.path)
        return self.state() or {}

    def remove(self) -> None:
        """Forget the account: reviews stay on the website."""
        self.path.unlink(missing_ok=True)

    def _token(self) -> str:
        """Return its token, a GitLabError without one."""
        token = str(self._kept().get("token") or "")
        if not token:
            raise GitLabError("F9 AI has no service account on GitLab: a master adds one on the Master page.")
        return token

    def version(self, project: str, number: int, head: str) -> dict[str, Any] | None:
        """Return the diff of merge request `number` of `project` with `head` as its last commit, as GitLab keeps it:
        its three commits and its files. None when GitLab has none, such as after its branch was written anew.
        """
        token, where = self._token(), f"{request_path(project, number)}/versions"
        versions, _ = get(self.settings, token, where, {"per_page": 100})
        for version in versions:
            if version["head_commit_sha"] == head:
                return dict(get(self.settings, token, f"{where}/{version['id']}")[0])
        return None

    def comment(self, project: str, number: int, body: str) -> int:
        """Post `body` as a comment of merge request `number` of `project`, and return the comment's id."""
        return int(self._post(project, number, "notes", {"body": body[:NOTE_CHARS]}).json()["id"])

    def thread(self, project: str, number: int, body: str, position: dict[str, Any]) -> int:
        """Post `body` on the line at `position` of the diff of merge request `number` of `project`, and return the
        comment's id: 0 when GitLab takes no comment there.
        """
        data = {"body": body[:NOTE_CHARS], "position": {"position_type": "text", **position}}
        answer = self._post(project, number, "discussions", data, (201, 400))
        return int(answer.json()["notes"][0]["id"]) if answer.status_code == 201 else 0

    def _post(
        self, project: str, number: int, what: str, data: dict[str, Any], fine: tuple[int, ...] = (201,)
    ) -> httpx.Response:
        """Post `data` to `what` of merge request `number` of `project`, and return GitLab's answer, one of `fine`."""
        token = self._token()
        try:
            with httpx.Client(timeout=self.settings.timeout, follow_redirects=False) as client:
                answer = client.post(
                    f"{self.settings.url}/api/v4{request_path(project, number)}/{what}", json=data,
                    headers={"PRIVATE-TOKEN": token},
                )  # fmt: skip
        except httpx.HTTPError as e:
            raise GitLabError(f"GitLab did not take the comment: {type(e).__name__}.") from None
        if answer.status_code in (401, 403, 404):
            raise GitLabError(
                f"The service account may not comment on !{number} of {project} (HTTP {answer.status_code}): add it "
                "to the project as a Reporter or more, or give F9 AI a new token when this one expired."
            )
        if answer.status_code not in fine:
            raise GitLabError(f"GitLab answered HTTP {answer.status_code} to the comment on !{number} of {project}.")
        return answer
