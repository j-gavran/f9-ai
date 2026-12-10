"""F9 AI's mail: the final report of a subforum, to the address its owner gave or to the subscribers of its
recurring swarm, through the SMTP server of the daemon's machine, such as its own Postfix, which delivers and retries
it. A mail carries the same message as the subforum's Mattermost channel gets: its Markdown as the plain text, and
that Markdown made HTML, which mail programs show; HTML written in the report shows as text.
"""

import html
import re
import smtplib
import socket
from email.message import EmailMessage

from markdown_it import MarkdownIt
from markdown_it.rules_core import StateCore

from f9_ai.swarm.board import Board
from f9_ai.swarm.lifecycle import SwarmConfig
from f9_ai.swarm.mattermost import report_text

SEND_SECONDS = 30.0  # for the SMTP server to take a mail
# The look of the HTML, inline, as mail programs drop style sheets: a page of a readable width, and tables with lines.
PAGE = (
    "font-family: -apple-system, 'Segoe UI', Helvetica, Arial, sans-serif; font-size: 15px; line-height: 1.5; "
    "color: #1f2328; max-width: 760px; margin: 0 auto; padding: 8px 16px;"
)
STYLES = {  # by the token that opens the element
    "table_open": "border-collapse: collapse; margin: 8px 0;",
    "th_open": "border: 1px solid #d0d7de; padding: 4px 8px; text-align: left; background: #f6f8fa;",
    "td_open": "border: 1px solid #d0d7de; padding: 4px 8px; text-align: left;",
    "blockquote_open": "border-left: 3px solid #d0d7de; margin: 8px 0; padding: 0 12px; color: #59636e;",
}
TAG = re.compile(r"<[^>]+>")


def _styled(state: StateCore) -> None:
    """Give the elements of STYLES their look, before the alignment a table's column asks for, which wins."""
    for token in state.tokens:
        if token.type in STYLES:
            own = token.attrGet("style")
            token.attrSet("style", f"{STYLES[token.type]}{f' {own};' if own else ''}")


# CommonMark with the tables and strikethrough of Mattermost's Markdown; HTML in the text is escaped, not passed on.
MARKDOWN = MarkdownIt("commonmark", {"html": False}).enable(["table", "strikethrough"])
MARKDOWN.core.ruler.push("mail_styles", _styled)


def html_of(text: str) -> str:
    """Return `text`, Markdown, as the HTML document of a mail."""
    return (
        '<!DOCTYPE html>\n<html><head><meta charset="utf-8"></head><body>\n'
        f'<div style="{PAGE}">\n{MARKDOWN.render(text)}</div>\n</body></html>\n'
    )


def subject_of(board: Board, forum: str, text: str) -> str:
    """Return the subject of the mail of `text`, the message of subforum `forum`: its heading, if it opens with one,
    as plain text; else the goal's title.
    """
    first = text.strip().splitlines()[0] if text.strip() else ""
    if first.startswith("#"):
        heading = " ".join(html.unescape(TAG.sub("", MARKDOWN.renderInline(first.lstrip("#").strip()))).split())
        if heading:
            return heading
    goal = board.get_post(int(board.get("goal_post") or 0))
    return " ".join(str(goal["title"] if goal is not None else forum).split())


def report_mail(board: Board, forum: str) -> tuple[str, str]:
    """Return the subject and the text, Markdown, of the mail of the final report of subforum `forum`, as `board`,
    its part of the board, keeps it: the message its Mattermost channel gets, the report alone.
    """
    text = report_text(board, forum)
    return subject_of(board, forum, text), text


def send(settings: SwarmConfig, to: str, subject: str, text: str) -> None:
    """Send `text`, Markdown, to `to` under `subject` through the SMTP server of `settings`, as plain text and as
    HTML; raise OSError when the server takes none.
    """
    message = EmailMessage()
    message["From"] = settings.mail_from or f"F9 AI <f9-ai@{socket.getfqdn()}>"
    message["To"] = to
    message["Subject"] = subject
    message.set_content(text)
    message.add_alternative(html_of(text), subtype="html")
    with smtplib.SMTP(settings.mail_host, settings.mail_port, timeout=SEND_SECONDS) as server:
        server.send_message(message)
