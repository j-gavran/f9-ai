"""F9 AI on Mattermost: the final report of a subforum, posted to the channel its owner gave through F9 AI's incoming
webhook, whose address the daemon keeps in a file of its own. A webhook belongs to one team: it posts to any public
channel of that team, and to the private ones its maker is in, for any user's subforum.
"""

import json
import re
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from f9_ai.swarm.board import Board, BoardError

SECONDS = 30.0  # for the server to answer
POST_CHARS = 16000  # of one post at most, as the server takes 16383 by default: a longer report goes as several
CHANNEL = re.compile(r"/([A-Za-z0-9_.-]+)/channels/([A-Za-z0-9_.-]+)/?")  # the path of a channel's link: team, name
# An image of the knowledge base that a report shows, ![its caption](kb:DOCUMENT/FILE), such as a slide's page,
# kb:DOC/pages/page-05.png: a mail carries it, a channel gets a link to its source, as a webhook posts no files.
KB_IMAGE = re.compile(r"!\[([^\]\n]*)\]\(kb:(\w[\w.-]*)/([\w./-]+)\)")
PAGE = re.compile(r"(?:^|/)page-0*(\d+)\.png$")  # a page of a PDF, as its document keeps it: its number


def report_text(board: Board, forum: str) -> str:
    """Return the message of subforum `forum` to its channel, in Markdown, as `board`, its part of the board, keeps
    it: the report its Admin signed off, under the goal's title unless it starts with a heading of its own; else the
    conclusions it accepted.
    """
    goal = board.get_post(int(board.get("goal_post") or 0))
    title = f"**{goal['title'] if goal is not None else forum}**"
    signed = board.get_post(int(board.get("report_post") or 0))
    if signed is not None:
        body = str(signed["body"]).strip()
        return body if body.startswith("#") else f"{title}\n\n{body}"
    accepted = []
    for post in reversed(board.latest_posts("conclusion", limit=500)):
        if post["verdict"] == "accepted":
            accepted.append(f"- {post['title']}")
    if not accepted:
        return f"{title}\n\nIt ended with no final report."
    return "\n".join([title, "", "It ended with no final report. What it found:", "", *accepted])


def kb_images(text: str) -> list[tuple[str, str]]:
    """Return the images of the knowledge base that `text` shows, each as its document and file, once, in order."""
    found: list[tuple[str, str]] = []
    for _, doc, path in KB_IMAGE.findall(text):
        if (doc, path) not in found:
            found.append((doc, path))
    return found


def linked(text: str, sources: dict[str, str]) -> str:
    """Return `text` with each image of the knowledge base as a link to the source of its document, `sources` gives
    them, at its page when it is a page of a PDF; as its caption alone when its document has none.
    """

    def link(match: re.Match[str]) -> str:
        caption, doc, path = match.groups()
        source = sources.get(doc, "")
        if not source:
            return f"*{caption}*" if caption else ""
        page = PAGE.search(path)
        if page and urlsplit(source).path.lower().endswith(".pdf"):
            source = f"{source}#page={int(page.group(1))}"
        return f"[{caption or 'The image'}]({source})"

    return KB_IMAGE.sub(link, text)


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
