"""What the Claude login of a user has left of its quota, as Anthropic counts it, and what that leaves the swarm.

A pledge of a Claude account gives the swarm a share of its quota, half unless its user says otherwise: the daemon's
pool starts no agent on the login while that share or more is used of the 5-hour window, of the week, or of the weekly
share of the agent's model, such as Fable's. Agents that run go on, and may pass it a little. Anthropic counts one
quota per account, so the user's own use counts too: what the swarm leaves is theirs.

The runner of a user who pledges Claude reads the quota every QUOTA_SECONDS, with the access token of their Claude
Code login where Claude Code keeps it, which it never renews; it tells the daemon the percentages used and when their
windows reset, never the token. Anthropic answers a client about 30 times an hour, the user's own tools such as
`/usage` among them, and keeps one that asked more waiting for an hour: so the runner asks rarely, and waits an hour
once refused.

An agent whose session meets the limit ends with LIMIT_EXIT and leaves the limit in LIMIT_FILE of its TMPDIR: its
runner tells the daemon, which starts no agent on the login until the limit resets, and the task goes back to open, as
none of its runs failed.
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
HOLD_SECONDS = 1800.0  # how long a login takes no agent after one met its limit, when nothing says until when
LIMIT_EXIT = 75  # the exit code of an agent's process that met the usage limit of its Claude login
LIMIT_FILE = "usage-limit.json"  # in the TMPDIR of that process: the limit it met, for its runner
WINDOWS = ("five_hour", "seven_day")  # the windows that count for every model; a model's weekly share, for its own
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


def access_token(now: float) -> tuple[str | None, str]:
    """Return the access token of the Claude login here, or None and why there is none to read its quota with."""
    if os.environ.get("ANTHROPIC_API_KEY"):
        return None, "Claude Code runs on a key of Anthropic's API here, which has no quota of a login"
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


def parse(data: dict[str, Any], now: float) -> dict[str, Any]:
    """Return the reading of Anthropic's answer `data`, read at `now`, as the daemon keeps it: of each window that
    counts, the percent of it used and when it resets.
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
    return {"read": now, "windows": windows, "error": ""}


def clock(when: float, now: float) -> str:
    """Return `when` as the website and the logs say it: its time of day, with its weekday when it is not soon."""
    return time.strftime("%H:%M" if when - now < 20 * 3600 else "%a %H:%M", time.localtime(when))


def blocked(
    reading: dict[str, Any] | None, limit: dict[str, Any] | None, share: float, family: str, now: float
) -> str | None:
    """Return why a login takes no agent on a model of `family` now, None when it does: a usage limit that an agent
    of it met, `limit`, until it resets; or a window of `reading` with `share` percent of it used or more, until it
    resets: the 5-hour window, the week, or the weekly share of the model.
    """
    if limit is not None and now < float(limit["until"]) and str(limit.get("share") or "") in family:
        window = name_of(str(limit.get("window") or ""))
        return f"it met its {f'{window} ' if window else ''}usage limit, until {clock(float(limit['until']), now)}"
    for name, window in ((reading or {}).get("windows") or {}).items():
        used, resets = float(window["pct"]), float(window.get("resets") or 0)
        if (name in WINDOWS or name in family) and (not resets or resets > now) and used >= share:
            until = f", until {clock(resets, now)}" if resets else ""
            return f"its {name_of(name)} use is at {used:g}%, and the swarm stops at {share:g}%{until}"
    return None


def hold(told: dict[str, Any] | None, now: float) -> dict[str, Any]:
    """Return how long a login takes no agent after one of its agents met the usage limit `told`, which may say
    nothing: until the limit resets, or HOLD_SECONDS when it does not say when.
    """
    told = told or {}
    window = str(told.get("window") or "")
    resets = told.get("resets")
    until = now + HOLD_SECONDS
    if isinstance(resets, int | float) and not isinstance(resets, bool) and float(resets) > now:
        until = float(resets)
    return {"window": window, "share": SHARES.get(window, ""), "until": until, "since": now}


def tell(limit: UsageLimit) -> bool:
    """Leave `limit` in the TMPDIR of this process, for its runner to tell the daemon; return whether it could."""
    folder = os.environ.get("TMPDIR")
    if not folder or not Path(folder).is_dir():
        return False
    try:
        (Path(folder) / LIMIT_FILE).write_text(
            json.dumps({"window": limit.window, "resets": limit.resets, "text": str(limit)[:500]})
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
