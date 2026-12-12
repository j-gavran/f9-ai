"""Recurring swarms: a swarm that opens again at the times its owner gives, such as every day at 06:00 and every
Thursday at 12:00. Each run is a subforum of its own, named by the time it is for, whose goal tells what the last run
did; one runs at a time. The final report of every run may go to a Mattermost channel, and by mail to its
subscribers: users who subscribe with their own address, and the addresses a master adds.
"""

import datetime as dt
import json
import re
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any

from f9_ai.log import logger
from f9_ai.swarm.board import Board, BoardError
from f9_ai.swarm.hub import NotFound
from f9_ai.swarm.powers import Forbidden

SETTING = "recurring"  # the setting of the whole board that keeps the recurring swarms
EVERY_DAY = "day"
DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
MAX_TIMES = 20  # times of one recurring swarm at most
NAME = re.compile(r"[a-z][a-z0-9-]{1,48}[a-z0-9]")  # its runs add -YYYYMMDD-HHMM, within a subforum's 64 characters
AT = re.compile(r"([01]\d|2[0-3]):[0-5]\d")
ADDRESS = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
RETRY_SECONDS = 300.0  # between two tries to open a run that could not open, such as while its owner's runner is down
REPORT_CHARS = 4000  # of the last run's final report in the goal of the next, at most
LEAST_MINUTES = 30.0  # of the time limit of a run once what it starts with, such as the daily import, took its time
STAMP = "%Y-%m-%d %H:%M"
FORM_KEYS = (  # what of the form for a new swarm opens each run
    "title", "description", "workdir", "crew", "budget_usd", "budget_gpu_hours", "time_limit_minutes",
    "wrap_up_percent", "run_on", "prompts", "external", "background", "mattermost", "freehand", "compact_tokens",
)  # fmt: skip


@dataclass
class Recurring:
    """A recurring swarm: what opens each of its runs, when, and who gets their final reports by mail."""

    name: str
    owner: str
    times: list[dict[str, str]]  # each {"day": "day" for every day or a weekday, "at": "HH:MM"}, by the local clock
    form: dict[str, Any]  # what opens each run, as the form for a new swarm gives it, see FORM_KEYS
    created: float
    subscribers: dict[str, str] = field(default_factory=dict)  # by user, the address their reports go to
    addresses: list[str] = field(default_factory=list)  # the addresses masters added, of no user
    paused: bool = False
    slot: float = 0.0  # the time the last run was for, opened or skipped
    last: str = ""  # the subforum of the last run
    runs: int = 0
    error: str = ""  # why the last try to open a run failed, or why a time was skipped
    tried: float = 0.0  # when a run last failed to open


def check_address(text: str) -> str:
    """Return `text`, an email address, checked; "" for none."""
    text = text.strip()
    if text and not ADDRESS.fullmatch(text):
        raise BoardError(f"An email address is such as name@example.org, not {text}.")
    return text


def check_times(times: Any) -> list[dict[str, str]]:
    """Return `times`, the times a recurring swarm runs at, checked: one to MAX_TIMES, each a day, every day or a
    weekday, and an hour HH:MM, each once.
    """
    if not isinstance(times, list) or not times:
        raise BoardError("Give the times it runs at: a day and an hour each, such as every Thursday at 12:00.")
    if len(times) > MAX_TIMES:
        raise BoardError(f"A recurring swarm runs at {MAX_TIMES} times at most, not {len(times)}.")
    found: list[dict[str, str]] = []
    for entry in times:
        given = entry if isinstance(entry, dict) else {}
        day = str(given.get("day") or "").strip().lower()
        at = str(given.get("at") or "").strip()
        if day != EVERY_DAY and day not in DAYS:
            raise BoardError(f"A day is every day or a weekday, such as thursday, not {day or 'none'}.")
        if not AT.fullmatch(at):
            raise BoardError(f"Give the hour as HH:MM, such as 12:00, not {at or 'none'}.")
        if {"day": day, "at": at} not in found:
            found.append({"day": day, "at": at})
    return found


def moments(times: list[dict[str, str]], now: float) -> list[float]:
    """Return the moments that `times` give, by the local clock, from a week before `now` to a week after, in order."""
    today = dt.datetime.fromtimestamp(now, tz=dt.UTC).astimezone().date()  # the local day
    found: set[float] = set()
    for offset in range(-7, 8):
        date = today + dt.timedelta(days=offset)
        for entry in times:
            if entry["day"] == EVERY_DAY or DAYS.index(entry["day"]) == date.weekday():
                hour, minute = entry["at"].split(":")
                found.add(dt.datetime.combine(date, dt.time(int(hour), int(minute))).timestamp())
    return sorted(found)


def latest(times: list[dict[str, str]], now: float) -> float | None:
    """Return the last moment up to `now` that `times` give, within a week."""
    found = None
    for moment in moments(times, now):
        if moment <= now:
            found = moment
    return found


def upcoming(times: list[dict[str, str]], now: float) -> float | None:
    """Return the first moment after `now` that `times` give, within a week."""
    for moment in moments(times, now):
        if moment > now:
            return moment
    return None


def times_text(times: list[dict[str, str]]) -> str:
    """Return `times` in words, such as every day at 06:00 and every Thursday at 12:00."""
    parts = []
    for entry in times:
        day = "every day" if entry["day"] == EVERY_DAY else f"every {entry['day'].capitalize()}"
        parts.append(f"{day} at {entry['at']}")
    if len(parts) == 1:
        return parts[0]
    return f"{', '.join(parts[:-1])} and {parts[-1]}"


def run_name(name: str, moment: float) -> str:
    """Return the name of the run of recurring swarm `name` for `moment`, such as hep-ml-papers-20261123-0600."""
    return f"{name}-{time.strftime('%Y%m%d-%H%M', time.localtime(moment))}"


def run_goal(entry: Recurring, last: dict[str, Any] | None, material: str = "") -> str:
    """Return the goal of the next run of `entry`: its whole description, what a run is, `material` that it starts
    with, such as the meetings of the day the daily import of Indico added, and of `last`, its last run if any, when it
    ran and the start of its final report.
    """
    lines = [
        str(entry.form.get("description") or "").strip(),
        "",
        f"This is a run of the recurring swarm {entry.name}, which runs {times_text(entry.times)}: each run is a "
        "subforum of its own, which ends when its goal is met or its time is up.",
    ]
    posted = "it is posted as it stands to the group's chat channel on Mattermost, which renders Markdown"
    mailed = "it is mailed as it stands to the subscribers of this recurring swarm, its Markdown made HTML"
    if entry.form.get("mattermost") and (entry.subscribers or entry.addresses):
        goes = f"{posted}, and {mailed.removeprefix('it is ')}"
    elif entry.form.get("mattermost"):
        goes = posted
    elif entry.subscribers or entry.addresses:
        goes = mailed
    else:
        goes = ""
    if goes:
        lines.append(
            f"Its final report is its message to the group: {goes}. Write it for the people who read it, who never "
            "see the board: open with a heading, and leave out post and task numbers, costs and how the swarm worked."
        )
    report = ""
    if last is None:
        lines.append("This is its first run.")
    else:
        started = time.strftime(STAMP, time.localtime(last["started"]))
        closed = time.strftime(STAMP, time.localtime(last["closed"])) if last["closed"] else "its end"
        lines.append(
            f"The last run, {last['forum']}, ran from {started} to {closed}. Go on from where it stopped, and do not "
            "do its work again."
        )
        report = str(last["report"] or "").strip()
        if not report:
            lines.append("It left no final report.")
    text = "\n".join(lines)
    if material:
        text += f"\n\n{material}"
    if report:
        cut = report if len(report) <= REPORT_CHARS else f"{report[: REPORT_CHARS - 4].rstrip()} ..."
        text += f"\n\nIts final report:\n\n{cut}"
    return text


def load(text: str) -> list[Recurring]:
    """Return the recurring swarms that `text`, the board's setting, keeps; one that does not read is left out."""
    try:
        found = json.loads(text) if text else []
    except json.JSONDecodeError:
        return []
    entries = []
    for item in found if isinstance(found, list) else []:
        try:
            entries.append(Recurring(**item))
        except TypeError:
            logger.warning(f"A recurring swarm of the board does not read, and is left out: {str(item)[:200]}")
    return entries


class Schedules:
    """The recurring swarms of the board, which open their runs as their times come, and their subscribers."""

    def __init__(
        self,
        board: Board,
        open_run: Callable[[str, dict[str, Any]], dict[str, Any]],
        last_run: Callable[[str], dict[str, Any] | None],
        running: Callable[[], set[str]],
        prepare: Callable[[str, float], str] | None = None,
    ) -> None:
        self.board = board
        self.open_run = open_run  # opens a subforum for its owner, as the form for a new swarm does
        self.last_run = last_run  # when a run ran, and its final report; None for one that is gone
        self.running = running  # the subforums that run now
        self.prepare = prepare  # what a recurring swarm's run at a moment starts with, such as the daily import's
        self._lock = threading.Lock()
        self._opening: set[str] = set()  # the recurring swarms whose run opens now
        self.entries = {entry.name: entry for entry in load(board.swarm_setting(SETTING))}

    def _save(self) -> None:
        """Keep the recurring swarms on the board, under the lock."""
        self.board.set_swarm_setting(SETTING, json.dumps([asdict(entry) for entry in self.entries.values()]))

    def _entry(self, name: str, user: str, master: bool = False) -> Recurring:
        """Return recurring swarm `name`, under the lock, when it is `user`'s, or any when a `master` asks."""
        entry = self.entries.get(name)
        if entry is None:
            raise NotFound(f"No recurring swarm {name}.")
        if entry.owner != user and not master:
            raise Forbidden(f"The recurring swarm {name} is not yours: only its owner or a master changes it.")
        return entry

    def add(self, owner: str, form: dict[str, Any], taken: set[str]) -> dict[str, Any]:
        """Keep recurring swarm `form["name"]` of `owner`, whose run opens as `form` says at each of `form["times"]`,
        the first at the next of them; the address of `form["email"]`, if any, subscribes its owner. Its name is no
        other recurring swarm's, nor a subforum's of `taken`. Return it as the website lists it.
        """
        name = str(form.get("name") or "").strip()
        if not NAME.fullmatch(name):
            raise BoardError(
                "A recurring swarm's name is 3 to 50 lower case letters, digits and -, starting with a letter and "
                f"ending with a letter or digit, such as hep-ml-papers: its runs add their day and hour. Not {name!r}."
            )
        times = check_times(form.get("times"))
        email = check_address(str(form.get("email") or ""))
        kept = {key: form[key] for key in FORM_KEYS if key in form}
        with self._lock:
            if name in self.entries or name in taken:
                raise BoardError(f"A swarm or a recurring swarm is called {name} already, or was: pick another name.")
            entry = Recurring(name, owner, times, kept, time.time(), {owner: email} if email else {})
            self.entries[name] = entry
            self._save()
        logger.info(f"{owner} made the recurring swarm {name}, which runs {times_text(times)}")
        return self.listed(entry, time.time())

    def edit(self, name: str, user: str, form: dict[str, Any], master: bool = False) -> dict[str, Any]:
        """Change what opens each run of recurring swarm `name` of `user`, or of anyone for a `master`, and its times,
        to those of `form`, from its next run on: a time the change puts in the past does not run. Its owner stays.
        Return it as the website lists it.
        """
        times = check_times(form.get("times"))
        with self._lock:
            entry = self._entry(name, user, master)
            entry.form = {key: form[key] for key in FORM_KEYS if key in form}
            entry.times = times
            entry.slot = max(entry.slot, time.time())
            self._save()
            return self.listed(entry, time.time())

    def details(self, name: str, master: bool = False) -> dict[str, Any]:
        """Return recurring swarm `name` for its page: as the website lists it, with what opens each run, and for a
        `master` the addresses its reports go to, each with the user who subscribed with it, "" for one a master added.
        """
        with self._lock:
            entry = self.entries.get(name)
            if entry is None:
                raise NotFound(f"No recurring swarm {name}.")
            found = {**self.listed(entry, time.time()), "form": dict(entry.form)}
            if master:
                users: dict[str, str] = {}  # by address, the first user who subscribed with it
                for user, address in sorted(entry.subscribers.items()):
                    users.setdefault(address, user)
                found["addresses"] = [
                    {"address": address, "user": users.get(address, "")}
                    for address in sorted({*entry.subscribers.values(), *entry.addresses})
                ]
            return found

    def remove(self, name: str, user: str, master: bool = False) -> None:
        """Remove recurring swarm `name` of `user`, or of anyone for a `master`: no run opens any more; its runs stay."""
        with self._lock:
            self._entry(name, user, master)
            del self.entries[name]
            self._save()
        logger.info(f"{user} removed the recurring swarm {name}")

    def pause(self, name: str, user: str, paused: bool, master: bool = False) -> None:
        """Pause recurring swarm `name` of `user`, or of anyone for a `master`, or resume it from its next time on."""
        with self._lock:
            entry = self._entry(name, user, master)
            entry.paused = paused
            if not paused:
                entry.slot = max(entry.slot, time.time())  # the times it missed while paused do not run
            self._save()

    def subscribe(self, name: str, user: str, email: str | None) -> None:
        """Send the final report of every run of recurring swarm `name` to `email` for `user`, any user of F9 AI;
        None unsubscribes them.
        """
        address = check_address(email) if email is not None else ""
        if email is not None and not address:
            raise BoardError("Give the email address that the final reports go to.")
        with self._lock:
            entry = self.entries.get(name)
            if entry is None:
                raise NotFound(f"No recurring swarm {name}.")
            if address:
                entry.subscribers[user] = address
            else:
                entry.subscribers.pop(user, None)
            self._save()

    def add_address(self, name: str, email: str) -> str:
        """Send the final report of every run of recurring swarm `name` to `email` too, as a master asks; return it."""
        address = check_address(email)
        if not address:
            raise BoardError("Give the email address that the final reports go to.")
        with self._lock:
            entry = self.entries.get(name)
            if entry is None:
                raise NotFound(f"No recurring swarm {name}.")
            if address not in entry.addresses:
                entry.addresses.append(address)
                self._save()
        return address

    def remove_address(self, name: str, email: str) -> None:
        """Send the final reports of recurring swarm `name` no more to `email`, as a master asks: whether a master
        added it or a user subscribed with it.
        """
        address = email.strip()
        with self._lock:
            entry = self.entries.get(name)
            if entry is None:
                raise NotFound(f"No recurring swarm {name}.")
            users = [user for user, theirs in entry.subscribers.items() if theirs == address]
            if address not in entry.addresses and not users:
                raise NotFound(f"The reports of {name} go to no {address}.")
            entry.addresses = [kept for kept in entry.addresses if kept != address]
            for user in users:
                del entry.subscribers[user]
            self._save()

    def subscribers(self, name: str) -> list[str]:
        """Return the addresses that the final reports of recurring swarm `name` go to, each once."""
        with self._lock:
            entry = self.entries.get(name)
            if entry is None:
                return []
            return sorted({*entry.subscribers.values(), *entry.addresses})

    def subscribed(self, user: str) -> dict[str, str]:
        """Return the recurring swarms `user` subscribed to, with the address of each: what they alone see."""
        with self._lock:
            found = {}
            for entry in self.entries.values():
                if user in entry.subscribers:
                    found[entry.name] = entry.subscribers[user]
            return found

    def run_now(self, name: str, user: str, master: bool = False) -> str:
        """Open a run of recurring swarm `name` of `user`, or of anyone for a `master`, now, in the background, as its
        owner, and return its name.
        """
        now = time.time()
        running = self.running()  # before the lock: the daemon's own lock is taken first, never inside this one
        with self._lock:
            entry = self._entry(name, user, master)
            if name in self._opening:
                raise BoardError(f"A run of {name} opens already.")
            if entry.last in running:
                raise BoardError(f"The last run of {name}, {entry.last}, still runs: one runs at a time.")
            self._opening.add(name)
        threading.Thread(target=self._open, args=(name, now), daemon=True, name=f"recurring-{name}").start()
        return run_name(name, now)

    def step(self, now: float | None = None) -> None:
        """Open the run of every recurring swarm whose time came, in a thread each: a time whose last run still runs is
        skipped, and a run that could not open is tried again every RETRY_SECONDS until its next time.
        """
        now = time.time() if now is None else now
        running = self.running()
        with self._lock:
            for entry in self.entries.values():
                if entry.paused or entry.name in self._opening:
                    continue
                moment = latest(entry.times, now)
                if moment is None or moment <= max(entry.slot, entry.created):
                    continue
                if entry.tried and now - entry.tried < RETRY_SECONDS:
                    continue
                if entry.last in running:
                    entry.slot = moment
                    entry.error = (
                        f"The run of {time.strftime(STAMP, time.localtime(moment))} was skipped: the last run, "
                        f"{entry.last}, still ran."
                    )
                    self._save()
                    logger.info(f"Recurring swarm {entry.name}: {entry.error}")
                    continue
                self._opening.add(entry.name)
                threading.Thread(
                    target=self._open, args=(entry.name, moment), daemon=True, name=f"recurring-{entry.name}"
                ).start()

    def _open(self, name: str, moment: float) -> None:
        """Open the run of recurring swarm `name` for `moment`, as its owner, and keep how it went."""
        try:
            with self._lock:
                entry = self.entries.get(name)
                if entry is None:
                    return
                owner, form, last = entry.owner, dict(entry.form), entry.last
            run = run_name(name, moment)
            if run in self.board.forum_names():  # opened before the board kept so, such as by a daemon that stopped
                forum = run
            else:
                try:
                    material = self.prepare(name, moment) if self.prepare is not None else ""
                    limit = float(form.get("time_limit_minutes") or 0)
                    if material and limit:  # the time it took counts: the run ends at its time plus its limit
                        form["time_limit_minutes"] = max(limit - (time.time() - moment) / 60, LEAST_MINUTES)
                    goal = run_goal(entry, self.last_run(last) if last else None, material)
                    forum = self.open_run(owner, {**form, "name": run, "description": goal, "recurring": name})["forum"]
                except Exception as e:  # noqa: BLE001  a run that does not open is tried again, and the website says why
                    with self._lock:
                        entry.error, entry.tried = f"The run of {run} did not open: {e}", time.time()
                        self._save()
                    logger.warning(f"Recurring swarm {name}: {entry.error}")
                    return
            with self._lock:
                entry.slot, entry.last, entry.runs = moment, forum, entry.runs + 1
                entry.error, entry.tried = "", 0.0
                self._save()
            logger.info(f"Recurring swarm {name} opened its run {forum}")
        finally:
            with self._lock:
                self._opening.discard(name)

    def listed(self, entry: Recurring, now: float) -> dict[str, Any]:
        """Return `entry` as the website lists it, with the Mattermost channel its runs post their reports to and how
        many addresses they are mailed to, without those addresses: each user sees their own alone.
        """
        return {
            "name": entry.name, "owner": entry.owner, "title": str(entry.form.get("title") or ""),
            "times": entry.times, "when": times_text(entry.times), "paused": entry.paused,
            "next": None if entry.paused else upcoming(entry.times, max(now, entry.slot)), "last": entry.last,
            "runs": entry.runs, "error": entry.error, "channel": str(entry.form.get("mattermost") or ""),
            "subscribers": len({*entry.subscribers.values(), *entry.addresses}),
            "background": bool(entry.form.get("background")), "freehand": bool(entry.form.get("freehand")),
            "created": entry.created,
            "opening": entry.name in self._opening,
        }  # fmt: skip

    def listing(self) -> list[dict[str, Any]]:
        """Return the recurring swarms as the website lists them, by name."""
        now = time.time()
        with self._lock:
            return [self.listed(entry, now) for entry in sorted(self.entries.values(), key=lambda found: found.name)]
