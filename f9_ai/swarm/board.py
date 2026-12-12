"""The board of the swarm in SQLite: posts and threads, messages, tasks, the moderation log, the inbox and the meters.

Every row belongs to a subforum, by its column `forum`: a `Board` reads and writes the rows of one subforum, and
`Board.scope` gives the board of another, on the same database. Post and task numbers are unique on the whole board.
Agents read every subforum (`everywhere`) but write in their own; a post may cite a post of any subforum, and staff
message staff of another subforum as name@forum.
Only the hub writes to it, from the threads of its web server, so every call takes one lock.
"""

import contextlib
import copy
import json
import re
import secrets
import sqlite3
import time
from bisect import bisect_left, bisect_right
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from f9_ai.swarm.watched import WatchedLock

# A handoff is a part of a task's result, handed to the tasks that wait for it with release, before its report.
MEMBER_TYPES = ("action", "finding", "question", "proposal", "conclusion", "blocker", "handoff")
STAFF_TYPES = (*MEMBER_TYPES, "guidance")
ADMIN_TYPES = (*STAFF_TYPES, "goal")
SYSTEM_TYPES = ("review", "decision", "report", "checkpoint")  # written by the hub, never posted directly
VOTED_TYPES = ("finding", "question", "proposal", "blocker", "action")  # a conclusion is reviewed, not voted on
LONG = 8  # a final report or a checkpoint may be this many times as long as a post
VERDICTS = ("", "accepted", "rejected", "contested", "revised")  # revised: a fix after a challenge replaced it
REVIEWS = ("endorse", "challenge", "flag")
# A proposed task is a follow-up an agent proposed, which starts once an idle agent could take it, or the gardener or a
# planner takes it up: it is open then.
TASK_STATES = ("proposed", "open", "assigned", "working", "review", "done", "failed", "cancelled")
# An @-mention: the name of an agent, or admin, after an @ that no word or @ comes right before, so that an email
# address is none.
MENTION = re.compile(r"(?<![\w@])@([A-Za-z][A-Za-z0-9_-]{0,31})")
MESSAGE_KINDS = ("message", "instruction", "notice")  # an instruction comes from staff; a notice says what was done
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
DELETED_TABLES = ("meta", "actors", "posts", "messages", "votes", "tasks", "events", "inbox", "checks", "comments",
                  "closures", "releases")  # fmt: skip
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
    ("tasks", "tools", "TEXT NOT NULL DEFAULT '[]'"),
    ("usage", "client", "TEXT NOT NULL DEFAULT ''"),
    ("usage", "requests", "INTEGER NOT NULL DEFAULT 0"),
    ("tasks", "version", "TEXT NOT NULL DEFAULT ''"),
    ("posts", "version", "TEXT NOT NULL DEFAULT ''"),
    ("posts", "evidence", "TEXT NOT NULL DEFAULT '{}'"),
    ("pledges", "quota_pct", "REAL NOT NULL DEFAULT 50"),
    ("pledges", "extra_usd", "REAL NOT NULL DEFAULT 0"),
    ("usage", "extra_usd", "REAL NOT NULL DEFAULT 0"),
    ("pledges", "cern", "INTEGER NOT NULL DEFAULT 0"),
    ("actors", "limits", "TEXT NOT NULL DEFAULT '{}'"),
)
# The columns taken out since, which a board made before goes without when it opens: table, column. What its owner
# said became of a task's accepted work; a pledge's cap of dollars a day, which counted what subscriptions paid too.
DROPPED = (("tasks", "merge"), ("pledges", "daily_usd"))
# The tables and the settings of the whole board taken out since, which a board made before goes without: the audits,
# re-checks of accepted results by a master's agents; the board's own checks, reviews and decisions are the truth.
DROPPED_TABLES = ("audits",)
DROPPED_SETTINGS = ("audits", "audit_run")
# The setting of the whole board that says its pledges are of a share of a Claude week and of the CERN models, no more of
# agents by model, which the masters' budget gives now: set on a board made new, and once `migrate_pledges` turned those
# of a board made before; once set, it turns none.
PLEDGES_TURNED = "pledges_turned"
PROMPTS = "config"  # the version of the prompts a subforum runs with when none is chosen: those of the config
# The stakes of an item that wakes the Admin at once: a blocker for it, a challenged conclusion, the report, a message
# from outside the website; and agents with nothing to do, or tasks that no agent takes, which waste the crew's time.
URGENT = 3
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
    forum TEXT NOT NULL DEFAULT '', name TEXT NOT NULL, rank TEXT NOT NULL, role TEXT NOT NULL DEFAULT '', model TEXT NOT NULL DEFAULT '',
    token TEXT UNIQUE NOT NULL, status TEXT NOT NULL DEFAULT 'active', created REAL NOT NULL, expires REAL,
    task INTEGER, seen_message INTEGER NOT NULL DEFAULT 0, seen_post INTEGER NOT NULL DEFAULT 0, until REAL,
    effort TEXT, spec TEXT NOT NULL DEFAULT '', prompt TEXT NOT NULL DEFAULT '', score REAL NOT NULL DEFAULT 0,
    skills TEXT NOT NULL DEFAULT '[]', limits TEXT NOT NULL DEFAULT '{}', PRIMARY KEY (forum, name)
);
CREATE TABLE IF NOT EXISTS posts (
    key INTEGER PRIMARY KEY, id INTEGER NOT NULL, forum TEXT NOT NULL DEFAULT '', author TEXT NOT NULL, type TEXT NOT NULL, title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '', thread INTEGER, parent INTEGER, refs TEXT NOT NULL DEFAULT '[]',
    disputes TEXT NOT NULL DEFAULT '[]', task INTEGER, subforum TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'visible', verdict TEXT NOT NULL DEFAULT '', review TEXT NOT NULL DEFAULT '',
    pinned INTEGER NOT NULL DEFAULT 0, locked INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL,
    summary TEXT NOT NULL DEFAULT '', summarized INTEGER NOT NULL DEFAULT 0, topics TEXT NOT NULL DEFAULT '[]',
    UNIQUE (forum, id)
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
CREATE TABLE IF NOT EXISTS votes (
    forum TEXT NOT NULL DEFAULT '', post INTEGER NOT NULL, voter TEXT NOT NULL, value INTEGER NOT NULL, created REAL NOT NULL,
    PRIMARY KEY (forum, post, voter)
);
CREATE TABLE IF NOT EXISTS tasks (
    key INTEGER PRIMARY KEY, id INTEGER NOT NULL, forum TEXT NOT NULL DEFAULT '', title TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '', role TEXT NOT NULL DEFAULT '',
    priority INTEGER NOT NULL DEFAULT 2, status TEXT NOT NULL DEFAULT 'open', assignee TEXT,
    created_by TEXT NOT NULL, parent INTEGER, subforum TEXT NOT NULL DEFAULT '', run TEXT, result INTEGER,
    created REAL NOT NULL, updated REAL NOT NULL, kind TEXT NOT NULL DEFAULT 'work', post INTEGER,
    model TEXT NOT NULL DEFAULT '', started REAL, heartbeat REAL, turns INTEGER NOT NULL DEFAULT 0,
    tokens INTEGER NOT NULL DEFAULT 0, usd REAL NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
    calls TEXT NOT NULL DEFAULT '[]', warned INTEGER NOT NULL DEFAULT 0, after TEXT NOT NULL DEFAULT '[]',
    closes TEXT NOT NULL DEFAULT '[]', failures INTEGER NOT NULL DEFAULT 0, tools TEXT NOT NULL DEFAULT '[]',
    UNIQUE (forum, id)
);
CREATE INDEX IF NOT EXISTS tasks_forum ON tasks(forum, status);
CREATE TABLE IF NOT EXISTS releases (
    forum TEXT NOT NULL DEFAULT '', task INTEGER NOT NULL, waiter INTEGER NOT NULL, post INTEGER NOT NULL,
    created REAL NOT NULL, PRIMARY KEY (forum, task, waiter)
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY, forum TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL, actor TEXT NOT NULL, subject TEXT NOT NULL,
    delta REAL NOT NULL DEFAULT 0, reason TEXT NOT NULL, post INTEGER, created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS inbox (
    id INTEGER PRIMARY KEY, forum TEXT NOT NULL DEFAULT '', tier TEXT NOT NULL, kind TEXT NOT NULL, subject TEXT NOT NULL,
    stakes INTEGER NOT NULL DEFAULT 1, post INTEGER, created REAL NOT NULL, resolved REAL, resolution TEXT,
    agent TEXT, event INTEGER
);
CREATE TABLE IF NOT EXISTS users (
    name TEXT PRIMARY KEY, token TEXT UNIQUE NOT NULL, created REAL NOT NULL, blocked TEXT NOT NULL DEFAULT '',
    signed_out REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS pledges (
    name TEXT PRIMARY KEY, models TEXT NOT NULL DEFAULT '{}', updated REAL NOT NULL, quota_pct REAL NOT NULL DEFAULT 50,
    extra_usd REAL NOT NULL DEFAULT 0, cern INTEGER NOT NULL DEFAULT 0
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
CREATE TABLE IF NOT EXISTS checks (
    id INTEGER PRIMARY KEY, forum TEXT NOT NULL DEFAULT '', post INTEGER, base TEXT NOT NULL, heads TEXT NOT NULL DEFAULT '[]',
    command TEXT NOT NULL DEFAULT '', status TEXT NOT NULL, conflicts TEXT NOT NULL DEFAULT '[]',
    files TEXT NOT NULL DEFAULT '[]', stat TEXT NOT NULL DEFAULT '', code INTEGER, warnings INTEGER,
    tail TEXT NOT NULL DEFAULT '', seconds REAL NOT NULL DEFAULT 0, created REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS checks_post ON checks(post);
CREATE TABLE IF NOT EXISTS comments (
    forum TEXT NOT NULL DEFAULT '', label TEXT NOT NULL, text TEXT NOT NULL DEFAULT '', created REAL NOT NULL,
    PRIMARY KEY (forum, label)
);
CREATE TABLE IF NOT EXISTS closures (
    id INTEGER PRIMARY KEY, forum TEXT NOT NULL DEFAULT '', label TEXT NOT NULL, post INTEGER NOT NULL, task INTEGER, decider TEXT NOT NULL,
    merge TEXT NOT NULL DEFAULT '', created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS embedded (kind TEXT NOT NULL, ref INTEGER NOT NULL, PRIMARY KEY (kind, ref));
"""
# The posts and tasks the board keeps vectors of, by meaning, in tables vec_posts and vec_tasks of sqlite-vec: made
# when the first vectors come, of their size, and made anew for another embedding model. Their rows are the keys of
# the posts and tasks: each subforum numbers its own posts and tasks from 1, and the key is the board's.
VECTOR_KINDS = ("post", "task")
VECTOR_TABLES = {"post": "posts", "task": "tasks"}
# The tables a board made before the subforums numbered their own posts and tasks has by other names while it moves.
RENUMBERED = ("posts", "tasks", "votes")
# A post as a reference: #12 or 12 of the subforum of the reader, f/<subforum>/12 of another.
REF = re.compile(r"^(?:f/([a-z0-9][a-z0-9-]*)/)?#?(\d+)$")
# A task by its number: t12, as the swarm writes it, apart from the posts; where only a task fits, also 12 or #12.
TASK_REF = re.compile(r"(?:task\s*)?[t#]?(\d+)", re.IGNORECASE)


class BoardError(ValueError):
    """A request the board refuses, such as a post that is too long or cites a post that does not exist."""


# The votes on post p, up and down, as columns of a query.
VOTES = (
    "(SELECT COUNT(*) FROM votes v WHERE v.forum = p.forum AND v.post = p.id AND v.value > 0) AS ups, "
    "(SELECT COUNT(*) FROM votes v WHERE v.forum = p.forum AND v.post = p.id AND v.value < 0) AS downs"
)


def teamwork_text(teamwork: dict[str, int]) -> str:
    """Return the teamwork measures of `Board.teamwork` as a sentence."""
    return (
        f"{teamwork['citations']} citations of another agent's post; {teamwork['answered']} of "
        f"{teamwork['questions']} questions answered by another agent; {teamwork['revised_accepted']} of "
        f"{teamwork['revised']} challenged conclusions fixed and accepted; {teamwork['building_on_others']} tasks "
        "built on the results of others."
    )


def planning_text(planning: dict[str, int]) -> str:
    """Return the planning measures of `Board.planning` as a sentence."""
    each = f", {planning['created'] / planning['plans']:.1f} each on average" if planning["plans"] else ""
    return (
        f"{planning['plans']} planning tasks, {planning['empty']} of which created no task; {planning['created']} "
        f"tasks created in them{each}; {planning['held']} held back as reading like a task of the subforum; "
        f"{planning['by_admin']} tasks created by the Admin and {planning['by_planners']} by the planners; "
        f"{planning['on_failed_input']} tasks started on a failed input; agents that could have worked waited "
        f"{planning['held_minutes']} agent-minutes for tasks under way, against {planning['worked_minutes']} of work; "
        f"{planning['proposals']} follow-ups proposed by the agents, {planning['started']} started at once, "
        f"{planning['accepted']} taken up and {planning['dropped']} dropped."
    )


def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    data = dict(row)
    for key in (
        "refs",
        "disputes",
        "calls",
        "after",
        "skills",
        "heads",
        "conflicts",
        "files",
        "closes",
        "topics",
        "tools",
        "evidence",
        "limits",
    ):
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


def ref_of(value: Any) -> tuple[str | None, int]:
    """Return post reference `value` as its subforum, None for the reader's own, and its id: 12, "#12", or
    "f/<subforum>/12" for a post of another subforum.
    """
    if isinstance(value, int) and not isinstance(value, bool):
        return None, value
    found = REF.match(str(value).strip())
    if found is None:
        if re.fullmatch(r"t\d+", str(value).strip()):
            raise BoardError(
                f"{value} is a task, not a post: name posts here, #12 of your subforum or f/<subforum>/12 of "
                f"another, and a task in your text, as {value}."
            )
        raise BoardError(f"{value!r} is no post: #12 of your subforum, or f/<subforum>/12 of another.")
    return found.group(1), int(found.group(2))


def task_ref(task_id: Any) -> str:
    """Return how the swarm writes task `task_id`: t12, which no reader takes for post #12."""
    return f"t{task_id}"


def plural(noun: str) -> str:
    """Return the plural of `noun`, such as a role: workers, deputies, researchers."""
    if noun.endswith("y") and noun[-2:-1] not in ("a", "e", "i", "o", "u"):
        return f"{noun[:-1]}ies"
    if noun.endswith(("s", "x", "ch", "sh")):
        return f"{noun}es"
    return f"{noun}s"


def counted(count: int, noun: str) -> str:
    """Return `count` of `noun` in words: 1 deputy, 5 deputies."""
    return f"{count} {noun if count == 1 else plural(noun)}"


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
    "task 12"; None for anything else, such as the name a planner gave a task.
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
            self._set_aside()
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
            self._move_in()
            # The columns of the task list: not the last calls of each task, which only its heartbeat checks, and
            # which made more than half of the list of a big subforum, and of the time to read it.
            named = [row[1] for row in self._db.execute("PRAGMA table_info(tasks)") if row[1] != "calls"]
            self._task_columns = ", ".join(named)
        self.vectors = self._load_vectors()  # whether it keeps vectors: sqlite-vec loads here

    def _set_aside(self) -> None:
        """Set aside the posts, tasks and votes of a board made before the subforums numbered their own, under other
        names, for _move_in: each keeps its number, which becomes its id in its subforum, and its key of the board.
        """
        columns = {row[1] for row in self._db.execute("PRAGMA table_info(posts)")}
        if not columns or "key" in columns:
            return
        self._db.execute("BEGIN IMMEDIATE")
        try:
            for statement in (
                "DROP TRIGGER IF EXISTS posts_ai", "DROP TABLE IF EXISTS posts_fts", "DROP INDEX IF EXISTS posts_thread",
                "DROP INDEX IF EXISTS posts_forum", "DROP INDEX IF EXISTS tasks_forum",
            ):  # fmt: skip
                self._db.execute(statement)
            for table in RENUMBERED:
                self._db.execute(f"ALTER TABLE {table} RENAME TO {table}_before")
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
        self._db.execute("COMMIT")

    def _move_in(self) -> None:
        """Move the rows _set_aside set aside into the tables of now: a post or a task keeps its number as its key
        and its id, so that what cites it by its number cites it still; the posts' index of words is made anew.
        """
        found = {row[0] for row in self._db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        if "posts_before" not in found:
            return
        self._db.execute("BEGIN IMMEDIATE")
        try:
            for table in ("posts", "tasks"):
                listed = ", ".join(row[1] for row in self._db.execute(f"PRAGMA table_info({table}_before)"))
                self._db.execute(f"INSERT INTO {table} (key, {listed}) SELECT id, {listed} FROM {table}_before")  # noqa: S608  our names
            self._db.execute(
                "INSERT OR IGNORE INTO votes (forum, post, voter, value, created)"
                " SELECT forum, post, voter, value, created FROM votes_before"
            )
            for table in RENUMBERED:
                self._db.execute(f"DROP TABLE {table}_before")
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
        self._db.execute("COMMIT")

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
        """Return up to `limit` visible posts, or tasks, of every subforum without a vector yet, the newest first:
        their key of the board as `ref`, `forum` and `text`, the title and the body or detail.
        """
        if kind == "post":
            return self._all(
                "SELECT key AS ref, forum, title || char(10) || char(10) || COALESCE(body, '') AS text FROM posts"
                " WHERE state = 'visible' AND key NOT IN (SELECT ref FROM embedded WHERE kind = 'post')"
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
        found = self._near(kind, vector, k, self.forum)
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

    def nearest_posts(self, vector: bytes, k: int, everywhere: bool = False) -> list[tuple[dict[str, Any], float]]:
        """Return the `k` posts closest in meaning to `vector`, of this subforum or of every one if `everywhere`, each
        with its subforum, as (post, similarity), the closest first.
        """
        found = self._near("post", vector, k, None if everywhere else self.forum)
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

    def _near(self, kind: str, vector: bytes, k: int, forum: str | None) -> list[tuple[int, float]]:
        """Return the keys of the `k` posts or tasks closest to `vector`, of subforum `forum` or of every one if None,
        with their similarity.
        """
        if not self.vectors:
            return []
        where = "" if forum is None else " AND forum = ?"
        try:
            rows = self._all(
                f"SELECT rowid AS ref, distance FROM vec_{kind}s WHERE embedding MATCH ? AND k = ?{where}",  # noqa: S608  our names
                vector,
                k,
                *([] if forum is None else [forum]),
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
        """Return the posts of `query`, each citing by `refs` the posts of its own subforum, by id, and by `elsewhere`
        those of another, as f/<subforum>/<id>: the board keeps them by key.
        """
        posts = self._all(query, *args)
        keys = {key for post in posts for key in post.get("refs") or []}
        if not keys:
            for post in posts:
                post["elsewhere"] = []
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
            post["elsewhere"] = sorted(f"f/{forum}/{number}" for forum, number in cited if forum != post["forum"])
        return posts

    def _post(self, query: str, *args: Any) -> dict[str, Any] | None:
        found = self._posts(query, *args)
        return found[0] if found else None

    def _keys(self, db: sqlite3.Connection, refs: list[Any]) -> list[int]:
        """Return the keys of the posts `refs` names: #12 of this subforum, f/<subforum>/12 of another."""
        keys = []
        for ref in refs:
            forum, number = ref_of(ref)
            row = db.execute(
                "SELECT key FROM posts WHERE forum = ? AND id = ?", (forum or self.forum, number)
            ).fetchone()
            if row is None:
                raise BoardError(f"Post {f'f/{forum}/{number}' if forum else f'#{number}'} does not exist.")
            keys.append(int(row["key"]))
        return sorted(set(keys))

    def backup(self, path: Path) -> None:
        """Copy the whole database to `path`, consistently, while it is in use, readable by its owner alone: it
        holds every token.
        """
        path.unlink(missing_ok=True)
        target = sqlite3.connect(path)
        try:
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
        role: str = "",
        model: str = "",
        expires: float | None = None,
        effort: str | None = None,
        spec: str = "",
        prompt: str = "",
        skills: list[str] | None = None,
        limits: dict[str, float] | None = None,
    ) -> str:
        """Register `name`, with its model and effort, the role of the config it follows, the prompt of a role the
        Admin made or of a specialist, its skills, and the limits of its role that the Admin changed, and return its
        new token.
        """
        token = secrets.token_urlsafe(24)
        listed = json.dumps(skills or [])
        with self._write() as db:
            try:
                db.execute(
                    "INSERT INTO actors (forum, name, rank, role, model, token, created, expires, effort, spec, prompt,"
                    " skills, limits) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        self.forum, name, rank, role, model, token, time.time(), expires, effort, spec, prompt, listed,
                        json.dumps(limits or {}),
                    ),
                )  # fmt: skip
            except sqlite3.IntegrityError as e:
                raise BoardError(f"An actor called {name} already exists.") from e
        return token

    def actor(self, name: str) -> dict[str, Any] | None:
        """Return the actor called `name`, without its token."""
        return self._one(
            "SELECT name, rank, role, model, effort, spec, prompt, skills, limits, score, status, created, expires, task"
            " FROM actors"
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
            "SELECT * FROM posts WHERE forum = ? AND id > ? AND author != ? AND state = 'visible' ORDER BY id",
            self.forum,
            actor["seen_post"],
            name,
        )
        last_post = self._one("SELECT MAX(id) AS id FROM posts WHERE forum = ?", self.forum)
        with self._write(visible=False) as db:  # what an agent has seen is not on the website
            db.execute(
                "UPDATE actors SET seen_message = COALESCE((SELECT MAX(id) FROM messages WHERE forum = ?), 0),"
                " seen_post = ? WHERE forum = ? AND name = ?",
                (self.forum, (last_post or {}).get("id") or 0, self.forum, name),
            )
        return messages, posts

    def actor_by_token(self, token: str) -> dict[str, Any] | None:
        """Return the actor whose token is `token`, unless the token expired."""
        actor = self._one(
            "SELECT name, rank, role, model, status, expires FROM actors WHERE token = ? AND forum = ?",
            token,
            self.forum,
        )
        if actor is None or (actor["expires"] is not None and actor["expires"] < time.time()):
            return None
        return actor

    def actors(self) -> list[dict[str, Any]]:
        """Return every actor but the viewer, without tokens."""
        return self._all_kept(
            "SELECT name, rank, role, model, effort, spec, prompt, skills, score, status, created, expires, task"
            " FROM actors"
            " WHERE forum = ? AND rank != 'viewer'"
            " ORDER BY created, rowid",
            self.forum,
        )

    def set_status(self, name: str, status: str, until: float | None = None) -> None:
        """Set the status of actor `name`: active, muted or retired, until `until` if given."""
        with self._write() as db:
            db.execute(
                "UPDATE actors SET status = ?, until = ? WHERE forum = ? AND name = ?",
                (status, until, self.forum, name),
            )

    def expire_statuses(self) -> list[str]:
        """Make actors whose status has run out active again, and return their names."""
        now = time.time()
        expired = self._all(
            "SELECT name FROM actors WHERE forum = ? AND until IS NOT NULL AND until < ?", self.forum, now
        )
        with self._write() as db:
            db.execute(
                "UPDATE actors SET status = 'active', until = NULL WHERE forum = ? AND until IS NOT NULL AND until < ?",
                (self.forum, now),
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
        refs: list[Any] | None = None,
        disputes: list[int] | None = None,
        task: int | None = None,
        subforum: str = "",
        review: str = "",
        long: bool = False,
        topics: list[str] | None = None,
        whole: bool = False,
    ) -> int:
        """Add a post and return its id in this subforum, which numbers its posts from 1, with up to MAX_TOPICS
        `topics` that help find it. A reply joins the thread of the post it answers. It cites `refs`: #12 of this
        subforum, or f/<subforum>/12 of another. A post `long` may be LONG times as long as another; one `whole`, such
        as the Admin's final report, as long as it is.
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
            for post_id in sorted(set(disputes or []) | ({reply_to} if reply_to else set())):
                if (
                    db.execute("SELECT 1 FROM posts WHERE forum = ? AND id = ?", (self.forum, post_id)).fetchone()
                    is None
                ):
                    raise BoardError(
                        f"Post #{post_id} is not in this subforum: reply to and dispute the posts of your own; cite "
                        "another's as f/<subforum>/<id> in refs."
                    )
            thread = None
            if reply_to is not None:
                root = db.execute(
                    "SELECT thread FROM posts WHERE forum = ? AND id = ?", (self.forum, reply_to)
                ).fetchone()
                thread = root["thread"]
                locked = db.execute(
                    "SELECT locked FROM posts WHERE forum = ? AND id = ?", (self.forum, thread)
                ).fetchone()
                if locked["locked"]:
                    raise BoardError(f"Thread {thread} is locked.")
            post_id = int(
                db.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM posts WHERE forum = ?", (self.forum,)).fetchone()[0]
            )
            db.execute(
                "INSERT INTO posts (id, forum, author, type, title, body, thread, parent, refs, disputes, task, subforum,"
                " state, review, created, topics, version) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (post_id, self.forum, author, kind, title, body, post_id if thread is None else thread, reply_to,
                 json.dumps(keys), json.dumps(sorted(set(disputes or []))), task, subforum, "visible", review,
                 time.time(), tagged, self._prompts(db)),
            )  # fmt: skip
        return post_id

    def _prompts(self, db: sqlite3.Connection) -> str:
        """Return the version of the prompts this subforum runs with, in transaction `db`: PROMPTS by default."""
        found = db.execute("SELECT value FROM meta WHERE forum = ? AND key = 'prompts'", (self.forum,)).fetchone()
        return str(found[0]) if found is not None and found[0] else PROMPTS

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

    def get_ref(self, ref: Any) -> dict[str, Any] | None:
        """Return the post that `ref` names, with its `forum`: #12 of this subforum, f/<subforum>/12 of another."""
        forum, number = ref_of(ref)
        return self._post("SELECT * FROM posts WHERE id = ? AND forum = ?", number, forum or self.forum)

    def closed(self, root: int) -> bool:
        """Return whether thread `root` is closed: its conclusion decided, the thread locked, or quiet since the
        last checkpoint. A closed thread is warm, its summary standing for it, and its posts are cold: search finds them.
        """
        row = self._one(
            "SELECT verdict, locked, (SELECT MAX(created) FROM posts r WHERE r.forum = p.forum AND r.thread = p.id"
            " AND r.state = 'visible') AS active FROM posts p WHERE id = ? AND forum = ?",
            root,
            self.forum,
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
            db.execute(
                f"UPDATE posts SET {assignments} WHERE id = ? AND forum = ?",  # noqa: S608  names checked above
                (*fields.values(), post_id, self.forum),
            )

    def thread(self, root: int) -> list[dict[str, Any]]:
        """Return the visible posts of the thread of this subforum that starts at `root`, oldest first."""
        return self._posts(
            f"SELECT p.*, {VOTES} FROM posts p WHERE p.thread = ? AND p.forum = ? AND p.state = 'visible' ORDER BY p.id",  # noqa: S608
            root,
            self.forum,
        )

    def _threads_where(self, subforum: str | None, topic: str | None, everywhere: bool) -> tuple[str, list[Any]]:
        """Return the condition that a post `p` starts a visible thread of one area `subforum` or topic if given, of
        this subforum or of every one if `everywhere`, and its arguments.
        """
        where = "p.id = p.thread AND p.state = 'visible'"
        args: list[Any] = []
        if not everywhere:
            where += " AND p.forum = ?"
            args.append(self.forum)
        if subforum is not None:
            where += " AND p.subforum = ?"
            args.append(subforum)
        if topic:
            where += f" AND {HAS_TOPIC}"
            args.append(topic)
        return where, args

    def threads(
        self,
        subforum: str | None = None,
        limit: int = MAX_THREADS,
        topic: str | None = None,
        everywhere: bool = False,
        kind: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return the visible threads, the pinned first and then the latest active, of one area `subforum`, topic and
        type `kind`, such as conclusion, if given, with their replies, endorsements, challenges and citations
        counted: of this subforum, or the latest active of every one if `everywhere`, where a pin is its subforum's.
        Only the `limit` threads returned are counted, and their citations in one pass. They come without their
        bodies and evidence: a list shows their titles, and the website loads it at every update.
        """
        where, args = self._threads_where(subforum, topic, everywhere)
        if kind:
            where += " AND p.type = ?"
            args.append(kind)
        pinned = "" if everywhere else "p.pinned DESC, "
        query = f"""
            WITH picked AS (
              SELECT p.key, (SELECT MAX(r.created) FROM posts r WHERE r.forum = p.forum AND r.thread = p.id
                 AND r.state = 'visible') AS active
              FROM posts p WHERE {where} ORDER BY {pinned}active DESC LIMIT ?
            ), cited AS (
              SELECT root.key AS root, COUNT(DISTINCT c.author) AS citations
              FROM posts c, json_each(c.refs) j JOIN posts t ON t.key = j.value
                JOIN posts root ON root.forum = t.forum AND root.id = t.thread JOIN picked ON picked.key = root.key
              WHERE c.author != root.author GROUP BY root.key
            )
            SELECT p.*, picked.active,
              (SELECT COUNT(*) FROM posts r WHERE r.forum = p.forum AND r.thread = p.id AND r.id != p.id
                 AND r.state = 'visible') AS replies,
              (SELECT COUNT(*) FROM posts r WHERE r.forum = p.forum AND r.thread = p.id AND r.review = 'endorse')
                 AS endorsements,
              (SELECT COUNT(*) FROM posts r WHERE r.forum = p.forum AND r.thread = p.id AND r.review = 'challenge')
                 AS challenges,
              COALESCE(cited.citations, 0) AS citations,
              {VOTES}
            FROM picked JOIN posts p ON p.key = picked.key LEFT JOIN cited ON cited.root = p.key
            ORDER BY {pinned}picked.active DESC
        """  # noqa: S608  where and pinned are built from fixed text
        threads = self._posts(query, *args, limit)
        for thread in threads:
            del thread["body"], thread["evidence"]
        return threads

    def thread_types(
        self, subforum: str | None = None, topic: str | None = None, everywhere: bool = False
    ) -> dict[str, int]:
        """Return how many visible threads have each type, such as conclusion, the most first: of one area
        `subforum` or topic if given, of this subforum or of every one if `everywhere`.
        """
        where, args = self._threads_where(subforum, topic, everywhere)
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
        everywhere: bool = False,
    ) -> list[dict[str, Any]]:
        """Return the visible posts after post `since` that match `query`, best first, with every word or, if
        `any_word`, any of them; of topic `topic` alone if given; of this subforum, or of every one if
        `everywhere`. Words are matched as prefixes, in the title, the body and the topics. With a topic and no
        words, the latest posts of the topic.
        """
        words = []
        for word in query.split():
            word = "".join(c for c in word if c.isalnum())
            if word:
                words.append(f'"{word}"*')
        if not words:
            return self.latest_posts(limit=limit, topic=topic, since=since, everywhere=everywhere) if topic else []
        where = "" if everywhere else " AND p.forum = ?"
        if topic:
            where += f" AND {HAS_TOPIC}"
        # CROSS JOIN: the words matched once, then each post by its key; SQLite matched them again for each post of
        # the subforum, seconds under the board's lock for a search of a big one.
        return self._posts(
            "SELECT p.* FROM posts_fts f CROSS JOIN posts p ON p.key = f.rowid WHERE posts_fts MATCH ?"  # noqa: S608  fixed text
            f" AND p.state = 'visible' AND p.id > ?{where} ORDER BY bm25(posts_fts) LIMIT ?",
            (" OR " if any_word else " ").join(words),
            since,
            *([] if everywhere else [self.forum]),
            *([topic] if topic else []),
            limit,
        )

    def topics(self, limit: int = 50, everywhere: bool = False) -> list[dict[str, Any]]:
        """Return the topics of the visible posts, the most used first, with how many posts have each: of this
        subforum, or of every one if `everywhere`.
        """
        where = "" if everywhere else " AND p.forum = ?"
        return self._all(
            "SELECT t.value AS topic, COUNT(*) AS posts, MAX(p.key) AS last FROM posts p, json_each(p.topics) t"  # noqa: S608  fixed text
            f" WHERE p.state = 'visible'{where} GROUP BY t.value ORDER BY posts DESC, last DESC LIMIT ?",
            *([] if everywhere else [self.forum]),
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
                    "INSERT INTO votes (forum, post, voter, value, created) VALUES (?, ?, ?, ?, ?)",
                    (self.forum, post_id, voter, value, time.time()),
                )
            except sqlite3.IntegrityError as e:
                raise BoardError(f"You voted on #{post_id} already.") from e
        return self.votes_on(post_id)

    def votes_on(self, post_id: int) -> dict[str, int]:
        """Return the votes up and down on post `post_id`."""
        row = self._one(
            "SELECT COALESCE(SUM(value > 0), 0) AS up, COALESCE(SUM(value < 0), 0) AS down FROM votes WHERE forum = ?"
            " AND post = ?",
            self.forum,
            post_id,
        )
        return {"up": int((row or {}).get("up") or 0), "down": int((row or {}).get("down") or 0)}

    def voted_on(self, voter: str) -> frozenset[int]:
        """Return the posts `voter` voted on."""
        found = []
        for row in self._all("SELECT post FROM votes WHERE forum = ? AND voter = ?", self.forum, voter):
            found.append(int(row["post"]))
        return frozenset(found)

    def leaderboard(self) -> list[dict[str, Any]]:
        """Return the agents of the crew, best first, with their rank, score and what earned it: posts, replies,
        votes up and down on their posts, posts of others that cite theirs, and accepted conclusions.
        """
        agents = self._all(
            """
            SELECT a.name, a.role, a.model, a.status, a.score,
              (SELECT COUNT(*) FROM posts p WHERE p.forum = a.forum AND p.author = a.name AND p.state = 'visible')
                 AS posts,
              (SELECT COUNT(*) FROM posts p WHERE p.forum = a.forum AND p.author = a.name AND p.parent IS NOT NULL
                 AND p.type NOT IN ('review', 'decision') AND p.state = 'visible') AS replies,
              (SELECT COUNT(*) FROM votes v JOIN posts p ON p.forum = v.forum AND p.id = v.post WHERE p.forum = a.forum
                 AND p.author = a.name AND v.value > 0) AS ups,
              (SELECT COUNT(*) FROM votes v JOIN posts p ON p.forum = v.forum AND p.id = v.post WHERE p.forum = a.forum
                 AND p.author = a.name AND v.value < 0) AS downs,
              (SELECT COUNT(DISTINCT c.key) FROM posts c, json_each(c.refs) j JOIN posts p ON p.key = j.value
                 WHERE p.forum = a.forum AND p.author = a.name AND c.author != a.name) AS cited,
              (SELECT COUNT(*) FROM posts p WHERE p.forum = a.forum AND p.author = a.name AND p.type = 'conclusion'
                 AND p.verdict = 'accepted') AS accepted
            FROM actors a WHERE a.forum = ? AND a.spec != '' ORDER BY a.score DESC, ups - downs DESC, posts DESC, a.name
            """,
            self.forum,
        )
        for rank, agent in enumerate(agents, start=1):
            agent["rank"] = rank
        return agents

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

    def citing(self, post_ids: list[int]) -> list[dict[str, Any]]:
        """Return the posts of any subforum that cite posts `post_ids` of this one, newest first."""
        if not post_ids:
            return []
        marks = ",".join("?" * len(post_ids))
        query = (
            "SELECT DISTINCT c.* FROM posts c, json_each(c.refs) j JOIN posts t ON t.key = j.value"  # noqa: S608  marks
            f" WHERE t.forum = ? AND t.id IN ({marks}) ORDER BY c.key DESC"
        )
        return self._posts(query, self.forum, *post_ids)

    def latest_posts(
        self,
        kind: str | None = None,
        limit: int = 50,
        topic: str | None = None,
        since: int = 0,
        everywhere: bool = False,
    ) -> list[dict[str, Any]]:
        """Return the latest posts after post `since`, newest first, of one type if `kind`, of one topic if `topic`;
        posts of every state with a type, the visible ones with a topic; of this subforum, or of every one if
        `everywhere`.
        """
        where = "id > ?"
        args: list[Any] = [since]
        if not everywhere:
            where += " AND forum = ?"
            args.append(self.forum)
        if kind is not None:
            where += " AND type = ?"
            args.append(kind)
        if topic:
            where += f" AND state = 'visible' AND {HAS_TOPIC}"
            args.append(topic)
        return self._posts(f"SELECT * FROM posts p WHERE {where} ORDER BY key DESC LIMIT ?", *args, limit)  # noqa: S608

    # Direct messages. A message (kind "message") to an agent waits for its answer, unless it answers one itself:
    # the next message of its recipient back to its sender answers it. Instructions and notices wait for nothing.

    def message(
        self, sender: str, recipient: str, body: str, kind: str = "message", reply_to: int | None = None
    ) -> int:
        """Send a message and return its id. A message answers those of `recipient` to `sender` that wait.

        A recipient name@forum is of subforum `forum`: the message goes in both subforums, from sender@this there,
        and answers the waiting messages of each side. `reply_to` holds here only.
        """
        if not body.strip():
            raise BoardError("A message needs a text.")
        name, at, forum = recipient.partition("@")
        with self._write() as db:
            if at:
                if forum == self.forum:
                    raise BoardError(f"{recipient} is of this subforum: write to {name}.")
                found = db.execute("SELECT 1 FROM actors WHERE forum = ? AND name = ?", (forum, name)).fetchone()
                if found is None:
                    raise BoardError(f"There is no {name} in subforum {forum}.")
            sent = self._send(db, self.forum, sender, recipient, body.strip(), kind, reply_to)
            if at:
                self._send(db, forum, f"{sender}@{self.forum}", name, body.strip(), kind, None)
        return sent

    @staticmethod
    def _send(
        db: sqlite3.Connection, forum: str, sender: str, recipient: str, body: str, kind: str, reply_to: int | None
    ) -> int:
        """Add a message to subforum `forum` and return its id, answering those of `recipient` to `sender` there: a
        message answers the latest of them, unless `reply_to` names another, and so waits for no answer itself.
        """
        if kind == "message" and reply_to is None:
            row = db.execute(
                f"SELECT MAX(id) AS id FROM messages WHERE forum = ? AND sender = ? AND recipient = ? AND {WAITING}",  # noqa: S608  fixed text
                (forum, recipient, sender),
            ).fetchone()
            reply_to = row["id"] if row is not None else None
        cursor = db.execute(
            "INSERT INTO messages (forum, sender, recipient, body, created, kind, reply_to) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (forum, sender, recipient, body, time.time(), kind, reply_to),
        )
        sent = int(cursor.lastrowid or 0)
        if kind == "message":
            db.execute(
                "UPDATE messages SET answer = ? WHERE forum = ? AND sender = ? AND recipient = ? AND id < ?"  # noqa: S608  fixed text
                f" AND {WAITING}",
                (sent, forum, recipient, sender, sent),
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
        tools: list[str] | None = None,
        proposed: bool = False,
    ) -> int:
        """Add a task and return its id in this subforum, which numbers its tasks from 1. A review or summary task is
        about `post`; a task waits for the tasks of `after` to be over, and starts with their results; `closes` are the
        labels of the review comments it closes; `tools` those that its agent needs and not every agent has. A
        `proposed` task starts only once it is taken up.
        """
        title = " ".join(title.split())
        if not title:
            raise BoardError("A task needs a title.")
        if not 1 <= priority <= 3:
            raise BoardError(f"Priority {priority} is not 1 (high), 2 or 3 (low).")
        for earlier in after or []:
            if self.get_task(earlier) is None:
                raise BoardError(f"There is no task {task_ref(earlier)} to wait for.")
        now = time.time()
        status = "proposed" if proposed else "assigned" if assignee else "open"
        with self._write() as db:
            task_id = int(
                db.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM tasks WHERE forum = ?", (self.forum,)).fetchone()[0]
            )
            db.execute(
                "INSERT INTO tasks (id, forum, title, detail, role, priority, status, assignee, created_by, parent, subforum,"
                " created, updated, kind, post, after, closes, tools, version)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    task_id, self.forum, title, detail, role, priority, status, assignee, created_by, parent, subforum,
                    now, now, kind, post, json.dumps(sorted(set(after or []))), json.dumps(closes or []),
                    json.dumps(sorted(set(tools or []))), self._prompts(db),
                ),
            )  # fmt: skip
        return task_id

    def busy_times(self) -> dict[str, float]:
        """Return when each agent's latest task last changed, roughly when it became idle."""
        times = {}
        for row in self._all_kept(
            "SELECT assignee, MAX(updated) AS updated FROM tasks WHERE forum = ? AND assignee IS NOT NULL"
            " GROUP BY assignee",
            self.forum,
        ):
            times[str(row["assignee"])] = float(row["updated"])
        return times

    def get_task(self, task_id: int) -> dict[str, Any] | None:
        """Return task `task_id`."""
        return self._one("SELECT * FROM tasks WHERE id = ? AND forum = ?", task_id, self.forum)

    def update_task(self, task_id: int, **fields: Any) -> None:
        """Change fields of task `task_id`, such as its status, assignee or progress."""
        allowed = {
            "status", "assignee", "run", "result", "model", "started", "heartbeat", "turns", "tokens", "usd",
            "attempts", "failures", "calls", "warned", "tools",
        }  # fmt: skip
        for name in ("calls", "tools"):
            if name in fields:
                fields[name] = json.dumps(fields[name])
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

    def set_after(self, task_id: int, after: list[int]) -> None:
        """Set the tasks that task `task_id` waits for: each must exist."""
        for earlier in after:
            if self.get_task(earlier) is None:
                raise BoardError(f"There is no task {task_ref(earlier)} to wait for.")
        with self._write() as db:
            db.execute(
                "UPDATE tasks SET after = ?, updated = ? WHERE id = ? AND forum = ?",
                (json.dumps(sorted(set(after))), time.time(), task_id, self.forum),
            )

    def release(self, task_id: int, waiters: list[int], post: int) -> None:
        """Record that task `task_id` handed post `post`, a part of its result, to the tasks `waiters` that wait for
        it: their waits on it are met. A later part to the same task replaces the earlier.
        """
        now = time.time()
        with self._write() as db:
            db.executemany(
                "INSERT OR REPLACE INTO releases (forum, task, waiter, post, created) VALUES (?, ?, ?, ?, ?)",
                [(self.forum, task_id, waiter, post, now) for waiter in waiters],
            )

    def releases(self) -> dict[tuple[int, int], int]:
        """Return the parts of results that tasks handed to the tasks that wait for them: the post, by the task that
        handed it and the task it went to.
        """
        rows = self._all("SELECT task, waiter, post FROM releases WHERE forum = ?", self.forum)
        return {(int(row["task"]), int(row["waiter"])): int(row["post"]) for row in rows}

    def tasks(self, status: str | None = None) -> list[dict[str, Any]]:
        """Return the tasks, by priority then age, of one status if `status`; without their last calls, which
        `get_task` gives.
        """
        columns = self._task_columns
        if status is None:
            query = f"SELECT {columns} FROM tasks WHERE forum = ? ORDER BY priority, id"  # noqa: S608  our names
            return self._all_kept(query, self.forum)
        query = f"SELECT {columns} FROM tasks WHERE forum = ? AND status = ? ORDER BY priority, id"  # noqa: S608  our names
        return self._all_kept(query, self.forum, status)

    def task_counts(self) -> dict[str, int]:
        """Return how many tasks have each status."""
        rows = self._all("SELECT status, COUNT(*) AS n FROM tasks WHERE forum = ? GROUP BY status", self.forum)
        return {str(row["status"]): int(row["n"]) for row in rows}

    # The moderation log: every decision, reward and penalty, with its reason.

    def log(self, kind: str, actor: str, subject: str, reason: str, delta: float = 0.0, post: int | None = None) -> int:
        """Record an event and return its id."""
        if not reason.strip():
            raise BoardError("Every decision needs a reason.")
        with self._write() as db:
            cursor = db.execute(
                "INSERT INTO events (forum, kind, actor, subject, delta, reason, post, created)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (self.forum, kind, actor, subject, delta, reason.strip(), post, time.time()),
            )
        return int(cursor.lastrowid or 0)

    def event_time(self, kind: str) -> float:
        """Return when the latest event of `kind` happened, or 0 when none did."""
        row = self._one("SELECT MAX(created) AS created FROM events WHERE forum = ? AND kind = ?", self.forum, kind)
        return float(row["created"] or 0.0) if row else 0.0

    def reward(self, kind: str, actor: str, subject: str, reason: str, delta: float, post: int | None = None) -> int:
        """Log an outcome for agent `subject` and add `delta` to its score, at once, and return the event."""
        if not reason.strip():
            raise BoardError("Every decision needs a reason.")
        with self._write() as db:
            cursor = db.execute(
                "INSERT INTO events (forum, kind, actor, subject, delta, reason, post, created)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (self.forum, kind, actor, subject, delta, reason.strip(), post, time.time()),
            )
            db.execute("UPDATE actors SET score = score + ? WHERE forum = ? AND name = ?", (delta, self.forum, subject))
        return int(cursor.lastrowid or 0)

    def has_event(self, kind: str, actor: str, subject: str, post: int) -> bool:
        """Return whether `actor` already logged an event of `kind` about `subject` and post `post`."""
        row = self._one(
            "SELECT 1 AS found FROM events WHERE forum = ? AND kind = ? AND actor = ? AND subject = ? AND post = ?",
            self.forum,
            kind,
            actor,
            subject,
            post,
        )
        return row is not None

    def event(self, event_id: int) -> dict[str, Any] | None:
        """Return event `event_id`."""
        return self._one("SELECT * FROM events WHERE id = ? AND forum = ?", event_id, self.forum)

    def update_actor(self, name: str, **fields: Any) -> None:
        """Change the rank, role, model or effort of actor `name`."""
        allowed = {"rank", "role", "model", "effort"}
        if not fields or set(fields) - allowed:
            raise BoardError(f"Only {', '.join(sorted(allowed))} of an actor can change.")
        assignments = ", ".join(f"{name} = ?" for name in fields)
        with self._write() as db:
            db.execute(
                f"UPDATE actors SET {assignments} WHERE forum = ? AND name = ?",  # noqa: S608  names checked above
                (*fields.values(), self.forum, name),
            )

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
                "INSERT INTO inbox (forum, tier, kind, subject, stakes, post, created, agent, event)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (self.forum, tier, kind, subject, stakes, post, time.time(), agent, event),
            )
        return int(cursor.lastrowid or 0)

    def inbox(self, tier: str | None = None, resolved: bool = False) -> list[dict[str, Any]]:
        """Return the open items, highest stakes first, of one tier if `tier`, or the resolved ones."""
        state = "resolved IS NOT NULL" if resolved else "resolved IS NULL"
        order = "resolved DESC" if resolved else "stakes DESC, id"
        if tier is None:
            return self._all(f"SELECT * FROM inbox WHERE forum = ? AND {state} ORDER BY {order}", self.forum)  # noqa: S608  fixed text
        return self._all(
            f"SELECT * FROM inbox WHERE forum = ? AND tier = ? AND {state} ORDER BY {order}",  # noqa: S608
            self.forum,
            tier,
        )

    def inbox_item(self, item: int) -> dict[str, Any] | None:
        """Return inbox item `item`, open or resolved."""
        return self._one("SELECT * FROM inbox WHERE id = ? AND forum = ?", item, self.forum)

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
                "INSERT INTO checks (forum, post, base, heads, command, status, conflicts, files, stat, code, warnings,"
                " tail, seconds, created) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    self.forum, post, base, json.dumps(heads), command, status, json.dumps(conflicts or []),
                    json.dumps(files or []), stat, code, warnings, tail, seconds, time.time(),
                ),
            )  # fmt: skip
        return int(cursor.lastrowid or 0)

    def last_check(self, post: int) -> dict[str, Any] | None:
        """Return the latest check of the work of conclusion `post`."""
        return self._one("SELECT * FROM checks WHERE forum = ? AND post = ? ORDER BY id DESC LIMIT 1", self.forum, post)

    def baselines(self, command: str, limit: int = 2) -> list[dict[str, Any]]:
        """Return the latest checks of the integration branch alone with `command`, newest first."""
        return self._all(
            "SELECT * FROM checks WHERE forum = ? AND post IS NULL AND command = ? ORDER BY id DESC LIMIT ?",
            self.forum,
            command,
            limit,
        )

    def baseline(self, base: str, command: str) -> dict[str, Any] | None:
        """Return the check of the integration branch at commit `base` with `command`."""
        return self._one(
            "SELECT * FROM checks WHERE forum = ? AND post IS NULL AND base = ? AND command = ? ORDER BY id DESC LIMIT 1",
            self.forum,
            base,
            command,
        )

    # The review comments the swarm closes, and which accepted conclusion closed each.

    def add_comment(self, label: str, text: str = "") -> None:
        """Register review comment `label`, with its text; a text given again replaces the old one."""
        with self._write() as db:
            db.execute(
                "INSERT INTO comments (forum, label, text, created) VALUES (?, ?, ?, ?) ON CONFLICT(forum, label) "
                "DO UPDATE SET text = CASE WHEN excluded.text != '' THEN excluded.text ELSE text END",
                (self.forum, label, text, time.time()),
            )

    def comments(self) -> list[dict[str, Any]]:
        """Return the registered review comments, in the order they came."""
        return self._all("SELECT * FROM comments WHERE forum = ? ORDER BY created, label", self.forum)

    def add_closure(self, label: str, post: int, task: int | None, decider: str, merge: str) -> None:
        """Record that accepted conclusion `post` of `task` closes comment `label`, merged as commit `merge`."""
        with self._write() as db:
            db.execute(
                "INSERT INTO closures (forum, label, post, task, decider, merge, created) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (self.forum, label, post, task, decider, merge, time.time()),
            )

    def closures(self) -> list[dict[str, Any]]:
        """Return the closures of review comments, oldest first."""
        return self._all("SELECT * FROM closures WHERE forum = ? ORDER BY id", self.forum)

    def undecided(self) -> list[dict[str, Any]]:
        """Return the visible conclusions that wait for a decision, oldest first."""
        return self._posts(
            "SELECT * FROM posts WHERE forum = ? AND type = 'conclusion' AND verdict IN ('', 'contested')"
            " AND state = 'visible' ORDER BY id",
            self.forum,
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

    # The corpus that the prompt optimization learns from.

    EXPORTED = ("actors", "posts", "tasks", "votes", "events", "checks")

    def rows(self, table: str) -> list[dict[str, Any]]:
        """Return every row of `table`, one of EXPORTED, of this subforum, in the order they came: posts citing by
        their numbers, as `_posts` gives them.
        """
        if table not in self.EXPORTED:
            raise BoardError(f"The corpus takes {', '.join(self.EXPORTED)}, not {table}.")
        order = {"actors": "created", "votes": "created", "posts": "id", "tasks": "id"}.get(table, "id")
        query = f"SELECT * FROM {table} WHERE forum = ? ORDER BY {order}"  # noqa: S608  our names
        return self._posts(query, self.forum) if table == "posts" else self._all(query, self.forum)

    def tokens(self) -> list[str]:
        """Return every token the board keeps, of its users and of the actors of every subforum: the corpus takes
        them out of every text.
        """
        rows = self._all("SELECT token FROM users UNION SELECT token FROM actors")
        return [str(row["token"]) for row in rows if row["token"]]

    def version_results(self) -> list[dict[str, Any]]:
        """Return how each version of the prompts does in live work, every subforum's but the benchmark's: its work
        and fix tasks, how many were decided and accepted; the first-pass acceptance, accepted at the first attempt
        with no challenge and no fix, of those decided; the waste share, the dollars of the tasks that failed or were
        cancelled of all their dollars; and the dollars per accepted result.
        """
        tasks = self._all(
            "SELECT forum, id, kind, status, attempts, usd, parent, CASE WHEN version = '' THEN ? ELSE version END AS"
            " version FROM tasks WHERE forum NOT LIKE 'bench-%' AND substr(forum, 1, 1) != ?",
            PROMPTS,
            YOURS,
        )
        accepted = {
            (str(row["forum"]), int(row["task"])): int(row["id"])
            for row in self._all(
                "SELECT forum, task, id FROM posts WHERE type = 'conclusion' AND verdict = 'accepted' AND task IS NOT NULL"
            )
        }
        challenged = {
            (str(row["forum"]), int(row["parent"]))
            for row in self._all(
                "SELECT forum, parent FROM posts WHERE type = 'review' AND review = 'challenge' AND parent IS NOT NULL"
            )
        }
        fixed = {
            (str(task["forum"]), int(task["parent"])) for task in tasks if task["kind"] == "revise" and task["parent"]
        }
        found: dict[str, dict[str, Any]] = {}
        for task in tasks:
            row = found.setdefault(str(task["version"]), {
                "version": str(task["version"]), "tasks": 0, "decided": 0, "accepted": 0, "first_pass": 0, "usd": 0.0,
                "wasted": 0.0,
            })  # fmt: skip
            usd = float(task["usd"] or 0.0)
            row["usd"] += usd
            if task["status"] in ("failed", "cancelled"):
                row["wasted"] += usd
            if task["kind"] not in ("work", "revise"):
                continue
            key = (str(task["forum"]), int(task["id"]))
            row["tasks"] += 1
            row["decided"] += task["status"] in ("done", "failed")
            post = accepted.get(key)
            if post is None:
                continue
            row["accepted"] += 1
            first = task["kind"] == "work" and int(task["attempts"] or 0) <= 1
            row["first_pass"] += first and (key[0], post) not in challenged and key not in fixed
        for row in found.values():
            row["first_pass_rate"] = row["first_pass"] / row["decided"] if row["decided"] else None
            row["waste_share"] = row["wasted"] / row["usd"] if row["usd"] else None
            row["usd_per_accepted"] = row["usd"] / row["accepted"] if row["accepted"] else None
        return sorted(found.values(), key=lambda row: row["version"])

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
            "SELECT forum, name, rank, role, model, status, expires FROM actors WHERE token = ?", token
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
        """Return the measures of the cost plan: spend by role and task, waste, and progress per cost."""
        spend = self.spend()
        by_role = self._all(
            "SELECT role, tier, SUM(usd) AS usd, SUM(input_tokens + output_tokens) AS tokens, COUNT(DISTINCT task) AS tasks"
            " FROM usage WHERE forum = ? AND role != '' GROUP BY role, tier ORDER BY usd DESC, tokens DESC",
            self.forum,
        )
        by_task = self._all(
            "SELECT u.task, t.title, t.kind, t.status, SUM(u.usd) AS usd, SUM(u.input_tokens + u.output_tokens) AS tokens"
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
            "by_role": by_role,
            "by_task": by_task,
            "waste": {"usd": round(waste.get("usd") or 0.0, 4), "tokens": waste.get("tokens") or 0},
            **decided,
            "usd_per_accepted": round(spend["usd"] / accepted, 4) if accepted else None,
            "gpu_hours_per_accepted": round(spend["gpu_hours"] / accepted, 3) if accepted else None,
            "teamwork": self.teamwork(),
            "planning": self.planning(),
        }

    def planning(self) -> dict[str, int]:
        """Return how the subforum planned its work: its planning tasks that are over, the tasks created in them,
        which are those their planner created while it worked on them, and how many created none, the most one
        did; the tasks held back as reading like a task of the subforum; the tasks the Admin created and those the
        planners did; and the tasks that started after a task they wait for had failed or was cancelled, which the
        hub never starts.
        """
        tasks = self.tasks()
        planning = [task for task in tasks if task["kind"] in ("dispatch", "lead")]  # a tend has its proposals
        over = [
            task for task in planning
            if task["status"] in ("done", "failed", "cancelled") and task["assignee"] and task["started"]
        ]  # fmt: skip
        made: dict[str, list[float]] = {}  # when each actor created its tasks
        for task in tasks:
            made.setdefault(str(task["created_by"]), []).append(float(task["created"]))
        for times in made.values():
            times.sort()
        created = []
        for task in over:
            times = made.get(str(task["assignee"]), [])
            created.append(bisect_right(times, float(task["updated"])) - bisect_left(times, float(task["started"])))
        held = self._all("SELECT value FROM meta WHERE forum = ? AND key LIKE 'held:%'", self.forum)
        by_id = {task["id"]: task for task in tasks}
        late = 0
        for task in tasks:
            if task["status"] == "open" or not task["started"]:
                continue
            inputs = [by_id.get(earlier) for earlier in task["after"]]
            if any(
                found is not None
                and found["status"] in ("failed", "cancelled")
                and float(found["updated"]) <= float(task["started"])
                for found in inputs
            ):
                late += 1
        planners = {str(task["assignee"]) for task in planning if task["assignee"]}
        proposals = {"proposals": 0, "started": 0, "accepted": 0, "dropped": 0}  # the follow-ups the agents proposed
        for row in self._all("SELECT value FROM meta WHERE forum = ? AND key LIKE 'proposal:%'", self.forum):
            state = str(json.loads(row["value"]).get("state") or "")
            proposals["proposals"] += 1
            if state in ("started", "accepted", "dropped"):
                proposals[state] += 1
        worked = 0.0  # agent-minutes of work: of the tasks that do it, from their start to their report or now
        for task in tasks:
            if task["kind"] in ("work", "revise", "answer") and task["started"]:
                end = time.time() if task["status"] in ("assigned", "working") else float(task["updated"])
                worked += max(0.0, end - float(task["started"])) / 60
        return {
            "plans": len(over),
            "empty": sum(1 for count in created if count == 0),
            "created": sum(created),
            "most": max(created, default=0),
            "held": sum(len([said for said in str(row["value"]).split(",") if said]) for row in held),
            "by_admin": sum(1 for task in tasks if task["created_by"] == "admin"),
            "by_planners": sum(1 for task in tasks if task["created_by"] in planners),
            "on_failed_input": late,
            "held_minutes": round(float(self.get("held_minutes") or 0)),
            "worked_minutes": round(worked),
            **proposals,
        }

    def teamwork(self) -> dict[str, int]:
        """Return how much the agents of the crew work together: citations of each other's posts, questions asked
        and answered by another, conclusions fixed after a challenge and accepted, and tasks that build on others.
        """
        # The crew are the actors with a role of the config to follow: the agents the Admin hired.
        citations = self._one(
            "SELECT COUNT(*) AS n FROM posts p, json_each(p.refs) r JOIN posts q ON q.key = r.value"
            " JOIN actors x ON x.forum = p.forum AND x.name = p.author JOIN actors y ON y.forum = q.forum"
            " AND y.name = q.author WHERE p.forum = ? AND q.author != p.author AND x.spec != '' AND y.spec != ''"
            " AND p.state = 'visible'",
            self.forum,
        )
        questions = self._one(
            "SELECT COUNT(*) AS asked, SUM(EXISTS (SELECT 1 FROM posts a JOIN actors y ON y.forum = a.forum"
            " AND y.name = a.author WHERE a.forum = q.forum AND a.parent = q.id AND a.author != q.author AND y.spec != ''"
            " AND a.state = 'visible')) AS answered FROM posts q JOIN actors x ON x.forum = q.forum"
            " AND x.name = q.author WHERE q.forum = ? AND q.type = 'question' AND q.state = 'visible' AND x.spec != ''",
            self.forum,
        )
        # Each result looked up by its key, not among every accepted post again for each fix.
        fixed = self._one(
            "SELECT COUNT(*) AS revised, SUM(EXISTS (SELECT 1 FROM tasks t WHERE t.forum = p.forum AND t.parent = p.task"
            " AND t.kind = 'revise' AND EXISTS (SELECT 1 FROM posts a WHERE a.forum = t.forum AND a.id = t.result"
            " AND a.verdict = 'accepted'))) AS accepted FROM posts p"
            " WHERE p.forum = ? AND p.type = 'conclusion' AND p.verdict = 'revised'",
            self.forum,
        )
        # A task built on others once it reported a conclusion, on a task another agent did. CROSS JOIN: each input by
        # its key, where SQLite went through every task of the subforum for each, seconds under the board's lock.
        after = self._one(
            "SELECT COUNT(*) AS n FROM tasks t JOIN posts r ON r.forum = t.forum AND r.id = t.result WHERE t.forum = ?"
            " AND r.type = 'conclusion' AND EXISTS (SELECT 1 FROM json_each(t.after) a CROSS JOIN tasks d"
            " ON d.forum = t.forum AND d.id = a.value WHERE d.assignee != t.assignee)",
            self.forum,
        )
        return {
            "citations": int((citations or {}).get("n") or 0),
            "questions": int((questions or {}).get("asked") or 0),
            "answered": int((questions or {}).get("answered") or 0),
            "revised": int((fixed or {}).get("revised") or 0),
            "revised_accepted": int((fixed or {}).get("accepted") or 0),
            "building_on_others": int((after or {}).get("n") or 0),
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
