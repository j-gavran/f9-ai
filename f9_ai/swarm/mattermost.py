"""F9 AI on Mattermost: the final report of a subforum, posted to the channel its owner gave through F9 AI's incoming
webhook, whose address the daemon keeps in a file of its own. A webhook belongs to one team: it posts to any public
channel of that team, and to the private ones its maker is in, for any user's subforum.
"""

import json
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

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
    """F9 AI's incoming webhook on a Mattermost server, which posts final reports to the channels of its team."""

    def __init__(self, url: str, team: str, webhook_file: Path) -> None:
        self.url = url.rstrip("/")
        self.team = team
        self.webhook_file = webhook_file

    def ready(self) -> bool:
        """Return whether F9 AI posts to Mattermost: a server, the webhook's team and the file of its address."""
        return bool(self.url and self.team) and self.webhook_file.is_file()

    def check(self, link: str) -> str:
        """Return `link`, the link of a channel of the webhook's team, checked; "" for none."""
        link = link.strip()
        if link:
            self.channel(link)
        return link

    def channel(self, link: str) -> str:
        """Return the name of the channel of `link`, a channel's link of the webhook's team."""
        path = link[len(self.url) :] if self.url and link.startswith(self.url + "/") else ""
        found = CHANNEL.fullmatch(path)
        if found is None:
            raise BoardError(
                f"A channel's link is such as {self.url or 'https://server'}/team/channels/name, not {link}."
            )
        if found.group(1) != self.team:
            raise BoardError(f"F9 AI posts to the channels of the team {self.team or 'none yet'} alone, not {link}.")
        return found.group(2)

    def post(self, link: str, report: str) -> int:
        """Post `report` to the channel of `link`, in parts of POST_CHARS at most, and return how many posts it took.
        Raise BoardError when the channel takes none, OSError when the server does not answer.
        """
        name = self.channel(link)
        if not self.ready():
            raise BoardError("F9 AI has no Mattermost webhook: a master gives it one.")
        hook = self.webhook_file.read_text().strip()
        if not hook.startswith(self.url + "/hooks/"):
            raise BoardError(f"F9 AI's Mattermost webhook is no webhook of {self.url}: a master gives it a new one.")
        found = parts(report)
        for part in found:
            request = urllib.request.Request(  # noqa: S310  of swarm.mattermost_url, which must be https
                hook,
                data=json.dumps({"channel": name, "text": part}).encode(),
                method="POST",
                headers={"Content-Type": "application/json"},
            )
            try:
                with urllib.request.urlopen(request, timeout=SECONDS):  # noqa: S310  the same
                    pass
            except urllib.error.HTTPError as e:
                if e.code == 404:  # what the server says names no channel
                    raise BoardError(
                        f"F9 AI's webhook posts to no channel {name} of the team {self.team}: "
                        "a public one, or a private one its account is in."
                    ) from e
                said = e.read().decode(errors="replace")
                try:
                    said = str(json.loads(said).get("message") or said)
                except (ValueError, AttributeError):
                    pass
                said = said.replace(hook.rsplit("/", 1)[-1], "...")  # the server names the webhook's key, a secret
                raise BoardError(f"Mattermost took no post to {link}: {said.strip()[:300] or e.code}") from e
        return len(found)
