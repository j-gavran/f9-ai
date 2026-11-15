"""What the Claude login of a user has left of its subscription, as Anthropic counts it, and what that leaves the swarm.

A Claude subscription has limits in two windows: the 5 hours since its first request, and the week, with a weekly
share of its own for a model such as Fable. A pledge of a Claude account gives the swarm all of each 5 hours, and a
share of the week, half unless its user says otherwise: the daemon's pool starts no agent on the login once the swarm
itself used that share of the week, or of the weekly share of the agent's model, whatever its user used. Agents that
run go on, and may pass it a little. Anthropic says what the whole account used, not who used it: the daemon counts
the swarm's part itself, see `attribute`. The user's own use stops the swarm only once the week is all used.

Once the subscription is spent, a limit met until it resets, Claude Code goes on on extra usage, which Anthropic bills
by the token while the account has it on; on a key of Anthropic's API, every token is paid. Of that, the swarm spends
at most the dollars a day its user pledges, none unless they say: the pool gives each agent on the login a part of
what is left of the day's, EXTRA_SHARE of them at most, in EXTRA_VARIABLE of its environment, and the agent's session
stops itself once it spent it, as at a limit; it may pass it by the request it is in.

The runner of a user who pledges Claude reads the subscription every QUOTA_SECONDS, with the access token of their
Claude Code login where Claude Code keeps it, which it never renews; it tells the daemon the percentages used, when
their windows reset and what the account spent of extra usage, never the token. Anthropic answers a client about 30
times an hour, the user's own tools such as `/usage` among them, and keeps one that asked more waiting for an hour: so
the runner asks rarely, and waits an hour once refused.

An agent whose session meets a limit it may not go past ends with LIMIT_EXIT and leaves the limit in LIMIT_FILE of its
TMPDIR: its runner tells the daemon, which knows the subscription spent until the limit resets, and the task goes back
to open, as none of its runs failed.
"""

import json
import os
import threading
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from f9_swarm.agents.claude import UsageLimit

USAGE_URL = "https://api.anthropic.com/api/oauth/usage"  # what Claude Code's /usage reads
BETA = "oauth-2025-04-20"  # the beta of Anthropic's API that takes a login's token
CLIENT = "quota-reader/1.0"  # the User-Agent of the readings
QUOTA_SECONDS = 600.0  # how often a runner reads its user's quota
SOON_SECONDS = 180.0  # the least time between two readings, as when an agent met the limit
REFUSED_SECONDS = 3600.0  # how long a runner waits once Anthropic refused to answer: it counts the requests of an hour
HOLD_SECONDS = 1800.0  # how long a login's subscription counts as spent after an agent met its limit, when nothing says
LIMIT_EXIT = 75  # the exit code of an agent's process that met a limit of its Claude login it may not go past
LIMIT_FILE = "usage-limit.json"  # in the TMPDIR of that process: the limit it met, for its runner
EXTRA_VARIABLE = "F9_SWARM_EXTRA_USD"  # the dollars an agent may pay on top of its login's subscription, as given
EXTRA_SHARE = 0.25  # of a login's dollars a day of extra usage, the most one agent gets: so that several share them
CENT = 0.01  # less than this left of the dollars of extra usage is none
FIVE_HOURS = "five_hour"  # the window of the 5 hours, all of which the swarm may use
WINDOWS = (FIVE_HOURS, "seven_day")  # the windows that count for every model; a model's weekly share, for its own
SHARES = {"seven_day_opus": "opus", "seven_day_sonnet": "sonnet"}  # Anthropic's windows of a model's weekly share
NAMES = {
    "five_hour": "5-hour", "seven_day": "weekly", "seven_day_overage_included": "weekly", "overage": "extra usage",
}  # fmt: skip


class QuotaError(RuntimeError):
    """Anthropic did not say what a login used of its quota; `refused` when it asked to wait."""

    def __init__(self, text: str, refused: bool = False) -> None:
        super().__init__(text)
        self.refused = refused


def name_of(window: str) -> str:
    """Return how the website names `window`: 5-hour, weekly, or the weekly share of a model, such as Fable weekly."""
    share = SHARES.get(window, window)
    return NAMES.get(window) or (f"{share.title()} weekly" if share else "")


def credentials() -> Path:
    """Return the file where Claude Code keeps its login here, as Claude Code finds it."""
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / ".credentials.json"


def keyed() -> bool:
    """Return whether Claude Code runs on a key of Anthropic's API here, which pays every token: no subscription."""
    return bool(os.environ.get("ANTHROPIC_API_KEY"))


def access_token(now: float) -> tuple[str | None, str]:
    """Return the access token of the Claude login here, or None and why there is none to read its quota with."""
    if os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
        return os.environ["CLAUDE_CODE_OAUTH_TOKEN"], ""
    try:
        login = json.loads(credentials().read_text()).get("claudeAiOauth")
    except (OSError, ValueError, AttributeError):
        login = None
    token = login.get("accessToken") if isinstance(login, dict) else None
    if not isinstance(token, str) or not token:
        return None, "Claude Code is not logged in here"
    expires = login.get("expiresAt") if isinstance(login, dict) else None
    if isinstance(expires, int | float) and expires / 1000 < now + 60:
        return None, "the token of the login expired: Claude Code renews it when it runs next"
    return token, ""


def fetch(token: str) -> dict[str, Any]:
    """Return what Anthropic says the login of `token` used of its quota: its answer to Claude Code's /usage."""
    headers = {"Authorization": f"Bearer {token}", "anthropic-beta": BETA, "User-Agent": CLIENT}
    try:
        response = httpx.get(USAGE_URL, headers=headers, timeout=10)
    except httpx.HTTPError as e:
        raise QuotaError(f"Anthropic does not answer: {type(e).__name__}") from None
    if response.status_code == 429:
        raise QuotaError("Anthropic asks to wait: the quota was read too often this hour", refused=True)
    if response.status_code != 200:
        raise QuotaError(f"Anthropic answered HTTP {response.status_code}")
    try:
        data = response.json()
    except ValueError:
        raise QuotaError("Anthropic's answer is no JSON") from None
    if not isinstance(data, dict):
        raise QuotaError("Anthropic's answer is no object")
    return data


def moment(text: Any) -> float:
    """Return the time that ISO `text` says, in seconds since the epoch; 0 when it says none."""
    if not isinstance(text, str) or not text:
        return 0.0
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def extra_of(data: dict[str, Any]) -> dict[str, Any] | None:
    """Return what Anthropic's answer `data` says of the account's extra usage: whether it is on, which it is not while
    it cannot pay, and of the month, its cap and what it spent, in dollars, None when not said; None when the answer
    says nothing of it. Anthropic counts them in cents.
    """
    extra = data.get("extra_usage")
    if not isinstance(extra, dict):
        return None

    def dollars(cents: Any) -> float | None:
        return float(cents) / 100 if isinstance(cents, int | float) and not isinstance(cents, bool) else None

    currency = extra.get("currency")
    return {
        "enabled": extra.get("is_enabled") is True, "limit": dollars(extra.get("monthly_limit")),
        "used": dollars(extra.get("used_credits")), "currency": currency if isinstance(currency, str) else "",
    }  # fmt: skip


def parse(data: dict[str, Any], now: float) -> dict[str, Any]:
    """Return the reading of Anthropic's answer `data`, read at `now`, as the daemon keeps it: of each window that
    counts, the percent of it used and when it resets; and the account's extra usage.
    """
    windows: dict[str, dict[str, float]] = {}

    def keep(name: str, used: Any, resets: Any) -> None:
        if isinstance(used, int | float) and not isinstance(used, bool):
            windows[name] = {"pct": float(used), "resets": moment(resets)}

    for key in (*WINDOWS, *SHARES):
        window = data.get(key)
        if isinstance(window, dict):
            keep(SHARES.get(key, key), window.get("utilization"), window.get("resets_at"))
    limits = data.get("limits")
    for limit in limits if isinstance(limits, list) else []:  # the weekly shares of models, such as Fable's
        if isinstance(limit, dict) and limit.get("kind") == "weekly_scoped":
            scope = limit.get("scope")
            model = scope.get("model") if isinstance(scope, dict) else None
            name = str(model.get("display_name") or "").strip().lower() if isinstance(model, dict) else ""
            if name:
                keep(name, limit.get("percent"), limit.get("resets_at"))
    return {"read": now, "windows": windows, "extra": extra_of(data), "error": ""}


def attribute(kept: dict[str, Any], reading: dict[str, Any], ran: bool) -> dict[str, Any]:
    """Return what the swarm used of each weekly window of a login, `kept` as it was with the percent of the account
    it last saw, after `reading`: the rise of each window since, the swarm's when an agent of the swarm ran on the login
    since the last reading, `ran`, and its user's own otherwise. A rise in which both used counts as the swarm's: it
    stops the swarm a little early, never late. A window that reset counts again from nothing.
    """
    found = {}
    for name, window in (reading.get("windows") or {}).items():
        if name == FIVE_HOURS:
            continue  # all of each 5 hours are the swarm's
        used, resets = float(window["pct"]), float(window.get("resets") or 0)
        before = kept.get(name) or {}
        same = bool(before) and abs(float(before.get("resets") or 0) - resets) < 3600  # of the same week
        seen = float(before.get("seen") or 0) if same else 0.0
        swarm = float(before.get("swarm") or 0) if same else 0.0
        rise = max(0.0, used - seen)
        found[name] = {"seen": used, "swarm": round(swarm + (rise if ran else 0.0), 3), "resets": resets}
    return found


def clock(when: float, now: float) -> str:
    """Return `when` as the website and the logs say it: its time of day, with its weekday when it is not soon."""
    return time.strftime("%H:%M" if when - now < 20 * 3600 else "%a %H:%M", time.localtime(when))


def counted(reading: dict[str, Any] | None, family: str, now: float) -> list[tuple[str, float, float]]:
    """Return the windows of `reading` that count for a model of `family` now, as (name, percent used, reset): the 5
    hours, the week, and the weekly share of the model; a window that reset counts no more.
    """
    found = []
    for name, window in ((reading or {}).get("windows") or {}).items():
        used, resets = float(window["pct"]), float(window.get("resets") or 0)
        if (name in WINDOWS or name in family) and (not resets or resets > now):
            found.append((name, used, resets))
    return found


def active(limit: dict[str, Any] | None, family: str, now: float) -> bool:
    """Return whether `limit`, which an agent on a login met, holds for a model of `family` now: until it resets, of
    the 5 hours or the week for every model, of a model's weekly share for that model.
    """
    return limit is not None and now < float(limit["until"]) and str(limit.get("share") or "") in family


def spent(reading: dict[str, Any] | None, limit: dict[str, Any] | None, family: str, now: float) -> str | None:
    """Return why the subscription of a login is spent for a model of `family` now, None while it has some left: a
    limit that an agent on it met, `limit`, until it resets; a window of `reading` all used, until it resets: the 5
    hours, the week, or the weekly share of the model; or a key of Anthropic's API, which has none.
    """
    if (reading or {}).get("key"):
        return "it runs on a key of Anthropic's API, which pays every token"
    if limit is not None and active(limit, family, now):
        window = name_of(str(limit.get("window") or ""))
        return f"it met its {f'{window} ' if window else ''}limit, until {clock(float(limit['until']), now)}"
    for name, used, resets in counted(reading, family, now):
        if used >= 100:
            return f"its {name_of(name)} limit is used up{f', until {clock(resets, now)}' if resets else ''}"
    return None


def cannot_pay(reading: dict[str, Any] | None, limit: dict[str, Any] | None, family: str, now: float) -> str:
    """Return why extra usage cannot pay for a model of `family` on a login whose subscription is spent, "" when it
    may: Anthropic refused it to an agent at the limit it met, `limit`; or `reading` says it is off for the account, or
    spent for the month.
    """
    if limit is not None and active(limit, family, now) and limit.get("extra") is not True:
        return "Anthropic refused it extra usage"
    extra = (reading or {}).get("extra")
    if not isinstance(extra, dict) or (reading or {}).get("key"):
        return ""
    if not extra.get("enabled"):
        return "extra usage is off for its account"
    if extra.get("limit") is not None and extra.get("used") is not None and extra["used"] >= extra["limit"]:
        return f"its account spent the ${extra['limit']:g} of extra usage of its month"
    return ""


def blocked(
    reading: dict[str, Any] | None, limit: dict[str, Any] | None, share: float, family: str, now: float,
    extra: float = 0.0, no_extra: str = "", swarm: dict[str, Any] | None = None,
) -> str | None:  # fmt: skip
    """Return why a login takes no agent on a model of `family` now, None when it does: its subscription is spent, see
    `spent`, and the agent may pay nothing on top of it, its `extra` dollars none, for `no_extra`, or the account's
    extra usage refused, see `cannot_pay`; or the swarm itself used `share` percent or more of the week, or of the
    weekly share of the model, as `swarm` counts it (see `attribute`), until it resets. Of the 5 hours, the swarm may
    use all.
    """
    out = spent(reading, limit, family, now)
    if out is not None:
        why = cannot_pay(reading, limit, family, now)
        if extra >= CENT and not why:
            return None  # on extra usage, or on a key
        return f"{out}, and {why or no_extra or 'its user pledges no extra usage'}"
    for name, _, resets in counted(reading, family, now):
        mine = float(((swarm or {}).get(name) or {}).get("swarm") or 0)
        if name != FIVE_HOURS and mine >= share:
            until = f", until {clock(resets, now)}" if resets else ""
            return f"the swarm's {name_of(name)} use is at {mine:g}%, and it stops at {share:g}%{until}"
    return None


def hold(told: dict[str, Any] | None, now: float) -> dict[str, Any]:
    """Return until when a login's subscription counts as spent after one of its agents met the limit `told`, which
    may say nothing: until the limit resets, or HOLD_SECONDS when it does not say when; and whether the agent stopped
    itself at what it could pay of extra usage, which goes on for others, `extra`, or Anthropic refused it more.
    """
    told = told or {}
    window = str(told.get("window") or "")
    resets = told.get("resets")
    until = now + HOLD_SECONDS
    if isinstance(resets, int | float) and not isinstance(resets, bool) and float(resets) > now:
        until = float(resets)
    return {
        "window": window,
        "share": SHARES.get(window, ""),
        "until": until,
        "since": now,
        "extra": told.get("extra") is True,
    }


def allowance() -> float | None:
    """Return the dollars this process may pay on top of its Claude login's subscription, as its pool gave them in
    EXTRA_VARIABLE; None outside the swarm, such as a session of its user's own, which has no cap of its own.
    """
    try:
        given = float(os.environ[EXTRA_VARIABLE])
    except (KeyError, ValueError):
        return None
    return max(0.0, given) if given == given else 0.0


def tell(limit: UsageLimit) -> bool:
    """Leave `limit` in the TMPDIR of this process, for its runner to tell the daemon; return whether it could."""
    folder = os.environ.get("TMPDIR")
    if not folder or not Path(folder).is_dir():
        return False
    try:
        (Path(folder) / LIMIT_FILE).write_text(
            json.dumps({"window": limit.window, "resets": limit.resets, "extra": limit.extra, "text": str(limit)[:500]})
        )
    except OSError:
        return False
    return True


def told(folder: Path) -> dict[str, Any] | None:
    """Return the usage limit that the process whose TMPDIR is `folder` left there, None when it left none."""
    try:
        found = json.loads((folder / LIMIT_FILE).read_text())
    except (OSError, ValueError):
        return None
    return found if isinstance(found, dict) else None


class QuotaReader:
    """The quota of the Claude login of a runner's user, read from Anthropic every QUOTA_SECONDS."""

    def __init__(self, ask: Callable[[str], dict[str, Any]] | None = None) -> None:
        self.ask = ask  # how it asks Anthropic, `fetch` unless given
        self.reading: dict[str, Any] | None = None  # the latest; after a failure, what it knew before, with why
        self.next_at = 0.0  # when it reads again
        self.asked = 0.0  # when it last asked Anthropic
        self.refused = 0.0  # until when Anthropic asked it to wait
        self.busy = False

    def soon(self) -> None:
        """Read again as soon as Anthropic may be asked: an agent met the login's limit."""
        self.next_at = max(self.refused, min(self.next_at, self.asked + SOON_SECONDS))

    def read(self, now: float) -> None:
        """Read the quota now, and keep it; or keep what it knew before, with why it could not read it."""
        if keyed():  # every token is paid: nothing to read
            self.reading = {"read": now, "windows": {}, "extra": None, "key": True, "error": ""}
            self.next_at = now + QUOTA_SECONDS
            return
        token, why = access_token(now)
        try:
            if token is None:
                raise QuotaError(why)
            self.asked = now
            self.reading = parse((self.ask or fetch)(token), now)
            self.next_at = now + QUOTA_SECONDS
        except QuotaError as e:
            self.reading = {**(self.reading or {"read": 0.0, "windows": {}}), "error": str(e)}
            self.next_at = now + (REFUSED_SECONDS if e.refused else QUOTA_SECONDS)
            if e.refused:
                self.refused = self.next_at

    def start(self) -> None:
        """Read the quota in the background when it is time: the runner's poll never waits for Anthropic."""
        if self.busy or time.time() < self.next_at:
            return
        self.busy = True

        def run() -> None:
            try:
                self.read(time.time())
            finally:
                self.busy = False

        threading.Thread(target=run, daemon=True, name="quota").start()
