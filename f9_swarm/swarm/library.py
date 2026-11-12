"""The swarm's role library: the specialists of the swarm and of its subforums, and every role an Admin made for a
subforum, kept in a database of their own beside the board, so that the Admins of every subforum find them, by
meaning and by words, and hire them as they are. A role stays there when its subforum is deleted.
"""

import json
import sqlite3
import threading
import time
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
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""
SOURCES = ("specialists", "admin")  # a specialist of a specialists file, or a role an Admin made
# What a search asks the embedding model, Qwen3-Embedding, which embeds a question with an instruction of what to find.
QUERY = "Instruct: Given the know-how a piece of work needs, find the roles of agents who have it\nQuery: "
HITS = 50  # roles each way, by words and by meaning, before they are put together
FUSION = 60  # the constant of reciprocal rank fusion, as the knowledge base's
DESCRIPTION_CHARS = 200  # of a description made from a prompt, at most


def description_of(prompt: str, name: str, like: str) -> str:
    """Return a description of a role made from its `prompt`: its first sentence, cut short; or what it is."""
    text = " ".join(prompt.split())
    first = text.split(". ")[0].strip()
    if not first:
        return f"A {like} for {name}."
    return first if len(first) <= DESCRIPTION_CHARS else f"{first[: DESCRIPTION_CHARS - 1].rstrip()}…"


class RoleLibrary:
    """The role library in the database at `path`, the daemon's alone: read and written under one lock."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        path.chmod(0o600)
        with self._lock:
            self._db.executescript(SCHEMA)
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
        source: str = "admin",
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
            return bool(cursor.rowcount)

    def get(self, name: str) -> dict[str, Any] | None:
        """Return role `name`, or None."""
        with self._lock:
            row = self._db.execute("SELECT * FROM roles WHERE name = ?", (name,)).fetchone()
        return _role(row) if row is not None else None

    def roles(self) -> list[dict[str, Any]]:
        """Return every role, the most hired first."""
        with self._lock:
            rows = self._db.execute("SELECT * FROM roles ORDER BY hires DESC, name").fetchall()
        return [_role(row) for row in rows]

    def hired(self, name: str, count: int = 1) -> None:
        """Count `count` agents more hired as role `name`."""
        with self._lock:
            self._db.execute("UPDATE roles SET hires = hires + ? WHERE name = ?", (count, name))

    # Finding.

    def search(self, query: str, vector: bytes | None = None, k: int = 8) -> list[dict[str, Any]]:
        """Return the `k` roles that best match `query`, by its words and, with `vector`, the vector of the query, by
        meaning, the two ranks fused; the most hired when the query is empty.
        """
        if not query.strip():
            return self.roles()[: max(1, k)]
        lists: list[list[int]] = []
        with self._lock:
            match = _match(query)
            if match:
                rows = self._db.execute(
                    "SELECT rowid FROM roles_fts WHERE roles_fts MATCH ? ORDER BY bm25(roles_fts) LIMIT ?",
                    (match, HITS),
                ).fetchall()
                lists.append([int(row["rowid"]) for row in rows])
            if vector is not None and self._has_vectors():
                rows = self._db.execute(
                    "SELECT rowid FROM vec_roles WHERE embedding MATCH ? AND k = ?", (vector, HITS)
                ).fetchall()
                lists.append([int(row["rowid"]) for row in rows])
            scores: dict[int, float] = {}
            for found in lists:
                for rank, role in enumerate(found):
                    scores[role] = scores.get(role, 0.0) + 1 / (FUSION + rank)
            ranked = sorted(scores, key=lambda role: -scores[role])[: max(1, k)]
            if not ranked:
                return []
            rows = self._db.execute(
                f"SELECT * FROM roles WHERE id IN ({','.join('?' * len(ranked))})",  # noqa: S608  marks only
                ranked,
            ).fetchall()
        by_id = {int(row["id"]): _role(row) for row in rows}
        return [by_id[role] for role in ranked if role in by_id]

    # The vectors, which the daemon has the runners make.

    @staticmethod
    def text_of(role: dict[str, Any]) -> str:
        """Return what is embedded of `role`: its name, what it is and what it is for."""
        return f"{role['name']}, like {role['like']}: {role['description']}\n\n{role['prompt']}"

    def unembedded(self, limit: int) -> list[tuple[int, str]]:
        """Return up to `limit` roles without a vector yet, as (id, text to embed)."""
        if not self.vectors:
            return []
        with self._lock:
            rows = self._db.execute(
                "SELECT r.* FROM pending p JOIN roles r ON r.id = p.role ORDER BY p.role LIMIT ?", (limit,)
            ).fetchall()
        return [(int(row["id"]), self.text_of(_role(row))) for row in rows]

    def store_vectors(self, rows: list[tuple[int, bytes]], model: str) -> None:
        """Keep the vectors of roles, given as (id, float32 bytes), that embedding model `model` made: those of another
        model, or of another size, go first, and every role is embedded anew.
        """
        if not rows or not self.vectors:
            return
        dims = len(rows[0][1]) // 4
        with self._lock:
            found = dict(self._db.execute("SELECT key, value FROM meta").fetchall())
            if found.get("vector_model") != model or found.get("vector_dims") != str(dims):
                self._reset_vectors()
                self._db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('vector_model', ?)", (model,))
                self._db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('vector_dims', ?)", (str(dims),))
            self._db.execute(
                f"CREATE VIRTUAL TABLE IF NOT EXISTS vec_roles USING vec0(embedding FLOAT[{dims}] distance_metric=cosine)"
            )
            for role, vector in rows:
                self._db.execute("DELETE FROM vec_roles WHERE rowid = ?", (role,))
                self._db.execute("INSERT INTO vec_roles (rowid, embedding) VALUES (?, ?)", (role, vector))
                self._db.execute("DELETE FROM pending WHERE role = ?", (role,))

    def keep_vectors_of(self, model: str) -> None:
        """Drop the vectors of another embedding model than `model`: every role is embedded anew with it."""
        if not self.vectors:
            return
        with self._lock:
            found = self._db.execute("SELECT value FROM meta WHERE key = 'vector_model'").fetchone()
            if found is not None and found[0] != model:
                self._reset_vectors()

    def _reset_vectors(self) -> None:
        self._db.execute("DROP TABLE IF EXISTS vec_roles")
        self._db.execute("DELETE FROM meta WHERE key IN ('vector_model', 'vector_dims')")
        self._db.execute("INSERT OR IGNORE INTO pending (role) SELECT id FROM roles")

    def _has_vectors(self) -> bool:
        """Return whether the library has a table of vectors yet, under the lock."""
        return bool(
            self.vectors
            and self._db.execute("SELECT 1 FROM sqlite_master WHERE name = 'vec_roles'").fetchone() is not None
        )


def _role(row: sqlite3.Row) -> dict[str, Any]:
    """Return a role of the database as a dict, its models a list."""
    found = dict(row)
    found["models"] = json.loads(found["models"] or "[]")
    return found
