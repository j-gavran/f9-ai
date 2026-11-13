"""The pcs the users reserve: a user who needs the GPU of a pc keeps the swarm off it for a while, from now on or from
a time to come.

A user reserves a pc on the Compute page of the website, from now or from a day and hour they pick on its calendar, up
to AHEAD_DAYS ahead, until another they pick, such as from 23:00 today until 08:00 tomorrow, up to MOST_MINUTES later;
or complains of the swarm's use of its GPU
with `f9-swarm complain --pc N`, which reserves it from now for COMPLAINT_MINUTES: the same reservation either way.
While a reservation holds, its pc is out of every model, as one a master took out of every model, and more: the
swarm's servers on it stop, the agents on them go on on other pcs, and a server that runs there all the same, such as
one that was loading as the reservation began, is stopped too. A user's reservations of one pc that overlap or meet
are one; they, or a master, release one early, or cancel one to come. Once it ends, the pc is the swarm's again as any
other: a server starts on it only while its GPU is free, with no one else's job on it, and gives the GPU up to any job
that starts.
"""

import json
import re
import secrets
import time
from dataclasses import asdict, dataclass
from typing import Any

SETTING = "reservations"  # the setting of the whole board that keeps them
KIND = "reservation"  # the kind of the board's events that keep who reserved and released which pc
COMPLAINT_MINUTES = 30  # what `f9-swarm complain` reserves a pc for
MOST_MINUTES = 7 * 24 * 60  # the longest reservation: a week
AHEAD_DAYS = 30  # how far ahead a reservation may start


@dataclass(frozen=True)
class Reservation:
    """Reservation `id` of pc `pc` by `user`: the swarm stays off the pc from `since` until `until`, in seconds since
    1970.
    """

    id: str
    pc: str
    user: str
    since: float
    until: float


def load(text: str) -> list[Reservation]:
    """Return the reservations of the JSON `text`, none when it is empty or not theirs."""
    try:
        data = json.loads(text or "[]")
    except ValueError:
        return []
    found = []
    for item in data if isinstance(data, list) else []:
        try:
            ident, pc, user = str(item.get("id") or secrets.token_hex(4)), str(item["pc"]), str(item["user"])
            found.append(Reservation(ident, pc, user, float(item["since"]), float(item["until"])))
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
    return found


def dump(reservations: list[Reservation]) -> str:
    """Return `reservations` as JSON, for the board."""
    return json.dumps([asdict(reservation) for reservation in reservations], sort_keys=True)


def current(reservations: list[Reservation], now: float) -> list[Reservation]:
    """Return those of `reservations` that hold at `now`, the earliest end first."""
    return sorted((found for found in reservations if found.since <= now < found.until), key=lambda found: found.until)


def ahead(reservations: list[Reservation], now: float) -> list[Reservation]:
    """Return those of `reservations` not over at `now`, those that hold and those to come: the earliest start first."""
    return sorted((found for found in reservations if now < found.until), key=lambda found: (found.since, found.until))


def reserve(
    reservations: list[Reservation], pc: str, user: str, since: float, until: float, now: float
) -> tuple[list[Reservation], Reservation]:
    """Return `reservations` with the reservation of pc `pc` by `user` from `since` until `until`, and without those
    over at `now`; and that reservation, which takes in every reservation of `user` of `pc` that it overlaps or meets:
    from the earliest start of them to the latest end.
    """
    kept = ahead(reservations, now)
    joined = [
        found
        for found in kept
        if (found.pc, found.user) == (pc, user) and found.since <= until and since <= found.until
    ]
    made = Reservation(
        joined[0].id if joined else secrets.token_hex(4), pc, user,
        min([since, *(found.since for found in joined)]), max([until, *(found.until for found in joined)]),
    )  # fmt: skip
    return [*(found for found in kept if found not in joined), made], made


def release(reservations: list[Reservation], ident: str, now: float) -> tuple[list[Reservation], Reservation] | None:
    """Return `reservations` without reservation `ident`, nor those over at `now`, and that reservation; None when it
    is not among those not over.
    """
    kept = ahead(reservations, now)
    found = next((found for found in kept if found.id == ident), None)
    return None if found is None else ([other for other in kept if other is not found], found)


def next_of(reservations: list[Reservation], pc: str, user: str, now: float) -> Reservation | None:
    """Return the reservation of pc `pc` by `user` that holds at `now`, else their next one; None without one."""
    return next((found for found in ahead(reservations, now) if (found.pc, found.user) == (pc, user)), None)


def minutes_of(value: Any) -> float:
    """Return `value` as the minutes of a reservation, 1 to MOST_MINUTES; ValueError when it is none."""
    try:
        minutes = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"A pc is reserved for a number of minutes, not {value!r}.") from None
    if not 1 <= minutes <= MOST_MINUTES:
        raise ValueError(f"A pc is reserved for 1 minute to {MOST_MINUTES // 1440} days, not {minutes:g} minutes.")
    return minutes


def start_of(value: Any, now: float) -> float:
    """Return when a reservation asked to start at `value`, in seconds since 1970, starts: at `now` for none, or for a
    time past; ValueError for one more than AHEAD_DAYS ahead, or for no time.
    """
    if value is None or value == "":
        return now
    try:
        start = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"A reservation starts at a time, in seconds since 1970, not {value!r}.") from None
    if start > now + AHEAD_DAYS * 86400:
        raise ValueError(f"A pc is reserved at most {AHEAD_DAYS} days ahead.")
    return max(start, now)


def times_of(start: Any, minutes: Any, end: Any, now: float) -> tuple[float, float]:
    """Return when a reservation asked for holds, from and until, in seconds since 1970: from `start`, see `start_of`;
    until `end` when it is given, such as from 23:00 today until 08:00 tomorrow, else for `minutes`, see `minutes_of`.
    ValueError for an end not a minute after the start at least, or more than MOST_MINUTES after it.
    """
    since = start_of(start, now)
    if end is None or end == "":
        return since, since + 60 * minutes_of(minutes)
    try:
        until = float(end)
    except (TypeError, ValueError):
        raise ValueError(f"A reservation ends at a time, in seconds since 1970, not {end!r}.") from None
    if not 60 <= until - since <= 60 * MOST_MINUTES:
        raise ValueError(f"A reservation ends 1 minute to {MOST_MINUTES // 1440} days after it starts, and after now.")
    return since, until


def pc_of(pcs: dict[str, str], text: str) -> str:
    """Return the pc of `pcs`, each name with its ssh address, that `text` names: by its name, such as pc12, by its
    address, such as f9pc12.ijs.si or f9pc12, or by its number, such as 12, or 2 for pc02. ValueError when it names
    none of them.
    """
    text = text.strip()
    for name, address in pcs.items():
        if text in (name, address, address.split(".")[0]):
            return name
    if text.isdigit():
        numbered = [name for name in pcs if (found := re.search(r"(\d+)$", name)) and int(found[1]) == int(text)]
        if len(numbered) == 1:
            return numbered[0]
    raise ValueError(f"{text or 'No pc'} is not a GPU pc of the swarm: {', '.join(pcs) or 'it has none'}.")


def when(moment: float, day: float | None = None) -> str:
    """Return the time `moment` for people, by the local clock: 16:45 on the day of `day`, by default today; Sat 14 Nov
    16:45 on another day.
    """
    on = time.localtime(time.time() if day is None else day)
    found = time.localtime(moment)
    same = (found.tm_year, found.tm_yday) == (on.tm_year, on.tm_yday)
    return time.strftime("%H:%M" if same else "%a %d %b %H:%M", found)


def span_text(reservation: Reservation, now: float | None = None) -> str:
    """Return when `reservation` holds, for people: until 16:45 when it holds at `now`, by default now; else from Sat 14
    Nov 09:00 until 17:00.
    """
    now = time.time() if now is None else now
    if reservation.since <= now:
        return f"until {when(reservation.until, now)}"
    return f"from {when(reservation.since, now)} until {when(reservation.until, reservation.since)}"


def held_text(reservation: Reservation, now: float | None = None) -> str:
    """Return who reserved the pc of `reservation`, and when, for people: jang reserved pc12 until 16:45."""
    return f"{reservation.user} reserved {reservation.pc} {span_text(reservation, now)}"


def reserved_lines(found: dict[str, Any], now: float | None = None) -> list[str]:
    """Return what the swarm does for a reservation the daemon made, `found` as its answer gives it, for people: it
    keeps off the pc while the reservation holds, its servers there stop, and it uses the pc again once its GPU is free.
    """
    now = time.time() if now is None else now
    reservation = Reservation(**found["reservation"])
    pc, span = reservation.pc, span_text(reservation, now)
    if reservation.since > now:
        lines = [
            f"The swarm keeps off {pc} {span}: it starts nothing there then, and its servers there stop as it begins."
        ]
    else:
        lines = [f"The swarm keeps off {pc} {span}: it starts nothing there."]
    if found["servers"] and found["asked"]:
        lines.append(f"Its servers there stop now: {', '.join(found['servers'])}. Their agents go on on other pcs.")
    elif found["servers"]:
        lines.append(
            f"Its servers there, {', '.join(found['servers'])}, stop once idle, or as a job of yours takes the GPU: no "
            "runner reaches the pcs now to stop them at once."
        )
    lines.append(f"Then it uses {pc} again only once its GPU is free.")
    return lines
