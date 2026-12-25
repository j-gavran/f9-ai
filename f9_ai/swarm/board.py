"""The board of the swarm in SQLite: posts and threads, messages, tasks, the log, the Admin's inbox and the meters.

Every row belongs to a subforum, by its column `forum`: a `Board` reads and writes the rows of one subforum, and
`Board.scope` gives the board of another, on the same database. Each subforum numbers its own posts and tasks.
A swarm reads its own board alone: its agents and its Admin search, read and cite the posts of its subforum, since
the posts of the others would only be noise. Only the website's front page shows every subforum's topics and their
threads (`everywhere`), for the people who read it.
Only the hub writes to it, from the threads of its web server, so every call takes one lock.
"""

import contextlib
import copy
import json
import re
import secrets
import sqlite3
import time
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from f9_ai.swarm.watched import WatchedLock

# What an agent posts as it works; its report is a conclusion, or a finding or a blocker when it did not finish.
AGENT_TYPES = ("finding", "question", "blocker")
REPORT_TYPES = ("conclusion", "finding", "blocker")
ADMIN_TYPES = (*AGENT_TYPES, "guidance", "goal")
USER_TYPES = ("question", "finding", "guidance")  # what the owner posts on the website
LONG = 8  # a final report may be this many times as long as a post
VERDICTS = ("", "accepted", "rejected")
# A task is its agent's from the start: it waits for a free slot of the agent's model, runs, and ends.
TASK_STATES = ("assigned", "working", "done", "failed", "cancelled")
OVER = ("done", "failed", "cancelled")  # the states of a task that is over
RANKS = ("admin", "agent", "user", "guest", "viewer")
# An @-mention: the name of an agent, or admin, after an @ that no word or @ comes right before, so that an email
# address is none.
MENTION = re.compile(r"(?<![\w@])@([A-Za-z][A-Za-z0-9_-]{0,31})")
# A message that waits for its answer: a message to one agent, not an answer itself, and not answered yet, by an
# agent that is not retired: a retired one never answers.
WAITING = (
    "kind = 'message' AND reply_to IS NULL AND answer IS NULL AND recipient NOT IN ('all', 'admin') AND NOT EXISTS "
    "(SELECT 1 FROM actors WHERE actors.forum = messages.forum AND actors.name = messages.recipient"
    " AND actors.status = 'retired')"
)
EVERYWHERE = "*"  # the meta rows of the whole board, such as its version, under this name of no subforum
YOURS = "~"  # the share of a user's own use without a board, by its name: ~jang, beside their subforums
FORMER = "former_forums"  # the names of the deleted subforums, kept when the books are cleared: none is used again
# Progress alone, such as a task's turns and heartbeat, the spend and the GPU time, which come several times a second
# in a busy subforum, reaches the website at most this often: every change shows it anyway.
PROGRESS_SECONDS = 30.0
PROGRESS_FIELDS = frozenset({"heartbeat", "turns", "tokens", "usd", "calls", "warned"})  # of a task, not its state
# The tables of a subforum that go with it when it is deleted; its usage and GPU time stay in the books.
DELETED_TABLES = ("meta", "actors", "posts", "messages", "tasks", "events", "inbox")
MAX_TOPICS = 5  # topics of a post or a subforum
TOPIC_CHARS = 64
# A post that has topic `?`.
HAS_TOPIC = "EXISTS (SELECT 1 FROM json_each(p.topics) t WHERE t.value = ?)"
MAX_THREADS = 1000  # threads a board lists at most, the latest active first: its page shows them a page at a time
# The columns added since the first boards, which a board made before them gets when it opens: table, column, type.
ADDED = (
    ("tasks", "failures", "INTEGER NOT NULL DEFAULT 0"),
    ("users", "blocked", "TEXT NOT NULL DEFAULT ''"),
    ("users", "signed_out", "REAL NOT NULL DEFAULT 0"),
    ("usage", "client", "TEXT NOT NULL DEFAULT ''"),
    ("usage", "requests", "INTEGER NOT NULL DEFAULT 0"),
    ("posts", "evidence", "TEXT NOT NULL DEFAULT '{}'"),
    ("pledges", "quota_pct", "REAL NOT NULL DEFAULT 50"),
    ("pledges", "extra_usd", "REAL NOT NULL DEFAULT 0"),
    ("usage", "extra_usd", "REAL NOT NULL DEFAULT 0"),
    ("pledges", "cern", "INTEGER NOT NULL DEFAULT 0"),
    ("actors", "limits", "TEXT NOT NULL DEFAULT '{}'"),
    ("actors", "tools", "TEXT NOT NULL DEFAULT '[]'"),
)
# The columns taken out since, which a board made before goes without when it opens: table, column. What its owner
# said became of a task's accepted work; a pledge's cap of dollars a day, which counted what subscriptions paid too;
# and what the swarms of roles had: their ranks and roles, scores and mutes, reviews, votes, locks and summaries of
# threads, areas, priorities and plans of tasks, the tiers and stakes of the inbox, and the versions of the prompts.
DROPPED = (
    ("tasks", "merge"), ("pledges", "daily_usd"),
    ("actors", "role"), ("actors", "until"), ("actors", "spec"), ("actors", "prompt"), ("actors", "score"),
    ("posts", "disputes"), ("posts", "subforum"), ("posts", "state"), ("posts", "review"), ("posts", "pinned"),
    ("posts", "locked"), ("posts", "summary"), ("posts", "summarized"), ("posts", "version"),
    ("tasks", "role"), ("tasks", "priority"), ("tasks", "created_by"), ("tasks", "parent"), ("tasks", "subforum"),
    ("tasks", "kind"), ("tasks", "post"), ("tasks", "after"), ("tasks", "closes"), ("tasks", "tools"),
    ("tasks", "version"),
    ("events", "delta"), ("inbox", "tier"), ("inbox", "stakes"), ("inbox", "event"),
)  # fmt: skip
# The tables and the settings of the whole board taken out since, which a board made before goes without: the audits,
# re-checks of accepted results by a master's agents; and the votes, the hand-offs between tasks, the checks of merged
# work and the review comments of the swarms of roles.
DROPPED_TABLES = ("audits", "votes", "releases", "checks", "comments", "closures")
DROPPED_SETTINGS = ("audits", "audit_run")
# The ranks of the agents of the swarms of roles, which are agents now.
OLD_RANKS = ("member", "staff", "lead")
# The setting of the whole board that says its pledges are of a share of a Claude week and of the CERN models, no more of
# agents by model, which the masters' budget gives now: set on a board made new, and once `migrate_pledges` turned those
# of a board made before; once set, it turns none.
PLEDGES_TURNED = "pledges_turned"
TOOL_VIAS = (
    "board",
    "agent",
    "mcp",
    "session",
)  # who called a tool: an agent of a subforum, a user's subagent, a user's MCP client, or a user's own session on the
# swarm's models, such as a chat, VS Code, Claude Code or f9-ai run, as their runner's endpoint saw its results
MAX_TOOLS = 200  # tools of one process that its report counts at most
CLIENT_CHARS = 40  # the name of a client, such as VS Code, at most
# Claude Code's own tools, by the name of the swarm agent's tool that does the same.
SAME_TOOLS = {"Read": "read_file", "Write": "write_file", "Edit": "edit_file", "MultiEdit": "edit_file", "Bash": "bash",
              "Glob": "glob", "Grep": "grep", "LS": "list_dir"}  # fmt: skip
ADMIN_SERVER = "admin"  # the name of the MCP server of the Admin's tools in its Claude session
# The Admin's tools that do what a tool of every agent does, by the name of that agent's tool.
ADMIN_SAME = {"search": "board_search", "read_post": "board_read"}
# What a client's User-Agent or MCP name holds, and the name the front page gives it.
CLIENTS = (("claude-cli", "Claude Code"), ("claude-code", "Claude Code"), ("claude code", "Claude Code"),
           ("visual studio code", "VS Code"), ("vscode", "VS Code"), ("vs code", "VS Code"), ("copilot", "VS Code"),
           ("f9-ai", "f9-ai run"))  # fmt: skip
SAMPLE_DAYS = 90  # the samples of the pcs and of the models' slots are kept this long

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    forum TEXT NOT NULL DEFAULT '', key TEXT NOT NULL, value TEXT NOT NULL, PRIMARY KEY (forum, key)
);
CREATE TABLE IF NOT EXISTS actors (
    forum TEXT NOT NULL DEFAULT '', name TEXT NOT NULL, rank TEXT NOT NULL, model TEXT NOT NULL DEFAULT '',
    token TEXT UNIQUE NOT NULL, status TEXT NOT NULL DEFAULT 'active', created REAL NOT NULL, expires REAL,
    task INTEGER, seen_message INTEGER NOT NULL DEFAULT 0, seen_post INTEGER NOT NULL DEFAULT 0, effort TEXT,
    skills TEXT NOT NULL DEFAULT '[]', limits TEXT NOT NULL DEFAULT '{}', tools TEXT NOT NULL DEFAULT '[]',
    PRIMARY KEY (forum, name)
);
CREATE TABLE IF NOT EXISTS posts (
    key INTEGER PRIMARY KEY, id INTEGER NOT NULL, forum TEXT NOT NULL DEFAULT '', author TEXT NOT NULL, type TEXT NOT NULL, title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '', thread INTEGER, parent INTEGER, refs TEXT NOT NULL DEFAULT '[]', task INTEGER,
    verdict TEXT NOT NULL DEFAULT '', created REAL NOT NULL, topics TEXT NOT NULL DEFAULT '[]',
    evidence TEXT NOT NULL DEFAULT '{}', UNIQUE (forum, id)
);
CREATE INDEX IF NOT EXISTS posts_thread ON posts(forum, thread);
CREATE VIRTUAL TABLE IF NOT EXISTS posts_fts USING fts5(title, body, topics, content='posts', content_rowid='key');
CREATE TRIGGER IF NOT EXISTS posts_ai AFTER INSERT ON posts BEGIN
    INSERT INTO posts_fts(rowid, title, body, topics) VALUES (new.key, new.title, new.body, new.topics);
END;
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY, forum TEXT NOT NULL DEFAULT '', sender TEXT NOT NULL, recipient TEXT NOT NULL, body TEXT NOT NULL,
    created REAL NOT NULL, kind TEXT NOT NULL DEFAULT 'message', reply_to INTEGER, answer INTEGER
);
CREATE INDEX IF NOT EXISTS messages_forum ON messages(forum, id);
CREATE TABLE IF NOT EXISTS tasks (
    key INTEGER PRIMARY KEY, id INTEGER NOT NULL, forum TEXT NOT NULL DEFAULT '', title TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'assigned', assignee TEXT, run TEXT, result INTEGER,
    created REAL NOT NULL, updated REAL NOT NULL, model TEXT NOT NULL DEFAULT '', started REAL, heartbeat REAL,
    turns INTEGER NOT NULL DEFAULT 0, tokens INTEGER NOT NULL DEFAULT 0, usd REAL NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0, calls TEXT NOT NULL DEFAULT '[]', warned INTEGER NOT NULL DEFAULT 0,
    failures INTEGER NOT NULL DEFAULT 0, UNIQUE (forum, id)
);
CREATE INDEX IF NOT EXISTS tasks_forum ON tasks(forum, status);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY, forum TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL, actor TEXT NOT NULL, subject TEXT NOT NULL,
    reason TEXT NOT NULL, post INTEGER, created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS inbox (
    id INTEGER PRIMARY KEY, forum TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL, subject TEXT NOT NULL, post INTEGER,
    created REAL NOT NULL, resolved REAL, resolution TEXT, agent TEXT
);
CREATE TABLE IF NOT EXISTS users (
    name TEXT PRIMARY KEY, token TEXT UNIQUE NOT NULL, created REAL NOT NULL, blocked TEXT NOT NULL DEFAULT '',
    signed_out REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS pledges (
    name TEXT PRIMARY KEY, models TEXT NOT NULL DEFAULT '{}', updated REAL NOT NULL, quota_pct REAL NOT NULL DEFAULT 50,
    extra_usd REAL NOT NULL DEFAULT 0, cern INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS skills (
    name TEXT PRIMARY KEY, description TEXT NOT NULL, instructions TEXT NOT NULL, author TEXT NOT NULL,
    created REAL NOT NULL, updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS usage (
    id INTEGER PRIMARY KEY, forum TEXT NOT NULL DEFAULT '', runner TEXT NOT NULL DEFAULT '', time REAL NOT NULL, actor TEXT NOT NULL, role TEXT NOT NULL DEFAULT '',
    task INTEGER, model TEXT NOT NULL, tier TEXT NOT NULL, input_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0,
    usd REAL NOT NULL DEFAULT 0, seconds REAL NOT NULL DEFAULT 0, extra_usd REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS usage_time ON usage(time);
CREATE INDEX IF NOT EXISTS usage_forum ON usage(forum);
CREATE TABLE IF NOT EXISTS gpu (
    id INTEGER PRIMARY KEY, forum TEXT NOT NULL DEFAULT '', time REAL NOT NULL, host TEXT NOT NULL, seconds REAL NOT NULL,
    serving INTEGER NOT NULL, utilization INTEGER, power_w REAL
);
CREATE INDEX IF NOT EXISTS gpu_time ON gpu(time);
CREATE INDEX IF NOT EXISTS gpu_forum ON gpu(forum);
CREATE TABLE IF NOT EXISTS tools (
    id INTEGER PRIMARY KEY, forum TEXT NOT NULL DEFAULT '', time REAL NOT NULL, actor TEXT NOT NULL, tool TEXT NOT NULL,
    calls INTEGER NOT NULL, via TEXT NOT NULL, client TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS tools_time ON tools(time);
CREATE INDEX IF NOT EXISTS tools_via ON tools(via, time);
CREATE TABLE IF NOT EXISTS subagents (
    id TEXT PRIMARY KEY, user TEXT NOT NULL, model TEXT NOT NULL, mode TEXT NOT NULL, client TEXT NOT NULL DEFAULT '',
    runner TEXT NOT NULL DEFAULT '', status TEXT NOT NULL, created REAL NOT NULL, started REAL, ended REAL,
    files INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY, user TEXT NOT NULL, kind TEXT NOT NULL, client TEXT NOT NULL DEFAULT '', started REAL NOT NULL,
    seen REAL NOT NULL, ended REAL, calls INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS pcs (
    time REAL NOT NULL, host TEXT NOT NULL, utilization REAL, used_mib REAL, total_mib REAL, swarm_mib REAL, power_w REAL
);
CREATE INDEX IF NOT EXISTS pcs_time ON pcs(time);
CREATE TABLE IF NOT EXISTS load (
    time REAL NOT NULL, model TEXT NOT NULL, running INTEGER NOT NULL, capacity INTEGER NOT NULL, waiting INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS load_time ON load(time);
CREATE TABLE IF NOT EXISTS embedded (kind TEXT NOT NULL, ref INTEGER NOT NULL, PRIMARY KEY (kind, ref));
"""
# The posts and tasks the board keeps vectors of, by meaning, in tables vec_posts and vec_tasks of sqlite-vec: made
# when the first vectors come, of their size, and made anew for another embedding model. Their rows are the keys of
# the posts and tasks: each subforum numbers its own posts and tasks from 1, and the key is the board's.
VECTOR_KINDS = ("post", "task")
VECTOR_TABLES = {"post": "posts", "task": "tasks"}
# A post as a reference: #12 or 12, of the reader's subforum.
REF = re.compile(r"^#?(\d+)$")
# A task by its number: t12, as the swarm writes it, apart from the posts; where only a task fits, also 12 or #12.
TASK_REF = re.compile(r"(?:task\s*)?[t#]?(\d+)", re.IGNORECASE)


class BoardError(ValueError):
    """A request the board refuses, such as a post that is too long or cites a post that does not exist."""


def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    data = dict(row)
    for key in ("refs", "calls", "topics", "evidence", "skills", "limits", "tools"):
        if isinstance(data.get(key), str):  # JSON; `calls` is also the count of calls in the meters
            data[key] = json.loads(data[key])
    return data


def topics_of(values: Any) -> list[str]:
    """Return `values`, a list or a text of words separated by commas, as the topics of a post or a subforum: in
    lower case, with - between words, without what is not a letter, a digit or one of +._-, at most MAX_TOPICS.
    """
    if values is None or values == "":
        return []
    if isinstance(values, str):
        values = values.split(",")
    if not isinstance(values, list):
        raise BoardError('topics is a list of short words, such as ["pytorch", "data-loading"].')
    found: list[str] = []
    for value in values:
        topic = re.sub(r"[^a-z0-9+._-]+", "-", str(value).strip().lower().lstrip("#")).strip("-._")
        topic = topic[:TOPIC_CHARS].strip("-._")
        if topic and topic not in found:
            found.append(topic)
    return found[:MAX_TOPICS]


def ref_of(value: Any) -> int:
    """Return the id of the post that reference `value` names: 12 or "#12", of the reader's subforum."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    found = REF.match(str(value).strip())
    if found is None:
        if re.fullmatch(r"t\d+", str(value).strip()):
            raise BoardError(
                f"{value} is a task, not a post: name posts here, as #12, and a task in your text, as {value}."
            )
        raise BoardError(f"{value!r} is no post: name one as #12, of your subforum.")
    return int(found.group(1))


def task_ref(task_id: Any) -> str:
    """Return how the swarm writes task `task_id`: t12, which no reader takes for post #12."""
    return f"t{task_id}"


def tool_name(name: str) -> str:
    """Return the name of a tool as the front page counts it, one name whoever called it. A tool of an MCP server goes
    by its own name, without the server's, which a Claude session puts before it: mcp__atlas__aos_search is
    aos_search, as the swarm's other agents call it, and mcp__swarm__post is post. A tool of the Admin's, or of
    Claude Code's own, that does what a tool of the swarm's agents does goes by that tool's name: the Admin's search
    is board_search, and Read is read_file. A name counted so already stays as it is; so does server/tool, as the
    board kept an MCP server's tool before, made one name too.
    """
    server, tool = "", name
    if name[:5].lower() == "mcp__":  # as a model may write it too: Mcp__atlas__fs_grep
        server, _, tool = name[5:].partition("__")
    elif "/" in name:
        server, _, tool = name.partition("/")
    if not tool:
        return name
    if server == ADMIN_SERVER:
        return ADMIN_SAME.get(tool, tool)
    return tool if server else SAME_TOOLS.get(tool, tool)


def client_name(said: str) -> str:
    """Return the name of the client that `said` names, a User-Agent or the name an MCP client gives: Claude Code,
    VS Code or f9-ai run; else its first word, "other" for none.
    """
    low = said.lower()
    for mark, name in CLIENTS:
        if mark in low:
            return name
    return said.split("/")[0].split(" ")[0].strip()[:CLIENT_CHARS] or "other"


def tool_counts(found: Any) -> dict[str, int]:
    """Return the tool calls that a process told, by tool, as `tool_name` names them: at most MAX_TOOLS tools, only
    counts that are whole numbers above zero.
    """
    counts: dict[str, int] = {}
    if not isinstance(found, dict):
        return counts
    for name, count in list(found.items())[:MAX_TOOLS]:
        if isinstance(name, str) and isinstance(count, int) and not isinstance(count, bool) and count > 0:
            key = tool_name(name)[:64]
            counts[key] = counts.get(key, 0) + count
    return counts


def task_number(value: Any) -> int | None:
    """Return the task that `value` names by its number, where only a task fits: 12, "12", "t12", "#12" or
    "task 12"; None for anything else, such as an agent's name.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    found = TASK_REF.fullmatch(str(value).strip())
    return int(found.group(1)) if found else None


def mentioned(text: str) -> set[str]:
    """Return the names that `text` mentions with @, such as worker-2 in "@worker-2, which loss?"."""
    return {name.rstrip("-_") for name in MENTION.findall(text)}


def _pledge(row: dict[str, Any]) -> dict[str, Any]:
    """Return a pledge as its row of the board has it."""
    return {"quota_pct": float(row["quota_pct"]), "cern": bool(row["cern"]), "updated": row["updated"]}


def _rows(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    result = []
    for row in rows:
        data = _row(row)
        if data is not None:
            result.append(data)
    return result


class Board:
    """The rows of subforum `forum` of the board in `path`."""

    def __init__(
        self,
        path: Path,
        title_chars: int = 100,
        body_chars: int = 1500,
        admin_body_chars: int | None = None,
        forum: str = "",
        wal: bool = False,
    ) -> None:
        self.path = path
        self.wal = wal
        self.forum = forum
        self.title_chars = title_chars
        self.body_chars = body_chars
        self.admin_body_chars = admin_body_chars or body_chars  # the Admin's posts may be longer
        self._lock = WatchedLock("the board")  # the log names a long hold of it, or a long wait
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        if wal:  # one that others read, such as a backup, while it writes: on a local disk alone, never a network one
            self._db.execute("PRAGMA journal_mode=WAL")
        self._shown: dict[str, float] = {}  # when the version of each subforum last moved, shared by its scopes
        # The rows of the reads a round repeats most, by query and arguments, with the board's count of changed rows
        # when read: good until a write changes one. Shared by the scopes, as their connection is.
        self._kept: dict[tuple[Any, ...], tuple[int, list[dict[str, Any]]]] = {}
        self._db.row_factory = sqlite3.Row
        with self._lock:
            found = self._db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'pledges'").fetchone()
            self._db.executescript(SCHEMA)
            if found is None:  # a board made new: its pledges are of shares from the start, with nothing to turn
                self._db.execute(
                    "INSERT OR IGNORE INTO meta (forum, key, value) VALUES (?, ?, '1')", (EVERYWHERE, PLEDGES_TURNED)
                )
            for table, column, kind in ADDED:  # to a board made before them
                if column not in {row[1] for row in self._db.execute(f"PRAGMA table_info({table})")}:
                    self._db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
            for table, column in DROPPED:  # from a board made before
                if column in {row[1] for row in self._db.execute(f"PRAGMA table_info({table})")}:
                    self._db.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
            for table in DROPPED_TABLES:
                self._db.execute(f"DROP TABLE IF EXISTS {table}")
            for key in DROPPED_SETTINGS:
                self._db.execute("DELETE FROM meta WHERE forum = ? AND key = ?", (EVERYWHERE, key))
            marks = ",".join("?" * len(OLD_RANKS))
            self._db.execute(f"UPDATE actors SET rank = 'agent' WHERE rank IN ({marks})", OLD_RANKS)  # noqa: S608
            # The tasks the swarms of roles left open, proposed or in review: their subforums ended with them undone.
            marks = ",".join("?" * len(TASK_STATES))
            self._db.execute(f"UPDATE tasks SET status = 'cancelled' WHERE status NOT IN ({marks})", TASK_STATES)  # noqa: S608
            # The columns of the task list: not the last calls of each task, which only its heartbeat checks, and
            # which made more than half of the list of a big subforum, and of the time to read it.
            named = [row[1] for row in self._db.execute("PRAGMA table_info(tasks)") if row[1] != "calls"]
            self._task_columns = ", ".join(named)
        self.vectors = self._load_vectors()  # whether it keeps vectors: sqlite-vec loads here

    def scope(
        self,
        forum: str,
        title_chars: int | None = None,
        body_chars: int | None = None,
        admin_body_chars: int | None = None,
    ) -> "Board":
        """Return the board of subforum `forum`, on the same database: its posts, tasks, actors and settings alone,
        with its own limits of a post if given.
        """
        other = copy.copy(self)  # the connection and its lock are shared
        other.forum = forum
        other.title_chars = title_chars or self.title_chars
        other.body_chars = body_chars or self.body_chars
        other.admin_body_chars = admin_body_chars or other.body_chars
        return other

    def _load_vectors(self) -> bool:
        """Load sqlite-vec into the connection, and return whether it loaded: a Python whose SQLite loads no
        extensions keeps no vectors, and the board searches by words alone.
        """
        try:
            import sqlite_vec  # here: without it, the board works on, by words

            with self._lock:
                self._db.enable_load_extension(True)
                sqlite_vec.load(self._db)
                self._db.enable_load_extension(False)
        except (ImportError, AttributeError, sqlite3.Error):
            return False
        return True

    def unembedded(self, kind: str, limit: int) -> list[dict[str, Any]]:
        """Return up to `limit` posts, or tasks, of every subforum without a vector yet, the newest first:
        their key of the board as `ref`, `forum` and `text`, the title and the body or detail.
        """
        if kind == "post":
            return self._all(
                "SELECT key AS ref, forum, title || char(10) || char(10) || COALESCE(body, '') AS text FROM posts"
                " WHERE key NOT IN (SELECT ref FROM embedded WHERE kind = 'post')"
                " ORDER BY key DESC LIMIT ?",
                limit,
            )
        return self._all(
            "SELECT key AS ref, forum, title || char(10) || char(10) || COALESCE(detail, '') AS text FROM tasks"
            " WHERE key NOT IN (SELECT ref FROM embedded WHERE kind = 'task') ORDER BY key DESC LIMIT ?",
            limit,
        )

    def store_vectors(self, kind: str, rows: list[tuple[int, str, bytes]], model: str) -> None:
        """Keep the vectors of posts or tasks, given as (key, subforum, float32 bytes), that embedding model `model`
        made. Those of another model, or of another size, go first: the board embeds everything anew.
        """
        if not rows or not self.vectors:
            return
        dims = len(rows[0][2]) // 4
        with self._write(visible=False) as db:
            found = dict(
                db.execute(
                    "SELECT key, value FROM meta WHERE forum = '' AND key IN ('vector_model', 'vector_dims')"
                ).fetchall()
            )
            if found.get("vector_model") != model or found.get("vector_dims") != str(dims):
                self._drop_vectors(db)
                for key, value in (("vector_model", model), ("vector_dims", str(dims))):
                    db.execute("INSERT INTO meta (forum, key, value) VALUES ('', ?, ?)", (key, value))
            for name in VECTOR_KINDS:
                db.execute(
                    f"CREATE VIRTUAL TABLE IF NOT EXISTS vec_{name}s USING vec0("
                    f"forum TEXT PARTITION KEY, embedding FLOAT[{dims}] distance_metric=cosine)"
                )
            for ref, forum, vector in rows:
                db.execute(f"DELETE FROM vec_{kind}s WHERE rowid = ?", (ref,))  # noqa: S608  our names
                db.execute(
                    f"INSERT INTO vec_{kind}s (rowid, forum, embedding) VALUES (?, ?, ?)",  # noqa: S608  our names
                    (ref, forum, vector),
                )
                db.execute("INSERT OR IGNORE INTO embedded (kind, ref) VALUES (?, ?)", (kind, ref))

    def keep_vectors_of(self, model: str) -> None:
        """Drop the vectors that another embedding model made, such as the one of the config before: the board
        embeds every post and task anew with `model`, even with nothing new to embed, and no search compares the
        vectors of two models.
        """
        if not self.vectors:
            return
        found = self._one("SELECT value FROM meta WHERE forum = '' AND key = 'vector_model'")
        if found is not None and found["value"] != model:
            with self._write(visible=False) as db:
                self._drop_vectors(db)

    @staticmethod
    def _drop_vectors(db: sqlite3.Connection) -> None:
        """Drop every vector, and the model that made them, in the transaction of `db`."""
        for name in VECTOR_KINDS:
            db.execute(f"DROP TABLE IF EXISTS vec_{name}s")
        db.execute("DELETE FROM embedded")
        db.execute("DELETE FROM meta WHERE forum = '' AND key IN ('vector_model', 'vector_dims')")

    def nearest(self, kind: str, vector: bytes, k: int) -> list[tuple[int, float]]:
        """Return the `k` posts, or tasks, of this subforum closest in meaning to `vector`, as (id, similarity), the
        closest first. None without vectors yet.
        """
        found = self._near(kind, vector, k)
        if not found:
            return []
        ids = {
            int(row["key"]): int(row["id"])
            for row in self._all(
                f"SELECT key, id FROM {VECTOR_TABLES[kind]} WHERE forum = ? AND key IN ({','.join('?' * len(found))})",  # noqa: S608  our names
                self.forum,
                *[key for key, _ in found],
            )
        }
        return [(ids[key], similarity) for key, similarity in found if key in ids]

    def nearest_posts(self, vector: bytes, k: int) -> list[tuple[dict[str, Any], float]]:
        """Return the `k` posts of this subforum closest in meaning to `vector`, as (post, similarity), the closest
        first.
        """
        found = self._near("post", vector, k)
        if not found:
            return []
        posts = {
            int(post["key"]): post
            for post in self._posts(
                f"SELECT * FROM posts WHERE key IN ({','.join('?' * len(found))})",  # noqa: S608  marks only
                *[key for key, _ in found],
            )
        }
        return [(posts[key], similarity) for key, similarity in found if key in posts]

    def _near(self, kind: str, vector: bytes, k: int) -> list[tuple[int, float]]:
        """Return the keys of the `k` posts or tasks of this subforum closest to `vector`, with their similarity."""
        if not self.vectors:
            return []
        try:
            rows = self._all(
                f"SELECT rowid AS ref, distance FROM vec_{kind}s WHERE embedding MATCH ? AND k = ? AND forum = ?",  # noqa: S608  our names
                vector,
                k,
                self.forum,
            )
        except sqlite3.OperationalError:  # no vectors yet, or of another size than `vector`
            return []
        return [(int(row["ref"]), 1.0 - float(row["distance"])) for row in rows]

    def vector_of(self, kind: str, ref: int) -> bytes | None:
        """Return the vector of post or task `ref` of this subforum, or None without one yet."""
        if not self.vectors:
            return None
        key = self._one(f"SELECT key FROM {VECTOR_TABLES[kind]} WHERE forum = ? AND id = ?", self.forum, ref)  # noqa: S608  our names
        if key is None:
            return None
        try:
            row = self._one(f"SELECT embedding FROM vec_{kind}s WHERE rowid = ?", key["key"])  # noqa: S608  our names
        except sqlite3.OperationalError:
            return None
        return bytes(row["embedding"]) if row is not None else None

    @contextmanager
    def _write(self, visible: bool = True, progress: bool = False) -> Iterator[sqlite3.Connection]:
        """Run one transaction, and count it in the versions of the subforum and of the whole board, so the website
        knows when to refresh: not one that changes no row, nor one that changes nothing it shows, such as the
        vectors, unless `visible`; and `progress` alone at most every PROGRESS_SECONDS.
        """
        with self._lock:
            now = time.time()
            self._db.execute("BEGIN IMMEDIATE")
            try:
                before = self._db.total_changes
                yield self._db
                counted = visible and self._db.total_changes > before
                if counted and progress:
                    counted = now - self._shown.get(self.forum, 0.0) >= PROGRESS_SECONDS
                if counted:
                    self._db.execute(
                        "INSERT INTO meta (forum, key, value) VALUES (?, 'version', '1'), (?, 'version', '1') "
                        "ON CONFLICT(forum, key) DO UPDATE SET value = CAST(value AS INTEGER) + 1",
                        (self.forum, EVERYWHERE),
                    )
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            try:
                self._db.execute("COMMIT")
            except sqlite3.Error:
                # Such as a database locked by a reader too long: left open, the transaction would fail every
                # write after it, of every subforum, until the daemon restarts.
                if self._db.in_transaction:
                    self._db.execute("ROLLBACK")
                raise
            if counted:
                self._shown[self.forum] = now

    def _all(self, query: str, *args: Any) -> list[dict[str, Any]]:
        with self._lock:
            return _rows(self._db.execute(query, args).fetchall())

    def _all_kept(self, query: str, *args: Any) -> list[dict[str, Any]]:
        """Return the rows of `query` as `_all` does, from its last run with the same `args` while no row of the board
        changed since: the round of a big subforum reads its tasks dozens of times, and each read held the lock that
        the website's requests wait for. Each row is a copy, which the caller may change.
        """
        with self._lock:
            changes = self._db.total_changes  # of every write on the connection, which every scope shares
            kept = self._kept.get((query, *args))
            if kept is None or kept[0] != changes:
                for key in [key for key, (counted, _) in self._kept.items() if counted != changes]:
                    del self._kept[key]  # out of date: what was read before the last write goes
                kept = (changes, _rows(self._db.execute(query, args).fetchall()))
                self._kept[(query, *args)] = kept
            return [dict(row) for row in kept[1]]

    def _one(self, query: str, *args: Any) -> dict[str, Any] | None:
        with self._lock:
            return _row(self._db.execute(query, args).fetchone())

    def _posts(self, query: str, *args: Any) -> list[dict[str, Any]]:
        """Return the posts of `query`, each with the posts of its subforum it cites, by id, in `refs`: the board keeps
        them by key. What a post of a board made before cited of another subforum is left out: a swarm reads its own.
        """
        posts = self._all(query, *args)
        keys = {key for post in posts for key in post.get("refs") or []}
        if not keys:
            return posts
        where = {
            int(row["key"]): (str(row["forum"]), int(row["id"]))
            for row in self._all(
                f"SELECT key, forum, id FROM posts WHERE key IN ({','.join('?' * len(keys))})",  # noqa: S608  marks only
                *keys,
            )
        }
        for post in posts:
            cited = [where[key] for key in post.get("refs") or [] if key in where]
            post["refs"] = sorted(number for forum, number in cited if forum == post["forum"])
        return posts

    def _post(self, query: str, *args: Any) -> dict[str, Any] | None:
        found = self._posts(query, *args)
        return found[0] if found else None

    def _keys(self, db: sqlite3.Connection, refs: list[Any]) -> list[int]:
        """Return the keys of the posts of this subforum that `refs` names, as #12 or 12."""
        keys = []
        for ref in refs:
            number = ref_of(ref)
            row = db.execute("SELECT key FROM posts WHERE forum = ? AND id = ?", (self.forum, number)).fetchone()
            if row is None:
                raise BoardError(f"Post #{number} does not exist.")
            keys.append(int(row["key"]))
        return sorted(set(keys))

    def backup(self, path: Path) -> None:
        """Copy the whole database to `path`, consistently, while it is in use, readable by its owner alone: it
        holds every token. A board in WAL mode is read through a connection of its own while it writes on, so no
        request waits for the copy; any other under its lock.
        """
        path.unlink(missing_ok=True)
        path.touch(mode=0o600)  # private from its first byte: others may pass through its folder
        target = sqlite3.connect(path)
        try:
            if self.wal:
                source = sqlite3.connect(self.path)
                try:
                    source.backup(target)
                finally:
                    source.close()
            else:
                with self._lock:
                    self._db.backup(target)
        finally:
            target.close()
        path.chmod(0o600)

    def close(self) -> None:
        """Close the database, for every subforum."""
        with self._lock:
            self._db.close()

    # Settings of the swarm: its goal, owner, status, budgets.

    def get(self, key: str, default: str = "") -> str:
        """Return the setting `key`."""
        row = self._one("SELECT value FROM meta WHERE forum = ? AND key = ?", self.forum, key)
        return default if row is None else str(row["value"])

    def set(self, key: str, value: str) -> None:
        """Change the setting `key`."""
        with self._write() as db:
            db.execute(
                "INSERT INTO meta (forum, key, value) VALUES (?, ?, ?) ON CONFLICT(forum, key) DO UPDATE SET value = ?",
                (self.forum, key, value, value),
            )

    def keep(self, key: str, value: str) -> None:
        """Change the setting `key`, one that the website does not show, such as the hub's own counts: it counts no
        new version, which would have the website and the work graph read the board again. An empty value drops the
        setting, so that a thread that writes it after its subforum was deleted brings no row of it back.
        """
        with self._write(visible=False) as db:
            if not value:
                db.execute("DELETE FROM meta WHERE forum = ? AND key = ?", (self.forum, key))
                return
            db.execute(
                "INSERT INTO meta (forum, key, value) VALUES (?, ?, ?) ON CONFLICT(forum, key) DO UPDATE SET value = ?",
                (self.forum, key, value, value),
            )

    def swarm_setting(self, key: str) -> str:
        """Return the setting `key` of the whole board, which no subforum has of its own, such as the masters'
        allocations; "" when it has none.
        """
        row = self._one("SELECT value FROM meta WHERE forum = ? AND key = ?", EVERYWHERE, key)
        return str((row or {}).get("value") or "")

    def set_swarm_setting(self, key: str, value: str) -> None:
        """Change the setting `key` of the whole board."""
        with self._write() as db:
            db.execute(
                "INSERT INTO meta (forum, key, value) VALUES (?, ?, ?) ON CONFLICT(forum, key) DO UPDATE SET value = ?",
                (EVERYWHERE, key, value, value),
            )

    @property
    def version(self) -> int:
        """Return the number of writes to this subforum so far."""
        return int(self.get("version", "0"))

    @property
    def everywhere_version(self) -> int:
        """Return the number of writes to the whole board so far."""
        row = self._one("SELECT value FROM meta WHERE forum = ? AND key = 'version'", EVERYWHERE)
        return 0 if row is None else int(row["value"])

    # Actors: everyone who may call the hub, with their token.

    def add_actor(
        self,
        name: str,
        rank: str,
        model: str = "",
        expires: float | None = None,
        effort: str | None = None,
        limits: dict[str, float] | None = None,
        skills: list[str] | None = None,
    ) -> str:
        """Register `name` of `rank`, with its model and effort, and the limits of its task and the skills the Admin
        gave it; and return its new token.
        """
        if rank not in RANKS:
            raise BoardError(f"An actor's rank is one of {', '.join(RANKS)}, not {rank}.")
        token = secrets.token_urlsafe(24)
        with self._write() as db:
            try:
                db.execute(
                    "INSERT INTO actors (forum, name, rank, model, token, created, expires, effort, limits, skills)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        self.forum,
                        name,
                        rank,
                        model,
                        token,
                        time.time(),
                        expires,
                        effort,
                        json.dumps(limits or {}),
                        json.dumps(skills or []),
                    ),
                )
            except sqlite3.IntegrityError as e:
                raise BoardError(f"An actor called {name} already exists.") from e
        return token

    def actor(self, name: str) -> dict[str, Any] | None:
        """Return the actor called `name`, without its token."""
        return self._one(
            "SELECT name, rank, model, effort, skills, limits, tools, status, created, expires, task FROM actors"
            " WHERE forum = ? AND name = ?",
            self.forum,
            name,
        )

    def token(self, name: str) -> str:
        """Return the token of actor `name`, which the hub hands to the process it starts for it."""
        row = self._one("SELECT token FROM actors WHERE forum = ? AND name = ?", self.forum, name)
        if row is None:
            raise BoardError(f"There is no actor called {name}.")
        return str(row["token"])

    def set_task(self, name: str, task: int | None) -> None:
        """Record the task actor `name` works on, None when it is idle."""
        with self._write() as db:
            db.execute("UPDATE actors SET task = ? WHERE forum = ? AND name = ?", (task, self.forum, name))

    def unseen(self, name: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Return what `name` has not seen yet, and mark it seen: the messages to it or to all, and the visible
        posts of others, oldest first.
        """
        actor = self._one("SELECT seen_message, seen_post FROM actors WHERE forum = ? AND name = ?", self.forum, name)
        if actor is None:
            return [], []
        messages = self._all(
            "SELECT * FROM messages WHERE forum = ? AND id > ? AND sender != ? AND (recipient = ? OR recipient = 'all')"
            " ORDER BY id",
            self.forum,
            actor["seen_message"],
            name,
            name,
        )
        posts = self._posts(
            "SELECT * FROM posts WHERE forum = ? AND id > ? AND author != ? ORDER BY id",
            self.forum,
            actor["seen_post"],
            name,
        )
        # Up to the last ones read, not the last ones there: what came since is new at the next look.
        last_message = messages[-1]["id"] if messages else 0
        last_post = posts[-1]["id"] if posts else 0
        with self._write(visible=False) as db:  # what an agent has seen is not on the website
            db.execute(
                "UPDATE actors SET seen_message = MAX(seen_message, ?), seen_post = MAX(seen_post, ?)"
                " WHERE forum = ? AND name = ?",
                (last_message, last_post, self.forum, name),
            )
        return messages, posts

    def actor_by_token(self, token: str) -> dict[str, Any] | None:
        """Return the actor whose token is `token`, unless the token expired."""
        actor = self._one(
            "SELECT name, rank, model, status, expires FROM actors WHERE token = ? AND forum = ?",
            token,
            self.forum,
        )
        if actor is None or (actor["expires"] is not None and actor["expires"] < time.time()):
            return None
        return actor

    def actors(self) -> list[dict[str, Any]]:
        """Return every actor but the viewer, without tokens."""
        return self._all_kept(
            "SELECT name, rank, model, effort, skills, limits, tools, status, created, expires, task FROM actors"
            " WHERE forum = ? AND rank != 'viewer' ORDER BY created, rowid",
            self.forum,
        )

    def agents(self) -> list[dict[str, Any]]:
        """Return the agents the Admin started, retired too, in the order they started."""
        return [actor for actor in self.actors() if actor["rank"] == "agent"]

    def set_status(self, name: str, status: str) -> None:
        """Set the status of actor `name`: active or retired."""
        with self._write() as db:
            db.execute("UPDATE actors SET status = ? WHERE forum = ? AND name = ?", (status, self.forum, name))

    # Posts and threads.

    def post(
        self,
        author: str,
        kind: str,
        title: str,
        body: str = "",
        reply_to: int | None = None,
        refs: list[Any] | None = None,
        task: int | None = None,
        long: bool = False,
        topics: list[str] | None = None,
        whole: bool = False,
    ) -> int:
        """Add a post and return its id in this subforum, which numbers its posts from 1, with up to MAX_TOPICS
        `topics` that help find it. A reply joins the thread of the post it answers. It cites `refs`, posts of this
        subforum as #12. A post `long` may be LONG times as long as another; one `whole`, such as the Admin's final
        report, as long as it is.
        """
        title = " ".join(title.split())
        if not title:
            raise BoardError("A post needs a title.")
        if len(title) > self.title_chars:
            raise BoardError(f"The title has {len(title)} characters, the limit is {self.title_chars}.")
        limit = (self.admin_body_chars if author == "admin" else self.body_chars) * (LONG if long else 1)
        if not whole and len(body) > limit:
            raise BoardError(f"The body has {len(body)} characters, the limit is {limit}: say less, or cite posts.")
        tagged = json.dumps(topics_of(topics))
        with self._write() as db:
            keys = self._keys(db, list(refs or []))
            thread = None
            if reply_to is not None:
                root = db.execute(
                    "SELECT thread FROM posts WHERE forum = ? AND id = ?", (self.forum, reply_to)
                ).fetchone()
                if root is None:
                    raise BoardError(f"Post #{reply_to} does not exist.")
                thread = root["thread"]
            post_id = int(
                db.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM posts WHERE forum = ?", (self.forum,)).fetchone()[0]
            )
            db.execute(
                "INSERT INTO posts (id, forum, author, type, title, body, thread, parent, refs, task, created, topics)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (post_id, self.forum, author, kind, title, body, post_id if thread is None else thread, reply_to,
                 json.dumps(keys), task, time.time(), tagged),
            )  # fmt: skip
        return post_id

    def add_evidence(self, post_id: int, evidence: dict[str, Any]) -> None:
        """Add `evidence` to the result that post `post_id` reports, beside what it holds: the files the work
        changed, the commands its agent ran, and the test and what was not verified, as its agent said them.
        """
        with self._write() as db:
            found = db.execute(
                "SELECT evidence FROM posts WHERE forum = ? AND id = ?", (self.forum, post_id)
            ).fetchone()
            if found is None:
                return
            merged = {**json.loads(found[0] or "{}"), **evidence}
            db.execute(
                "UPDATE posts SET evidence = ? WHERE forum = ? AND id = ?", (json.dumps(merged), self.forum, post_id)
            )

    def get_post(self, post_id: int) -> dict[str, Any] | None:
        """Return post `post_id` of this subforum, with its `forum`."""
        return self._post("SELECT * FROM posts WHERE id = ? AND forum = ?", post_id, self.forum)

    def set_verdict(self, post_id: int, verdict: str) -> None:
        """Set the verdict of result `post_id`: accepted or rejected."""
        if verdict not in VERDICTS:
            raise BoardError(f"A verdict is accepted or rejected, not {verdict}.")
        with self._write() as db:
            db.execute("UPDATE posts SET verdict = ? WHERE id = ? AND forum = ?", (verdict, post_id, self.forum))

    def thread(self, root: int) -> list[dict[str, Any]]:
        """Return the posts of the thread of this subforum that starts at `root`, oldest first."""
        return self._posts(
            "SELECT * FROM posts WHERE thread = ? AND forum = ? ORDER BY id",
            root,
            self.forum,
        )

    def _threads_where(self, topic: str | None, everywhere: bool) -> tuple[str, list[Any]]:
        """Return the condition that a post `p` starts a thread of one topic if given, of this subforum or of every
        one if `everywhere`, and its arguments.
        """
        where = "p.id = p.thread"
        args: list[Any] = []
        if not everywhere:
            where += " AND p.forum = ?"
            args.append(self.forum)
        if topic:
            where += f" AND {HAS_TOPIC}"
            args.append(topic)
        return where, args

    def threads(
        self,
        limit: int = MAX_THREADS,
        topic: str | None = None,
        everywhere: bool = False,
        kind: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return the threads, the latest active first, of one topic and type `kind`, such as conclusion, if given,
        with their replies and citations counted: of this subforum, or of every one if `everywhere`. Only the `limit`
        threads returned are counted, and their citations in one pass. They come without their bodies and evidence:
        a list shows their titles, and the website loads it at every update.
        """
        where, args = self._threads_where(topic, everywhere)
        if kind:
            where += " AND p.type = ?"
            args.append(kind)
        query = f"""
            WITH picked AS (
              SELECT p.key, (SELECT MAX(r.created) FROM posts r WHERE r.forum = p.forum AND r.thread = p.id) AS active
              FROM posts p WHERE {where} ORDER BY active DESC LIMIT ?
            ), cited AS (
              SELECT root.key AS root, COUNT(DISTINCT c.author) AS citations
              FROM posts c, json_each(c.refs) j JOIN posts t ON t.key = j.value
                JOIN posts root ON root.forum = t.forum AND root.id = t.thread JOIN picked ON picked.key = root.key
              WHERE c.author != root.author GROUP BY root.key
            )
            SELECT p.*, picked.active,
              (SELECT COUNT(*) FROM posts r WHERE r.forum = p.forum AND r.thread = p.id AND r.id != p.id) AS replies,
              COALESCE(cited.citations, 0) AS citations
            FROM picked JOIN posts p ON p.key = picked.key LEFT JOIN cited ON cited.root = p.key
            ORDER BY picked.active DESC
        """  # noqa: S608  where is built from fixed text
        threads = self._posts(query, *args, limit)
        for thread in threads:
            del thread["body"], thread["evidence"]
        return threads

    def thread_types(self, topic: str | None = None, everywhere: bool = False) -> dict[str, int]:
        """Return how many threads have each type, such as conclusion, the most first: of one topic if given, of this
        subforum or of every one if `everywhere`.
        """
        where, args = self._threads_where(topic, everywhere)
        rows = self._all(
            f"SELECT p.type, COUNT(*) AS threads FROM posts p WHERE {where} GROUP BY p.type ORDER BY threads DESC, p.type",  # noqa: S608  fixed text
            *args,
        )
        return {row["type"]: row["threads"] for row in rows}

    def search(
        self,
        query: str,
        limit: int = 20,
        any_word: bool = False,
        since: int = 0,
        topic: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return the posts of this subforum after post `since` that match `query`, best first, with every word or,
        if `any_word`, any of them; of topic `topic` alone if given. Words are matched as prefixes, in the title, the
        body and the topics. With a topic and no words, the latest posts of the topic.
        """
        words = []
        for word in query.split():
            word = "".join(c for c in word if c.isalnum())
            if word:
                words.append(f'"{word}"*')
        if not words:
            return self.latest_posts(limit=limit, topic=topic, since=since) if topic else []
        where = " AND p.forum = ?"
        if topic:
            where += f" AND {HAS_TOPIC}"
        # CROSS JOIN: the words matched once, then each post by its key; SQLite matched them again for each post of
        # the subforum, seconds under the board's lock for a search of a big one.
        return self._posts(
            "SELECT p.* FROM posts_fts f CROSS JOIN posts p ON p.key = f.rowid WHERE posts_fts MATCH ?"  # noqa: S608  fixed text
            f" AND p.id > ?{where} ORDER BY bm25(posts_fts) LIMIT ?",
            (" OR " if any_word else " ").join(words),
            since,
            self.forum,
            *([topic] if topic else []),
            limit,
        )

    def topics(self, limit: int = 50, everywhere: bool = False) -> list[dict[str, Any]]:
        """Return the topics of the posts, the most used first, with how many posts have each: of this
        subforum, or of every one if `everywhere`.
        """
        where = "" if everywhere else " AND p.forum = ?"
        return self._all(
            "SELECT t.value AS topic, COUNT(*) AS posts, MAX(p.key) AS last FROM posts p, json_each(p.topics) t"  # noqa: S608  fixed text
            f" WHERE 1{where} GROUP BY t.value ORDER BY posts DESC, last DESC LIMIT ?",
            *([] if everywhere else [self.forum]),
            limit,
        )

    def posts_by(self, author: str, limit: int = 50) -> list[dict[str, Any]]:
        """Return the latest posts of `author`, newest first."""
        return self._posts(
            "SELECT * FROM posts WHERE forum = ? AND author = ? ORDER BY id DESC LIMIT ?", self.forum, author, limit
        )

    def posts_of_task(self, task_id: int, limit: int = 50) -> list[dict[str, Any]]:
        """Return the latest posts of task `task_id`, newest first."""
        return self._posts(
            "SELECT * FROM posts WHERE forum = ? AND task = ? ORDER BY id DESC LIMIT ?", self.forum, task_id, limit
        )

    def latest_posts(
        self,
        kind: str | None = None,
        limit: int = 50,
        topic: str | None = None,
        since: int = 0,
    ) -> list[dict[str, Any]]:
        """Return the latest posts of this subforum after post `since`, newest first, of one type if `kind`, of one
        topic if `topic`.
        """
        where = "id > ? AND forum = ?"
        args: list[Any] = [since, self.forum]
        if kind is not None:
            where += " AND type = ?"
            args.append(kind)
        if topic:
            where += f" AND {HAS_TOPIC}"
            args.append(topic)
        return self._posts(f"SELECT * FROM posts p WHERE {where} ORDER BY key DESC LIMIT ?", *args, limit)  # noqa: S608

    # Direct messages. A message (kind "message") to an agent waits for its answer, unless it answers one itself:
    # the next message of its recipient back to its sender answers it. Notices wait for nothing.

    def message(
        self, sender: str, recipient: str, body: str, kind: str = "message", reply_to: int | None = None
    ) -> int:
        """Send a message and return its id. A message answers the latest of those of `recipient` to `sender` that
        wait, unless `reply_to` names another, and so waits for no answer itself.
        """
        if not body.strip():
            raise BoardError("A message needs a text.")
        with self._write() as db:
            if kind == "message" and reply_to is None:
                row = db.execute(
                    f"SELECT MAX(id) AS id FROM messages WHERE forum = ? AND sender = ? AND recipient = ? AND {WAITING}",  # noqa: S608  fixed text
                    (self.forum, recipient, sender),
                ).fetchone()
                reply_to = row["id"] if row is not None else None
            cursor = db.execute(
                "INSERT INTO messages (forum, sender, recipient, body, created, kind, reply_to)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (self.forum, sender, recipient, body.strip(), time.time(), kind, reply_to),
            )
            sent = int(cursor.lastrowid or 0)
            if kind == "message":
                db.execute(
                    "UPDATE messages SET answer = ? WHERE forum = ? AND sender = ? AND recipient = ? AND id < ?"  # noqa: S608  fixed text
                    f" AND {WAITING}",
                    (sent, self.forum, recipient, sender, sent),
                )
        return sent

    def delete_forum(self, forum: str) -> None:
        """Delete everything of subforum `forum`, but what it spent: that stays in the books of the swarm and of the
        pledges that paid for it.
        """
        if forum in ("", EVERYWHERE):
            raise BoardError("Only a subforum of a name can be deleted.")
        with self._write() as db:
            db.execute(
                "INSERT INTO posts_fts(posts_fts, rowid, title, body, topics)"
                " SELECT 'delete', key, title, body, topics FROM posts WHERE forum = ?",
                (forum,),
            )
            for kind, table in VECTOR_TABLES.items():
                refs = [(row[0],) for row in db.execute(f"SELECT key FROM {table} WHERE forum = ?", (forum,))]  # noqa: S608  our names
                db.executemany("DELETE FROM embedded WHERE kind = ? AND ref = ?", [(kind, ref) for (ref,) in refs])
                with contextlib.suppress(sqlite3.OperationalError):  # no vectors yet
                    db.executemany(f"DELETE FROM vec_{kind}s WHERE rowid = ?", refs)  # noqa: S608  our names
            for table in DELETED_TABLES:
                db.execute(f"DELETE FROM {table} WHERE forum = ?", (forum,))  # noqa: S608  the names are ours

    def forum_names(self) -> frozenset[str]:
        """Return the name of every subforum the board has or had: those it holds, and those deleted that its books
        still name.
        """
        rows = self._all("SELECT forum FROM meta UNION SELECT forum FROM usage UNION SELECT forum FROM gpu")
        former = {str(name) for name in json.loads(self.swarm_setting(FORMER) or "[]")}
        return (frozenset(str(row["forum"]) for row in rows) | former) - {"", EVERYWHERE}

    def forums(self) -> list[str]:
        """Return the names of every named subforum with a row of settings, in the order they came: not the board's
        own rows, "" and EVERYWHERE, nor a user's own use outside the boards, ~<user>, whose writes count a version.
        """
        rows = self._all(
            "SELECT forum, MIN(rowid) AS first FROM meta WHERE forum NOT IN ('', ?) AND substr(forum, 1, 1) != ?"
            " GROUP BY forum ORDER BY first",
            EVERYWHERE,
            YOURS,
        )
        return [str(row["forum"]) for row in rows]

    def forum_settings(self, keys: tuple[str, ...]) -> dict[str, dict[str, str]]:
        """Return the settings `keys` that every subforum has, of those `forums` lists and in its order: in one query,
        where `get` takes one for each setting of each subforum.
        """
        rows = self._all(
            f"SELECT forum, key, value FROM meta WHERE key IN ({','.join('?' * len(keys))})",  # noqa: S608  marks only
            *keys,
        )
        found: dict[str, dict[str, str]] = {forum: {} for forum in self.forums()}
        for row in rows:
            if row["forum"] in found:
                found[row["forum"]][str(row["key"])] = str(row["value"])
        return found

    def get_message(self, message_id: int) -> dict[str, Any] | None:
        """Return message `message_id`, or None."""
        return self._one("SELECT * FROM messages WHERE id = ? AND forum = ?", message_id, self.forum)

    def messages(self, name: str | None = None, limit: int = 200, other: str | None = None) -> list[dict[str, Any]]:
        """Return the latest messages, newest first: all, those of `name` and to all, or, with `other`, those
        between `name` and `other` (`all`: the messages of `name` to all).
        """
        forum = self.forum
        if name is None:
            return self._all("SELECT * FROM messages WHERE forum = ? ORDER BY id DESC LIMIT ?", forum, limit)
        if other == "all":
            return self._all(
                "SELECT * FROM messages WHERE forum = ? AND sender = ? AND recipient = 'all' ORDER BY id DESC LIMIT ?",
                forum, name, limit,
            )  # fmt: skip
        if other:
            return self._all(
                "SELECT * FROM messages WHERE forum = ? AND ((sender = ? AND recipient = ?) OR (sender = ? AND "
                "recipient = ?)) ORDER BY id DESC LIMIT ?",
                forum, name, other, other, name, limit,
            )  # fmt: skip
        return self._all(
            "SELECT * FROM messages WHERE forum = ? AND (sender = ? OR recipient = ? OR recipient = 'all')"
            " ORDER BY id DESC LIMIT ?",
            forum, name, name, limit,
        )  # fmt: skip

    def waiting_messages(self, name: str | None = None) -> list[dict[str, Any]]:
        """Return the messages that wait for an answer, oldest first: those to agent `name`, or all of them."""
        if name is None:
            return self._all(f"SELECT * FROM messages WHERE forum = ? AND {WAITING} ORDER BY id", self.forum)  # noqa: S608  fixed text
        return self._all(
            f"SELECT * FROM messages WHERE forum = ? AND recipient = ? AND {WAITING} ORDER BY id",  # noqa: S608
            self.forum,
            name,
        )

    def conversations(self, name: str | None = None) -> list[dict[str, Any]]:
        """Return the conversations, the latest first: each pair of correspondents, and each sender's messages to
        all, with how many messages it has, how many of them wait for an answer, and its latest message; all, or
        those of `name`.
        """
        rows = self._all(
            "SELECT CASE WHEN recipient = 'all' THEN sender ELSE MIN(sender, recipient) END AS first, "  # noqa: S608
            "CASE WHEN recipient = 'all' THEN 'all' ELSE MAX(sender, recipient) END AS second, "
            f"COUNT(*) AS count, MAX(id) AS last, SUM({WAITING}) AS waiting "
            "FROM messages WHERE forum = ? GROUP BY first, second ORDER BY last DESC",
            self.forum,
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

    def add_task(self, title: str, detail: str, assignee: str) -> int:
        """Add the task of agent `assignee` and return its id in this subforum, which numbers its tasks from 1."""
        title = " ".join(title.split())
        if not title:
            raise BoardError("A task needs a title.")
        now = time.time()
        with self._write() as db:
            task_id = int(
                db.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM tasks WHERE forum = ?", (self.forum,)).fetchone()[0]
            )
            db.execute(
                "INSERT INTO tasks (id, forum, title, detail, status, assignee, created, updated)"
                " VALUES (?, ?, ?, ?, 'assigned', ?, ?, ?)",
                (task_id, self.forum, title, detail, assignee, now, now),
            )
        return task_id

    def get_task(self, task_id: int) -> dict[str, Any] | None:
        """Return task `task_id`."""
        return self._one("SELECT * FROM tasks WHERE id = ? AND forum = ?", task_id, self.forum)

    def update_task(self, task_id: int, **fields: Any) -> None:
        """Change fields of task `task_id`, such as its status or progress."""
        allowed = {
            "status", "run", "result", "model", "started", "heartbeat", "turns", "tokens", "usd", "attempts",
            "failures", "calls", "warned",
        }  # fmt: skip
        if "calls" in fields:
            fields["calls"] = json.dumps(fields["calls"])
        if not fields or set(fields) - allowed:
            raise BoardError(f"Only {', '.join(sorted(allowed))} of a task can change.")
        if "status" in fields and fields["status"] not in TASK_STATES:
            raise BoardError(f"Task status {fields['status']} is not one of {', '.join(TASK_STATES)}.")
        assignments = ", ".join(f"{name} = ?" for name in fields)
        with self._write(progress=set(fields) <= PROGRESS_FIELDS) as db:
            db.execute(
                f"UPDATE tasks SET {assignments}, updated = ? WHERE id = ? AND forum = ?",  # noqa: S608  names checked above
                (*fields.values(), time.time(), task_id, self.forum),
            )

    def tasks(self, status: str | None = None) -> list[dict[str, Any]]:
        """Return the tasks, the oldest first, of one status if `status`; without their last calls, which `get_task`
        gives.
        """
        columns = self._task_columns
        if status is None:
            query = f"SELECT {columns} FROM tasks WHERE forum = ? ORDER BY id"  # noqa: S608  our names
            return self._all_kept(query, self.forum)
        query = f"SELECT {columns} FROM tasks WHERE forum = ? AND status = ? ORDER BY id"  # noqa: S608  our names
        return self._all_kept(query, self.forum, status)

    def task_counts(self) -> dict[str, int]:
        """Return how many tasks have each status."""
        rows = self._all("SELECT status, COUNT(*) AS n FROM tasks WHERE forum = ? GROUP BY status", self.forum)
        return {str(row["status"]): int(row["n"]) for row in rows}

    # The log: what the hub, the Admin and the owner did, and why.

    def log(self, kind: str, actor: str, subject: str, reason: str, post: int | None = None) -> int:
        """Record an event and return its id."""
        if not reason.strip():
            raise BoardError("Every decision needs a reason.")
        with self._write() as db:
            cursor = db.execute(
                "INSERT INTO events (forum, kind, actor, subject, reason, post, created) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (self.forum, kind, actor, subject, reason.strip(), post, time.time()),
            )
        return int(cursor.lastrowid or 0)

    def event_time(self, kind: str) -> float:
        """Return when the latest event of `kind` happened, or 0 when none did."""
        row = self._one("SELECT MAX(created) AS created FROM events WHERE forum = ? AND kind = ?", self.forum, kind)
        return float(row["created"] or 0.0) if row else 0.0

    def events(self, subject: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        """Return the latest events, newest first, about `subject` only if given."""
        if subject is None:
            return self._all("SELECT * FROM events WHERE forum = ? ORDER BY id DESC LIMIT ?", self.forum, limit)
        return self._all(
            "SELECT * FROM events WHERE forum = ? AND subject = ? ORDER BY id DESC LIMIT ?", self.forum, subject, limit
        )

    def events_of(self, kinds: tuple[str, ...], limit: int = 200) -> list[dict[str, Any]]:
        """Return the latest events of `kinds`, newest first."""
        marks = ",".join("?" * len(kinds))
        return self._all(
            f"SELECT * FROM events WHERE forum = ? AND kind IN ({marks}) ORDER BY id DESC LIMIT ?",  # noqa: S608  marks only
            self.forum,
            *kinds,
            limit,
        )

    # The Admin's inbox: what came in for it.

    def raise_item(self, kind: str, subject: str, post: int | None = None, agent: str | None = None) -> int:
        """Put an item in the Admin's inbox, about a post or an agent, and return its id."""
        with self._write() as db:
            cursor = db.execute(
                "INSERT INTO inbox (forum, kind, subject, post, created, agent) VALUES (?, ?, ?, ?, ?, ?)",
                (self.forum, kind, subject, post, time.time(), agent),
            )
        return int(cursor.lastrowid or 0)

    def inbox(self, resolved: bool = False) -> list[dict[str, Any]]:
        """Return the open items, the oldest first, or the resolved ones, the latest first."""
        if resolved:
            return self._all(
                "SELECT * FROM inbox WHERE forum = ? AND resolved IS NOT NULL ORDER BY resolved DESC", self.forum
            )
        return self._all("SELECT * FROM inbox WHERE forum = ? AND resolved IS NULL ORDER BY id", self.forum)

    def resolve(self, item: int, resolution: str) -> None:
        """Close inbox item `item`."""
        with self._write() as db:
            db.execute(
                "UPDATE inbox SET resolved = ?, resolution = ? WHERE id = ? AND forum = ?",
                (time.time(), resolution, item, self.forum),
            )

    def resolve_post(self, post: int, resolution: str) -> None:
        """Close every open inbox item about post `post`."""
        with self._write() as db:
            db.execute(
                "UPDATE inbox SET resolved = ?, resolution = ? WHERE forum = ? AND post = ? AND resolved IS NULL",
                (time.time(), resolution, self.forum, post),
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
        runner: str = "",
        client: str = "",
        requests: int = 0,
        extra_usd: float = 0.0,
    ) -> None:
        """Record what one call or session used, on the accounts of user `runner` whose runner ran it, if any: its
        `requests` to the model, and the `client` that made them for a session without a board, such as VS Code. Of
        its `usd`, `extra_usd` were paid on top of a Claude login's subscription: extra usage once it was spent, or a
        key of Anthropic's API.
        """
        with self._write(progress=True) as db:
            db.execute(
                "INSERT INTO usage (forum, runner, time, actor, role, task, model, tier, input_tokens, cached_tokens,"
                " output_tokens, usd, seconds, client, requests, extra_usd)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (self.forum, runner, time.time(), actor, role, task, model, tier, input_tokens, cached_tokens,
                 output_tokens, usd, seconds, client, requests, extra_usd),
            )  # fmt: skip

    def record_tools(self, actor: str, counts: dict[str, int], via: str, client: str = "") -> None:
        """Record the tool calls that `actor` made since it last told: how many of each tool, `via` one of TOOL_VIAS,
        and by which MCP `client`, such as VS Code.
        """
        rows = [(name[:64], int(count)) for name, count in counts.items() if name and int(count) > 0]
        if not rows:
            return
        now = time.time()
        with self._write(progress=True) as db:
            db.executemany(
                "INSERT INTO tools (forum, time, actor, tool, calls, via, client) VALUES (?, ?, ?, ?, ?, ?, ?)",
                [(self.forum, now, actor, name, count, via, client) for name, count in rows],
            )

    def keep_subagent(self, agent: dict[str, Any]) -> None:
        """Keep subagent `agent` of a user, as it starts, runs and ends, for the history of the front page."""
        with self._write(progress=True) as db:
            db.execute(
                "INSERT INTO subagents (id, user, model, mode, client, runner, status, created, started, ended, files)"
                " VALUES (:id, :user, :model, :mode, :client, :runner, :status, :created, :started, :ended, :files)"
                " ON CONFLICT(id) DO UPDATE SET runner = :runner, status = :status, started = :started,"
                " ended = :ended, files = :files",
                {key: agent.get(key) for key in ("id", "user", "model", "mode", "client", "runner", "status", "created",
                                                  "started", "ended", "files")},
            )  # fmt: skip

    def keep_session(self, ident: str, user: str, kind: str, client: str, calls: int = 0, ended: bool = False) -> None:
        """Keep session `ident` of `user`, such as their MCP client's: seen now, with `calls` more tool calls, and
        ended when it is.
        """
        now = time.time()
        with self._write(progress=True) as db:
            db.execute(
                "INSERT INTO sessions (id, user, kind, client, started, seen, ended, calls) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(id) DO UPDATE SET seen = excluded.seen, ended = excluded.ended,"
                " calls = sessions.calls + excluded.calls WHERE sessions.user = excluded.user",
                (ident, user, kind, client[:64], now, now, now if ended else None, calls),
            )

    def open_sessions(self, since: float) -> list[dict[str, Any]]:
        """Return the sessions seen since `since` that did not end, the latest first."""
        return self._all(
            "SELECT id, user, kind, client, started, seen, calls FROM sessions WHERE ended IS NULL AND seen >= ?"
            " ORDER BY started DESC",
            since,
        )

    def record_samples(self, pcs: list[dict[str, Any]], load: list[dict[str, Any]]) -> None:
        """Record one sample of the pcs, each GPU's work and memory, and of the models, each one's slots: running,
        all of them, and how many shares wait for one; and forget those older than SAMPLE_DAYS.
        """
        now = time.time()
        with self._write(progress=True) as db:
            db.executemany(
                "INSERT INTO pcs (time, host, utilization, used_mib, total_mib, swarm_mib, power_w)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                [(now, pc["host"], pc.get("utilization"), pc.get("used_mib"), pc.get("total_mib"), pc.get("swarm_mib"),
                  pc.get("power_w")) for pc in pcs],
            )  # fmt: skip
            db.executemany(
                "INSERT INTO load (time, model, running, capacity, waiting) VALUES (?, ?, ?, ?, ?)",
                [(now, row["model"], row["running"], row["capacity"], row["waiting"]) for row in load],
            )
            old = now - SAMPLE_DAYS * 86400
            db.execute("DELETE FROM pcs WHERE time < ?", (old,))
            db.execute("DELETE FROM load WHERE time < ?", (old,))

    def costs(self) -> dict[str, Any]:
        """Return what every subforum spent together: the totals, and the spend by subforum, by model and by the user
        whose pledge paid it, the most first.
        """
        rows: dict[str, dict[str, Any]] = {}

        def row(forum: str) -> dict[str, Any]:
            return rows.setdefault(
                forum, {"forum": forum, "usd": 0.0, "tokens": 0, "calls": 0, "gpu_hours": 0.0, "kwh": 0.0}
            )

        for found in self._all(
            "SELECT forum, SUM(usd) AS usd, SUM(input_tokens + cached_tokens + output_tokens) AS tokens,"
            " COUNT(*) AS calls FROM usage WHERE forum NOT IN ('', '*') GROUP BY forum"
        ):
            row(found["forum"]).update(usd=found["usd"] or 0.0, tokens=found["tokens"] or 0, calls=found["calls"])
        for found in self._all(
            "SELECT forum, SUM(CASE WHEN serving THEN seconds ELSE 0 END) / 3600.0 AS gpu_hours,"
            " SUM(CASE WHEN serving AND power_w IS NOT NULL THEN power_w * seconds ELSE 0 END) / 3.6e6 AS kwh"
            " FROM gpu WHERE forum NOT IN ('', '*') GROUP BY forum"
        ):
            row(found["forum"]).update(gpu_hours=found["gpu_hours"] or 0.0, kwh=found["kwh"] or 0.0)
        by_forum = sorted(rows.values(), key=lambda found: (-found["usd"], -found["gpu_hours"], found["forum"]))
        total: dict[str, Any] = {
            key: round(sum(found[key] for found in by_forum), 4) for key in ("usd", "gpu_hours", "kwh")
        }
        total["tokens"] = sum(found["tokens"] for found in by_forum)
        by_model = self._all(
            "SELECT model, tier, SUM(usd) AS usd, SUM(input_tokens + cached_tokens + output_tokens) AS tokens,"
            " COUNT(*) AS calls FROM usage WHERE forum NOT IN ('', '*') GROUP BY model, tier"
            " ORDER BY usd DESC, tokens DESC"
        )
        by_user = self._all(
            "SELECT runner AS user, SUM(usd) AS usd, SUM(input_tokens + cached_tokens + output_tokens) AS tokens,"
            " COUNT(*) AS calls FROM usage WHERE forum NOT IN ('', '*') GROUP BY runner ORDER BY usd DESC, tokens DESC"
        )
        return {"total": total, "by_forum": by_forum, "by_model": by_model, "by_user": by_user}

    def clear_costs(self) -> dict[str, int]:
        """Clear the books of the whole board, from its first call on: what every subforum and every session without a
        board spent, in dollars, tokens, GPU time and energy. The Costs tab, each subforum's costs and what its caps
        count, and each pledge's spend today all start again from zero. The names of the deleted subforums, which only
        the books still held, stay taken. Return how many records went: of calls, and of GPU time.
        """
        former = sorted(self.forum_names() - set(self.forums()))
        with self._write() as db:
            calls = db.execute("DELETE FROM usage").rowcount
            gpu = db.execute("DELETE FROM gpu").rowcount
            db.execute(
                "INSERT INTO meta (forum, key, value) VALUES (?, ?, ?) ON CONFLICT(forum, key) DO UPDATE SET value = ?",
                (EVERYWHERE, FORMER, json.dumps(former), json.dumps(former)),
            )
        return {"calls": calls, "gpu": gpu}

    def history(
        self, start: float, end: float, step: float | None, details: bool = True
    ) -> dict[str, list[dict[str, Any]]]:
        """Return what the whole board recorded from `start` to `end`, for the front page's pictures: by bucket `b`,
        of `step` seconds from `start` or the local date when `step` is None, the tokens, dollars and requests by model
        and tier, in a subforum or outside every board (`own`); the GPU-hours and kWh, alike; the tasks done and
        failed, and the subagents that ended so; the conclusions accepted; the subagents started; the tool calls; the
        requests of each client and the MCP sessions opened, outside the boards; and the samples of the pcs and of the
        models' slots. Of the whole range besides, the usage by model; and with `details`, what the breakdowns by who
        and what take.
        """

        def bucket(column: str) -> tuple[str, list[Any]]:
            if step is None:
                return f"date({column}, 'unixepoch', 'localtime')", []
            return f"CAST(({column} - ?) / ? AS INTEGER)", [start, step]

        tokens = "SUM(input_tokens + cached_tokens + output_tokens)"
        span = "time >= ? AND time < ?"
        by_time, at = bucket("time")
        by_update, updated = bucket("updated")
        by_created, created = bucket("created")
        by_end, ended = bucket("ended")
        by_start, opened = bucket("started")
        found = {
            "usage": self._all(
                f"SELECT {by_time} AS b, model, tier, substr(forum, 1, 1) = '~' AS own, {tokens} AS tokens,"  # noqa: S608  our text
                f" SUM(usd) AS usd, SUM(requests) AS requests FROM usage WHERE {span} GROUP BY b, model, tier, own",
                *at,
                start,
                end,
            ),
            "gpu": self._all(
                f"SELECT {by_time} AS b, substr(forum, 1, 1) = '~' AS own,"  # noqa: S608  our text
                " SUM(CASE WHEN serving THEN seconds ELSE 0 END) / 3600.0 AS gpu_hours,"
                " SUM(CASE WHEN serving AND power_w IS NOT NULL THEN power_w * seconds ELSE 0 END) / 3.6e6 AS kwh"
                f" FROM gpu WHERE {span} GROUP BY b, own",
                *at,
                start,
                end,
            ),
            "tasks": self._all(
                f"SELECT {by_update} AS b, status, COUNT(*) AS n FROM tasks WHERE status IN ('done', 'failed')"  # noqa: S608  our text
                " AND updated >= ? AND updated < ? GROUP BY b, status",
                *updated,
                start,
                end,
            ),
            "ended": self._all(
                f"SELECT {by_end} AS b, status, COUNT(*) AS n FROM subagents WHERE status IN ('done', 'failed')"  # noqa: S608  our text
                " AND ended >= ? AND ended < ? GROUP BY b, status",
                *ended,
                start,
                end,
            ),
            "accepted": self._all(
                f"SELECT {by_created} AS b, forum, id, title, created FROM posts WHERE type = 'conclusion'"  # noqa: S608  our text
                " AND verdict = 'accepted' AND created >= ? AND created < ? ORDER BY created DESC LIMIT 2000",
                *created,
                start,
                end,
            ),
            "subagents": self._all(
                f"SELECT {by_created} AS b, COUNT(*) AS n FROM subagents WHERE created >= ? AND created < ? GROUP BY b",  # noqa: S608  our text
                *created,
                start,
                end,
            ),
            "tools": self._all(
                f"SELECT {by_time} AS b, via, SUM(calls) AS n FROM tools WHERE {span} GROUP BY b, via",  # noqa: S608  our text
                *at,
                start,
                end,
            ),
            "pcs": self._all(
                f"SELECT {by_time} AS b, host, AVG(utilization) AS utilization, AVG(used_mib) AS used_mib,"  # noqa: S608  our text
                f" MAX(total_mib) AS total_mib, AVG(swarm_mib) AS swarm_mib FROM pcs WHERE {span} GROUP BY b, host",
                *at,
                start,
                end,
            ),
            "load": self._all(
                f"SELECT {by_time} AS b, model, AVG(running) AS running, AVG(capacity) AS capacity,"  # noqa: S608  our text
                f" AVG(waiting) AS waiting, MAX(waiting) AS most FROM load WHERE {span} GROUP BY b, model",
                *at,
                start,
                end,
            ),
            "by_model": self._all(
                "SELECT model, tier, SUM(input_tokens) AS input, SUM(cached_tokens) AS cached,"  # noqa: S608  our text
                " SUM(output_tokens) AS output, SUM(usd) AS usd, SUM(requests) AS requests FROM usage"
                f" WHERE {span} GROUP BY model, tier",
                start,
                end,
            ),
            # Outside the boards, a user's own use, by bucket: the requests of each client, and the MCP sessions
            # opened.
            "own_clients": self._all(
                f"SELECT {by_time} AS b, client, SUM(requests) AS n FROM usage WHERE {span}"  # noqa: S608  our text
                f" AND substr(forum, 1, 1) = '{YOURS}' GROUP BY b, client",
                *at,
                start,
                end,
            ),
            "opened": self._all(
                f"SELECT {by_start} AS b, COUNT(*) AS n FROM sessions WHERE started >= ? AND started < ? GROUP BY b",  # noqa: S608  our text
                *opened,
                start,
                end,
            ),
        }
        if not details:  # the totals alone, such as today's for the front page's now: no breakdowns by who and what
            return {
                **found,
                "items": [],
                "tool_items": [],
                "all_usage": [],
                "all_tools": [],
                "mcp_items": [],
                "all_mcp": [],
            }
        # By bucket, and of all time, for the breakdowns: the usage of each subforum or user's own use (forum ~user),
        # model and role, and the tool calls of each tool and caller.
        found["items"] = self._all(
            f"SELECT {by_time} AS b, forum, model, tier, role, {tokens} AS tokens, SUM(usd) AS usd,"  # noqa: S608  our text
            f" SUM(requests) AS requests FROM usage WHERE {span} GROUP BY b, forum, model, tier, role",
            *at,
            start,
            end,
        )
        found["tool_items"] = self._all(
            f"SELECT {by_time} AS b, tool, via, SUM(calls) AS n FROM tools WHERE {span} GROUP BY b, tool, via",  # noqa: S608  our text
            *at,
            start,
            end,
        )
        found["all_usage"] = self._all(
            f"SELECT forum, model, tier, role, {tokens} AS tokens FROM usage GROUP BY forum, model, tier, role"  # noqa: S608  our text
        )
        found["all_tools"] = self._all("SELECT tool, via, SUM(calls) AS n FROM tools GROUP BY tool, via")
        # The calls of the users' MCP clients, by bucket, user and tool, and of all time.
        found["mcp_items"] = self._all(
            f"SELECT {by_time} AS b, actor, tool, SUM(calls) AS n FROM tools WHERE {span} AND via = 'mcp'"  # noqa: S608  our text
            " GROUP BY b, actor, tool",
            *at,
            start,
            end,
        )
        found["all_mcp"] = self._all(
            "SELECT actor, tool, SUM(calls) AS n FROM tools WHERE via = 'mcp' GROUP BY actor, tool"
        )
        return found

    def user_token(self, name: str) -> str:
        """Return the token of user `name`, made at their first sign-in; they are signed in again, if a master signed
        them out.
        """
        row = self._one("SELECT token, signed_out FROM users WHERE name = ?", name)
        if row is not None:
            if row["signed_out"]:
                with self._write() as db:
                    db.execute("UPDATE users SET signed_out = 0 WHERE name = ?", (name,))
            return str(row["token"])
        token = secrets.token_urlsafe(24)
        with self._write() as db:
            db.execute("INSERT INTO users (name, token, created) VALUES (?, ?, ?)", (name, token, time.time()))
        return token

    def renew_user_token(self, name: str) -> str:
        """Sign user `name` out with a new token, and return it: their links and sign-ins of the old one work no more,
        and they are signed out until they sign in again.
        """
        token = secrets.token_urlsafe(24)
        with self._write() as db:
            changed = db.execute(
                "UPDATE users SET token = ?, signed_out = ? WHERE name = ?", (token, time.time(), name)
            )
            if changed.rowcount == 0:
                raise BoardError(f"There is no user {name}.")
        return token

    def block_user(self, name: str, reason: str) -> None:
        """Block user `name`, for `reason`; an empty reason unblocks them."""
        with self._write() as db:
            if db.execute("UPDATE users SET blocked = ? WHERE name = ?", (reason, name)).rowcount == 0:
                raise BoardError(f"There is no user {name}.")

    def blocked(self, name: str) -> str:
        """Return why user `name` is blocked, "" when they are not."""
        row = self._one("SELECT blocked FROM users WHERE name = ?", name)
        return str((row or {}).get("blocked") or "")

    def users(self) -> list[dict[str, Any]]:
        """Return the users, the first to sign in first: their names, since when, why they are blocked, if they are,
        and since when they are signed out, 0 while signed in; not their tokens.
        """
        return self._all("SELECT name, created, blocked, signed_out FROM users ORDER BY created")

    def pledge_of(self, user: str) -> dict[str, Any]:
        """Return what `user` gives F9 AI: the share of the week of their Claude subscription it may use, in
        percent, 0 for none; and whether it may use their CERN models, on their key and tunnel.
        """
        row = self._one("SELECT quota_pct, cern, updated FROM pledges WHERE name = ?", user)
        if row is None:
            return {"quota_pct": 0.0, "cern": False, "updated": None}
        return _pledge(row)

    def set_pledge(self, user: str, quota_pct: float, cern: bool) -> None:
        """Keep what `user` gives F9 AI: the share of the week of their Claude subscription, and their CERN models
        or not.
        """
        with self._write() as db:
            db.execute(
                "INSERT INTO pledges (name, quota_pct, cern, updated) VALUES (?, ?, ?, ?)"
                " ON CONFLICT(name) DO UPDATE SET quota_pct = excluded.quota_pct, cern = excluded.cern,"
                " updated = excluded.updated",
                (user, quota_pct, int(cern), time.time()),
            )

    def skills(self) -> list[dict[str, Any]]:
        """Return the library of skills, by name: know-how that the Admin of a swarm gives the agents it starts."""
        return self._all("SELECT name, description, instructions, author, created, updated FROM skills ORDER BY name")

    def skill(self, name: str) -> dict[str, Any] | None:
        """Return skill `name` of the library."""
        return self._one(
            "SELECT name, description, instructions, author, created, updated FROM skills WHERE name = ?", name
        )

    def save_skill(self, name: str, description: str, instructions: str, author: str, anyone: bool = False) -> bool:
        """Add skill `name` to the library, written by `author`, or change it: only its author changes it, or anyone
        with `anyone`, such as a master, and it keeps its author. Return whether it is new.
        """
        now = time.time()
        with self._write() as db:
            found = db.execute("SELECT author FROM skills WHERE name = ?", (name,)).fetchone()
            if found is None:
                db.execute(
                    "INSERT INTO skills (name, description, instructions, author, created, updated)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (name, description, instructions, author, now, now),
                )
                return True
            if found["author"] != author and not anyone:
                raise BoardError(f"The skill {name} is {found['author']}'s: only they or a master change it.")
            db.execute(
                "UPDATE skills SET description = ?, instructions = ?, updated = ? WHERE name = ?",
                (description, instructions, now, name),
            )
            return False

    def remove_skill(self, name: str, by: str, anyone: bool = False) -> None:
        """Remove skill `name` from the library: only its author does, or anyone with `anyone`, such as a master."""
        with self._write() as db:
            found = db.execute("SELECT author FROM skills WHERE name = ?", (name,)).fetchone()
            if found is None:
                raise BoardError(f"No skill {name}.")
            if found["author"] != by and not anyone:
                raise BoardError(f"The skill {name} is {found['author']}'s: only they or a master remove it.")
            db.execute("DELETE FROM skills WHERE name = ?", (name,))

    def set_tools(self, name: str, tools: list[str]) -> None:
        """Keep the tools that agent `name` has, as its process says when it starts."""
        with self._write() as db:
            db.execute(
                "UPDATE actors SET tools = ? WHERE forum = ? AND name = ?", (json.dumps(tools), self.forum, name)
            )

    def pledges(self) -> dict[str, dict[str, Any]]:
        """Return what each user gives F9 AI, by user."""
        rows = self._all("SELECT name, quota_pct, cern, updated FROM pledges ORDER BY name")
        return {str(row["name"]): _pledge(row) for row in rows}

    def migrate_pledges(self, claude: Collection[str], cern: Collection[str]) -> dict[str, int]:
        """Turn the pledges as they were, of agents at once by model, into a share of the week of a Claude subscription,
        kept for a user who pledged a model of `claude` and 0 for another, and the CERN models for one who pledged any
        of `cern`; their dollars of extra usage go. Return the agents at once pledged of each model in all, from which
        the masters' budget starts; once turned, nothing.
        """
        totals: dict[str, int] = {}
        with self._write() as db:
            if db.execute("SELECT 1 FROM meta WHERE forum = ? AND key = ?", (EVERYWHERE, PLEDGES_TURNED)).fetchone():
                return totals
            for row in db.execute("SELECT name, models, quota_pct FROM pledges").fetchall():
                counts = {str(name): int(count) for name, count in json.loads(row["models"] or "{}").items()}
                for name, count in counts.items():
                    totals[name] = totals.get(name, 0) + max(count, 0)
                share = float(row["quota_pct"]) if any(counts.get(name, 0) > 0 for name in claude) else 0.0
                given = any(counts.get(name, 0) > 0 for name in cern)
                db.execute(
                    "UPDATE pledges SET models = '{}', extra_usd = 0, quota_pct = ?, cern = ? WHERE name = ?",
                    (share, int(given), row["name"]),
                )
            db.execute("INSERT INTO meta (forum, key, value) VALUES (?, ?, '1')", (EVERYWHERE, PLEDGES_TURNED))
        return {name: count for name, count in totals.items() if count > 0}

    def sessions_since(self, since: float) -> list[dict[str, Any]]:
        """Return the MCP sessions seen since `since`, open or ended, by user."""
        return self._all("SELECT user, client, calls, seen, ended FROM sessions WHERE seen >= ? ORDER BY user", since)

    def tool_calls_since(self, since: float, via: str) -> list[dict[str, Any]]:
        """Return the tool calls made `via` one of TOOL_VIAS since `since`, by actor and tool, the most called first."""
        return self._all(
            "SELECT actor, tool, SUM(calls) AS calls FROM tools WHERE time >= ? AND via = ? GROUP BY actor, tool"
            " ORDER BY actor, calls DESC, tool",
            since,
            via,
        )

    def user_of(self, token: str) -> str | None:
        """Return the user whose token is `token`, or None."""
        row = self._one("SELECT name FROM users WHERE token = ?", token) if token else None
        return None if row is None else str(row["name"])

    def find_actor(self, token: str) -> tuple[str, dict[str, Any]] | None:
        """Return the subforum and the actor whose token is `token`, in any subforum, unless the token expired."""
        actor = self._one(
            "SELECT forum, name, rank, model, status, expires FROM actors WHERE token = ?", token
        ) if token else None  # fmt: skip
        if actor is None or (actor["expires"] is not None and actor["expires"] < time.time()):
            return None
        return str(actor.pop("forum")), actor

    def record_gpu(
        self, host: str, seconds: float, serving: bool, utilization: int | None, power_w: float | None
    ) -> None:
        """Record one interval of a GPU: how long, and whether a swarm server ran on it."""
        with self._write(progress=True) as db:
            db.execute(
                "INSERT INTO gpu (forum, time, host, seconds, serving, utilization, power_w) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (self.forum, time.time(), host, seconds, int(serving), utilization, power_w),
            )

    def dashboard(self) -> dict[str, Any]:
        """Return the measures of the cost plan: spend by agent and task, waste, and progress per cost."""
        spend = self.spend()
        by_agent = self._all(
            "SELECT actor, tier, SUM(usd) AS usd, SUM(input_tokens + output_tokens) AS tokens, COUNT(DISTINCT task) AS"
            " tasks FROM usage WHERE forum = ? GROUP BY actor, tier ORDER BY usd DESC, tokens DESC",
            self.forum,
        )
        by_task = self._all(
            "SELECT u.task, t.title, t.status, SUM(u.usd) AS usd, SUM(u.input_tokens + u.output_tokens) AS tokens"
            " FROM usage u JOIN tasks t ON t.forum = u.forum AND t.id = u.task WHERE u.forum = ? GROUP BY u.task ORDER BY usd DESC,"
            " tokens DESC LIMIT 10",
            self.forum,
        )
        waste = (
            self._one(
                "SELECT SUM(u.usd) AS usd, SUM(u.input_tokens + u.output_tokens) AS tokens FROM usage u"
                " JOIN tasks t ON t.forum = u.forum AND t.id = u.task WHERE u.forum = ? AND t.status IN ('failed', 'cancelled')",
                self.forum,
            )
            or {}
        )
        decided = {"accepted": 0, "rejected": 0}
        for row in self._all(
            "SELECT verdict, COUNT(*) AS n FROM posts WHERE forum = ? AND type = 'conclusion' GROUP BY verdict",
            self.forum,
        ):
            if row["verdict"] in decided:
                decided[row["verdict"]] = row["n"]
        accepted = decided["accepted"]
        return {
            "by_agent": by_agent,
            "by_task": by_task,
            "waste": {"usd": round(waste.get("usd") or 0.0, 4), "tokens": waste.get("tokens") or 0},
            **decided,
            "usd_per_accepted": round(spend["usd"] / accepted, 4) if accepted else None,
            "gpu_hours_per_accepted": round(spend["gpu_hours"] / accepted, 3) if accepted else None,
        }

    def spend_points(self) -> list[dict[str, Any]]:
        """Return the time and dollars of each record of the meters that cost some, the earliest first."""
        return self._all("SELECT time, usd FROM usage WHERE forum = ? AND usd != 0 ORDER BY time", self.forum)

    def spend(self) -> dict[str, Any]:
        """Return the totals of the meters: dollars, tokens and GPU-hours, by tier, model and host."""
        by_tier = self._all(
            "SELECT tier, SUM(usd) AS usd, SUM(input_tokens) AS input_tokens, SUM(cached_tokens) AS cached_tokens,"
            " SUM(output_tokens) AS output_tokens, COUNT(*) AS calls FROM usage WHERE forum = ? GROUP BY tier"
            " ORDER BY tier",
            self.forum,
        )
        by_model = self._all(
            "SELECT model, tier, SUM(usd) AS usd, SUM(input_tokens + cached_tokens + output_tokens) AS tokens,"
            " COUNT(*) AS calls FROM usage WHERE forum = ? GROUP BY model, tier ORDER BY usd DESC, tokens DESC",
            self.forum,
        )
        by_host = self._all(
            "SELECT host, SUM(CASE WHEN serving THEN seconds ELSE 0 END) / 3600.0 AS gpu_hours,"
            " SUM(CASE WHEN serving AND power_w IS NOT NULL THEN power_w * seconds ELSE 0 END) / 3.6e6 AS kwh"
            " FROM gpu WHERE forum = ? GROUP BY host ORDER BY host",
            self.forum,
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

    def spent_by(self, actor: str) -> float:
        """Return the dollars that `actor` spent in this subforum, as the meters took them."""
        row = self._one("SELECT SUM(usd) AS usd FROM usage WHERE forum = ? AND actor = ?", self.forum, actor)
        return round(float((row or {}).get("usd") or 0.0), 4)

    def spent_by_forum(self) -> dict[str, dict[str, float]]:
        """Return the dollars and the GPU-hours of every subforum that spent any, as `spend` totals them: in two
        queries of the whole board, where `spend` takes three for each subforum.
        """
        found: dict[str, dict[str, float]] = {}
        for row in self._all("SELECT forum, SUM(usd) AS usd FROM usage GROUP BY forum"):
            found.setdefault(str(row["forum"]), {"usd": 0.0, "gpu_hours": 0.0})["usd"] = round(row["usd"] or 0.0, 4)
        for row in self._all(
            "SELECT forum, SUM(CASE WHEN serving THEN seconds ELSE 0 END) / 3600.0 AS gpu_hours FROM gpu GROUP BY forum"
        ):
            spent = found.setdefault(str(row["forum"]), {"usd": 0.0, "gpu_hours": 0.0})
            spent["gpu_hours"] = round(row["gpu_hours"] or 0.0, 3)
        return found
