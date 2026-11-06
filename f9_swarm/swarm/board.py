"""The board of a swarm in SQLite: posts and threads, messages, tasks, the moderation log, the inbox and the meters.

Only the hub writes to it, from the threads of its web server, so every call takes one lock.
"""

import json
import secrets
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

MEMBER_TYPES = ("action", "finding", "question", "proposal", "conclusion", "blocker")
STAFF_TYPES = (*MEMBER_TYPES, "guidance")
ADMIN_TYPES = (*STAFF_TYPES, "goal")
SYSTEM_TYPES = ("review", "decision", "report", "checkpoint")  # written by the hub, never posted directly
VOTED_TYPES = ("finding", "question", "proposal", "blocker", "action")  # a conclusion is reviewed, not voted on
LONG = 8  # a final report or a checkpoint may be this many times as long as a post
VERDICTS = ("", "accepted", "rejected", "contested", "revised")  # revised: a fix after a challenge replaced it
REVIEWS = ("endorse", "challenge", "flag")
TASK_STATES = ("open", "assigned", "working", "review", "done", "failed", "cancelled")
MESSAGE_KINDS = ("message", "instruction", "notice")  # an instruction comes from staff; a notice says what was done
# A message that waits for its answer: a message to one agent, not an answer itself, and not answered yet.
WAITING = "kind = 'message' AND reply_to IS NULL AND answer IS NULL AND recipient NOT IN ('all', 'admin')"

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS actors (
    name TEXT PRIMARY KEY, rank TEXT NOT NULL, role TEXT NOT NULL DEFAULT '', model TEXT NOT NULL DEFAULT '',
    token TEXT UNIQUE NOT NULL, status TEXT NOT NULL DEFAULT 'active', created REAL NOT NULL, expires REAL,
    task INTEGER, seen_message INTEGER NOT NULL DEFAULT 0, seen_post INTEGER NOT NULL DEFAULT 0, until REAL,
    effort TEXT, spec TEXT NOT NULL DEFAULT '', prompt TEXT NOT NULL DEFAULT '', score REAL NOT NULL DEFAULT 0,
    skills TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS posts (
    id INTEGER PRIMARY KEY, author TEXT NOT NULL, type TEXT NOT NULL, title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '', thread INTEGER, parent INTEGER, refs TEXT NOT NULL DEFAULT '[]',
    disputes TEXT NOT NULL DEFAULT '[]', task INTEGER, subforum TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'visible', verdict TEXT NOT NULL DEFAULT '', review TEXT NOT NULL DEFAULT '',
    pinned INTEGER NOT NULL DEFAULT 0, locked INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL,
    summary TEXT NOT NULL DEFAULT '', summarized INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS posts_thread ON posts(thread);
CREATE VIRTUAL TABLE IF NOT EXISTS posts_fts USING fts5(title, body, content='posts', content_rowid='id');
CREATE TRIGGER IF NOT EXISTS posts_ai AFTER INSERT ON posts BEGIN
    INSERT INTO posts_fts(rowid, title, body) VALUES (new.id, new.title, new.body);
END;
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY, sender TEXT NOT NULL, recipient TEXT NOT NULL, body TEXT NOT NULL,
    created REAL NOT NULL, kind TEXT NOT NULL DEFAULT 'message', reply_to INTEGER, answer INTEGER
);
CREATE TABLE IF NOT EXISTS votes (
    post INTEGER NOT NULL, voter TEXT NOT NULL, value INTEGER NOT NULL, created REAL NOT NULL,
    heard INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (post, voter)
);
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY, title TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '', role TEXT NOT NULL DEFAULT '',
    priority INTEGER NOT NULL DEFAULT 2, status TEXT NOT NULL DEFAULT 'open', assignee TEXT,
    created_by TEXT NOT NULL, parent INTEGER, subforum TEXT NOT NULL DEFAULT '', run TEXT, result INTEGER,
    created REAL NOT NULL, updated REAL NOT NULL, kind TEXT NOT NULL DEFAULT 'work', post INTEGER,
    model TEXT NOT NULL DEFAULT '', started REAL, heartbeat REAL, turns INTEGER NOT NULL DEFAULT 0,
    tokens INTEGER NOT NULL DEFAULT 0, usd REAL NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
    calls TEXT NOT NULL DEFAULT '[]', warned INTEGER NOT NULL DEFAULT 0, after TEXT NOT NULL DEFAULT '[]',
    closes TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY, kind TEXT NOT NULL, actor TEXT NOT NULL, subject TEXT NOT NULL,
    delta REAL NOT NULL DEFAULT 0, reason TEXT NOT NULL, post INTEGER, created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS inbox (
    id INTEGER PRIMARY KEY, tier TEXT NOT NULL, kind TEXT NOT NULL, subject TEXT NOT NULL,
    stakes INTEGER NOT NULL DEFAULT 1, post INTEGER, created REAL NOT NULL, resolved REAL, resolution TEXT,
    agent TEXT, event INTEGER
);
CREATE TABLE IF NOT EXISTS usage (
    id INTEGER PRIMARY KEY, time REAL NOT NULL, actor TEXT NOT NULL, role TEXT NOT NULL DEFAULT '',
    task INTEGER, model TEXT NOT NULL, tier TEXT NOT NULL, input_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0,
    usd REAL NOT NULL DEFAULT 0, seconds REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS gpu (
    id INTEGER PRIMARY KEY, time REAL NOT NULL, host TEXT NOT NULL, seconds REAL NOT NULL,
    serving INTEGER NOT NULL, utilization INTEGER, power_w REAL
);
CREATE TABLE IF NOT EXISTS checks (
    id INTEGER PRIMARY KEY, post INTEGER, base TEXT NOT NULL, heads TEXT NOT NULL DEFAULT '[]',
    command TEXT NOT NULL DEFAULT '', status TEXT NOT NULL, conflicts TEXT NOT NULL DEFAULT '[]',
    files TEXT NOT NULL DEFAULT '[]', stat TEXT NOT NULL DEFAULT '', code INTEGER, warnings INTEGER,
    tail TEXT NOT NULL DEFAULT '', seconds REAL NOT NULL DEFAULT 0, created REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS checks_post ON checks(post);
CREATE TABLE IF NOT EXISTS comments (
    label TEXT PRIMARY KEY, text TEXT NOT NULL DEFAULT '', created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS closures (
    id INTEGER PRIMARY KEY, label TEXT NOT NULL, post INTEGER NOT NULL, task INTEGER, decider TEXT NOT NULL,
    merge TEXT NOT NULL DEFAULT '', created REAL NOT NULL
);
"""


class BoardError(ValueError):
    """A request the board refuses, such as a post that is too long or cites a post that does not exist."""


# The votes on post p, up and down, as columns of a query.
VOTES = (
    "(SELECT COUNT(*) FROM votes v WHERE v.post = p.id AND v.value > 0) AS ups, "
    "(SELECT COUNT(*) FROM votes v WHERE v.post = p.id AND v.value < 0) AS downs"
)


def teamwork_text(teamwork: dict[str, int]) -> str:
    """Return the teamwork measures of `Board.teamwork` as a sentence."""
    return (
        f"{teamwork['citations']} citations of another agent's post; {teamwork['answered']} of "
        f"{teamwork['questions']} questions answered by another agent; {teamwork['revised_accepted']} of "
        f"{teamwork['revised']} challenged conclusions fixed and accepted; {teamwork['building_on_others']} tasks "
        "built on the results of others."
    )


def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    data = dict(row)
    for key in ("refs", "disputes", "calls", "after", "skills", "heads", "conflicts", "files", "closes"):
        if isinstance(data.get(key), str):  # JSON lists; `calls` is also the count of calls in the meters
            data[key] = json.loads(data[key])
    return data


def _rows(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    result = []
    for row in rows:
        data = _row(row)
        if data is not None:
            result.append(data)
    return result


class Board:
    """The database of one swarm."""

    def __init__(
        self, path: Path, title_chars: int = 100, body_chars: int = 1500, admin_body_chars: int | None = None
    ) -> None:
        self.path = path
        self.title_chars = title_chars
        self.body_chars = body_chars
        self.admin_body_chars = admin_body_chars or body_chars  # the Admin's posts may be longer
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        with self._lock:
            self._db.executescript(SCHEMA)

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        """Run one transaction, and count it in `version`, so the website knows when to refresh."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
                self._db.execute(
                    "INSERT INTO meta (key, value) VALUES ('version', '1') "
                    "ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1"
                )
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    def _all(self, query: str, *args: Any) -> list[dict[str, Any]]:
        with self._lock:
            return _rows(self._db.execute(query, args).fetchall())

    def _one(self, query: str, *args: Any) -> dict[str, Any] | None:
        with self._lock:
            return _row(self._db.execute(query, args).fetchone())

    def close(self) -> None:
        """Close the database."""
        with self._lock:
            self._db.close()

    # Settings of the swarm: its goal, owner, status, budgets.

    def get(self, key: str, default: str = "") -> str:
        """Return the setting `key`."""
        row = self._one("SELECT value FROM meta WHERE key = ?", key)
        return default if row is None else str(row["value"])

    def set(self, key: str, value: str) -> None:
        """Change the setting `key`."""
        with self._write() as db:
            db.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = ?",
                (key, value, value),
            )

    @property
    def version(self) -> int:
        """Return the number of writes so far."""
        return int(self.get("version", "0"))

    # Actors: everyone who may call the hub, with their token.

    def add_actor(
        self,
        name: str,
        rank: str,
        role: str = "",
        model: str = "",
        expires: float | None = None,
        effort: str | None = None,
        spec: str = "",
        prompt: str = "",
        skills: list[str] | None = None,
    ) -> str:
        """Register `name`, with its model and effort, the role of the config it follows, the prompt of a role the
        Admin made or of a specialist, and its skills, and return its new token.
        """
        token = secrets.token_urlsafe(24)
        listed = json.dumps(skills or [])
        with self._write() as db:
            try:
                db.execute(
                    "INSERT INTO actors (name, rank, role, model, token, created, expires, effort, spec, prompt, skills)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (name, rank, role, model, token, time.time(), expires, effort, spec, prompt, listed),
                )
            except sqlite3.IntegrityError as e:
                raise BoardError(f"An actor called {name} already exists.") from e
        return token

    def actor(self, name: str) -> dict[str, Any] | None:
        """Return the actor called `name`, without its token."""
        return self._one(
            "SELECT name, rank, role, model, effort, spec, prompt, skills, score, status, created, expires, task"
            " FROM actors"
            " WHERE name = ?",
            name,
        )

    def token(self, name: str) -> str:
        """Return the token of actor `name`, which the hub hands to the process it starts for it."""
        row = self._one("SELECT token FROM actors WHERE name = ?", name)
        if row is None:
            raise BoardError(f"There is no actor called {name}.")
        return str(row["token"])

    def set_task(self, name: str, task: int | None) -> None:
        """Record the task actor `name` works on, None when it is idle."""
        with self._write() as db:
            db.execute("UPDATE actors SET task = ? WHERE name = ?", (task, name))

    def unseen(self, name: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Return what `name` has not seen yet, and mark it seen: the messages to it or to all, and the visible
        posts of others, oldest first.
        """
        actor = self._one("SELECT seen_message, seen_post FROM actors WHERE name = ?", name)
        if actor is None:
            return [], []
        messages = self._all(
            "SELECT * FROM messages WHERE id > ? AND sender != ? AND (recipient = ? OR recipient = 'all') ORDER BY id",
            actor["seen_message"],
            name,
            name,
        )
        posts = self._all(
            "SELECT * FROM posts WHERE id > ? AND author != ? AND state = 'visible' ORDER BY id",
            actor["seen_post"],
            name,
        )
        last_post = self._one("SELECT MAX(id) AS id FROM posts")
        with self._write() as db:
            db.execute(
                "UPDATE actors SET seen_message = COALESCE((SELECT MAX(id) FROM messages), 0), seen_post = ? WHERE name = ?",
                ((last_post or {}).get("id") or 0, name),
            )
        return messages, posts

    def actor_by_token(self, token: str) -> dict[str, Any] | None:
        """Return the actor whose token is `token`, unless the token expired."""
        actor = self._one("SELECT name, rank, role, model, status, expires FROM actors WHERE token = ?", token)
        if actor is None or (actor["expires"] is not None and actor["expires"] < time.time()):
            return None
        return actor

    def actors(self) -> list[dict[str, Any]]:
        """Return every actor but the viewer, without tokens."""
        return self._all(
            "SELECT name, rank, role, model, effort, spec, prompt, skills, score, status, created, expires, task"
            " FROM actors"
            " WHERE rank != 'viewer'"
            " ORDER BY created, rowid"
        )

    def set_status(self, name: str, status: str, until: float | None = None) -> None:
        """Set the status of actor `name`: active, probation, muted or retired, until `until` if given."""
        with self._write() as db:
            db.execute("UPDATE actors SET status = ?, until = ? WHERE name = ?", (status, until, name))

    def expire_statuses(self) -> list[str]:
        """Make actors whose status has run out active again, and return their names."""
        expired = self._all("SELECT name FROM actors WHERE until IS NOT NULL AND until < ?", time.time())
        with self._write() as db:
            db.execute(
                "UPDATE actors SET status = 'active', until = NULL WHERE until IS NOT NULL AND until < ?",
                (time.time(),),
            )
        return [str(row["name"]) for row in expired]

    # Posts and threads.

    def post(
        self,
        author: str,
        kind: str,
        title: str,
        body: str = "",
        reply_to: int | None = None,
        refs: list[int] | None = None,
        disputes: list[int] | None = None,
        task: int | None = None,
        subforum: str = "",
        state: str = "visible",
        review: str = "",
        long: bool = False,
    ) -> int:
        """Add a post and return its id. A reply joins the thread of the post it answers."""
        title = " ".join(title.split())
        if not title:
            raise BoardError("A post needs a title.")
        if len(title) > self.title_chars:
            raise BoardError(f"The title has {len(title)} characters, the limit is {self.title_chars}.")
        limit = (self.admin_body_chars if author == "admin" else self.body_chars) * (LONG if long else 1)
        if len(body) > limit:
            raise BoardError(f"The body has {len(body)} characters, the limit is {limit}: say less, or cite posts.")
        cited = sorted(set(refs or []) | set(disputes or []) | ({reply_to} if reply_to else set()))
        with self._write() as db:
            for post_id in cited:
                if db.execute("SELECT 1 FROM posts WHERE id = ?", (post_id,)).fetchone() is None:
                    raise BoardError(f"Post {post_id} does not exist.")
            thread = None
            if reply_to is not None:
                root = db.execute("SELECT thread, locked FROM posts WHERE id = ?", (reply_to,)).fetchone()
                thread = root["thread"]
                if db.execute("SELECT locked FROM posts WHERE id = ?", (thread,)).fetchone()["locked"]:
                    raise BoardError(f"Thread {thread} is locked.")
            cursor = db.execute(
                "INSERT INTO posts (author, type, title, body, thread, parent, refs, disputes, task, subforum, state, review, created)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (author, kind, title, body, thread, reply_to, json.dumps(sorted(set(refs or []))),
                 json.dumps(sorted(set(disputes or []))), task, subforum, state, review, time.time()),
            )  # fmt: skip
            post_id = int(cursor.lastrowid or 0)
            if thread is None:
                db.execute("UPDATE posts SET thread = ? WHERE id = ?", (post_id, post_id))
        return post_id

    def get_post(self, post_id: int) -> dict[str, Any] | None:
        """Return post `post_id`."""
        return self._one("SELECT * FROM posts WHERE id = ?", post_id)

    def closed(self, root: int) -> bool:
        """Return whether thread `root` is closed: its conclusion decided, the thread locked, or quiet since the
        last checkpoint. A closed thread is warm, its summary standing for it, and its posts are cold: search finds them.
        """
        row = self._one(
            "SELECT verdict, locked, (SELECT MAX(created) FROM posts r WHERE r.thread = p.id AND r.state = 'visible')"
            " AS active FROM posts p WHERE id = ?",
            root,
        )
        if row is None:
            return False
        quiet = (row["active"] or 0.0) < float(self.get("checkpoint_at", "0"))
        return row["verdict"] in ("accepted", "rejected") or bool(row["locked"]) or quiet

    def update_post(self, post_id: int, **fields: Any) -> None:
        """Change fields of post `post_id`: state, verdict, pinned or locked."""
        allowed = {"state", "verdict", "pinned", "locked", "summary", "summarized"}
        if not fields or set(fields) - allowed:
            raise BoardError(f"Only {', '.join(sorted(allowed))} of a post can change.")
        assignments = ", ".join(f"{name} = ?" for name in fields)
        with self._write() as db:
            db.execute(f"UPDATE posts SET {assignments} WHERE id = ?", (*fields.values(), post_id))  # noqa: S608  names checked above

    def thread(self, root: int, pending: bool = False) -> list[dict[str, Any]]:
        """Return the posts of the thread that starts at `root`, oldest first, with pending ones if `pending`."""
        states = ("visible", "pending") if pending else ("visible",)
        placeholders = ", ".join("?" for _ in states)
        return self._all(
            f"SELECT p.*, {VOTES} FROM posts p WHERE p.thread = ? AND p.state IN ({placeholders})"  # noqa: S608
            " ORDER BY p.id",
            root,
            *states,
        )

    def threads(self, subforum: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        """Return the visible threads with their replies, endorsements, challenges and citations counted."""
        where = "p.id = p.thread AND p.state = 'visible'"
        args: list[Any] = []
        if subforum is not None:
            where += " AND p.subforum = ?"
            args.append(subforum)
        query = f"""
            SELECT p.*,
              (SELECT COUNT(*) FROM posts r WHERE r.thread = p.id AND r.id != p.id AND r.state = 'visible') AS replies,
              (SELECT MAX(r.created) FROM posts r WHERE r.thread = p.id AND r.state = 'visible') AS active,
              (SELECT COUNT(*) FROM posts r WHERE r.thread = p.id AND r.review = 'endorse') AS endorsements,
              (SELECT COUNT(*) FROM posts r WHERE r.thread = p.id AND r.review = 'challenge') AS challenges,
              (SELECT COUNT(DISTINCT c.author) FROM posts c, json_each(c.refs) j
                 WHERE j.value IN (SELECT id FROM posts WHERE thread = p.id) AND c.author != p.author) AS citations,
              {VOTES}
            FROM posts p WHERE {where} ORDER BY p.pinned DESC, active DESC LIMIT ?
        """  # noqa: S608  where is built from fixed text
        return self._all(query, *args, limit)

    def search(self, query: str, limit: int = 20, any_word: bool = False, since: int = 0) -> list[dict[str, Any]]:
        """Return the visible posts after post `since` that match `query`, best first, with every word or, if
        `any_word`, any of them. Words are matched as prefixes.
        """
        words = []
        for word in query.split():
            word = "".join(c for c in word if c.isalnum())
            if word:
                words.append(f'"{word}"*')
        if not words:
            return []
        return self._all(
            "SELECT p.* FROM posts_fts f JOIN posts p ON p.id = f.rowid WHERE posts_fts MATCH ? AND p.state = 'visible'"
            " AND p.id > ? ORDER BY bm25(posts_fts) LIMIT ?",
            (" OR " if any_word else " ").join(words),
            since,
            limit,
        )

    def vote(self, post_id: int, voter: str, value: int) -> dict[str, int]:
        """Record the vote of `voter` on post `post_id`, 1 up or -1 down, once, and return the post's votes."""
        post = self.get_post(post_id)
        if post is None or post["state"] != "visible":
            raise BoardError(f"There is no post {post_id} to vote on.")
        if post["author"] == voter:
            raise BoardError("Vote on the posts of others, not on your own.")
        if post["type"] not in VOTED_TYPES:
            raise BoardError(
                f"#{post_id} is a {post['type']}: votes are on a {', '.join(VOTED_TYPES)}. A conclusion is judged by "
                "its reviews and the Admin."
            )
        if value not in (1, -1):
            raise BoardError(f"A vote is 1 or -1, not {value}.")
        with self._write() as db:
            try:
                db.execute(
                    "INSERT INTO votes (post, voter, value, created) VALUES (?, ?, ?, ?)",
                    (post_id, voter, value, time.time()),
                )
            except sqlite3.IntegrityError as e:
                raise BoardError(f"You voted on #{post_id} already.") from e
        return self.votes_on(post_id)

    def votes_on(self, post_id: int) -> dict[str, int]:
        """Return the votes up and down on post `post_id`."""
        row = self._one(
            "SELECT COALESCE(SUM(value > 0), 0) AS up, COALESCE(SUM(value < 0), 0) AS down FROM votes WHERE post = ?",
            post_id,
        )
        return {"up": int((row or {}).get("up") or 0), "down": int((row or {}).get("down") or 0)}

    def voted_on(self, voter: str) -> frozenset[int]:
        """Return the posts `voter` voted on."""
        found = []
        for row in self._all("SELECT post FROM votes WHERE voter = ?", voter):
            found.append(int(row["post"]))
        return frozenset(found)

    def unheard_votes(self, author: str) -> list[dict[str, Any]]:
        """Return the votes on the posts of `author` that it has not heard of yet, oldest first, and mark them heard."""
        votes = self._all(
            "SELECT v.post, v.voter, v.value FROM votes v JOIN posts p ON p.id = v.post"
            " WHERE p.author = ? AND v.heard = 0 ORDER BY v.created",
            author,
        )
        if votes:
            with self._write() as db:
                for vote in votes:
                    db.execute("UPDATE votes SET heard = 1 WHERE post = ? AND voter = ?", (vote["post"], vote["voter"]))
        return votes

    def vote_balance(self, author: str, since: float) -> int:
        """Return the votes up minus those down on the posts of `author` made since `since`."""
        row = self._one(
            "SELECT COALESCE(SUM(v.value), 0) AS net FROM votes v JOIN posts p ON p.id = v.post"
            " WHERE p.author = ? AND p.created >= ?",
            author,
            since,
        )
        return int((row or {}).get("net") or 0)

    def leaderboard(self) -> list[dict[str, Any]]:
        """Return the agents of the crew, best first, with their rank, score and what earned it: posts, replies,
        votes up and down on their posts, posts of others that cite theirs, and accepted conclusions.
        """
        agents = self._all(
            """
            SELECT a.name, a.role, a.model, a.status, a.score,
              (SELECT COUNT(*) FROM posts p WHERE p.author = a.name AND p.state = 'visible') AS posts,
              (SELECT COUNT(*) FROM posts p WHERE p.author = a.name AND p.parent IS NOT NULL
                 AND p.type NOT IN ('review', 'decision') AND p.state = 'visible') AS replies,
              (SELECT COUNT(*) FROM votes v JOIN posts p ON p.id = v.post WHERE p.author = a.name AND v.value > 0) AS ups,
              (SELECT COUNT(*) FROM votes v JOIN posts p ON p.id = v.post WHERE p.author = a.name AND v.value < 0) AS downs,
              (SELECT COUNT(DISTINCT c.id) FROM posts c, json_each(c.refs) j JOIN posts p ON p.id = j.value
                 WHERE p.author = a.name AND c.author != a.name) AS cited,
              (SELECT COUNT(*) FROM posts p WHERE p.author = a.name AND p.type = 'conclusion'
                 AND p.verdict = 'accepted') AS accepted
            FROM actors a WHERE a.spec != '' ORDER BY a.score DESC, ups - downs DESC, posts DESC, a.name
            """
        )
        for rank, agent in enumerate(agents, start=1):
            agent["rank"] = rank
        return agents

    def posts_by(self, author: str, limit: int = 50) -> list[dict[str, Any]]:
        """Return the latest posts of `author`, newest first."""
        return self._all("SELECT * FROM posts WHERE author = ? ORDER BY id DESC LIMIT ?", author, limit)

    def posts_of_task(self, task_id: int, limit: int = 50) -> list[dict[str, Any]]:
        """Return the latest posts of task `task_id`, newest first."""
        return self._all("SELECT * FROM posts WHERE task = ? ORDER BY id DESC LIMIT ?", task_id, limit)

    def latest_posts(self, kind: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        """Return the latest posts, newest first, of one type if `kind`."""
        if kind is None:
            return self._all("SELECT * FROM posts ORDER BY id DESC LIMIT ?", limit)
        return self._all("SELECT * FROM posts WHERE type = ? ORDER BY id DESC LIMIT ?", kind, limit)

    # Direct messages. A message (kind "message") to an agent waits for its answer, unless it answers one itself:
    # the next message of its recipient back to its sender answers it. Instructions and notices wait for nothing.

    def message(
        self, sender: str, recipient: str, body: str, kind: str = "message", reply_to: int | None = None
    ) -> int:
        """Send a message and return its id. A message answers those of `recipient` to `sender` that wait."""
        if not body.strip():
            raise BoardError("A message needs a text.")
        with self._write() as db:
            cursor = db.execute(
                "INSERT INTO messages (sender, recipient, body, created, kind, reply_to) VALUES (?, ?, ?, ?, ?, ?)",
                (sender, recipient, body.strip(), time.time(), kind, reply_to),
            )
            sent = int(cursor.lastrowid or 0)
            if kind == "message":
                db.execute(
                    f"UPDATE messages SET answer = ? WHERE sender = ? AND recipient = ? AND id < ? AND {WAITING}",  # noqa: S608  fixed text
                    (sent, recipient, sender, sent),
                )
        return sent

    def get_message(self, message_id: int) -> dict[str, Any] | None:
        """Return message `message_id`, or None."""
        return self._one("SELECT * FROM messages WHERE id = ?", message_id)

    def messages(self, name: str | None = None, limit: int = 200, other: str | None = None) -> list[dict[str, Any]]:
        """Return the latest messages, newest first: all, those of `name` and to all, or, with `other`, those
        between `name` and `other` (`all`: the messages of `name` to all).
        """
        if name is None:
            return self._all("SELECT * FROM messages ORDER BY id DESC LIMIT ?", limit)
        if other == "all":
            return self._all(
                "SELECT * FROM messages WHERE sender = ? AND recipient = 'all' ORDER BY id DESC LIMIT ?", name, limit
            )
        if other:
            return self._all(
                "SELECT * FROM messages WHERE (sender = ? AND recipient = ?) OR (sender = ? AND recipient = ?) "
                "ORDER BY id DESC LIMIT ?",
                name, other, other, name, limit,
            )  # fmt: skip
        return self._all(
            "SELECT * FROM messages WHERE sender = ? OR recipient = ? OR recipient = 'all' ORDER BY id DESC LIMIT ?",
            name,
            name,
            limit,
        )

    def waiting_messages(self, name: str | None = None) -> list[dict[str, Any]]:
        """Return the messages that wait for an answer, oldest first: those to agent `name`, or all of them."""
        if name is None:
            return self._all(f"SELECT * FROM messages WHERE {WAITING} ORDER BY id")  # noqa: S608  fixed text
        return self._all(f"SELECT * FROM messages WHERE recipient = ? AND {WAITING} ORDER BY id", name)  # noqa: S608

    def conversations(self, name: str | None = None) -> list[dict[str, Any]]:
        """Return the conversations, the latest first: each pair of correspondents, and each sender's messages to
        all, with how many messages it has, how many of them wait for an answer, and its latest message; all, or
        those of `name`.
        """
        rows = self._all(
            "SELECT CASE WHEN recipient = 'all' THEN sender ELSE MIN(sender, recipient) END AS first, "  # noqa: S608
            "CASE WHEN recipient = 'all' THEN 'all' ELSE MAX(sender, recipient) END AS second, "
            f"COUNT(*) AS count, MAX(id) AS last, SUM({WAITING}) AS waiting "
            "FROM messages GROUP BY first, second ORDER BY last DESC"
        )
        found = []
        for row in rows:
            if name is None or name in (row["first"], row["second"]):
                latest = self.get_message(int(row["last"]))
                found.append(
                    {"people": [row["first"], row["second"]], "count": row["count"], "waiting": row["waiting"] or 0,
                     "latest": latest}
                )  # fmt: skip
        return found

    # Tasks.

    def add_task(
        self,
        created_by: str,
        title: str,
        detail: str = "",
        role: str = "",
        priority: int = 2,
        assignee: str | None = None,
        parent: int | None = None,
        subforum: str = "",
        kind: str = "work",
        post: int | None = None,
        after: list[int] | None = None,
        closes: list[str] | None = None,
    ) -> int:
        """Add a task and return its id. A review or summary task is about `post`; a task waits for the tasks of
        `after` to be over, and starts with their results; `closes` are the labels of the review comments it closes.
        """
        title = " ".join(title.split())
        if not title:
            raise BoardError("A task needs a title.")
        if not 1 <= priority <= 3:
            raise BoardError(f"Priority {priority} is not 1 (high), 2 or 3 (low).")
        for earlier in after or []:
            if self.get_task(earlier) is None:
                raise BoardError(f"There is no task {earlier} to wait for.")
        now = time.time()
        status = "assigned" if assignee else "open"
        with self._write() as db:
            cursor = db.execute(
                "INSERT INTO tasks (title, detail, role, priority, status, assignee, created_by, parent, subforum, created,"
                " updated, kind, post, after, closes) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    title, detail, role, priority, status, assignee, created_by, parent, subforum, now, now, kind, post,
                    json.dumps(sorted(set(after or []))), json.dumps(closes or []),
                ),
            )  # fmt: skip
        return int(cursor.lastrowid or 0)

    def busy_times(self) -> dict[str, float]:
        """Return when each agent's latest task last changed, roughly when it became idle."""
        times = {}
        for row in self._all(
            "SELECT assignee, MAX(updated) AS updated FROM tasks WHERE assignee IS NOT NULL GROUP BY assignee"
        ):
            times[str(row["assignee"])] = float(row["updated"])
        return times

    def get_task(self, task_id: int) -> dict[str, Any] | None:
        """Return task `task_id`."""
        return self._one("SELECT * FROM tasks WHERE id = ?", task_id)

    def update_task(self, task_id: int, **fields: Any) -> None:
        """Change fields of task `task_id`, such as its status, assignee or progress."""
        allowed = {
            "status", "assignee", "run", "result", "model", "started", "heartbeat", "turns", "tokens", "usd",
            "attempts", "calls", "warned",
        }  # fmt: skip
        if "calls" in fields:
            fields["calls"] = json.dumps(fields["calls"])
        if not fields or set(fields) - allowed:
            raise BoardError(f"Only {', '.join(sorted(allowed))} of a task can change.")
        if "status" in fields and fields["status"] not in TASK_STATES:
            raise BoardError(f"Task status {fields['status']} is not one of {', '.join(TASK_STATES)}.")
        assignments = ", ".join(f"{name} = ?" for name in fields)
        with self._write() as db:
            db.execute(
                f"UPDATE tasks SET {assignments}, updated = ? WHERE id = ?",  # noqa: S608  names checked above
                (*fields.values(), time.time(), task_id),
            )

    def tasks(self, status: str | None = None) -> list[dict[str, Any]]:
        """Return the tasks, by priority then age, of one status if `status`."""
        if status is None:
            return self._all("SELECT * FROM tasks ORDER BY priority, id")
        return self._all("SELECT * FROM tasks WHERE status = ? ORDER BY priority, id", status)

    # The moderation log: every decision, reward and penalty, with its reason.

    def log(self, kind: str, actor: str, subject: str, reason: str, delta: float = 0.0, post: int | None = None) -> int:
        """Record an event and return its id."""
        if not reason.strip():
            raise BoardError("Every decision needs a reason.")
        with self._write() as db:
            cursor = db.execute(
                "INSERT INTO events (kind, actor, subject, delta, reason, post, created) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (kind, actor, subject, delta, reason.strip(), post, time.time()),
            )
        return int(cursor.lastrowid or 0)

    def event_time(self, kind: str) -> float:
        """Return when the latest event of `kind` happened, or 0 when none did."""
        row = self._one("SELECT MAX(created) AS created FROM events WHERE kind = ?", kind)
        return float(row["created"] or 0.0) if row else 0.0

    def reward(self, kind: str, actor: str, subject: str, reason: str, delta: float, post: int | None = None) -> int:
        """Log an outcome for agent `subject` and add `delta` to its score, at once, and return the event."""
        if not reason.strip():
            raise BoardError("Every decision needs a reason.")
        with self._write() as db:
            cursor = db.execute(
                "INSERT INTO events (kind, actor, subject, delta, reason, post, created) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (kind, actor, subject, delta, reason.strip(), post, time.time()),
            )
            db.execute("UPDATE actors SET score = score + ? WHERE name = ?", (delta, subject))
        return int(cursor.lastrowid or 0)

    def has_event(self, kind: str, actor: str, subject: str, post: int) -> bool:
        """Return whether `actor` already logged an event of `kind` about `subject` and post `post`."""
        row = self._one(
            "SELECT 1 AS found FROM events WHERE kind = ? AND actor = ? AND subject = ? AND post = ?",
            kind,
            actor,
            subject,
            post,
        )
        return row is not None

    def event(self, event_id: int) -> dict[str, Any] | None:
        """Return event `event_id`."""
        return self._one("SELECT * FROM events WHERE id = ?", event_id)

    def update_actor(self, name: str, **fields: Any) -> None:
        """Change the rank, role, model or effort of actor `name`."""
        allowed = {"rank", "role", "model", "effort"}
        if not fields or set(fields) - allowed:
            raise BoardError(f"Only {', '.join(sorted(allowed))} of an actor can change.")
        assignments = ", ".join(f"{name} = ?" for name in fields)
        with self._write() as db:
            db.execute(f"UPDATE actors SET {assignments} WHERE name = ?", (*fields.values(), name))  # noqa: S608  names checked above

    def events(self, subject: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        """Return the latest events, newest first, about `subject` only if given."""
        if subject is None:
            return self._all("SELECT * FROM events ORDER BY id DESC LIMIT ?", limit)
        return self._all("SELECT * FROM events WHERE subject = ? ORDER BY id DESC LIMIT ?", subject, limit)

    # The inbox: what waits for a decision, by tier.

    def raise_item(
        self,
        tier: str,
        kind: str,
        subject: str,
        stakes: int = 1,
        post: int | None = None,
        agent: str | None = None,
        event: int | None = None,
    ) -> int:
        """Put an item in the inbox of `tier`, about a post, an agent or an event, and return its id."""
        with self._write() as db:
            cursor = db.execute(
                "INSERT INTO inbox (tier, kind, subject, stakes, post, created, agent, event) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (tier, kind, subject, stakes, post, time.time(), agent, event),
            )
        return int(cursor.lastrowid or 0)

    def inbox(self, tier: str | None = None, resolved: bool = False) -> list[dict[str, Any]]:
        """Return the open items, highest stakes first, of one tier if `tier`, or the resolved ones."""
        state = "resolved IS NOT NULL" if resolved else "resolved IS NULL"
        order = "resolved DESC" if resolved else "stakes DESC, id"
        if tier is None:
            return self._all(f"SELECT * FROM inbox WHERE {state} ORDER BY {order}")  # noqa: S608  fixed text
        return self._all(f"SELECT * FROM inbox WHERE tier = ? AND {state} ORDER BY {order}", tier)  # noqa: S608

    def inbox_item(self, item: int) -> dict[str, Any] | None:
        """Return inbox item `item`, open or resolved."""
        return self._one("SELECT * FROM inbox WHERE id = ?", item)

    def resolve(self, item: int, resolution: str) -> None:
        """Close inbox item `item`."""
        with self._write() as db:
            db.execute("UPDATE inbox SET resolved = ?, resolution = ? WHERE id = ?", (time.time(), resolution, item))

    def resolve_post(self, post: int, resolution: str) -> None:
        """Close every open inbox item about post `post`."""
        with self._write() as db:
            db.execute(
                "UPDATE inbox SET resolved = ?, resolution = ? WHERE post = ? AND resolved IS NULL",
                (time.time(), resolution, post),
            )

    # The hub's checks of the work of conclusions, and of the integration branch itself (post None).

    def add_check(
        self,
        post: int | None,
        base: str,
        heads: list[str],
        command: str,
        status: str,
        conflicts: list[str] | None = None,
        files: list[str] | None = None,
        stat: str = "",
        code: int | None = None,
        warnings: int | None = None,
        tail: str = "",
        seconds: float = 0.0,
    ) -> int:
        """Record a check: of conclusion `post`, whose work is the branches and commits of `heads`, merged onto the
        integration branch at commit `base`; or of the integration branch alone, for `post` None. Return its id.
        """
        with self._write() as db:
            cursor = db.execute(
                "INSERT INTO checks (post, base, heads, command, status, conflicts, files, stat, code, warnings, tail,"
                " seconds, created) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    post, base, json.dumps(heads), command, status, json.dumps(conflicts or []),
                    json.dumps(files or []), stat, code, warnings, tail, seconds, time.time(),
                ),
            )  # fmt: skip
        return int(cursor.lastrowid or 0)

    def last_check(self, post: int) -> dict[str, Any] | None:
        """Return the latest check of the work of conclusion `post`."""
        return self._one("SELECT * FROM checks WHERE post = ? ORDER BY id DESC LIMIT 1", post)

    def baselines(self, command: str, limit: int = 2) -> list[dict[str, Any]]:
        """Return the latest checks of the integration branch alone with `command`, newest first."""
        return self._all(
            "SELECT * FROM checks WHERE post IS NULL AND command = ? ORDER BY id DESC LIMIT ?", command, limit
        )

    def baseline(self, base: str, command: str) -> dict[str, Any] | None:
        """Return the check of the integration branch at commit `base` with `command`."""
        return self._one(
            "SELECT * FROM checks WHERE post IS NULL AND base = ? AND command = ? ORDER BY id DESC LIMIT 1",
            base,
            command,
        )

    # The review comments the swarm closes, and which accepted conclusion closed each.

    def add_comment(self, label: str, text: str = "") -> None:
        """Register review comment `label`, with its text; a text given again replaces the old one."""
        with self._write() as db:
            db.execute(
                "INSERT INTO comments (label, text, created) VALUES (?, ?, ?) "
                "ON CONFLICT(label) DO UPDATE SET text = CASE WHEN excluded.text != '' THEN excluded.text ELSE text END",
                (label, text, time.time()),
            )

    def comments(self) -> list[dict[str, Any]]:
        """Return the registered review comments, in the order they came."""
        return self._all("SELECT * FROM comments ORDER BY created, label")

    def add_closure(self, label: str, post: int, task: int | None, decider: str, merge: str) -> None:
        """Record that accepted conclusion `post` of `task` closes comment `label`, merged as commit `merge`."""
        with self._write() as db:
            db.execute(
                "INSERT INTO closures (label, post, task, decider, merge, created) VALUES (?, ?, ?, ?, ?, ?)",
                (label, post, task, decider, merge, time.time()),
            )

    def closures(self) -> list[dict[str, Any]]:
        """Return the closures of review comments, oldest first."""
        return self._all("SELECT * FROM closures ORDER BY id")

    def undecided(self) -> list[dict[str, Any]]:
        """Return the visible conclusions that wait for a decision, oldest first."""
        return self._all(
            "SELECT * FROM posts WHERE type = 'conclusion' AND verdict IN ('', 'contested') AND state = 'visible'"
            " ORDER BY id"
        )

    # The meters.

    def record_usage(
        self,
        actor: str,
        model: str,
        tier: str,
        input_tokens: int = 0,
        cached_tokens: int = 0,
        output_tokens: int = 0,
        usd: float = 0.0,
        seconds: float = 0.0,
        role: str = "",
        task: int | None = None,
    ) -> None:
        """Record what one call or session used."""
        with self._write() as db:
            db.execute(
                "INSERT INTO usage (time, actor, role, task, model, tier, input_tokens, cached_tokens, output_tokens, usd, seconds)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (time.time(), actor, role, task, model, tier, input_tokens, cached_tokens, output_tokens, usd, seconds),
            )

    def record_gpu(
        self, host: str, seconds: float, serving: bool, utilization: int | None, power_w: float | None
    ) -> None:
        """Record one interval of a GPU: how long, and whether a swarm server ran on it."""
        with self._write() as db:
            db.execute(
                "INSERT INTO gpu (time, host, seconds, serving, utilization, power_w) VALUES (?, ?, ?, ?, ?, ?)",
                (time.time(), host, seconds, int(serving), utilization, power_w),
            )

    def dashboard(self) -> dict[str, Any]:
        """Return the measures of the cost plan: spend by role and task, waste, and progress per cost."""
        spend = self.spend()
        by_role = self._all(
            "SELECT role, tier, SUM(usd) AS usd, SUM(input_tokens + output_tokens) AS tokens, COUNT(DISTINCT task) AS tasks"
            " FROM usage WHERE role != '' GROUP BY role, tier ORDER BY usd DESC, tokens DESC"
        )
        by_task = self._all(
            "SELECT u.task, t.title, t.kind, t.status, SUM(u.usd) AS usd, SUM(u.input_tokens + u.output_tokens) AS tokens"
            " FROM usage u JOIN tasks t ON t.id = u.task GROUP BY u.task ORDER BY usd DESC, tokens DESC LIMIT 10"
        )
        waste = (
            self._one(
                "SELECT SUM(u.usd) AS usd, SUM(u.input_tokens + u.output_tokens) AS tokens FROM usage u"
                " JOIN tasks t ON t.id = u.task WHERE t.status IN ('failed', 'cancelled')"
            )
            or {}
        )
        decided = {"accepted": 0, "rejected": 0}
        for row in self._all("SELECT verdict, COUNT(*) AS n FROM posts WHERE type = 'conclusion' GROUP BY verdict"):
            if row["verdict"] in decided:
                decided[row["verdict"]] = row["n"]
        accepted = decided["accepted"]
        return {
            "by_role": by_role,
            "by_task": by_task,
            "waste": {"usd": round(waste.get("usd") or 0.0, 4), "tokens": waste.get("tokens") or 0},
            **decided,
            "usd_per_accepted": round(spend["usd"] / accepted, 4) if accepted else None,
            "gpu_hours_per_accepted": round(spend["gpu_hours"] / accepted, 3) if accepted else None,
            "teamwork": self.teamwork(),
        }

    def teamwork(self) -> dict[str, int]:
        """Return how much the agents of the crew work together: citations of each other's posts, questions asked
        and answered by another, conclusions fixed after a challenge and accepted, and tasks that build on others.
        """
        # The crew are the actors with a role of the config to follow: the agents the Admin hired.
        citations = self._one(
            "SELECT COUNT(*) AS n FROM posts p, json_each(p.refs) r JOIN posts q ON q.id = r.value"
            " JOIN actors x ON x.name = p.author JOIN actors y ON y.name = q.author"
            " WHERE q.author != p.author AND x.spec != '' AND y.spec != '' AND p.state = 'visible'"
        )
        questions = self._one(
            "SELECT COUNT(*) AS asked, SUM(EXISTS (SELECT 1 FROM posts a JOIN actors y ON y.name = a.author"
            " WHERE a.parent = q.id AND a.author != q.author AND y.spec != '' AND a.state = 'visible')) AS answered"
            " FROM posts q JOIN actors x ON x.name = q.author WHERE q.type = 'question' AND q.state = 'visible'"
            " AND x.spec != ''"
        )
        fixed = self._one(
            "SELECT COUNT(*) AS revised, SUM(EXISTS (SELECT 1 FROM tasks t WHERE t.parent = p.task AND t.kind = 'revise'"
            " AND t.result IN (SELECT id FROM posts WHERE verdict = 'accepted'))) AS accepted FROM posts p"
            " WHERE p.type = 'conclusion' AND p.verdict = 'revised'"
        )
        # A task built on others once it reported a conclusion, on a task another agent did.
        after = self._one(
            "SELECT COUNT(*) AS n FROM tasks t JOIN posts r ON r.id = t.result WHERE r.type = 'conclusion'"
            " AND EXISTS (SELECT 1 FROM json_each(t.after) a JOIN tasks d ON d.id = a.value"
            " WHERE d.assignee != t.assignee)"
        )
        return {
            "citations": int((citations or {}).get("n") or 0),
            "questions": int((questions or {}).get("asked") or 0),
            "answered": int((questions or {}).get("answered") or 0),
            "revised": int((fixed or {}).get("revised") or 0),
            "revised_accepted": int((fixed or {}).get("accepted") or 0),
            "building_on_others": int((after or {}).get("n") or 0),
        }

    def spend(self) -> dict[str, Any]:
        """Return the totals of the meters: dollars, tokens and GPU-hours, by tier, model and host."""
        by_tier = self._all(
            "SELECT tier, SUM(usd) AS usd, SUM(input_tokens) AS input_tokens, SUM(cached_tokens) AS cached_tokens,"
            " SUM(output_tokens) AS output_tokens, COUNT(*) AS calls FROM usage GROUP BY tier ORDER BY tier"
        )
        by_model = self._all(
            "SELECT model, tier, SUM(usd) AS usd, SUM(input_tokens + cached_tokens + output_tokens) AS tokens,"
            " COUNT(*) AS calls FROM usage GROUP BY model, tier ORDER BY usd DESC, tokens DESC"
        )
        by_host = self._all(
            "SELECT host, SUM(CASE WHEN serving THEN seconds ELSE 0 END) / 3600.0 AS gpu_hours,"
            " SUM(CASE WHEN serving AND power_w IS NOT NULL THEN power_w * seconds ELSE 0 END) / 3.6e6 AS kwh"
            " FROM gpu GROUP BY host ORDER BY host"
        )
        usd = 0.0
        for row in by_tier:
            usd += row["usd"] or 0.0
        gpu_hours = 0.0
        kwh = 0.0
        for row in by_host:
            gpu_hours += row["gpu_hours"] or 0.0
            kwh += row["kwh"] or 0.0
        return {
            "usd": round(usd, 4),
            "gpu_hours": round(gpu_hours, 3),
            "kwh": round(kwh, 3),
            "by_tier": by_tier,
            "by_model": by_model,
            "by_host": by_host,
        }
