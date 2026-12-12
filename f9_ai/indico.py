"""CERN's Indico as its users see it: the protected events too, with a personal token of theirs.

Each user who adds Indico at `f9-ai login` keeps a personal token of theirs in their private folder, of the scope
"Everything (only GET)": it reads what they may read, and changes nothing. Their processes send it to Indico alone,
at every redirect, and it serves their work alone: their own sessions, and the agents of their subforums and their
subagents, wherever these run, whose calls go through the daemon to that user's runner, which makes them with the
token. So the knowledge base takes a protected page through the runner of whom it is added for. The address of an
event adds every talk of it, each with its title, speakers and day.
"""

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

SSO_HOSTS = ("auth.cern.ch", "login.cern.ch")  # where Indico sends who it does not know: a page it protects
# The form for the key of an event that has one: what Indico gives, with HTTP 200 at the file's own address, to who
# brings no key, in place of the event's pages and files.
ACCESS_KEY = re.compile(r'id="access-key-form"|action="[^"]*/key-access"')
# The path of an event's own page: its overview, its timetable or its list of contributions; not a talk's or a file's.
EVENT_PAGE = re.compile(r"/(?:event|e)/(\d+)(?:/(?:overview|contributions|program|timetable(?:/[^?#]*)?))?/?")
CANCELLED = re.compile(r"\bcancel+ed\b", re.IGNORECASE)  # a talk that did not take place, as its title says
IMAGE = re.compile(r"\.(?:png|jpe?g|gif|bmp|tiff?|webp|svg|eps)$", re.IGNORECASE)  # a plot or a photo alone


@dataclass
class IndicoConfig:
    """Indico, from the `indico` section of the config."""

    url: str = "https://indico.cern.ch"  # the Indico its users' tokens are of
    tokens: str = "https://indico.cern.ch/user/tokens/"  # where a user makes a personal token
    token_file: str = "indico.token"  # noqa: S105  the name of the token's file in cern.private_dir
    timeout: float = 60.0  # seconds a request may take
    daily_category: str = ""  # the category whose meetings of a run's day go into the knowledge base; "": none
    daily_skip: list[str] = field(default_factory=list)  # the titles of its branches left out
    daily_swarm: str = ""  # the recurring swarm whose runs start with that import, at its times
    daily_topics: list[str] = field(default_factory=list)  # the topics of the knowledge base every talk gets
    daily_home: list[str] = field(default_factory=list)  # affiliations whose speakers' talks the list marks

    def __post_init__(self) -> None:
        self.url = str(self.url).rstrip("/")
        self.tokens = str(self.tokens)
        self.token_file = str(self.token_file)
        if not self.token_file or "/" in self.token_file:
            raise ValueError(f"indico.token_file must be a file name, in cern.private_dir, got {self.token_file!r}.")
        if not self.url.startswith("https://") or not self.host:
            raise ValueError(f"indico.url must be an https URL, got {self.url!r}.")
        self.timeout = float(self.timeout)
        if self.timeout <= 0:
            raise ValueError("indico.timeout must be positive.")
        self.daily_category = str(self.daily_category or "").strip()
        self.daily_swarm = str(self.daily_swarm or "").strip()
        if not isinstance(self.daily_skip, list):
            raise ValueError(f"indico.daily_skip is a list of the titles of branches, not {self.daily_skip!r}.")
        self.daily_skip = [str(title).strip() for title in self.daily_skip if str(title).strip()]
        if not isinstance(self.daily_topics, list):
            raise ValueError(f"indico.daily_topics is a list of topics, not {self.daily_topics!r}.")
        self.daily_topics = [str(topic).strip() for topic in self.daily_topics if str(topic).strip()]
        if not isinstance(self.daily_home, list):
            raise ValueError(f"indico.daily_home is a list of affiliations, not {self.daily_home!r}.")
        self.daily_home = [" ".join(str(name).split()) for name in self.daily_home if str(name).strip()]
        if self.daily_category and not self.daily_category.isdigit():
            raise ValueError(f"indico.daily_category is the number of a category, not {self.daily_category!r}.")
        if bool(self.daily_category) != bool(self.daily_swarm):
            raise ValueError(
                "indico.daily_category and indico.daily_swarm go together: the import starts the swarm's runs."
            )

    @property
    def host(self) -> str:
        """Return the host of Indico, the one its token goes to."""
        return (urlsplit(self.url).hostname or "").lower()

    def token_path(self, private: Path) -> Path:
        """Return the path of the token in the private folder `private`."""
        return private / self.token_file

    def token(self, private: Path) -> str | None:
        """Return the token of the user this runs as, None when they did not add Indico."""
        path = self.token_path(private)
        try:
            found = path.read_text().strip() if path.is_file() else ""
        except OSError:  # such as AFS without its tokens
            return None
        return found or None

    def owns(self, url: str) -> bool:
        """Return whether `url` is an address of Indico: what its token may be sent with."""
        parts = urlsplit(url)
        return parts.scheme == "https" and (parts.hostname or "").lower() == self.host


def event_of(settings: IndicoConfig, url: str) -> str | None:
    """Return the number of the event of Indico whose own page `url` is, such as its timetable; None for any other
    address, such as a talk's or a file's.
    """
    if not settings.owns(url):
        return None
    found = EVENT_PAGE.fullmatch(urlsplit(url).path)
    return found.group(1) if found else None


def name_of(person: dict[str, Any]) -> str:
    """Return the name of a person of Indico's export, first name first: Ann Doe."""
    first, last = str(person.get("first_name") or ""), str(person.get("last_name") or "")
    if not (first or last):
        last, _, first = str(person.get("fullName") or "").partition(",")
    return " ".join(f"{first} {last}".split())


def talks_of(event: dict[str, Any], pages: bool = True) -> tuple[list[dict[str, Any]], list[str]]:
    """Return what the knowledge base adds of `event`, as Indico's export gives it with its contributions: of each
    talk its PDFs, else its other files but images, else, with `pages`, its page when it has an abstract, each with
    the talk's title, its speakers, its day and its year; and the talks it leaves out, each with why.
    """
    items: list[dict[str, Any]] = []
    left: list[str] = []
    day = str((event.get("startDate") or {}).get("date") or "")[:10]
    for talk in event.get("contributions") or []:
        if not isinstance(talk, dict):
            continue
        title = " ".join(str(talk.get("title") or "").split()) or "Untitled talk"
        if CANCELLED.search(title):
            left.append(f"{title}: cancelled")
            continue
        people = [
            person for person in talk.get("speakers") or talk.get("primaryauthors") or [] if isinstance(person, dict)
        ]
        authors = [name for name in (name_of(person) for person in people) if name]
        affiliations = [" ".join(str(person.get("affiliation") or "").split()) for person in people]
        on = str((talk.get("startDate") or {}).get("date") or "")[:10] or day  # the talk's day, else its event's
        when = {"date": on, "year": on[:4]}
        attached = [
            found
            for folder in talk.get("folders") or [] if isinstance(folder, dict)
            for found in folder.get("attachments") or []
            if isinstance(found, dict) and found.get("type") == "file" and found.get("download_url")
            and not str(found.get("content_type") or "").startswith("image/")
            and not IMAGE.search(str(found.get("filename") or ""))
        ]  # fmt: skip  # an image alone, a plot or a photo, is no material: the slides carry it
        pdfs = [
            found for found in attached
            if found.get("content_type") == "application/pdf" or str(found.get("filename") or "").lower().endswith(".pdf")
        ]  # fmt: skip
        chosen = pdfs or attached
        for found in chosen:
            name = title if len(chosen) == 1 else f"{title} ({found.get('filename')})"
            items.append(
                {
                    "url": str(found["download_url"]),
                    "title": name,
                    "authors": authors,
                    "affiliations": affiliations,
                    **when,
                }
            )
        if not chosen:
            if not pages:
                left.append(f"{title}: no file")
            elif str(talk.get("description") or "").strip() and talk.get("url"):
                items.append(
                    {"url": str(talk["url"]), "title": title, "authors": authors, "affiliations": affiliations, **when}
                )
            else:
                left.append(f"{title}: no file and no abstract")
    unique = {item["url"]: item for item in reversed(items)}  # a file of two talks, once: the first's
    return [item for item in items if unique[item["url"]] is item], left
