import os
import re
import sqlite3
import threading
import time
from typing import Any

import pytest

from f9_ai.swarm import board as board_module
from f9_ai.swarm import watched
from f9_ai.swarm.board import DROPPED, SAMPLE_DAYS, Board, BoardError, mentioned
from f9_ai.swarm.powers import POWERS, Actor, Forbidden
from f9_ai.swarm.watched import WatchedLock, WatchedRLock


@pytest.fixture
def board(tmp_path):
    board = Board(tmp_path / "swarm.db", title_chars=40, body_chars=200)
    yield board
    board.close()


def test_a_setting_kept_empty_has_no_row_so_a_deleted_subforum_does_not_come_back(board):
    gone = board.scope("gone")
    gone.set("status", "running")
    gone.keep("merges", "[1]")
    assert gone.get("merges") == "[1]" and "gone" in board.forums()
    board.delete_forum("gone")
    gone.keep("merges", "")  # the last write of a merge that ended after its subforum was deleted
    assert "gone" not in board.forums() and gone.get("merges") == ""


def test_a_long_hold_of_the_boards_lock_or_a_long_wait_for_it_is_logged_with_the_callers(monkeypatch, caplog):
    monkeypatch.setattr(watched, "SLOW_LOCK", 0.1)
    lock = WatchedLock("the board")
    with lock:
        pass
    assert "the lock of the board" not in caplog.text  # a quick one is not
    held = threading.Event()

    def write():  # as a long write
        with lock:
            held.set()
            time.sleep(0.5)

    holder = threading.Thread(target=write, name="holder")
    holder.start()
    held.wait(5)
    with lock:  # waits for it
        pass
    holder.join(5)
    holding = r"holder waited 0\.\d s for the lock of the board and held it 0\.[5-9] s, from:\n(.*\n)*.*in write"
    assert re.search(holding, caplog.text)
    assert re.search(
        r"waited 0\.[2-9] s for the lock of the board and held it 0\.0 s, from:\n(.*\n)*.*in test_a_long", caplog.text
    )


def test_a_reentrant_watched_lock_logs_once_the_whole_hold_from_its_first_with_to_its_last(monkeypatch, caplog):
    monkeypatch.setattr(watched, "SLOW_LOCK", 0.1)
    lock = WatchedRLock("the knowledge base")
    with lock, lock:
        pass
    assert "the lock of the knowledge base" not in caplog.text
    with lock:
        with lock:  # as a write that indexes its document again: long, but not yet the end of the hold
            time.sleep(0.15)
        time.sleep(0.06)
    assert caplog.text.count("the lock of the knowledge base") == 1
    assert re.search(r"waited 0\.0 s for the lock of the knowledge base and held it 0\.[2-9] s", caplog.text)


def test_actors_are_found_by_their_token(board):
    token = board.add_actor("worker-1", "agent", model="m")
    assert board.actor_by_token(token)["name"] == "worker-1"
    assert board.actor_by_token("nope") is None
    with pytest.raises(BoardError, match="already exists"):
        board.add_actor("worker-1", "agent")
    with pytest.raises(BoardError, match="rank is one of admin, agent, user, guest, viewer, not member"):
        board.add_actor("worker-3", "member")  # the swarms of roles' ranks are gone
    expired = board.add_actor("worker-2", "agent", expires=time.time() - 1)
    assert board.actor_by_token(expired) is None


def test_replies_join_the_thread_of_the_post_they_answer(board):
    root = board.post("worker-1", "finding", "Loss is NaN after epoch 3")
    reply = board.post("worker-2", "question", "Which loss?", reply_to=root)
    deeper = board.post("worker-1", "finding", "The focal loss", reply_to=reply, refs=[root])
    assert [post["id"] for post in board.thread(root)] == [root, reply, deeper]
    assert board.get_post(deeper)["parent"] == reply
    assert board.get_post(deeper)["refs"] == [root]
    other = board.post("worker-2", "conclusion", "Clamp the probabilities", refs=[deeper])
    assert board.get_post(other)["thread"] == other  # a citation alone does not join a thread


def test_posts_are_short_and_cite_real_posts(board):
    with pytest.raises(BoardError, match="needs a title"):
        board.post("a", "finding", "   ")
    with pytest.raises(BoardError, match="the limit is 40"):
        board.post("a", "finding", "x" * 41)
    with pytest.raises(BoardError, match="the limit is 200: say less, or cite posts"):
        board.post("a", "finding", "t", body="x" * 201)
    with pytest.raises(BoardError, match="Post #99 does not exist"):
        board.post("a", "finding", "t", refs=[99])
    assert board.post("a", "finding", "  spaces   collapse ") == 1
    assert board.get_post(1)["title"] == "spaces collapse"


def test_the_admin_may_post_more(tmp_path):
    board = Board(tmp_path / "swarm.db", title_chars=40, body_chars=200, admin_body_chars=500)
    assert board.post("admin", "guidance", "Read this", body="x" * 500)
    with pytest.raises(BoardError, match="the limit is 500"):
        board.post("admin", "guidance", "Too long", body="x" * 501)
    with pytest.raises(BoardError, match="the limit is 200"):
        board.post("worker-1", "finding", "t", body="x" * 201)  # the agents keep theirs


def test_the_website_hears_of_a_change_at_once_and_of_progress_alone_at_most_every_progress_seconds(board, monkeypatch):
    board.add_actor("worker-1", "agent")
    task = board.add_task("Fix the loss", "", "worker-1")
    other = board.scope("other")
    other.add_task("Theirs", "", "worker-1")
    versions = (board.version, board.everywhere_version, other.version)
    board.update_task(task, heartbeat=time.time(), turns=3, tokens=900)
    board.record_usage("worker-1", "claude", "claude", input_tokens=10, usd=0.01, task=task)
    board.record_gpu("pc1", 2.0, True, None, 300.0)
    board.unseen("worker-1")  # what an agent has seen is never on the website
    assert (board.version, board.everywhere_version, other.version) == versions  # progress alone, just after a change
    assert board.get_task(task)["turns"] == 3 and board.spend()["usd"] == 0.01  # kept all the same
    board.update_task(task, status="working")
    assert (board.version, board.everywhere_version) == (versions[0] + 1, versions[1] + 1)  # a change, at once
    monkeypatch.setattr(board_module, "PROGRESS_SECONDS", 0.0)
    board.update_task(task, turns=4)
    assert board.version == versions[0] + 2  # progress, once its time has come
    board.unseen("worker-1")
    assert board.version == versions[0] + 2 and other.version == versions[2]


def test_threads_count_replies_and_citations(board):
    root = board.post("a", "conclusion", "Clamp the probabilities")
    board.post("b", "finding", "Checked the clamp", reply_to=root)
    board.post("c", "question", "Is a test missing?", reply_to=root)
    board.post("d", "finding", "Clamping fixed my run too", refs=[root])
    board.post("a", "finding", "Self-citation", refs=[root])  # the author's own citation does not count
    thread = board.threads()[-1]
    assert thread["id"] == root
    assert (thread["replies"], thread["citations"]) == (2, 1)
    assert "body" not in thread and "evidence" not in thread  # a list shows titles; its thread shows the rest
    assert "evidence" in board.thread(root)[0]


def test_threads_of_one_type_and_how_many_threads_have_each_type(board):
    nan = board.post("a", "finding", "Loss is NaN", body="In epoch 3.")
    board.post("b", "conclusion", "Clamp the probabilities", topics=["nan"])
    board.post("c", "finding", "Slow GPU", topics=["gpu"])
    board.post("b", "finding", "Checked", reply_to=nan)  # a reply starts no thread
    board.scope("other").post("d", "finding", "Theirs", topics=["nan"])
    assert list(board.thread_types().items()) == [("finding", 2), ("conclusion", 1)]  # the most first
    assert board.thread_types(topic="nan") == {"conclusion": 1}
    assert board.thread_types(topic="nan", everywhere=True) == {"finding": 1, "conclusion": 1}
    assert [thread["title"] for thread in board.threads(kind="finding")] == ["Loss is NaN", "Slow GPU"]  # latest active
    assert all("body" not in thread for thread in board.threads())  # a list shows their titles


def test_threads_count_each_citing_agent_once_of_any_post_of_the_thread(board):
    mine, other = board.scope("mine"), board.scope("other")
    root = mine.post("a", "conclusion", "Clamp the probabilities")
    reply = mine.post("b", "finding", "Checked", reply_to=root)
    mine.post("c", "finding", "Built on the check", refs=[reply])  # a reply of the thread counts for it
    mine.post("d", "finding", "Clamping fixed my run too", refs=[root, reply])  # once an agent
    with pytest.raises(BoardError, match="no post: name one as #12, of your subforum"):
        other.post("e", "finding", "Ours too", refs=[f"f/mine/{root}"])  # a swarm cites its own board alone
    theirs = other.post("e", "finding", "Ours too")
    for author in ("f", "g", "f"):
        other.post(author, "finding", "Note", refs=[theirs])  # their #1 shares no count with our #1
    assert theirs == root and {thread["id"]: thread["citations"] for thread in mine.threads()}[root] == 2
    assert {thread["id"]: thread["citations"] for thread in other.threads()}[theirs] == 2
    question = mine.post("b", "question", "And the scheduler?")
    assert mine.threads()[0]["id"] == question  # the latest active first
    assert {thread["forum"] for thread in mine.threads(everywhere=True)} == {"mine", "other"}
    assert [thread["id"] for thread in mine.threads(limit=1, everywhere=True)] == [question]


def test_search_matches_word_prefixes(board):
    board.post("a", "finding", "Focal loss underflows", body="log(0) when p is tiny")
    board.post("a", "finding", "Unrelated", body="nothing here")
    assert [post["id"] for post in board.search("focal")] == [1]
    assert [post["id"] for post in board.search("underflow")] == [1]
    assert board.search("tiny") and not board.search("absent")
    assert board.search("  ") == []
    assert board.search('quote" OR *') == []  # punctuation cannot break the query


def test_a_search_matches_its_words_once_and_finds_each_post_by_its_key(board, monkeypatch):
    board.post("a", "finding", "Focal loss underflows")
    plans = []
    rows = board._all

    def explained(query, *args):
        if "posts_fts" in query:
            plans.append([str(row["detail"]) for row in rows(f"EXPLAIN QUERY PLAN {query}", *args)])
        return rows(query, *args)

    monkeypatch.setattr(board, "_all", explained)
    assert [post["id"] for post in board.search("focal")] == [1]
    # Not the words matched again for each post of the subforum: 4 s for a search of 3000 posts.
    assert plans[0][0].startswith("SCAN f VIRTUAL TABLE") and "SEARCH p USING INTEGER PRIMARY KEY" in plans[0][1]


def test_tasks_messages_events_and_inbox(board):
    task = board.add_task("Find the NaN", "It shows in epoch 3.", "worker-1")
    assert (board.get_task(task)["status"], board.get_task(task)["assignee"]) == ("assigned", "worker-1")
    with pytest.raises(BoardError, match="needs a title"):
        board.add_task("  ", "", "worker-1")
    board.update_task(task, status="working")
    assert board.tasks("working")[0]["assignee"] == "worker-1"
    with pytest.raises(BoardError, match="not one of"):
        board.update_task(task, status="lost")
    with pytest.raises(BoardError, match="Only attempts"):
        board.update_task(task, assignee="worker-2")  # a task is its agent's for good
    board.message("worker-1", "worker-2", "Can you check the clamp?")
    board.message("admin", "all", "Focus on the loss.")
    assert len(board.messages("worker-2")) == 2  # its own and the one to all
    with pytest.raises(BoardError, match="needs a reason"):
        board.log("accept", "admin", "worker-1", " ")
    board.log("accept", "admin", "worker-1", "Verified by test", post=1)
    assert board.events("worker-1")[0]["post"] == 1
    item = board.raise_item("blocker", "worker-1 is stuck", post=1)
    board.raise_item("question", "Which loss?", agent="worker-1")
    assert [entry["id"] for entry in board.inbox()] == [item, item + 1]
    board.resolve_post(1, "handled")
    assert [entry["id"] for entry in board.inbox()] == [item + 1]
    assert [entry["id"] for entry in board.inbox(resolved=True)] == [item]


def test_the_task_list_the_hub_reads_again_and_again_is_read_anew_after_any_write(board):
    first = board.add_task("Find the NaN", "", "worker-1")
    assert [task["title"] for task in board.tasks()] == ["Find the NaN"]
    listed = board.tasks()
    listed[0]["title"] = "changed by a reader"
    listed.append({"id": 0})
    assert [task["title"] for task in board.tasks()] == ["Find the NaN"]  # each read is a copy of its own
    board.update_task(first, status="working")
    assert board.tasks()[0]["status"] == "working"  # the same read again, anew after the write
    assert board.tasks("working")[0]["assignee"] == "worker-1" and board.tasks("assigned") == []
    board.update_task(first, calls=["read_file({})"] * 5)
    assert "calls" not in board.tasks()[0] and board.get_task(first)["calls"] == ["read_file({})"] * 5
    with board._write() as db:  # any write, as a test or a migration makes it
        db.execute("UPDATE tasks SET title = 'Find the batch' WHERE id = ? AND forum = ?", (first, board.forum))
    assert [task["title"] for task in board.tasks()] == ["Find the batch"]
    assert [actor["name"] for actor in board.actors()] == []
    board.add_actor("worker-2", "agent")
    assert [actor["name"] for actor in board.actors()] == ["worker-2"]
    other = board.scope("other")  # another subforum, on the same connection and its kept reads
    other.add_task("Elsewhere", "", "worker-3")
    assert [task["title"] for task in other.tasks()] == ["Elsewhere"]
    assert [task["title"] for task in board.tasks()] == ["Find the batch"]


def test_a_board_made_before_a_column_gets_it_when_it_opens(tmp_path):
    path = tmp_path / "swarm.db"
    Board(path).close()
    with sqlite3.connect(path) as db:
        db.execute("ALTER TABLE tasks DROP COLUMN failures")  # as on a board made before it
    board = Board(path)
    task = board.add_task("Find the NaN", "", "worker-1")
    board.update_task(task, failures=1)
    assert board.get_task(task)["failures"] == 1
    board.close()


def test_a_board_made_before_a_column_was_taken_out_goes_without_it_when_it_opens(tmp_path):
    path = tmp_path / "swarm.db"
    Board(path).close()
    with sqlite3.connect(path) as db:
        db.execute("ALTER TABLE tasks ADD COLUMN merge TEXT NOT NULL DEFAULT ''")  # what its owner said they merged
        db.execute(
            "INSERT INTO tasks (forum, id, title, assignee, created, updated) VALUES ('', 1, 'Fix it', 'worker-1', 0, 0)"
        )
    board = Board(path)
    assert "merge" not in board.get_task(1)  # its tasks keep the rest
    with pytest.raises(BoardError):
        board.update_task(1, merge="merged")
    board.close()


def test_a_board_made_before_the_audits_were_taken_out_goes_without_them_when_it_opens(tmp_path):
    path = tmp_path / "swarm.db"
    Board(path).close()
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE audits (id INTEGER PRIMARY KEY, forum TEXT, post INTEGER)")  # as before
        db.execute("INSERT INTO audits (forum, post) VALUES ('f', 1)")
        db.execute("INSERT INTO meta (forum, key, value) VALUES ('*', 'audit_run', '{\"id\": 1}')")
        db.execute("INSERT INTO meta (forum, key, value) VALUES ('*', 'audits', '{}')")
    board = Board(path)
    assert board.swarm_setting("audit_run") == board.swarm_setting("audits") == ""
    board.close()
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT 1 FROM sqlite_master WHERE name = 'audits'").fetchone() is None


def test_a_board_of_the_swarms_of_roles_goes_without_their_columns_tables_and_ranks_when_it_opens(tmp_path):
    path = tmp_path / "swarm.db"
    Board(path).close()
    with sqlite3.connect(path) as db:  # as a board of before: every column of theirs, their votes and a lead
        for table, column in DROPPED:
            if column not in {row[1] for row in db.execute(f"PRAGMA table_info({table})")}:
                db.execute(f'ALTER TABLE {table} ADD COLUMN "{column}" TEXT')
        db.execute("CREATE TABLE votes (forum TEXT, post INTEGER, voter TEXT, value INTEGER, created REAL)")
        db.execute("INSERT INTO actors (forum, name, rank, token, created) VALUES ('f', 'lead-1', 'lead', 't', 0)")
        for number, status in enumerate(("open", "review", "proposed", "done", "failed"), 1):
            db.execute(
                "INSERT INTO tasks (forum, id, title, status, created, updated) VALUES ('f', ?, 'T', ?, 0, 0)",
                (number, status),
            )
    board = Board(path)
    old = board.scope("f")
    assert old.actor("lead-1")["rank"] == "agent"  # an agent like any other
    assert [task["status"] for task in old.tasks()] == ["cancelled", "cancelled", "cancelled", "done", "failed"]
    board.close()
    with sqlite3.connect(path) as db:
        for table, column in DROPPED:
            assert column not in {row[1] for row in db.execute(f"PRAGMA table_info({table})")}, (table, column)
        assert db.execute("SELECT 1 FROM sqlite_master WHERE name = 'votes'").fetchone() is None


def test_every_write_bumps_the_version(board):
    before = board.version
    board.post("a", "finding", "x")
    board.set("goal", "Find the NaN")
    assert board.version == before + 2
    assert board.get("goal") == "Find the NaN"


def test_spend_adds_up_dollars_tokens_and_gpu_hours(board):
    board.record_usage("admin", "opus", "admin", input_tokens=4000, cached_tokens=20000, output_tokens=2000, usd=0.12)
    board.record_usage("worker-1", "qwen-27b", "local", input_tokens=9000, output_tokens=800)
    board.record_gpu("pc13", 1800, True, 90, 300.0)
    board.record_gpu("pc13", 1800, False, 0, 20.0)
    spend = board.spend()
    assert spend["usd"] == 0.12
    assert spend["gpu_hours"] == 0.5
    assert spend["kwh"] == 0.15
    assert {row["tier"] for row in spend["by_tier"]} == {"admin", "local"}


def test_the_subforums_settings_task_counts_and_spend_are_read_for_all_at_once(board):
    first, second = board.scope("first"), board.scope("second")
    first.set("owner", "ann")
    first.set("status", "running")
    second.set("owner", "bob")
    board.scope("~ann").record_usage("ann", "opus", "claude", usd=5.0)  # outside the boards: no subforum
    board.set_swarm_setting("owner", "nobody")  # of the whole board: no subforum either
    for title in ("a", "b", "c"):
        first.add_task(title, "", "worker-1")
    first.update_task(2, status="done")
    first.record_usage("admin", "opus", "admin", input_tokens=4000, usd=0.12)
    first.record_usage("worker-1", "opus", "claude", output_tokens=10, usd=0.03)
    first.record_gpu("pc13", 1800, True, 90, 300.0)
    first.record_gpu("pc13", 1800, False, 0, 20.0)  # no swarm server on it: not counted
    assert board.forum_settings(("owner", "status")) == {
        "first": {"owner": "ann", "status": "running"},
        "second": {"owner": "bob"},  # what it has
    }
    assert first.task_counts() == {"assigned": 2, "done": 1} and second.task_counts() == {}
    spent = board.spent_by_forum()
    assert spent["first"] == {"usd": 0.15, "gpu_hours": 0.5}
    assert (first.spend()["usd"], first.spend()["gpu_hours"]) == (0.15, 0.5)  # as spend totals them
    assert "second" not in spent and spent["~ann"]["usd"] == 5.0  # the subforums that spent, and each user's own use


def test_each_rank_has_its_powers_and_the_admin_has_all():
    agent, owner = Actor("worker-1", "agent"), Actor("ann", "user")
    assert agent.may("report") and agent.may("message") and not agent.may("goal")
    assert owner.may("caps") and owner.may("stop") and not owner.may("report")
    assert Actor("bob", "guest").may("message") and not Actor("bob", "guest").may("post")
    assert not Actor("you", "viewer").may("post")
    for power in set().union(*POWERS.values()):
        assert Actor("admin", "admin").may(power)
    with pytest.raises(Forbidden, match=r"worker-1 \(agent\) may not stop"):
        agent.check("stop")


def test_mentions_are_names_after_an_at_and_never_an_email():
    text = "@worker-1, @worker-10 and @admin: which loss? Mail jan@ijs.si, or @@nobody; (@scribe-1)."
    assert mentioned(text) == {"worker-1", "worker-10", "admin", "scribe-1"}
    assert mentioned("Ask @deep_inspector-2.") == {"deep_inspector-2"} and mentioned("no tags here") == set()


def test_the_board_keeps_the_samples_of_the_pcs_and_the_models_for_90_days(tmp_path):
    board = Board(tmp_path / "board.db")
    old = time.time() - (SAMPLE_DAYS + 1) * 86400
    board._db.execute("INSERT INTO pcs (time, host) VALUES (?, 'pc01')", (old,))
    board._db.execute("INSERT INTO load (time, model, running, capacity, waiting) VALUES (?, 'm', 0, 0, 0)", (old,))
    board.record_samples(
        [{"host": "pc02", "utilization": 5.0}], [{"model": "m", "running": 1, "capacity": 2, "waiting": 0}]
    )
    assert board._all("SELECT host, utilization FROM pcs") == [{"host": "pc02", "utilization": 5.0}]  # the old one went
    assert board._all("SELECT model, running FROM load") == [{"model": "m", "running": 1}]


class LockedOnce:
    """A connection whose next COMMIT fails, as when a reader held the database too long."""

    def __init__(self, db: sqlite3.Connection) -> None:
        self.db = db
        self.failed = False

    def execute(self, sql: str, *args: Any) -> sqlite3.Cursor:
        if sql == "COMMIT" and not self.failed:
            self.failed = True
            raise sqlite3.OperationalError("database is locked")
        return self.db.execute(sql, *args)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.db, name)


def test_a_write_whose_commit_fails_leaves_no_transaction_open(board, monkeypatch):
    real = board._db
    monkeypatch.setattr(board, "_db", LockedOnce(real))
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        board.post("a", "finding", "Lost")
    assert not real.in_transaction  # else every write after it would fail, of every subforum
    board.post("a", "finding", "Kept")
    assert [thread["title"] for thread in board.threads()] == ["Kept"]


def test_the_daemons_board_writes_while_another_reads_it(tmp_path):
    board = Board(tmp_path / "board.db", wal=True)
    try:
        board.post("a", "finding", "First")
        board._db.execute("PRAGMA busy_timeout = 300")
        reader = sqlite3.connect(tmp_path / "board.db")
        reader.execute("BEGIN")
        assert reader.execute("SELECT COUNT(*) FROM posts").fetchone() == (1,)  # a backup that reads, holding it
        board.post("b", "finding", "Second")  # the board writes on, not waiting for it
        assert reader.execute("SELECT COUNT(*) FROM posts").fetchone() == (1,)  # which reads what it began with
        reader.close()
    finally:
        board.close()


def test_a_copy_of_the_board_is_private_from_its_first_byte_and_read_while_the_board_writes(tmp_path, monkeypatch):
    board = Board(tmp_path / "board.db", wal=True)
    board.user_token("bob")
    modes: list[int] = []
    connect = sqlite3.connect

    def watched_connect(path: Any, *args: Any, **kwargs: Any) -> sqlite3.Connection:
        if str(path).endswith("copy.db"):
            modes.append(os.stat(path).st_mode & 0o777)  # it holds every token as soon as sqlite writes
        return connect(path, *args, **kwargs)

    monkeypatch.setattr(board_module.sqlite3, "connect", watched_connect)
    old = os.umask(0o022)
    try:
        done = threading.Event()

        def back_up() -> None:
            board.backup(tmp_path / "copy.db")
            done.set()

        with board._lock:  # a write under way
            threading.Thread(target=back_up, daemon=True).start()
            assert done.wait(10)
    finally:
        os.umask(old)
    assert modes == [0o600] and (tmp_path / "copy.db").stat().st_mode & 0o777 == 0o600
    copy = connect(tmp_path / "copy.db")
    assert copy.execute("SELECT name FROM users").fetchall() == [("bob",)]
    copy.close()


def test_what_comes_while_an_agent_reads_its_news_reaches_it_the_next_time(tmp_path, monkeypatch):
    board = Board(tmp_path / "board.db")
    for name in ("a", "b"):
        board.add_actor(name, "agent", model="m")
    board.post("b", "finding", "One", "")
    real = board._posts

    def then_more(*query):
        """Return the posts read, and have more come right after."""
        found = real(*query)
        monkeypatch.setattr(board, "_posts", real)
        board.post("b", "finding", "Two", "")
        board.message("b", "a", "Did you see it?")
        return found

    monkeypatch.setattr(board, "_posts", then_more)
    messages, posts = board.unseen("a")
    assert ([post["title"] for post in posts], messages) == (["One"], [])
    messages, posts = board.unseen("a")
    assert ([post["title"] for post in posts], [message["body"] for message in messages]) == (
        ["Two"],
        ["Did you see it?"],
    )
    assert board.unseen("a") == ([], [])
