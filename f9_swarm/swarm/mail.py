"""The swarm's mail: the final report of a subforum, to the address its owner gave or to the subscribers of its
recurring swarm, through the SMTP server of the daemon's machine, such as its own Postfix, which delivers and retries
it.
"""

import smtplib
import socket
import time
from email.message import EmailMessage

from f9_swarm.swarm.board import Board
from f9_swarm.swarm.lifecycle import SwarmConfig

SEND_SECONDS = 30.0  # for the SMTP server to take a mail
STAMP = "%Y-%m-%d %H:%M"


def report_mail(board: Board, forum: str, recurring: str = "") -> tuple[str, str]:
    """Return the subject and the text of the mail of the final report of subforum `forum`, a run of recurring swarm
    `recurring` if given, as `board`, its part of the board, keeps it: the report its Admin signed off, else the
    conclusions it accepted.
    """
    goal = board.get_post(int(board.get("goal_post") or 0))
    title = goal["title"] if goal is not None else forum
    started = time.localtime(float(board.get("created") or 0))
    closed = time.localtime(float(board.get("closed") or 0) or time.time())
    spend = board.spend()
    lines = [
        title,
        "",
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
    lines += ["", f"Its board is on the swarm's website, under Swarms: {forum}."]
    if recurring:
        lines.append(
            f"You get this mail as a subscriber of the recurring swarm {recurring}: unsubscribe on the website, under "
            "Swarms."
        )
    return f"F9 Swarm: {title} ({time.strftime('%Y-%m-%d', started)})", "\n".join(lines) + "\n"


def send(settings: SwarmConfig, to: str, subject: str, text: str) -> None:
    """Send `text` to `to` under `subject` through the SMTP server of `settings`; raise OSError when it takes none."""
    message = EmailMessage()
    message["From"] = settings.mail_from or f"F9 Swarm <f9-swarm@{socket.getfqdn()}>"
    message["To"] = to
    message["Subject"] = subject
    message.set_content(text)
    with smtplib.SMTP(settings.mail_host, settings.mail_port, timeout=SEND_SECONDS) as server:
        server.send_message(message)
