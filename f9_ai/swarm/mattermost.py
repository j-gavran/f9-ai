"""F9 AI on Mattermost: the final report of a subforum, posted to the channel its owner gave, by F9 AI's account on
the server, whose personal access token the daemon keeps in a file of its own. Any user's subforum posts to any
channel that account is in.
"""

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from f9_ai.swarm.board import Board, BoardError

SECONDS = 30.0  # for the server to answer
POST_CHARS = 16000  # of one post at most, as the server takes 16383 by default: a longer report goes as several
STAMP = "%Y-%m-%d %H:%M"
CHANNEL = re.compile(r"/([A-Za-z0-9_.-]+)/channels/([A-Za-z0-9_.-]+)/?")  # the path of a channel's link: team, name


def report_text(board: Board, forum: str) -> str:
    """Return the post of the final report of subforum `forum`, in Markdown, as `board`, its part of the board, keeps
    it: the report its Admin signed off, else the conclusions it accepted.
    """
    goal = board.get_post(int(board.get("goal_post") or 0))
    title = goal["title"] if goal is not None else forum
    started = time.localtime(float(board.get("created") or 0))
    closed = time.localtime(float(board.get("closed") or 0) or time.time())
    spend = board.spend()
    lines = [
        f"**{title}**",
        f"Swarm {forum}, from {time.strftime(STAMP, started)} to {time.strftime(STAMP, closed)}: "
        f"${spend['usd']:.2f} and {spend['gpu_hours']:.2f} GPU-hours.",
        "",
    ]
    signed = board.get_post(int(board.get("report_post") or 0))
    if signed is not None:
        lines.append(str(signed["body"]).strip())
    else:
        accepted = []
        for post in reversed(board.latest_posts("conclusion", limit=500)):
            if post["verdict"] == "accepted":
                accepted.append(f"- #{post['id']} {post['title']} ({post['author']})")
        lines.append("No final report was signed off." + (" The conclusions it accepted:" if accepted else ""))
        if accepted:
            lines += ["", *accepted]
    lines += ["", f"Its board is on F9 AI's website, under Swarms: {forum}."]
    return "\n".join(lines)


def parts(text: str) -> list[str]:
    """Return `text` in parts of POST_CHARS characters at most, cut between lines where a line is not longer."""
    found: list[str] = []
    part = ""
    for line in text.splitlines(keepends=True):
        if part and len(part) + len(line) > POST_CHARS:
            found.append(part)
            part = ""
        part += line
        while len(part) > POST_CHARS:
            found.append(part[:POST_CHARS])
            part = part[POST_CHARS:]
    if part.strip():
        found.append(part)
    return [part.strip() for part in found if part.strip()]


class Mattermost:
    """F9 AI's account on a Mattermost server, which posts final reports to the channels it is in."""

    def __init__(self, url: str, token_file: Path) -> None:
        self.url = url.rstrip("/")
        self.token_file = token_file
        self._name = ""  # the account's user name, once the server told it

    def ready(self) -> bool:
        """Return whether F9 AI has an account on the server: the server, and the file of its token."""
        return bool(self.url) and self.token_file.is_file()

    def _call(self, method: str, path: str, data: dict[str, Any] | None = None) -> Any:
        """Return the answer of the server's API to `method` `path` with `data`, as F9 AI's account; raise OSError."""
        token = self.token_file.read_text().strip()
        request = urllib.request.Request(  # noqa: S310  swarm.mattermost_url, which must be https
            self.url + path,
            data=json.dumps(data).encode() if data is not None else None,
            method=method,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=SECONDS) as answer:  # noqa: S310  the same
            return json.loads(answer.read() or b"null")

    def name(self) -> str:
        """Return the user name of F9 AI's account, "" when the server does not tell it."""
        if not self._name and self.ready():
            try:
                self._name = str(self._call("GET", "/api/v4/users/me")["username"])
            except (OSError, ValueError, KeyError, TypeError):
                return ""  # it only names the account in what the website says
        return self._name

    def team_and_name(self, link: str) -> tuple[str, str]:
        """Return the team and the name of the channel of `link`, a channel's link on the server."""
        path = link[len(self.url) :] if self.url and link.startswith(self.url + "/") else ""
        found = CHANNEL.fullmatch(path)
        if found is None:
            raise BoardError(
                f"A channel's link is such as {self.url or 'https://server'}/team/channels/name, not {link}."
            )
        return found.group(1), found.group(2)

    def channel(self, link: str) -> str:
        """Return the id of the channel of `link`, which F9 AI's account must be in to post there."""
        if not self.ready():
            raise BoardError("F9 AI has no Mattermost account yet: a master gives it one.")
        team, name = self.team_and_name(link)
        try:
            found = self._call(
                "GET", f"/api/v4/teams/name/{urllib.parse.quote(team)}/channels/name/{urllib.parse.quote(name)}"
            )
            self._call("GET", f"/api/v4/channels/{urllib.parse.quote(str(found['id']))}/members/me")
        except urllib.error.HTTPError as e:
            if e.code == 401:
                raise BoardError("Mattermost refused F9 AI's token: a master gives it a new one.") from e
            if e.code in (403, 404):
                account = self.name()
                raise BoardError(
                    f"F9 AI is not in the channel {link}: add {f'@{account}' if account else 'its account'} to it first."
                ) from e
            raise
        return str(found["id"])

    def check(self, link: str) -> str:
        """Return `link`, the link of a channel that F9 AI's account is in, checked on the server; "" for none."""
        link = link.strip()
        if not link:
            return ""
        try:
            self.channel(link)
        except OSError as e:
            raise BoardError(f"Mattermost did not answer, so the channel is not checked: {e}") from e
        return link

    def post(self, link: str, report: str) -> int:
        """Post `report` to the channel of `link`, in parts of POST_CHARS at most, and return how many posts it took.
        Raise BoardError when the channel takes none, OSError when the server fails.
        """
        channel = self.channel(link)
        found = parts(report)
        for part in found:
            self._call("POST", "/api/v4/posts", {"channel_id": channel, "message": part})
        return len(found)
