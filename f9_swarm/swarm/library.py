"""The swarm's library, in a database of its own beside the board: the role library and the skill library, and the
versions of the prompts.

The role library keeps the specialists of the swarm and of its subforums, and the roles the users add; the skill
library, the skills of the swarm and of its subforums, and those the users add. Never a role or a skill an Admin made
up for its subforum, which fits that subforum alone, and which it keeps itself: a role on its agents, a skill on its
board. The Admins of every subforum find them, by meaning and by words, and hire a role, or give a skill, as it is. A
role or a skill stays there when its subforum is deleted.

A role or a skill a user added changes by revisions: the user who added it, or a master, edits it, and each edit is a
revision of its own, with who made it, when and why; new hires take the latest, and an agent hired before keeps the
text it was hired with. They, or a master, retire one: no Admin finds it or hires it any more, and its revisions
stay. A role or a skill of a specialists or a skills file changes in its file.

The versions of the prompts are what the prompt optimization makes: each distillation of the board, its candidate
prompts as a master reviews them, and the versions the masters adopted, one of them active.
"""

import json
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from f9_swarm.swarm.knowledge import _match

SCHEMA = """
CREATE TABLE IF NOT EXISTS roles (
    id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, like TEXT NOT NULL, description TEXT NOT NULL,
    prompt TEXT NOT NULL, models TEXT NOT NULL DEFAULT '[]', source TEXT NOT NULL, forum TEXT NOT NULL DEFAULT '',
    user TEXT NOT NULL DEFAULT '', created REAL NOT NULL, hires INTEGER NOT NULL DEFAULT 0
);
CREATE VIRTUAL TABLE IF NOT EXISTS roles_fts USING fts5(name, description, prompt, content='roles', content_rowid='id');
CREATE TRIGGER IF NOT EXISTS roles_ai AFTER INSERT ON roles BEGIN
    INSERT INTO roles_fts(rowid, name, description, prompt) VALUES (new.id, new.name, new.description, new.prompt);
END;
CREATE TRIGGER IF NOT EXISTS roles_ad AFTER DELETE ON roles BEGIN
    INSERT INTO roles_fts(roles_fts, rowid, name, description, prompt)
    VALUES ('delete', old.id, old.name, old.description, old.prompt);
END;
CREATE TABLE IF NOT EXISTS pending (role INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS skills (
    id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, description TEXT NOT NULL, instructions TEXT NOT NULL,
    agents TEXT NOT NULL DEFAULT '[]', tools TEXT NOT NULL DEFAULT '[]', source TEXT NOT NULL,
    forum TEXT NOT NULL DEFAULT '', user TEXT NOT NULL DEFAULT '', created REAL NOT NULL, uses INTEGER NOT NULL DEFAULT 0
);
CREATE VIRTUAL TABLE IF NOT EXISTS skills_fts USING fts5(
    name, description, instructions, content='skills', content_rowid='id'
);
CREATE TRIGGER IF NOT EXISTS skills_ai AFTER INSERT ON skills BEGIN
    INSERT INTO skills_fts(rowid, name, description, instructions)
    VALUES (new.id, new.name, new.description, new.instructions);
END;
CREATE TRIGGER IF NOT EXISTS skills_ad AFTER DELETE ON skills BEGIN
    INSERT INTO skills_fts(skills_fts, rowid, name, description, instructions)
    VALUES ('delete', old.id, old.name, old.description, old.instructions);
END;
CREATE TABLE IF NOT EXISTS pending_skills (skill INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS revisions (
    kind TEXT NOT NULL, name TEXT NOT NULL, revision INTEGER NOT NULL, like TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL, text TEXT NOT NULL, by TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '',
    created REAL NOT NULL, PRIMARY KEY (kind, name, revision)
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS distillations (
    id INTEGER PRIMARY KEY, status TEXT NOT NULL, settings TEXT NOT NULL DEFAULT '{}', corpus TEXT NOT NULL DEFAULT '',
    agents TEXT NOT NULL DEFAULT '[]', counts TEXT NOT NULL DEFAULT '{}', usd REAL NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '', report TEXT NOT NULL DEFAULT '',
    by TEXT NOT NULL DEFAULT '', created REAL NOT NULL, ended REAL
);
CREATE TABLE IF NOT EXISTS candidates (
    distillation INTEGER NOT NULL, path TEXT NOT NULL, current TEXT NOT NULL DEFAULT '', proposed TEXT NOT NULL,
    text TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', PRIMARY KEY (distillation, path)
);
CREATE TABLE IF NOT EXISTS versions (
    id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, distillation INTEGER, parent TEXT NOT NULL DEFAULT '',
    by TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '', created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS version_files (
    version INTEGER NOT NULL, path TEXT NOT NULL, text TEXT NOT NULL, PRIMARY KEY (version, path)
);
"""
# The columns added since the first libraries, which one made before them gets when it opens: table, column, type.
ADDED = tuple(
    (table, column, kind)
    for table in ("roles", "skills")
    for column, kind in (("revision", "INTEGER NOT NULL DEFAULT 1"), ("updated", "REAL"), ("retired", "REAL"),
                         ("retired_by", "TEXT NOT NULL DEFAULT ''"), ("retired_why", "TEXT NOT NULL DEFAULT ''"))
)  # fmt: skip
# Each edit of a role or a skill keeps the index of its words: the triggers of the tables' updates.
UPDATES = """
CREATE TRIGGER IF NOT EXISTS roles_au AFTER UPDATE OF description, prompt ON roles BEGIN
    INSERT INTO roles_fts(roles_fts, rowid, name, description, prompt)
    VALUES ('delete', old.id, old.name, old.description, old.prompt);
    INSERT INTO roles_fts(rowid, name, description, prompt) VALUES (new.id, new.name, new.description, new.prompt);
END;
CREATE TRIGGER IF NOT EXISTS skills_au AFTER UPDATE OF description, instructions ON skills BEGIN
    INSERT INTO skills_fts(skills_fts, rowid, name, description, instructions)
    VALUES ('delete', old.id, old.name, old.description, old.instructions);
    INSERT INTO skills_fts(rowid, name, description, instructions)
    VALUES (new.id, new.name, new.description, new.instructions);
END;
"""
EDITABLE = ("admin", "user")  # the sources whose roles and skills change by revisions; the files' change in them
DISTILL_STATES = ("exporting", "distilling", "reconciling", "review", "adopted", "rejected", "failed", "stopped")
FILE_STATES = ("pending", "accepted", "rejected")
CONFIG = "config"  # the version of the prompts of the config: none adopted, or none active
SOURCES = ("specialists", "user")  # of a specialists file, or added by a user: never one an Admin made up
SKILL_SOURCES = ("skills", "user")  # of a skills file, or added by a user: never one an Admin made up
NOTE_CHARS = 300  # of what a role or a skill a user adds is for
TEXT_CHARS = 40_000  # of the prompt of a role, or the know-how of a skill, that a user adds
# What a search asks the embedding model, Qwen3-Embedding, which embeds a question with an instruction of what to find.
QUERY = "Instruct: Given the know-how a piece of work needs, find the roles of agents who have it\nQuery: "
SKILL_QUERY = "Instruct: Given the work an agent must do, find the know-how that helps it do it\nQuery: "
HITS = 50  # roles or skills each way, by words and by meaning, before they are put together
FUSION = 60  # the constant of reciprocal rank fusion, as the knowledge base's
DESCRIPTION_CHARS = 200  # of a description made from a prompt, at most


@dataclass(frozen=True)
class Kind:
    """A kind of what the library keeps, roles or skills: its tables, the column that counts its uses, the meta keys
    of its vectors, and what a search asks the embedding model.
    """

    table: str
    fts: str
    vectors: str
    pending: str  # the table of those not embedded yet, by their `column`
    column: str
    count: str
    model_key: str
    dims_key: str


KINDS = {
    "role": Kind("roles", "roles_fts", "vec_roles", "pending", "role", "hires", "vector_model", "vector_dims"),
    "skill": Kind("skills", "skills_fts", "vec_skills", "pending_skills", "skill", "uses", "skill_vector_model",
                  "skill_vector_dims"),
}  # fmt: skip


def description_of(prompt: str, name: str, like: str) -> str:
    """Return a description of a role made from its `prompt`: its first sentence, cut short; or what it is."""
    text = " ".join(prompt.split())
    first = text.split(". ")[0].strip()
    if not first:
        return f"A {like} for {name}."
    return first if len(first) <= DESCRIPTION_CHARS else f"{first[: DESCRIPTION_CHARS - 1].rstrip()}…"


class Library:
    """The library in the database at `path`, the daemon's alone: read and written under one lock."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        path.chmod(0o600)
        with self._lock:
            self._db.executescript(SCHEMA)
            for table, column, kind in ADDED:
                known = {row[1] for row in self._db.execute(f"PRAGMA table_info({table})")}
                if column not in known:
                    self._db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
            self._db.executescript(UPDATES)
            for fts in ("roles_fts", "skills_fts"):  # the words of every role and skill, whatever kept them before
                self._db.execute(f"INSERT INTO {fts}({fts}) VALUES ('rebuild')")  # noqa: S608  our names
            # The first revision of every role and skill kept before revisions: as it is.
            self._db.execute(
                "INSERT OR IGNORE INTO revisions (kind, name, revision, like, description, text, by, note, created)"
                " SELECT 'role', name, revision, like, description, prompt, user, '', created FROM roles"
            )
            self._db.execute(
                "INSERT OR IGNORE INTO revisions (kind, name, revision, like, description, text, by, note, created)"
                " SELECT 'skill', name, revision, '', description, instructions, user, '', created FROM skills"
            )
        self.vectors = self._load_vectors()

    def _load_vectors(self) -> bool:
        """Load sqlite-vec, and return whether it loaded: without it, the library finds by words alone."""
        try:
            import sqlite_vec  # here: without it, the library works on, by words

            with self._lock:
                self._db.enable_load_extension(True)
                sqlite_vec.load(self._db)
                self._db.enable_load_extension(False)
        except (ImportError, AttributeError, sqlite3.Error):
            return False
        return True

    def close(self) -> None:
        """Close the database."""
        with self._lock:
            self._db.close()

    # Keeping roles.

    def add(
        self,
        name: str,
        like: str,
        description: str,
        prompt: str,
        models: list[str] | None = None,
        source: str = "specialists",
        forum: str = "",
        user: str = "",
    ) -> bool:
        """Keep role `name`, made like role `like` of the config with `prompt`, on `models` alone if given, from
        `source` (one of SOURCES) of subforum `forum` of `user`; and return whether it is new. A role of a name the
        library has stays as it is: a name is one role, in every subforum.
        """
        if source not in SOURCES:
            raise ValueError(f"A role comes from one of {', '.join(SOURCES)}, not {source!r}.")
        with self._lock:
            cursor = self._db.execute(
                "INSERT OR IGNORE INTO roles (name, like, description, prompt, models, source, forum, user, created)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (name, like, " ".join(description.split()) or description_of(prompt, name, like), prompt.strip(),
                 json.dumps(list(models or [])), source, forum, user, time.time()),
            )  # fmt: skip
            if cursor.rowcount:
                self._db.execute("INSERT OR IGNORE INTO pending (role) VALUES (?)", (cursor.lastrowid,))
                self._first_revision("role", name)
            return bool(cursor.rowcount)

    def get(self, name: str) -> dict[str, Any] | None:
        """Return role `name`, or None."""
        with self._lock:
            row = self._db.execute("SELECT * FROM roles WHERE name = ?", (name,)).fetchone()
        return _role(row) if row is not None else None

    def roles(self, retired: bool = False) -> list[dict[str, Any]]:
        """Return every role, the most hired first; those retired too, if `retired`."""
        where = "" if retired else "WHERE retired IS NULL "
        with self._lock:
            rows = self._db.execute(f"SELECT * FROM roles {where}ORDER BY hires DESC, name").fetchall()  # noqa: S608  our text
        return [_role(row) for row in rows]

    def forget_made_up(self) -> list[str]:
        """Remove the roles and the skills that Admins made up for their subforums, which a library kept before, with
        their revisions and their vectors: each fits its own subforum alone, which keeps it itself. Return their names.
        """
        gone: list[str] = []
        with self._lock:
            for kind, found in KINDS.items():
                rows = self._db.execute(f"SELECT id, name FROM {found.table} WHERE source = 'admin'").fetchall()  # noqa: S608  our names
                vectors = self._has_vectors(kind)
                for row in rows:
                    if vectors:
                        self._db.execute(f"DELETE FROM {found.vectors} WHERE rowid = ?", (row["id"],))  # noqa: S608
                    self._db.execute(f"DELETE FROM {found.pending} WHERE {found.column} = ?", (row["id"],))  # noqa: S608
                    self._db.execute("DELETE FROM revisions WHERE kind = ? AND name = ?", (kind, row["name"]))
                    self._db.execute(f"DELETE FROM {found.table} WHERE id = ?", (row["id"],))  # noqa: S608
                gone += [str(row["name"]) for row in rows]
        return gone

    def hired(self, name: str, count: int = 1) -> None:
        """Count `count` agents more hired as role `name`."""
        with self._lock:
            self._db.execute("UPDATE roles SET hires = hires + ? WHERE name = ?", (count, name))

    # Keeping skills.

    def add_skill(
        self,
        name: str,
        description: str,
        instructions: str,
        agents: list[str] | None = None,
        tools: list[str] | None = None,
        source: str = "skills",
        forum: str = "",
        user: str = "",
    ) -> bool:
        """Keep skill `name`, what it is for and its know-how, for the agents of `agents` in its skills file, with
        the board tools of `tools`, from `source` (one of SKILL_SOURCES) of subforum `forum` of `user`; and return
        whether it is new. A skill of a name the library has stays as it is: a name is one skill, in every subforum.
        """
        if source not in SKILL_SOURCES:
            raise ValueError(f"A skill comes from one of {', '.join(SKILL_SOURCES)}, not {source!r}.")
        with self._lock:
            cursor = self._db.execute(
                "INSERT OR IGNORE INTO skills (name, description, instructions, agents, tools, source, forum, user,"
                " created) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (name, " ".join(description.split()), instructions.strip(), json.dumps(list(agents or [])),
                 json.dumps(list(tools or [])), source, forum, user, time.time()),
            )  # fmt: skip
            if cursor.rowcount:
                self._db.execute("INSERT OR IGNORE INTO pending_skills (skill) VALUES (?)", (cursor.lastrowid,))
                self._first_revision("skill", name)
            return bool(cursor.rowcount)

    def get_skill(self, name: str) -> dict[str, Any] | None:
        """Return skill `name`, or None."""
        with self._lock:
            row = self._db.execute("SELECT * FROM skills WHERE name = ?", (name,)).fetchone()
        return _skill(row) if row is not None else None

    def skills(self, retired: bool = False) -> list[dict[str, Any]]:
        """Return every skill, the most given first; those retired too, if `retired`."""
        where = "" if retired else "WHERE retired IS NULL "
        with self._lock:
            rows = self._db.execute(f"SELECT * FROM skills {where}ORDER BY uses DESC, name").fetchall()  # noqa: S608  our text
        return [_skill(row) for row in rows]

    # Revisions, and retiring.

    def _first_revision(self, kind: str, name: str) -> None:
        """Keep the first revision of role or skill `name`, as it was kept, under the lock."""
        if kind == "role":
            query = (
                "INSERT OR IGNORE INTO revisions (kind, name, revision, like, description, text, by, note, created)"
                " SELECT 'role', name, 1, like, description, prompt, user, '', created FROM roles WHERE name = ?"
            )
        else:
            query = ("INSERT OR IGNORE INTO revisions (kind, name, revision, like, description, text, by, note, created)"
                     " SELECT 'skill', name, 1, '', description, instructions, user, '', created FROM skills"
                     " WHERE name = ?")  # fmt: skip
        self._db.execute(query, (name,))

    def revise(self, kind: str, name: str, by: str, description: str, text: str, like: str = "", note: str = "") -> int:
        """Keep a new revision of role or skill `name`, by `by`, for `note`: what it is for, and its prompt or its
        know-how, `text`; for a role, the role it is like. Return its number. Raises ValueError for a role or a skill
        of a file, or one it has not.
        """
        found = KINDS[kind]
        current = self.get(name) if kind == "role" else self.get_skill(name)
        if current is None:
            raise ValueError(f"The library has no {kind} {name}.")
        if current["source"] not in EDITABLE:
            raise ValueError(f"The {kind} {name} comes from a file: it changes there.")
        number = int(current["revision"]) + 1
        column = "prompt" if kind == "role" else "instructions"
        description = " ".join(description.split()) or str(current["description"])
        like = like or str(current.get("like") or "")
        with self._lock:
            self._db.execute(
                f"UPDATE {found.table} SET description = ?, {column} = ?, revision = ?, updated = ?"  # noqa: S608  our names
                + (", like = ?" if kind == "role" else "")
                + " WHERE name = ?",
                (description, text.strip(), number, time.time(), *((like,) if kind == "role" else ()), name),
            )
            self._db.execute(
                "INSERT INTO revisions (kind, name, revision, like, description, text, by, note, created)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (kind, name, number, like if kind == "role" else "", description, text.strip(), by, note.strip(),
                 time.time()),
            )  # fmt: skip
            self._db.execute(
                f"INSERT OR IGNORE INTO {found.pending} ({found.column}) SELECT id FROM {found.table} WHERE name = ?",  # noqa: S608
                (name,),
            )
        return number

    def history(self, kind: str, name: str) -> list[dict[str, Any]]:
        """Return the revisions of role or skill `name`, the latest first."""
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM revisions WHERE kind = ? AND name = ? ORDER BY revision DESC", (kind, name)
            ).fetchall()
        return [dict(row) for row in rows]

    def retire(self, kind: str, name: str, by: str, why: str = "") -> None:
        """Retire role or skill `name`, as `by` says, for `why`: no Admin finds it or takes it any more; or bring it
        back, with `by` empty.
        """
        found = KINDS[kind]
        current = self.get(name) if kind == "role" else self.get_skill(name)
        if current is None:
            raise ValueError(f"The library has no {kind} {name}.")
        if current["source"] not in EDITABLE:
            raise ValueError(f"The {kind} {name} comes from a file: it goes from there.")
        with self._lock:
            self._db.execute(
                f"UPDATE {found.table} SET retired = ?, retired_by = ?, retired_why = ? WHERE name = ?",  # noqa: S608  our names
                (time.time() if by else None, by, " ".join(why.split()) if by else "", name),
            )

    def used(self, name: str, count: int = 1) -> None:
        """Count `count` agents more given skill `name`."""
        with self._lock:
            self._db.execute("UPDATE skills SET uses = uses + ? WHERE name = ?", (count, name))

    # Finding.

    def search(self, query: str, vector: bytes | None = None, k: int = 8, kind: str = "role") -> list[dict[str, Any]]:
        """Return the `k` roles, or skills of `kind` skill, that best match `query`, by its words and, with
        `vector`, the vector of the query, by meaning, the two ranks fused; the most used when the query is empty.
        """
        if not query.strip():
            return (self.roles() if kind == "role" else self.skills())[: max(1, k)]
        found = KINDS[kind]
        lists: list[list[int]] = []
        with self._lock:
            match = _match(query)
            if match:
                rows = self._db.execute(
                    f"SELECT rowid FROM {found.fts} WHERE {found.fts} MATCH ? ORDER BY bm25({found.fts}) LIMIT ?",  # noqa: S608  our names
                    (match, HITS),
                ).fetchall()
                lists.append([int(row["rowid"]) for row in rows])
            if vector is not None and self._has_vectors(kind):
                rows = self._db.execute(
                    f"SELECT rowid FROM {found.vectors} WHERE embedding MATCH ? AND k = ?",  # noqa: S608  our names
                    (vector, HITS),
                ).fetchall()
                lists.append([int(row["rowid"]) for row in rows])
            scores: dict[int, float] = {}
            for ranks in lists:
                for rank, item in enumerate(ranks):
                    scores[item] = scores.get(item, 0.0) + 1 / (FUSION + rank)
            ranked = sorted(scores, key=lambda item: -scores[item])  # the retired go below, before the first k
            if not ranked:
                return []
            rows = self._db.execute(
                f"SELECT * FROM {found.table} WHERE retired IS NULL AND id IN ({','.join('?' * len(ranked))})",  # noqa: S608  marks only
                ranked,
            ).fetchall()
        decode = _role if kind == "role" else _skill
        by_id = {int(row["id"]): decode(row) for row in rows}
        return [by_id[item] for item in ranked if item in by_id][: max(1, k)]

    # The distillations of the board, their candidate prompts, and the versions the masters adopted.

    def add_distillation(self, by: str, settings: dict[str, Any]) -> int:
        """Begin a distillation that master `by` started with `settings`; return it."""
        with self._lock:
            cursor = self._db.execute(
                "INSERT INTO distillations (status, settings, by, created) VALUES ('exporting', ?, ?, ?)",
                (json.dumps(settings), by, time.time()),
            )
        return int(cursor.lastrowid or 0)

    def distillation(self, number: int) -> dict[str, Any] | None:
        """Return distillation `number`, or None."""
        with self._lock:
            row = self._db.execute("SELECT * FROM distillations WHERE id = ?", (number,)).fetchone()
        return _distillation(row) if row is not None else None

    def distillations(self, limit: int = 50) -> list[dict[str, Any]]:
        """Return the latest distillations, the latest first."""
        with self._lock:
            rows = self._db.execute("SELECT * FROM distillations ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [_distillation(row) for row in rows]

    def update_distillation(self, number: int, **fields: Any) -> None:
        """Change fields of distillation `number`."""
        allowed = {"status", "corpus", "agents", "counts", "usd", "error", "report", "ended"}
        if not fields or set(fields) - allowed:
            raise ValueError(f"Only {', '.join(sorted(allowed))} of a distillation change.")
        if "status" in fields and fields["status"] not in DISTILL_STATES:
            raise ValueError(f"A distillation is one of {', '.join(DISTILL_STATES)}, not {fields['status']}.")
        for name in ("agents", "counts"):
            if name in fields:
                fields[name] = json.dumps(fields[name])
        assignments = ", ".join(f"{name} = ?" for name in fields)
        with self._lock:
            self._db.execute(f"UPDATE distillations SET {assignments} WHERE id = ?", (*fields.values(), number))  # noqa: S608  names checked

    def stop_unfinished(self) -> int:
        """End the distillations that were under way when the daemon stopped, whose agents went with it."""
        with self._lock:
            cursor = self._db.execute(
                "UPDATE distillations SET status = 'failed', error = 'The daemon restarted while it ran.', ended = ?"
                " WHERE status IN ('exporting', 'distilling', 'reconciling')",
                (time.time(),),
            )
        return int(cursor.rowcount)

    def add_candidates(self, number: int, files: dict[str, tuple[str, str]]) -> None:
        """Keep the prompts that distillation `number` proposes, by path: the current text and the proposed one."""
        with self._lock:
            self._db.executemany(
                "INSERT OR REPLACE INTO candidates (distillation, path, current, proposed, text) VALUES (?, ?, ?, ?, ?)",
                [(number, path, current, proposed, proposed) for path, (current, proposed) in sorted(files.items())],
            )

    def candidates(self, number: int) -> list[dict[str, Any]]:
        """Return the prompts that distillation `number` proposes, by path."""
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM candidates WHERE distillation = ? ORDER BY path", (number,)
            ).fetchall()
        return [dict(row) for row in rows]

    def judge_candidate(self, number: int, path: str, status: str, text: str | None = None) -> None:
        """Accept or reject the prompt `path` that distillation `number` proposes, with `text` as edited."""
        if status not in FILE_STATES:
            raise ValueError(f"A proposed prompt is one of {', '.join(FILE_STATES)}, not {status}.")
        with self._lock:
            cursor = self._db.execute(
                "UPDATE candidates SET status = ?, text = COALESCE(?, text) WHERE distillation = ? AND path = ?",
                (status, text, number, path),
            )
        if not cursor.rowcount:
            raise ValueError(f"Distillation {number} proposes no {path}.")

    def add_version(self, files: dict[str, str], by: str, distillation: int | None = None, note: str = "") -> str:
        """Keep a version of the prompts, `files` by path, that master `by` adopted, from `distillation`; return its
        name, v1, v2 and on.
        """
        with self._lock:
            count = self._db.execute("SELECT COUNT(*) FROM versions").fetchone()[0]
            name = f"v{int(count) + 1}"
            cursor = self._db.execute(
                "INSERT INTO versions (name, distillation, parent, by, note, created) VALUES (?, ?, ?, ?, ?, ?)",
                (name, distillation, self.active(), by, note, time.time()),
            )
            self._db.executemany(
                "INSERT INTO version_files (version, path, text) VALUES (?, ?, ?)",
                [(cursor.lastrowid, path, text) for path, text in sorted(files.items())],
            )
        return name

    def versions(self) -> list[dict[str, Any]]:
        """Return the versions, the latest first, each with the paths of its files."""
        with self._lock:
            rows = self._db.execute("SELECT * FROM versions ORDER BY id DESC").fetchall()
            paths = self._db.execute("SELECT version, path FROM version_files ORDER BY path").fetchall()
        files: dict[int, list[str]] = {}
        for row in paths:
            files.setdefault(int(row["version"]), []).append(str(row["path"]))
        return [{**dict(row), "files": files.get(int(row["id"]), [])} for row in rows]

    def version_files(self, name: str) -> dict[str, str]:
        """Return the files of version `name` by path: none for the config's."""
        if name in ("", CONFIG):
            return {}
        with self._lock:
            rows = self._db.execute(
                "SELECT f.path, f.text FROM version_files f JOIN versions v ON v.id = f.version WHERE v.name = ?",
                (name,),
            ).fetchall()
            known = self._db.execute("SELECT 1 FROM versions WHERE name = ?", (name,)).fetchone()
        if known is None:
            raise ValueError(f"There is no version {name} of the prompts.")
        return {str(row["path"]): str(row["text"]) for row in rows}

    def active(self) -> str:
        """Return the version of the prompts that new subforums take when asked: config when none."""
        with self._lock:
            row = self._db.execute("SELECT value FROM meta WHERE key = 'active'").fetchone()
        return str(row[0]) if row is not None and row[0] else CONFIG

    def activate(self, name: str) -> None:
        """Make version `name` the active one; config for none."""
        self.version_files(name)  # it exists
        with self._lock:
            self._db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('active', ?)", (name,))

    # The vectors, which the daemon has the runners make.

    @staticmethod
    def text_of(item: dict[str, Any], kind: str = "role") -> str:
        """Return what is embedded of role or skill `item`: its name, what it is and what it is for."""
        if kind == "skill":
            return f"{item['name']}: {item['description']}\n\n{item['instructions']}"
        return f"{item['name']}, like {item['like']}: {item['description']}\n\n{item['prompt']}"

    def unembedded(self, limit: int, kind: str = "role") -> list[tuple[int, str]]:
        """Return up to `limit` roles, or skills of `kind` skill, without a vector yet, as (id, text to embed)."""
        if not self.vectors:
            return []
        found = KINDS[kind]
        with self._lock:
            rows = self._db.execute(
                f"SELECT r.* FROM {found.pending} p JOIN {found.table} r ON r.id = p.{found.column}"  # noqa: S608  our names
                f" ORDER BY p.{found.column} LIMIT ?",
                (limit,),
            ).fetchall()
        decode = _role if kind == "role" else _skill
        return [(int(row["id"]), self.text_of(decode(row), kind)) for row in rows]

    def store_vectors(self, rows: list[tuple[int, bytes]], model: str, kind: str = "role") -> None:
        """Keep the vectors of roles, or skills of `kind` skill, given as (id, float32 bytes), that embedding model
        `model` made: those of another model, or of another size, go first, and every one is embedded anew.
        """
        if not rows or not self.vectors:
            return
        found = KINDS[kind]
        dims = len(rows[0][1]) // 4
        with self._lock:
            meta = dict(self._db.execute("SELECT key, value FROM meta").fetchall())
            if meta.get(found.model_key) != model or meta.get(found.dims_key) != str(dims):
                self._reset_vectors(kind)
                self._db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (found.model_key, model))
                self._db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (found.dims_key, str(dims)))
            self._db.execute(
                f"CREATE VIRTUAL TABLE IF NOT EXISTS {found.vectors} USING vec0(embedding FLOAT[{dims}]"
                " distance_metric=cosine)"
            )
            for item, vector in rows:
                self._db.execute(f"DELETE FROM {found.vectors} WHERE rowid = ?", (item,))  # noqa: S608  our names
                self._db.execute(f"INSERT INTO {found.vectors} (rowid, embedding) VALUES (?, ?)", (item, vector))  # noqa: S608
                self._db.execute(f"DELETE FROM {found.pending} WHERE {found.column} = ?", (item,))  # noqa: S608

    def keep_vectors_of(self, model: str) -> None:
        """Drop the vectors of another embedding model than `model`: every role and skill is embedded anew with it."""
        if not self.vectors:
            return
        with self._lock:
            for kind, found in KINDS.items():
                row = self._db.execute("SELECT value FROM meta WHERE key = ?", (found.model_key,)).fetchone()
                if row is not None and row[0] != model:
                    self._reset_vectors(kind)

    def _reset_vectors(self, kind: str) -> None:
        found = KINDS[kind]
        self._db.execute(f"DROP TABLE IF EXISTS {found.vectors}")
        self._db.execute("DELETE FROM meta WHERE key IN (?, ?)", (found.model_key, found.dims_key))
        self._db.execute(f"INSERT OR IGNORE INTO {found.pending} ({found.column}) SELECT id FROM {found.table}")  # noqa: S608

    def _has_vectors(self, kind: str = "role") -> bool:
        """Return whether the library has a table of vectors of `kind` yet, under the lock."""
        return bool(
            self.vectors
            and self._db.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (KINDS[kind].vectors,)).fetchone()
            is not None
        )


def _distillation(row: sqlite3.Row) -> dict[str, Any]:
    """Return a distillation of the database as a dict, its settings and agents decoded."""
    found = dict(row)
    found["settings"] = json.loads(found["settings"] or "{}")
    found["agents"] = json.loads(found["agents"] or "[]")
    found["counts"] = json.loads(found["counts"] or "{}")
    return found


def _role(row: sqlite3.Row) -> dict[str, Any]:
    """Return a role of the database as a dict, its models a list."""
    found = dict(row)
    found["models"] = json.loads(found["models"] or "[]")
    return found


def _skill(row: sqlite3.Row) -> dict[str, Any]:
    """Return a skill of the database as a dict, its agents and tools lists."""
    found = dict(row)
    found["agents"] = json.loads(found["agents"] or "[]")
    found["tools"] = json.loads(found["tools"] or "[]")
    return found
