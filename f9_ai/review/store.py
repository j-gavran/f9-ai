"""What the reviews keep, in an SQLite file of the daemon's folder: the merge requests of the code base's projects as
GitLab last gave them, the reviews with their agents and reports, and the projects reviewed by themselves.
"""

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

OPEN = ("waiting", "preparing", "reviewing", "merging", "posting")  # the states of a review that is not over
STATES = ("opened", "merged", "closed")  # of a merge request; a locked one is being merged
PAGE = 50  # merge requests of a page of the website
OVERLAP = 300.0  # seconds that two updates of a list overlap
SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    project TEXT PRIMARY KEY, synced REAL NOT NULL DEFAULT 0, checked REAL NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '', guidance TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS requests (
    project TEXT NOT NULL, iid INTEGER NOT NULL, title TEXT NOT NULL, state TEXT NOT NULL, draft INTEGER NOT NULL,
    author TEXT NOT NULL, author_name TEXT NOT NULL, source TEXT NOT NULL, target TEXT NOT NULL,
    created REAL NOT NULL, updated REAL NOT NULL, url TEXT NOT NULL, PRIMARY KEY (project, iid)
);
CREATE INDEX IF NOT EXISTS requests_latest ON requests (state, created);
CREATE TABLE IF NOT EXISTS reviews (
    id TEXT PRIMARY KEY, project TEXT NOT NULL, iid INTEGER NOT NULL, title TEXT NOT NULL, url TEXT NOT NULL,
    user TEXT NOT NULL, auto INTEGER NOT NULL, status TEXT NOT NULL, why TEXT NOT NULL DEFAULT '',
    plan TEXT NOT NULL, request TEXT NOT NULL DEFAULT '{}', change TEXT NOT NULL DEFAULT '{}',
    final TEXT NOT NULL DEFAULT '', note INTEGER NOT NULL DEFAULT 0, threads TEXT NOT NULL DEFAULT '{}',
    created REAL NOT NULL, started REAL NOT NULL DEFAULT 0, ended REAL NOT NULL DEFAULT 0,
    after REAL NOT NULL DEFAULT 0, tries INTEGER NOT NULL DEFAULT 0, forum TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS reviews_of ON reviews (project, iid);
CREATE TABLE IF NOT EXISTS agents (
    review TEXT NOT NULL, position INTEGER NOT NULL, role TEXT NOT NULL, model TEXT NOT NULL, effort TEXT NOT NULL,
    focus TEXT NOT NULL, agent TEXT NOT NULL DEFAULT '', copy TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'waiting', report TEXT NOT NULL DEFAULT '', why TEXT NOT NULL DEFAULT '',
    ended REAL NOT NULL DEFAULT 0, usd REAL NOT NULL DEFAULT 0, stats TEXT NOT NULL DEFAULT '{}',
    part TEXT NOT NULL DEFAULT '', files TEXT NOT NULL DEFAULT '[]',
    PRIMARY KEY (review, position)
);
CREATE TABLE IF NOT EXISTS events (
    agent TEXT NOT NULL, position INTEGER NOT NULL, at REAL NOT NULL, event TEXT NOT NULL,
    PRIMARY KEY (agent, position)
);
CREATE INDEX IF NOT EXISTS events_at ON events (at);
CREATE TABLE IF NOT EXISTS rules (
    project TEXT PRIMARY KEY, user TEXT NOT NULL, plan TEXT NOT NULL, drafts INTEGER NOT NULL, since REAL NOT NULL,
    polled REAL NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT ''
);
"""
REQUEST = (
    "iid", "title", "state", "draft", "author", "author_name", "source", "target", "created", "updated", "url",
)  # fmt: skip
FIELDS = {  # that `change_review` and `change_agent` may set
    "reviews": {
        "status",
        "why",
        "request",
        "change",
        "final",
        "note",
        "threads",
        "started",
        "ended",
        "after",
        "tries",
        "forum",
    },
    "agents": {"agent", "copy", "status", "report", "why", "ended", "usd", "stats", "part", "files"},
}


class ReviewStore:
    """The tables of the reviews in file `path`."""

    def __init__(self, path: Path) -> None:
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        path.chmod(0o600)
        self._db.execute("PRAGMA journal_mode = WAL")
        self._db.executescript(SCHEMA)
        if "forum" not in [row["name"] for row in self._db.execute("PRAGMA table_info(reviews)")]:  # from before it
            self._db.execute("ALTER TABLE reviews ADD COLUMN forum TEXT NOT NULL DEFAULT ''")
        if "part" not in [row["name"] for row in self._db.execute("PRAGMA table_info(agents)")]:
            self._db.execute("ALTER TABLE agents ADD COLUMN part TEXT NOT NULL DEFAULT ''")
            self._db.execute("ALTER TABLE agents ADD COLUMN files TEXT NOT NULL DEFAULT '[]'")
        for table in ("reviews", "rules"):  # plans of before, with settings that are gone and long waits for a command
            self._db.execute(
                f"UPDATE {table} SET plan = json_set(json_remove(plan, '$.more_agents', '$.confine'), "  # noqa: S608
                "'$.command_minutes', min(3.0, json_extract(plan, '$.command_minutes'))) "
                "WHERE json_type(plan, '$.confine') IS NOT NULL"
            )

    def _all(self, sql: str, *values: Any) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(row) for row in self._db.execute(sql, values).fetchall()]

    def _one(self, sql: str, *values: Any) -> dict[str, Any] | None:
        found = self._all(sql, *values)
        return found[0] if found else None

    def _do(self, sql: str, *values: Any) -> int:
        """Run `sql`, which changes the tables, and return how many rows it changed."""
        with self._lock:
            return self._db.execute(sql, values).rowcount

    # The merge requests.

    def keep(self, project: str, items: list[dict[str, Any]]) -> None:
        """Keep the merge requests `items` of `project`, each as GitLab gave it now."""
        columns = ", ".join(REQUEST)
        marks = ", ".join("?" for _ in REQUEST)
        with self._lock:
            self._db.execute("BEGIN")
            for item in items:
                values = [item[name] for name in REQUEST]
                self._db.execute(f"REPLACE INTO requests (project, {columns}) VALUES (?, {marks})", (project, *values))  # noqa: S608  names of ours
            self._db.execute("COMMIT")

    def request(self, project: str, iid: int) -> dict[str, Any] | None:
        """Return merge request `iid` of `project`, None when it is not in the list."""
        return self._one("SELECT * FROM requests WHERE project = ? AND iid = ?", project, iid)

    def requests(
        self, projects: list[str], state: str = "", text: str = "", page: int = 1
    ) -> tuple[list[dict[str, Any]], int]:
        """Return page `page` of the merge requests of `projects` in `state`, any without one, whose title, author,
        branch or number has every word of `text`, the newest first; and how many there are.
        """
        where = [f"project IN ({', '.join('?' for _ in projects)})"]
        values: list[Any] = [*projects]
        if state:
            where.append("state = ?")
            values.append(state)
        for word in text.split():
            where.append(
                "(title || ' ' || author || ' ' || author_name || ' ' || source || ' !' || iid) LIKE ? ESCAPE '\\'"
            )
            escaped = word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            values.append(f"%{escaped}%")
        said = " AND ".join(where)
        count = self._all(f"SELECT COUNT(*) AS n FROM requests WHERE {said}", *values)[0]["n"]  # noqa: S608
        rows = self._all(
            f"SELECT * FROM requests WHERE {said} ORDER BY created DESC, iid DESC LIMIT ? OFFSET ?",  # noqa: S608
            *values, PAGE, PAGE * (max(1, page) - 1),
        )  # fmt: skip
        return rows, int(count)

    def counts(self) -> dict[str, dict[str, int]]:
        """Return how many merge requests each project has, by its state."""
        found: dict[str, dict[str, int]] = {}
        for row in self._all("SELECT project, state, COUNT(*) AS n FROM requests GROUP BY project, state"):
            found.setdefault(row["project"], {})[row["state"]] = row["n"]
        return found

    # The projects.

    def project(self, project: str) -> dict[str, Any]:
        """Return what is kept of `project`: when its list was brought up to date, and its instructions."""
        found = self._one("SELECT * FROM projects WHERE project = ?", project)
        return found or {"project": project, "synced": 0.0, "checked": 0.0, "error": "", "guidance": ""}

    def refreshed(self, project: str, checked: float, error: str) -> None:
        """Keep that the list of `project` was asked for at `checked`, and why it did not come, if so. The next time
        starts OVERLAP before it, as GitLab's clock is another.
        """
        self._do(
            "INSERT INTO projects (project, checked, error) VALUES (?, ?, ?)"
            " ON CONFLICT(project) DO UPDATE SET checked = excluded.checked, error = excluded.error",
            project, checked, error,
        )  # fmt: skip
        if not error:
            self._do("UPDATE projects SET synced = ? WHERE project = ?", checked - OVERLAP, project)

    def guide(self, project: str, text: str) -> None:
        """Keep `text`, what every review of `project` is told."""
        self._do(
            "INSERT INTO projects (project, guidance) VALUES (?, ?)"
            " ON CONFLICT(project) DO UPDATE SET guidance = excluded.guidance", project, text,
        )  # fmt: skip

    # The reviews.

    def add(self, review: dict[str, Any], agents: list[dict[str, str]]) -> None:
        """Keep a new `review` with its `agents`, its lead last: those that the lead starts come after it."""
        names = ", ".join(review)
        with self._lock:
            self._db.execute("BEGIN")
            marks = ", ".join("?" for _ in review)
            self._db.execute(f"INSERT INTO reviews ({names}) VALUES ({marks})", tuple(review.values()))  # noqa: S608  names of ours
            for position, agent in enumerate(agents):
                self._db.execute(
                    "INSERT INTO agents (review, position, role, model, effort, focus) VALUES (?, ?, ?, ?, ?, ?)",
                    (review["id"], position, agent["role"], agent["model"], agent["effort"], agent["focus"]),
                )
            self._db.execute("COMMIT")

    def add_agent(self, review: str, agent: dict[str, str]) -> int:
        """Keep another `agent` of review `review`, after those it has, and return its position."""
        with self._lock:
            position = self._all("SELECT COUNT(*) AS number FROM agents WHERE review = ?", review)[0]["number"]
            self._do(
                "INSERT INTO agents (review, position, role, model, effort, focus) VALUES (?, ?, ?, ?, ?, ?)",
                review, position, agent["role"], agent["model"], agent["effort"], agent["focus"],
            )  # fmt: skip
        return int(position)

    def review(self, review: str) -> dict[str, Any] | None:
        """Return review `review` with its agents, None when there is none."""
        found = self._one("SELECT * FROM reviews WHERE id = ?", review)
        if found is None:
            return None
        for key in ("plan", "request", "change", "threads"):
            found[key] = json.loads(found[key])
        found["agents"] = self._all("SELECT * FROM agents WHERE review = ? ORDER BY position", review)
        for agent in found["agents"]:
            agent["stats"], agent["files"] = json.loads(agent["stats"]), json.loads(agent["files"])
        return found

    def open_reviews(self) -> list[str]:
        """Return the reviews that are not over, the oldest first."""
        marks = ", ".join("?" for _ in OPEN)
        rows = self._all(f"SELECT id FROM reviews WHERE status IN ({marks}) ORDER BY created", *OPEN)  # noqa: S608
        return [row["id"] for row in rows]

    def latest(self, limit: int, project: str = "", iid: int = 0) -> list[dict[str, Any]]:
        """Return the latest reviews, of merge request `iid` of `project` alone when given: without their texts."""
        return self._all(
            "SELECT id, project, iid, title, url, user, auto, status, why, note, created, started, ended,"
            " (SELECT COUNT(*) FROM agents WHERE review = reviews.id) AS agents,"
            " (SELECT COALESCE(SUM(usd), 0) FROM agents WHERE review = reviews.id) AS usd"
            " FROM reviews WHERE ? = '' OR (project = ? AND iid = ?) ORDER BY created DESC LIMIT ?",
            project, project, iid, limit,
        )  # fmt: skip

    def latest_of(self, requests: list[dict[str, Any]]) -> dict[tuple[str, int], dict[str, Any]]:
        """Return the latest review of each of the merge requests `requests` that has one."""
        found = {}
        for request in requests:
            reviews = self.latest(1, request["project"], request["iid"])
            if reviews:
                found[(request["project"], request["iid"])] = reviews[0]
        return found

    def _change(self, table: str, where: str, keys: tuple[Any, ...], values: dict[str, Any]) -> int:
        unknown = set(values) - FIELDS[table]
        if unknown:
            raise ValueError(f"No column {', '.join(sorted(unknown))} of {table} may change.")
        names = ", ".join(f"{name} = ?" for name in values)
        kept = [json.dumps(value) if isinstance(value, dict | list) else value for value in values.values()]
        return self._do(f"UPDATE {table} SET {names} WHERE {where}", *kept, *keys)  # noqa: S608  names of ours

    def change_review(self, review: str, was: str = "", **values: Any) -> bool:
        """Change `values` of review `review`, only while its status is `was`, when given; return whether it did."""
        if was:
            return self._change("reviews", "id = ? AND status = ?", (review, was), values) > 0
        return self._change("reviews", "id = ?", (review,), values) > 0

    def change_agent(self, review: str, position: int, **values: Any) -> None:
        """Change `values` of the agent at `position` of review `review`."""
        self._change("agents", "review = ? AND position = ?", (review, position), values)

    def copies_left(self) -> list[tuple[str, str]]:
        """Return the copies of the reviews that are over which are not known to be deleted, each with its user."""
        marks = ", ".join("?" for _ in OPEN)
        rows = self._all(
            "SELECT reviews.user, agents.copy FROM agents JOIN reviews ON reviews.id = agents.review"  # noqa: S608
            f" WHERE agents.copy != '' AND reviews.status NOT IN ({marks})",
            *OPEN,
        )
        return [(row["user"], row["copy"]) for row in rows]

    def forget_copy(self, copy: str) -> None:
        """Forget the copy `copy` of an agent, which is deleted."""
        self._do("UPDATE agents SET copy = '' WHERE copy = ?", copy)

    # What the agents do.

    def hear(self, agent: str, start: int, events: list[dict[str, Any]]) -> None:
        """Keep the `events` of the transcript of `agent`, from its position `start` on."""
        with self._lock:
            self._do("DELETE FROM events WHERE agent = ? AND position >= ?", agent, start)
            for position, event in enumerate(events, start):
                self._do("INSERT INTO events VALUES (?, ?, ?, ?)", agent, position, time.time(), json.dumps(event))

    def count_events(self, agent: str) -> int:
        """Return how many events of `agent` there are."""
        found = self._one("SELECT COUNT(*) AS n FROM events WHERE agent = ?", agent)
        return int(found["n"]) if found is not None else 0

    def events(self, agent: str, start: int = 0) -> list[dict[str, Any]]:
        """Return the events of `agent` from its position `start` on, each with its position and when it came."""
        rows = self._all(
            "SELECT position, at, event FROM events WHERE agent = ? AND position >= ? ORDER BY position", agent, start
        )
        return [{**json.loads(row["event"]), "position": row["position"], "at": row["at"]} for row in rows]

    def forget_events(self, before: float) -> None:
        """Forget the events that came before the time `before`."""
        self._do("DELETE FROM events WHERE at < ?", before)

    # The projects reviewed by themselves.

    def rules(self) -> list[dict[str, Any]]:
        """Return the projects whose new merge requests are reviewed by themselves, each with its settings."""
        found = self._all("SELECT * FROM rules ORDER BY project")
        for rule in found:
            rule["plan"] = json.loads(rule["plan"])
        return found

    def set_rule(self, project: str, user: str, plan: dict[str, Any], drafts: bool, since: float) -> None:
        """Review the merge requests of `project` opened from `since` on, for `user`, as `plan` says."""
        self._do(
            "REPLACE INTO rules (project, user, plan, drafts, since) VALUES (?, ?, ?, ?, ?)",
            project, user, json.dumps(plan), int(drafts), since,
        )  # fmt: skip

    def drop_rule(self, project: str) -> None:
        """Review the merge requests of `project` no more by themselves."""
        self._do("DELETE FROM rules WHERE project = ?", project)

    def polled(self, project: str, when: float, error: str) -> None:
        """Keep that the new merge requests of `project` were asked for at `when`, and what went wrong, if so."""
        self._do("UPDATE rules SET polled = ?, error = ? WHERE project = ?", when, error, project)

    def reviewed(self, project: str, iid: int) -> bool:
        """Return whether merge request `iid` of `project` had a review by itself."""
        found = self._one("SELECT 1 AS n FROM reviews WHERE project = ? AND iid = ? AND auto = 1", project, iid)
        return found is not None

    def close(self) -> None:
        """Close the file."""
        with self._lock:
            self._db.close()
