"""The Indico tools of an agent or a session: a search of Indico, a category's events, an event with its contributions
or its timetable, and any page or file of Indico, as the user of the token sees them, the protected ones too. See
`f9_swarm.indico`.
"""

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urljoin

from f9_swarm.indico import INDICO_VARIABLE, SSO_HOSTS, IndicoConfig
from f9_swarm.swarm.knowledge import KnowledgeError, Page, fetch, page_text, pdf_text

READ_CHARS = 20_000  # of a text indico_read gives at once: the rest by offset
LISTED = 50  # contributions indico_event lists at once: the rest by offset
DESCRIPTION_CHARS = 1500  # of an event's description in indico_event
EVENT = re.compile(r"/(?:event|e)/(\d+)(?:[/?#]|$)")  # an event's number in its address
CATEGORY = re.compile(r"/(?:category|categ)/(\d+)(?:[/?#]|$)")  # a category's number in its address
DAY = re.compile(r"\d{4}-\d{2}-\d{2}")  # a day, as the search takes it
WHEN = re.compile(r"today|yesterday|tomorrow|[+-]\d+d|\d{4}-\d{2}-\d{2}(T\d{2}:\d{2})?")  # as the export takes it
KINDS = {"event": "event", "contribution": "contribution", "file": "attachment", "minutes": "event_note"}
EXCERPT_CHARS = 200  # of a hit's description or minutes, in indico_search
GUIDE = (
    "CERN's Indico, as your user sees it, the protected events too: indico_search finds events, talks, files and "
    "minutes by words, as Indico's search box; indico_category lists a category's events between two days; "
    "indico_event shows an event's contributions with their speakers and files, or its timetable; indico_read reads a "
    "page or a file of Indico, such as slides, as text. To keep a file in the knowledge base, add its address with "
    "knowledge_add; the address of an event adds every talk of it."
)
SPECS: dict[str, tuple[str, dict[str, Any]]] = {
    "indico_search": (
        "Search CERN's Indico by words, as its search box does, the protected events that your user may see too: "
        "contributions (talks and posters, the default), events, files, or minutes. Each hit with its date, speakers, "
        "event and address, 10 a page. Narrow it by the days of its start, by a person, or the newest first.",
        {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "The words, such as jet tagging"},
                "kind": {"type": "string", "enum": list(KINDS), "description": "What to find (default contribution)"},
                "since": {"type": "string", "description": "Only from this day on, YYYY-MM-DD"},
                "until": {"type": "string", "description": "Only up to this day, YYYY-MM-DD"},
                "person": {"type": "string", "description": "Only of this speaker or author, such as Maurizio Pierini"},
                "newest": {"type": "boolean", "description": "The newest first, rather than the best match"},
                "page": {"type": "integer", "description": "The page of hits, from 1 (default 1)"},
            },
            "required": ["query"],
        },
    ),
    "indico_category": (
        "List the events of a category of CERN's Indico between two days, as your user sees them, the protected ones "
        "too: a group's meetings this week, a workshop series. Give the category's address or number; the days as "
        f"today, +14d, -7d or YYYY-MM-DD (default from today to +14d). {LISTED} events at a time: pass offset.",
        {
            "type": "object",
            "properties": {
                "category": {"type": "string", "description": "The category's address or number, such as 6725"},
                "since": {"type": "string", "description": "From this day: today, -7d, YYYY-MM-DD (default today)"},
                "until": {"type": "string", "description": "Up to this day: +14d, YYYY-MM-DD (default +14d)"},
                "offset": {"type": "integer", "description": "First event to list, from 0 (default 0)"},
            },
            "required": ["category"],
        },
    ),
    "indico_event": (
        "Read an event of CERN's Indico, public or protected, as your user sees it: its title, dates, place and "
        "chairs, and its contributions in order, each with its time, speakers, session and files, whose addresses "
        "indico_read reads; or with timetable, its timetable day by day: its sessions with their rooms, their talks "
        f"and the breaks. {LISTED} entries at a time: pass offset for the next.",
        {
            "type": "object",
            "properties": {
                "event": {"type": "string", "description": "The event's address or number, such as 1752432"},
                "timetable": {"type": "boolean", "description": "Its timetable rather than its contributions"},
                "offset": {"type": "integer", "description": "First entry to list, from 0 (default 0)"},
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
        if name == "indico_search":
            return self.search(
                str(arguments.get("query") or ""), str(arguments.get("kind") or "contribution"),
                str(arguments.get("since") or ""), str(arguments.get("until") or ""),
                str(arguments.get("person") or ""), bool(arguments.get("newest")), int(arguments.get("page") or 1),
            )  # fmt: skip
        if name == "indico_category":
            return self.category(
                str(arguments.get("category") or ""), str(arguments.get("since") or "today"),
                str(arguments.get("until") or "+14d"), int(arguments.get("offset") or 0),
            )  # fmt: skip
        if name == "indico_event":
            offset = int(arguments.get("offset") or 0)
            if arguments.get("timetable"):
                return self.timetable(str(arguments.get("event") or ""), offset)
            return self.event(str(arguments.get("event") or ""), offset)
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

    def json(self, path: str, params: dict[str, Any]) -> Any:
        """Return what Indico answers at `path` with `params`, as the user sees it: its JSON."""
        url = f"{self.settings.url}{path}?{urlencode(params)}"
        try:
            return json.loads(get(self.settings, self.token, url, "application/json").text())
        except ValueError:
            raise IndicoError(f"Indico's answer at {path} is no JSON.") from None

    def search(
        self, query: str, kind: str = "contribution", since: str = "", until: str = "", person: str = "",
        newest: bool = False, page: int = 1,
    ) -> str:  # fmt: skip
        """Return the hits of `query` in Indico, as its search box finds them: of `kind`, between the days `since` and
        `until`, of `person`, the newest first if asked, page `page` of them.
        """
        query = query.strip()
        if not query:
            raise IndicoError("Give the words to search for.")
        if kind not in KINDS:
            raise IndicoError(f"Search for {', '.join(KINDS)}, not {kind}.")
        for day in (since, until):
            if day and not DAY.fullmatch(day):
                raise IndicoError(f"Give a day as YYYY-MM-DD, not {day}.")
        page = max(1, page)
        params: dict[str, Any] = {"q": query, "type": KINDS[kind], "page": page}
        if since or until:
            params["start_range"] = f"[{since or '*'} TO {until or '*'}]"
        if person.strip():
            params["person_name"] = person.strip()
        if newest:
            params["sort"] = "mostrecent"
        found = self.json("/search/api/search", params)
        if not isinstance(found, dict):
            raise IndicoError("Indico's search answered no object.")
        hits = [hit for hit in found.get("results") or [] if isinstance(hit, dict)]
        total, pages = int(found.get("total") or 0), int(found.get("pages") or 0)
        if not hits:
            return f"Indico finds no {kind} for {query!r}" + (" on that page." if page > 1 else ".")
        lines = [f"{total} {kind} hit(s) for {query!r}, page {page} of {pages}:"]
        lines += [self.hit(hit) for hit in hits]
        if page < pages:
            lines.append(f"[page {page + 1} has the next]")
        return "\n".join(lines)

    def hit(self, hit: dict[str, Any]) -> str:
        """Return a hit of Indico's search in a few lines: its date, title, people, event and address."""
        url = urljoin(self.settings.url + "/", str(hit.get("url") or "").lstrip("/"))
        day = str(hit.get("start_dt") or hit.get("modified_dt") or "")[:10]
        names = [
            f"{person['name']}{f' ({person["affiliation"]})' if person.get('affiliation') else ''}"
            for person in hit.get("persons") or []
            if isinstance(person, dict) and person.get("name")
        ]
        user = hit.get("user") if isinstance(hit.get("user"), dict) else None
        if not names and user and user.get("name"):
            names = [str(user["name"])]
        found_path = hit.get("event_path")
        path: list[Any] = found_path if isinstance(found_path, list) else []
        event = next(
            (str(item.get("title")) for item in path if isinstance(item, dict) and item.get("type") == "event"), ""
        )
        head = f"- {f'[{day}] ' if day else ''}{hit.get('title')}"
        head += f" -- {', '.join(names[:4])}{' et al.' if len(names) > 4 else ''}" if names else ""
        lines = [head + (f" (in {event})" if event and event != hit.get("title") else ""), f"  {url}"]
        text = page_text(str(hit.get("description") or hit.get("content") or ""))[1].strip()
        if text:
            lines.append(f"  {text[:EXCERPT_CHARS]}{'...' if len(text) > EXCERPT_CHARS else ''}")
        return "\n".join(lines)

    def category(self, category: str, since: str = "today", until: str = "+14d", offset: int = 0) -> str:
        """Return the events of `category` between the days `since` and `until`, as the user sees them, from
        `offset`.
        """
        number = category.strip()
        if not number.isdigit():
            found = CATEGORY.search(number if "://" in number else f"/{number.lstrip('/')}")
            if found is None:
                raise IndicoError(f"{category or 'Nothing'} names no category of Indico: give its address or number.")
            number = found.group(1)
        for day in (since, until):
            if not WHEN.fullmatch(day):
                raise IndicoError(f"Give a day as today, +14d, -7d or YYYY-MM-DD, not {day}.")
        data = self.json(f"/export/categ/{number}.json", {"from": since, "to": until, "order": "start", "pretty": "no"})
        events = [
            event
            for event in (data.get("results") if isinstance(data, dict) else None) or []
            if isinstance(event, dict)
        ]
        if not events:
            return f"Category {number} has no event that your user sees from {since} to {until}."
        lines = [
            f"Category {number}, from {since} to {until}: {len(events)} event(s)"
            + (f", from {offset}" if offset else "")
        ]
        for event in events[offset : offset + LISTED]:
            place = ", ".join(str(part) for part in (event.get("location"), event.get("room")) if part)
            lines.append(
                f"- [{moment(event.get('startDate'))}] {event.get('title')}" + (f" ({place})" if place else "")
            )
            lines.append(f"  {event.get('url') or ''}")
        if len(events) > offset + LISTED:
            lines.append(f"[{len(events) - offset - LISTED} more: offset {offset + LISTED} lists them]")
        return "\n".join(lines)

    def timetable(self, event: str, offset: int = 0) -> str:
        """Return the timetable of `event`, as the user sees it, day by day: its sessions, their talks and the breaks,
        each with its time and room, from entry `offset`.
        """
        number = self.number(event)
        data = self.json(f"/export/timetable/{number}.json", {"pretty": "no"})
        results = data.get("results") if isinstance(data, dict) else None
        days = results.get(number) if isinstance(results, dict) else None
        if not isinstance(days, dict) or not days:
            raise IndicoError(f"Indico shows your token no timetable of event {number}.")
        entries: list[tuple[str, str]] = []  # each line, with its day
        for day in sorted(days):
            label = f"{day[:4]}-{day[4:6]}-{day[6:]}"
            entries.append((label, label))
            found = days[day] if isinstance(days[day], dict) else {}
            for entry in sorted((entry for entry in found.values() if isinstance(entry, dict)), key=start_of):
                entries.append((label, entry_line(entry, "  ")))
                within = entry.get("entries")
                inside: dict[str, Any] = within if isinstance(within, dict) else {}
                for inner in sorted((inner for inner in inside.values() if isinstance(inner, dict)), key=start_of):
                    entries.append((label, entry_line(inner, "    ")))
        shown = [line for _, line in entries[offset : offset + LISTED]]
        if shown and offset and entries[offset][1] != entries[offset][0]:  # a page that starts within a day: its day
            shown.insert(0, entries[offset][0])
        more = (
            f"\n[{len(entries) - offset - LISTED} more: offset {offset + LISTED} lists them]"
            if len(entries) > offset + LISTED
            else ""
        )
        return (
            f"Timetable of event {number}"
            + (f", from entry {offset}" if offset else "")
            + ":\n"
            + "\n".join(shown)
            + more
        )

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


def start_of(entry: Any) -> str:
    """Return when a timetable entry starts, to put the entries in order."""
    return moment(entry.get("startDate")) if isinstance(entry, dict) else ""


def entry_line(entry: dict[str, Any], indent: str) -> str:
    """Return a timetable entry in a line: its time, its kind, its title, its presenters and its room."""
    start = str((entry.get("startDate") or {}).get("time") or "")[:5]
    end = str((entry.get("endDate") or {}).get("time") or "")[:5]
    kind = str(entry.get("entryType") or "")
    names = [
        " ".join(str(person.get(key) or "") for key in ("firstName", "familyName")).strip()
        for person in [*(entry.get("presenters") or []), *(entry.get("conveners") or [])]
        if isinstance(person, dict)
    ]
    line = f"{indent}{start}{f'-{end}' if end and kind != 'Contribution' else ''} {kind + ': ' if kind != 'Contribution' else ''}"
    line += str(entry.get("title") or entry.get("slotTitle") or "")
    line += f" -- {', '.join(name for name in names if name)}" if any(names) else ""
    return line + (f" [{entry['room']}]" if entry.get("room") and kind == "Session" else "")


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
