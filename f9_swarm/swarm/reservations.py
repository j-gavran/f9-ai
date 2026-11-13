"""The pcs the users reserve: a user who needs the GPU of a pc keeps the swarm off it, from now on, for a while.

A user reserves a pc on the Compute page of the website, for as long as they choose, up to MOST_MINUTES; or complains
of the swarm's use of its GPU with `f9-swarm complain --pc N`, which reserves it for COMPLAINT_MINUTES: the same
reservation either way. A reserved pc is out of every model, as one a master took out of every model, and more: the
swarm's servers on it stop at once, the agents on them go on on other pcs, and a server that runs there all the same,
such as one that was loading as the pc was reserved, is stopped too. A user who reserves a pc they hold already keeps
it until the later end; they, or a master, release it early. Once it ends, the pc is the swarm's again as any other:
a server starts on it only while its GPU is free, with no one else's job on it, and gives the GPU up to any job that
starts.
"""

import json
import re
import time
from dataclasses import asdict, dataclass
from typing import Any

SETTING = "reservations"  # the setting of the whole board that keeps them
KIND = "reservation"  # the kind of the board's events that keep who reserved and released which pc
COMPLAINT_MINUTES = 30  # what `f9-swarm complain` reserves a pc for
MOST_MINUTES = 7 * 24 * 60  # the longest reservation: a week


@dataclass(frozen=True)
class Reservation:
    """The reservation of pc `pc` by `user`: the swarm stays off it from `since` until `until`, in seconds since 1970."""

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
            found.append(Reservation(str(item["pc"]), str(item["user"]), float(item["since"]), float(item["until"])))
        except (KeyError, TypeError, ValueError):
            continue
    return found


def dump(reservations: list[Reservation]) -> str:
    """Return `reservations` as JSON, for the board."""
    return json.dumps([asdict(reservation) for reservation in reservations], sort_keys=True)


def current(reservations: list[Reservation], now: float) -> list[Reservation]:
    """Return those of `reservations` that hold at `now`, the earliest end first."""
    return sorted((found for found in reservations if found.since <= now < found.until), key=lambda found: found.until)


def reserve(
    reservations: list[Reservation], pc: str, user: str, minutes: float, now: float
) -> tuple[list[Reservation], Reservation]:
    """Return `reservations` with that of pc `pc` by `user` for `minutes` from `now`, and without those over; and
    that reservation, which lasts until the later end when `user` holds `pc` already.
    """
    kept = current(reservations, now)
    held = next((found for found in kept if (found.pc, found.user) == (pc, user)), None)
    made = Reservation(pc, user, held.since if held else now, max(now + 60 * minutes, held.until if held else 0.0))
    return [*(found for found in kept if found is not held), made], made


def release(reservations: list[Reservation], pc: str, user: str, now: float) -> list[Reservation] | None:
    """Return `reservations` without the reservation of pc `pc` by `user`, nor those over at `now`; None when `user`
    holds no reservation of `pc` now.
    """
    kept = current(reservations, now)
    left = [found for found in kept if (found.pc, found.user) != (pc, user)]
    return left if len(left) < len(kept) else None


def minutes_of(value: Any) -> float:
    """Return `value` as the minutes of a reservation, 1 to MOST_MINUTES; ValueError when it is none."""
    try:
        minutes = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"A pc is reserved for a number of minutes, not {value!r}.") from None
    if not 1 <= minutes <= MOST_MINUTES:
        raise ValueError(f"A pc is reserved for 1 minute to {MOST_MINUTES // 1440} days, not {minutes:g} minutes.")
    return minutes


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


def when(moment: float, now: float | None = None) -> str:
    """Return the time `moment` for people, by the local clock: 16:45 today, Sat 14 Nov 16:45 another day."""
    today = time.localtime(time.time() if now is None else now)
    found = time.localtime(moment)
    same = (found.tm_year, found.tm_yday) == (today.tm_year, today.tm_yday)
    return time.strftime("%H:%M" if same else "%a %d %b %H:%M", found)


def held_text(reservation: Reservation, now: float | None = None) -> str:
    """Return who holds the pc of `reservation`, and until when, for people: jang reserved pc12 until 16:45."""
    return f"{reservation.user} reserved {reservation.pc} until {when(reservation.until, now)}"


def reserved_lines(found: dict[str, Any]) -> list[str]:
    """Return what the swarm does for a reservation the daemon made, `found` as its answer gives it, for people: it
    keeps off the pc until its end, its servers there stop, and it uses the pc again once its GPU is free.
    """
    pc, until = found["reservation"]["pc"], when(found["reservation"]["until"])
    lines = [f"The swarm keeps off {pc} until {until}: it starts nothing there."]
    if found["servers"] and found["asked"]:
        lines.append(f"Its servers there stop now: {', '.join(found['servers'])}. Their agents go on on other pcs.")
    elif found["servers"]:
        lines.append(
            f"Its servers there, {', '.join(found['servers'])}, stop once idle, or as a job of yours takes the GPU: no "
            "runner reaches the pcs now to stop them at once."
        )
    lines.append(f"Then it uses {pc} again only once its GPU is free.")
    return lines
