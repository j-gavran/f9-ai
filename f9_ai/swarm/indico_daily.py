"""The daily import of Indico: each run of one recurring swarm starts with the meetings of its day in one category of
Indico, the day of its time 12 hours before, so that a run in the evening takes its own day and one after midnight the
day before, all its branches but those left out, added to the knowledge base talk by talk, as the master who
turned the import on sees them, through their runner with their Indico API token. The run's goal lists the meetings,
each talk with the document it became.
"""

import json
import threading
import time
import unicodedata
from collections.abc import Callable
from datetime import date
from typing import Any

from f9_ai.indico import CANCELLED, IndicoConfig, name_of, talks_of
from f9_ai.log import logger
from f9_ai.swarm.board import Board, BoardError
from f9_ai.swarm.knowledge import Knowledge, KnowledgeError, Page

BY = "indico_daily_by"  # the board's setting: the master who turned the import on, "" while it is off
LAST = "indico_daily_last"  # the board's setting: how the last import went
FAILED = 20  # failures the last import keeps for the Master page
BACK = 12 * 3600  # a run's day is that of its time less this: its own in the evening, the day before after midnight
READ_WAIT = 30 * 60.0  # the most a run waits, once the meetings are in, for Docling to read their files
READ_POLL = 15.0  # seconds between two looks at the files Docling still reads
Meeting = tuple[str, dict[str, Any], list[dict[str, Any]]]  # its branch, its event as Indico exports it, its talks


class IndicoDaily:
    """The daily import of the meetings of one category of Indico, with which each run of one recurring swarm starts."""

    def __init__(
        self,
        settings: IndicoConfig,
        board: Board,
        knowledge: Knowledge | None,
        through: Callable[[str, str], Page],
    ) -> None:
        self.settings = settings
        self.board = board
        self.knowledge = knowledge
        self.through = through  # a page of Indico, as the runner of a user fetched it with their token
        self._lock = threading.Lock()  # one import at a time
        self._paths: dict[str, list[dict[str, Any]]] = {}  # the path of each category from Home, by its number
        self.progress: dict[str, Any] | None = None  # the import that runs now: its day and how far it is
        self.read_wait, self.read_poll = READ_WAIT, READ_POLL  # of the wait for Docling, which tests shorten

    def state(self) -> dict[str, Any] | None:
        """Return the import for the Master page: what it takes, who turned it on, what runs now and how the last
        went; None when the config names no category.
        """
        if not self.settings.daily_category:
            return None
        last = self.board.swarm_setting(LAST)
        return {
            "category": self.settings.daily_category, "url": f"{self.settings.url}/category/{self.settings.daily_category}/",
            "skip": self.settings.daily_skip, "swarm": self.settings.daily_swarm, "by": self.board.swarm_setting(BY),
            "running": self.progress, "last": json.loads(last) if last else None,
        }  # fmt: skip

    def turn(self, master: str, on: bool) -> None:
        """Turn the import on for `master`, through whose runner it fetches, or off."""
        if not self.settings.daily_category:
            raise BoardError("The config names no category of Indico for a daily import: indico.daily_category.")
        self.board.set_swarm_setting(BY, master if on else "")

    def prepare(self, swarm: str, moment: float) -> str:
        """Return what the run of recurring swarm `swarm` at `moment` starts with: the meetings of its day, once they
        are in the knowledge base, for the swarm of the import; "" for any other.
        """
        if not self.settings.daily_category or swarm != self.settings.daily_swarm:
            return ""
        user = self.board.swarm_setting(BY)
        if not user:
            raise BoardError("The daily import of Indico is off: a master turns it on, on the Master page.")
        if self.knowledge is None:
            raise BoardError("F9 AI has no knowledge base for the daily import of Indico: swarm.knowledge_dir.")
        day = date(*time.localtime(moment - BACK)[:3])  # by the daemon's clock, as the swarm's times
        return self.run(day.isoformat(), user, self.knowledge)

    def run(self, day: str, user: str, knowledge: Knowledge) -> str:
        """Add the meetings of `day`, such as 2026-12-08, to `knowledge` as `user` sees them, and return their list."""
        with self._lock:
            started = time.time()
            last: dict[str, Any] = {"day": day, "by": user, "started": started, "finished": 0.0, "error": ""}
            try:
                return self._run(day, user, knowledge, last)
            except (KnowledgeError, OSError, ValueError, KeyError, TypeError) as e:
                last["error"] = f"The meetings of {day} did not come: {e}"
                raise BoardError(last["error"]) from None
            finally:
                last["finished"] = time.time()
                self.progress = None
                self.board.set_swarm_setting(LAST, json.dumps(last))
                logger.info(f"The daily import of Indico for {day}: {last}")

    def _run(self, day: str, user: str, knowledge: Knowledge, last: dict[str, Any]) -> str:
        """Add the meetings of `day` to `knowledge` as `user` sees them, keeping in `last` how it goes, and return
        their list.
        """
        category = self.settings.daily_category
        url = f"{self.settings.url}/export/categ/{category}.json?from={day}&to={day}&detail=contributions&pretty=no"
        events = [
            event for event in json.loads(self.through(url, user).body).get("results") or [] if isinstance(event, dict)
        ]
        title = str(self._path(category, user)[-1]["title"])
        meetings: list[Meeting] = []
        skipped = 0
        failed: list[str] = []
        for event in events:
            try:
                branch = self._branch(str(event.get("categoryId") or category), user)
            except KnowledgeError as e:  # a category Indico hides, such as an institute's: its branch is unknown
                failed.append(f"{event.get('title')}: {e}")
                continue
            if branch and branch[0] in self.settings.daily_skip:
                skipped += 1
                continue
            items = [item for item in talks_of(event, pages=False)[0] if item["date"] == day]  # material alone
            if items or str((event.get("startDate") or {}).get("date") or "") == day:
                meetings.append((" / ".join(branch) or title, event, items))
        meetings.sort(key=lambda found: (found[0], str((found[1].get("startDate") or {}).get("time") or "")))
        last.update({"meetings": len(meetings), "skipped": skipped, "files": sum(len(found[2]) for found in meetings)})
        for done, (_, event, items) in enumerate(meetings):
            self.progress = {"day": day, "done": done, "meetings": len(meetings), "started": last["started"]}
            if not items:
                continue
            number = str(event.get("id") or "")
            running = knowledge.imports.get(number)
            if running is not None:
                running.join()  # the same meeting, added by another
            try:
                knowledge.add_event(number, user, "", self.settings.daily_topics, day=day, pages=False)
            except KnowledgeError as e:
                failed.append(f"{event.get('title')}: {e}")
                continue
            knowledge.imports[number].join()
        ids = knowledge.ids_of([item["url"] for _, _, items in meetings for item in items])
        waiting = knowledge.waiting_to_read(list(ids.values()))
        until = time.time() + self.read_wait
        while waiting and time.time() < until:  # the run reads Docling's text, with its tables, formulas and OCR
            self.progress = {
                "day": day, "done": len(meetings), "meetings": len(meetings), "started": last["started"],
                "reading": len(waiting),
            }  # fmt: skip
            time.sleep(self.read_poll)
            waiting = knowledge.waiting_to_read(waiting)
        last.update({"kept": len(ids), "failed": failed[:FAILED], "unread": len(waiting)})
        return index_text(day, title, self.settings, meetings, ids)

    def _path(self, category: str, user: str) -> list[dict[str, Any]]:
        """Return the path of category `category` from Home, each step with its id and title, as `user` sees it."""
        if category not in self._paths:
            info = json.loads(self.through(f"{self.settings.url}/category/{category}/info", user).body)
            self._paths[category] = [step for step in info["category"]["path"] if isinstance(step, dict)]
        return self._paths[category]

    def _branch(self, category: str, user: str) -> list[str]:
        """Return the titles of the path of category `category` below the import's category."""
        path = self._path(category, user)
        ids = [str(step["id"]) for step in path]
        below = ids.index(self.settings.daily_category) + 1 if self.settings.daily_category in ids else len(path)
        return [str(step["title"]) for step in path[below:]]


HOME = "\N{PARTY POPPER}"  # the mark of a talk with a speaker of the group's own institute


def plain(name: str) -> str:
    """Return `name` without accents, in lower case, its words split by one space: a name as people write it."""
    letters = unicodedata.normalize("NFKD", name)
    return " ".join("".join(letter for letter in letters if not unicodedata.combining(letter)).lower().split())


def is_home(affiliations: list[str], settings: IndicoConfig) -> bool:
    """Return whether one of `affiliations`, a talk's speakers', is one of `settings.daily_home`."""
    for affiliation in affiliations:
        for home in settings.daily_home:
            if plain(home) in plain(affiliation):
                return True
    return False


def home_talks(day: str, settings: IndicoConfig, meetings: list[Meeting]) -> list[str]:
    """Return a line for each talk of `day` in `meetings` with a speaker of `settings.daily_home`, with slides or
    without: its title, speakers, meeting and address.
    """
    found = []
    for _, event, _ in meetings:
        meeting = " ".join(str(event.get("title") or "").split())
        start = str((event.get("startDate") or {}).get("date") or "")[:10]
        for talk in event.get("contributions") or []:
            if not isinstance(talk, dict):
                continue
            title = " ".join(str(talk.get("title") or "").split())
            on = str((talk.get("startDate") or {}).get("date") or "")[:10] or start
            people = [
                person
                for person in talk.get("speakers") or talk.get("primaryauthors") or []
                if isinstance(person, dict)
            ]
            affiliations = [str(person.get("affiliation") or "") for person in people]
            if on != day or CANCELLED.search(title) or not is_home(affiliations, settings):
                continue
            names = ", ".join(name_of(person) for person in people)
            found.append(f"- {title} ({names}), at {meeting}, {talk.get('url') or event.get('url') or ''}")
    return found


def index_text(
    day: str,
    title: str,
    settings: IndicoConfig,
    meetings: list[Meeting],
    ids: dict[str, str],
) -> str:
    """Return the list of `meetings` of `day` in category `title`, for a run's goal: by branch, each meeting with its
    time and address, each talk of the day with a file with its speakers and the document `ids` gives it; the talks
    of a speaker of the group's own institute marked HOME, and listed first too.
    """
    when = date.fromisoformat(day)
    files = sum(len(items) for _, _, items in meetings)
    left = f", all its branches but {', '.join(settings.daily_skip)}" if settings.daily_skip else ""
    lines = [
        f"## The meetings of {title} on {when:%A} {when.day} {when:%B %Y}",
        "",
        f"From Indico's category {title}, {settings.url}/category/{settings.daily_category}/{left}: "
        f"{len(meetings)} meetings with {files} files of talks of that day. {len(ids)} of the files are in the "
        "knowledge base, as the documents named here; the others did not come.",
    ]
    homes = home_talks(day, settings, meetings)
    if homes:
        lines += [
            "", f"### Talks of speakers of {', '.join(settings.daily_home)} {HOME}", "",
            f"The group's own, with slides or not; those with slides are marked {HOME} in the list too.", *homes,
        ]  # fmt: skip
    branch = None
    for found, event, items in meetings:
        if found != branch:
            branch = found
            lines += ["", f"### {branch}"]
        start = event.get("startDate") or {}
        at = str(start.get("time") or "")[:5] if str(start.get("date") or "") == day else str(start.get("date") or "")
        lines += ["", f"**{' '.join(str(event.get('title') or '').split())}**, {at}, {event.get('url') or ''}"]
        for item in items:
            speakers = f" ({', '.join(item['authors'])})" if item["authors"] else ""
            mark = f" {HOME}" if is_home(item["affiliations"], settings) else ""
            lines.append(f"- {item['title']}{speakers}{mark}: {ids.get(item['url'], 'not in the knowledge base')}")
        if not items:
            lines.append("- no files")
    return "\n".join(lines)
