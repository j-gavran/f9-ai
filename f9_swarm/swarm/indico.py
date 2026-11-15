"""The Indico tools of an agent or a session: an event with its contributions, and any page or file of Indico, as the
user of the token sees them, the protected ones too. See `f9_swarm.indico`.
"""

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

from f9_swarm.indico import INDICO_VARIABLE, SSO_HOSTS, IndicoConfig
from f9_swarm.swarm.knowledge import KnowledgeError, Page, fetch, page_text, pdf_text

READ_CHARS = 20_000  # of a text indico_read gives at once: the rest by offset
LISTED = 50  # contributions indico_event lists at once: the rest by offset
DESCRIPTION_CHARS = 1500  # of an event's description in indico_event
EVENT = re.compile(r"/(?:event|e)/(\d+)(?:[/?#]|$)")  # an event's number in its address
GUIDE = (
    "CERN's Indico, as your user sees it, the protected events too: indico_event lists an event's contributions with "
    "their speakers and files, and indico_read reads a page or a file of Indico, such as slides, as text. To keep a "
    "file in the knowledge base, add its address with knowledge_add."
)
SPECS: dict[str, tuple[str, dict[str, Any]]] = {
    "indico_event": (
        "Read an event of CERN's Indico, public or protected, as your user sees it: its title, dates, place and "
        "chairs, and its contributions in order, each with its time, speakers, session and files, whose addresses "
        f"indico_read reads. {LISTED} contributions at a time: pass offset for the next.",
        {
            "type": "object",
            "properties": {
                "event": {"type": "string", "description": "The event's address or number, such as 1752432"},
                "offset": {"type": "integer", "description": "First contribution to list, from 0 (default 0)"},
            },
            "required": ["event"],
        },
    ),
    "indico_read": (
        "Read a page or a file of CERN's Indico, public or protected, as your user sees it: an event's or a "
        "contribution's page as its text, a PDF such as slides or a poster as its text. A long text comes in parts: "
        f"pass offset for the next {READ_CHARS} characters. Addresses of Indico alone.",
        {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "An address of Indico, such as the download_url of a file"},
                "offset": {"type": "integer", "description": "First character to read, from 0 (default 0)"},
            },
            "required": ["url"],
        },
    ),
}


class IndicoError(RuntimeError):
    """Indico did not give what a tool asked for, with why."""


def allowed() -> bool:
    """Return whether this process may read Indico: the owner of its subforum added a token, as its pool says."""
    return os.environ.get(INDICO_VARIABLE) == "1"


def indico_tools(settings: IndicoConfig, private: Path, gate: bool = True) -> "IndicoTools | None":
    """Return the Indico tools with the token of the user this runs as, in their private folder `private`: None when
    they added none, or with `gate` when this process may not read Indico.
    """
    if gate and not allowed():
        return None
    token = settings.token(private)
    return IndicoTools(settings, token) if token is not None else None


def indico_from_env() -> "IndicoTools | None":
    """Return the Indico tools of an MCP server of a Claude session, when its process may read Indico, as its
    environment says: with the token of the user it runs as, as the config of the swarm names their private folder.
    """
    if not allowed():
        return None
    from f9_swarm.config import config_path, load_config

    config = load_config(config_path(None))
    return indico_tools(config.indico, config.cern.private())


def get(settings: IndicoConfig, token: str, url: str, accept: str = "") -> Page:
    """Return `url`, an address of Indico, as the user of `token` sees it: the token goes to Indico alone, at every
    redirect. A page that Indico protects from the token is an IndicoError.
    """
    if not settings.owns(url):
        raise IndicoError(f"{url} is no address of {settings.host}: the Indico tools read it alone.")
    headers = {"Authorization": f"Bearer {token}", **({"Accept": accept} if accept else {})}
    try:
        return fetch(url, headers, hosts=(settings.host,))
    except KnowledgeError as e:
        if any(host in str(e) for host in SSO_HOSTS) or "is not fetched this way" in str(e):
            raise IndicoError(
                f"Indico asks for a login at {url}: your token cannot see it, or it expired. A new one: "
                f"{settings.tokens}, of the scope Everything (only GET)."
            ) from None
        raise IndicoError(str(e)) from None


def whoami(settings: IndicoConfig, token: str) -> str:
    """Return the name of the user whom Indico knows `token` as: an IndicoError when it does not take it."""
    try:
        found = json.loads(get(settings, token, f"{settings.url}/api/user/", "application/json").text())
    except ValueError:
        raise IndicoError("Indico's answer about the token is no JSON.") from None
    except IndicoError as e:
        if "HTTP 401" in str(e) or "HTTP 403" in str(e):
            raise IndicoError(
                f"Indico does not take the token: make one at {settings.tokens} with the scope Everything (only GET)."
            ) from None
        raise
    if not isinstance(found, dict):
        raise IndicoError("Indico's answer about the token is no object.")
    name = " ".join(str(found.get(key) or "") for key in ("first_name", "last_name")).strip()
    return name or str(found.get("full_name") or "a user of Indico")


class IndicoTools:
    """The Indico tools, with the token of a user: what they see of Indico, nothing they could change."""

    specs = SPECS

    def __init__(self, settings: IndicoConfig, token: str) -> None:
        self.settings = settings
        self.token = token

    def call(self, name: str, arguments: dict[str, Any]) -> str:
        """Run tool `name` with `arguments`; an IndicoError says what Indico did not give."""
        if name == "indico_event":
            return self.event(str(arguments.get("event") or ""), int(arguments.get("offset") or 0))
        if name == "indico_read":
            return self.read(str(arguments.get("url") or ""), int(arguments.get("offset") or 0))
        raise IndicoError(f"No Indico tool {name}.")

    def number(self, event: str) -> str:
        """Return the number of `event`, its address or its number."""
        event = event.strip()
        if event.isdigit():
            return event
        found = EVENT.search(event if "://" in event else f"/{event.lstrip('/')}")
        if found is None:
            raise IndicoError(f"{event or 'Nothing'} names no event of Indico: give its address or its number.")
        return found.group(1)

    def event(self, event: str, offset: int = 0) -> str:
        """Return event `event` of Indico, as the user sees it: what it is, and its contributions from `offset`."""
        number = self.number(event)
        url = f"{self.settings.url}/export/event/{number}.json?detail=contributions&pretty=no"
        try:
            data = json.loads(get(self.settings, self.token, url, "application/json").text())
        except ValueError:
            raise IndicoError(f"Indico's answer for event {number} is no JSON.") from None
        results = data.get("results") if isinstance(data, dict) else None
        if not results:
            raise IndicoError(
                f"Indico shows your token no event {number}: it does not exist, or your user may not see it."
            )
        return event_text(results[0], max(0, offset))

    def read(self, url: str, offset: int = 0) -> str:
        """Return the text of `url`, a page or a file of Indico, from character `offset`."""
        if url.startswith("/"):
            url = urljoin(self.settings.url + "/", url.lstrip("/"))
        page = get(self.settings, self.token, url)
        title, text = "", ""
        if page.body[:5] == b"%PDF-":
            with tempfile.NamedTemporaryFile(suffix=".pdf") as file:
                file.write(page.body)
                file.flush()
                text = pdf_text(Path(file.name))
        elif page.type in ("text/html", "application/xhtml+xml"):
            title, text = page_text(page.text())
        elif page.type.startswith("text/") or page.type == "application/json":
            text = page.text()
        else:
            megabytes = len(page.body) / 1e6
            return (
                f"{url} is a file of {page.type or 'no media type'}, {megabytes:.1f} MB, which indico_read cannot "
                "read: add its address to the knowledge base with knowledge_add, which reads office documents too."
            )
        text = text.strip()
        if not text:
            return f"{url} has no text to read, such as a PDF of images alone."
        head = f"{title}\n{url}\n\n" if title else f"{url}\n\n"
        part = text[offset : offset + READ_CHARS]
        rest = len(text) - offset - len(part)
        more = f"\n\n[{rest} more characters: offset {offset + len(part)} reads on]" if rest > 0 else ""
        return f"{head}{part}{more}" if part else f"{head}[the text ends before offset {offset}: {len(text)} in all]"


def event_text(event: dict[str, Any], offset: int) -> str:
    """Return an event of Indico's export, as its tools give it: what it is, and its contributions from `offset`."""
    lines = [f"Event {event.get('id')}: {event.get('title')}", str(event.get("url") or "")]
    when = f"{moment(event.get('startDate'))} to {moment(event.get('endDate'))}"
    place = ", ".join(str(part) for part in (event.get("location"), event.get("room")) if part)
    lines.append(f"When: {when}" + (f"; where: {place}" if place else ""))
    chairs = people(event.get("chairs"))
    if chairs:
        lines.append(f"Chairs: {chairs}")
    description = page_text(str(event.get("description") or ""))[1].strip() if event.get("description") else ""
    if description:
        cut = "..." if len(description) > DESCRIPTION_CHARS else ""
        lines.append(f"Description: {description[:DESCRIPTION_CHARS]}{cut}")
    found = sorted(
        event.get("contributions") or [],
        key=lambda c: (moment(c.get("startDate")) or "~", str(c.get("title") or "")),
    )
    lines.append(f"\nContributions: {len(found)}" + (f", from {offset}" if offset else ""))
    for contribution in found[offset : offset + LISTED]:
        when = moment(contribution.get("startDate"))
        speakers = people(contribution.get("speakers"))
        session = contribution.get("session") or contribution.get("track") or ""
        head = f"- {f'[{when}] ' if when else ''}{contribution.get('title')}"
        head += f" -- {speakers}" if speakers else ""
        head += f" ({session})" if session else ""
        lines.append(head)
        for folder in contribution.get("folders") or []:
            for item in folder.get("attachments") or []:
                address = item.get("download_url") or item.get("link_url") or ""
                size = f", {int(item['size']) / 1e6:.1f} MB" if item.get("size") else ""
                lines.append(f"    file: {item.get('filename') or item.get('title')}{size}: {address}")
    if len(found) > offset + LISTED:
        lines.append(f"[{len(found) - offset - LISTED} more: offset {offset + LISTED} lists them]")
    return "\n".join(lines)


def moment(value: Any) -> str:
    """Return a date of Indico's export, as {date, time, tz}, in a word: empty for none."""
    if not isinstance(value, dict) or not value.get("date"):
        return ""
    return f"{value['date']} {str(value.get('time') or '')[:5]}".strip()


def people(found: Any) -> str:
    """Return the names, and affiliations, of people of Indico's export: chairs, speakers."""
    names = []
    for person in found if isinstance(found, list) else []:
        if isinstance(person, dict) and person.get("fullName"):
            where = person.get("affiliation")
            names.append(f"{person['fullName']}{f' ({where})' if where else ''}")
    return ", ".join(names)
