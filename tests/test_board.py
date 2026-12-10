import re
import sqlite3
import threading
import time
from typing import Any

import pytest

from f9_ai.swarm import board as board_module
from f9_ai.swarm import watched
from f9_ai.swarm.board import SAMPLE_DAYS, Board, BoardError, counted, mentioned, plural
from f9_ai.swarm.powers import ADMIN_ONLY, POWERS, Actor, Forbidden, PowersConfig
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


def test_plurals_of_roles_and_counts():
    words = ["worker", "deputy", "boss", "day", "inspector", "match"]
    assert [plural(word) for word in words] == ["workers", "deputies", "bosses", "days", "inspectors", "matches"]
    assert (counted(1, "deputy"), counted(5, "deputy"), counted(0, "item")) == ("1 deputy", "5 deputies", "0 items")


def test_actors_are_found_by_their_token(board):
    token = board.add_actor("worker-1", "member", role="worker", model="m")
    assert board.actor_by_token(token)["name"] == "worker-1"
    assert board.actor_by_token("nope") is None
    with pytest.raises(BoardError, match="already exists"):
        board.add_actor("worker-1", "member")
    expired = board.add_actor("worker-2", "member", expires=time.time() - 1)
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
    board.add_actor("worker-1", "member")
    task = board.add_task("admin", "Fix the loss")
    other = board.scope("other")
    other.add_task("admin", "Theirs")
    versions = (board.version, board.everywhere_version, other.version)
    board.update_task(task, heartbeat=time.time(), turns=3, tokens=900)
    board.record_usage("worker-1", "claude", "claude", input_tokens=10, usd=0.01, task=task)
    board.record_gpu("pc1", 2.0, True, None, 300.0)
    board.unseen("worker-1")  # what an agent has seen is never on the website
    board.expire_statuses()  # nothing to expire: no row changes
    assert (board.version, board.everywhere_version, other.version) == versions  # progress alone, just after a change
    assert board.get_task(task)["turns"] == 3 and board.spend()["usd"] == 0.01  # kept all the same
    board.update_task(task, status="working")
    assert (board.version, board.everywhere_version) == (versions[0] + 1, versions[1] + 1)  # a change, at once
    monkeypatch.setattr(board_module, "PROGRESS_SECONDS", 0.0)
    board.update_task(task, turns=4)
    assert board.version == versions[0] + 2  # progress, once its time has come
    board.unseen("worker-1")
    assert board.version == versions[0] + 2 and other.version == versions[2]


def test_a_locked_thread_takes_no_replies(board):
    root = board.post("a", "question", "Why?")
    board.update_post(root, locked=1)
    with pytest.raises(BoardError, match="locked"):
        board.post("b", "finding", "Because", reply_to=root)


def test_threads_count_replies_reviews_and_citations(board):
    root = board.post("a", "conclusion", "Clamp the probabilities")
    board.post("b", "review", "Checked the clamp", reply_to=root, review="endorse")
    board.post("c", "review", "The test is missing", reply_to=root, review="challenge")
    board.post("d", "finding", "Clamping fixed my run too", refs=[root])
    board.post("a", "finding", "Self-citation", refs=[root])  # the author's own citation does not count
    board.post("e", "finding", "Hidden", reply_to=root)
    board.update_post(6, state="hidden")
    thread = board.threads()[-1]
    assert thread["id"] == root
    assert (thread["replies"], thread["endorsements"], thread["challenges"], thread["citations"]) == (2, 1, 1, 1)
    assert "body" not in thread and "evidence" not in thread  # a list shows titles; its thread shows the rest
    assert "evidence" in board.thread(root)[0]


def test_threads_of_one_type_and_how_many_threads_have_each_type(board):
    nan = board.post("a", "finding", "Loss is NaN", body="In epoch 3.")
    board.post("b", "conclusion", "Clamp the probabilities", topics=["nan"])
    board.post("c", "finding", "Slow GPU", subforum="gpu", topics=["nan"])
    board.post("b", "review", "Checked", reply_to=nan, review="endorse")  # a reply starts no thread
    board.scope("other").post("d", "finding", "Theirs", topics=["nan"])
    assert list(board.thread_types().items()) == [("finding", 2), ("conclusion", 1)]  # the most first
    assert board.thread_types(subforum="gpu") == {"finding": 1}
    assert board.thread_types(topic="nan") == {"conclusion": 1, "finding": 1}
    assert board.thread_types(topic="nan", everywhere=True) == {"finding": 2, "conclusion": 1}
    assert [thread["title"] for thread in board.threads(kind="finding")] == ["Loss is NaN", "Slow GPU"]  # latest active
    assert [thread["title"] for thread in board.threads(kind="finding", subforum="gpu")] == ["Slow GPU"]
    assert all("body" not in thread for thread in board.threads())  # a list shows their titles


def test_threads_count_each_citing_agent_once_of_any_post_of_the_thread_and_any_subforum(board):
    mine, other = board.scope("mine"), board.scope("other")
    root = mine.post("a", "conclusion", "Clamp the probabilities")
    reply = mine.post("b", "review", "Checked", reply_to=root, review="endorse")
    mine.post("c", "finding", "Built on the review", refs=[reply])  # a reply of the thread counts for it
    mine.post("d", "finding", "Clamping fixed my run too", refs=[root, reply])  # once an agent
    theirs = other.post("e", "finding", "Ours too", refs=[f"f/mine/{root}"])  # of any subforum
    for author in ("f", "g", "f"):
        other.post(author, "finding", "Note", refs=[theirs])  # their #1 shares no count with our #1
    assert theirs == root and {thread["id"]: thread["citations"] for thread in mine.threads()}[root] == 3
    assert {thread["id"]: thread["citations"] for thread in other.threads()}[theirs] == 2
    question = mine.post("b", "question", "And the scheduler?")
    assert mine.threads()[0]["id"] == question  # the latest active first
    mine.update_post(root, pinned=1)
    assert [thread["id"] for thread in mine.threads(limit=2)] == [root, question]  # the pinned before them
    assert mine.threads(limit=1)[0]["citations"] == 3  # counted for the threads it returns
    assert {thread["forum"] for thread in mine.threads(everywhere=True)} == {"mine", "other"}
    assert [thread["id"] for thread in mine.threads(limit=1, everywhere=True)] == [question]  # a pin is its subforum's


def test_search_matches_word_prefixes_in_visible_posts(board):
    board.post("a", "finding", "Focal loss underflows", body="log(0) when p is tiny")
    board.post("a", "finding", "Unrelated", body="nothing here")
    hidden = board.post("a", "finding", "Focal again")
    board.update_post(hidden, state="hidden")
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
    task = board.add_task("admin", "Find the NaN", role="worker", priority=1)
    assert board.get_task(task)["status"] == "open"
    board.update_task(task, status="working", assignee="worker-1")
    assert board.tasks("working")[0]["assignee"] == "worker-1"
    with pytest.raises(BoardError, match="not one of"):
        board.update_task(task, status="lost")
    with pytest.raises(BoardError, match="Priority 5"):
        board.add_task("admin", "x", priority=5)
    board.message("worker-1", "worker-2", "Can you check the clamp?")
    board.message("admin", "all", "Focus on the loss.")
    assert len(board.messages("worker-2")) == 2  # its own and the one to all
    with pytest.raises(BoardError, match="needs a reason"):
        board.log("accept", "admin", "worker-1", " ")
    board.log("accept", "admin", "worker-1", "Verified by test", delta=3, post=1)
    assert board.events("worker-1")[0]["delta"] == 3
    item = board.raise_item("admin", "blocker", "worker-1 is stuck", stakes=3, post=1)
    board.raise_item("admin", "question", "low", stakes=1)
    assert [entry["id"] for entry in board.inbox("admin")] == [item, item + 1]
    board.resolve_post(1, "handled")
    assert [entry["id"] for entry in board.inbox("admin")] == [item + 1]


def test_the_task_list_a_round_reads_again_and_again_is_read_anew_after_any_write(board):
    first = board.add_task("admin", "Find the NaN", role="worker")
    assert [task["title"] for task in board.tasks()] == ["Find the NaN"]
    listed = board.tasks()
    listed[0]["title"] = "changed by a reader"
    listed.append({"id": 0})
    assert [task["title"] for task in board.tasks()] == ["Find the NaN"]  # each read is a copy of its own
    board.update_task(first, status="working", assignee="worker-1")
    assert board.tasks()[0]["assignee"] == "worker-1"  # the same read again, anew after the write
    assert board.tasks("working")[0]["assignee"] == "worker-1" and board.tasks("open") == []
    assert board.busy_times().keys() == {"worker-1"}
    board.update_task(first, calls=["read_file({})"] * 5)
    assert "calls" not in board.tasks()[0] and board.get_task(first)["calls"] == ["read_file({})"] * 5
    with board._write() as db:  # any write, as a test or a migration makes it
        db.execute("UPDATE tasks SET title = 'Find the batch' WHERE id = ? AND forum = ?", (first, board.forum))
    assert [task["title"] for task in board.tasks()] == ["Find the batch"]
    assert [actor["name"] for actor in board.actors()] == []
    board.add_actor("worker-2", "member", role="worker")
    assert [actor["name"] for actor in board.actors()] == ["worker-2"]
    other = board.scope("other")  # another subforum, on the same connection and its kept reads
    other.add_task("admin", "Elsewhere", role="worker")
    assert [task["title"] for task in other.tasks()] == ["Elsewhere"]
    assert [task["title"] for task in board.tasks()] == ["Find the batch"]


def test_the_dashboard_finds_each_input_and_result_by_its_key_not_among_every_task_and_post(board, monkeypatch):
    plans = []
    one = board._one

    def explained(query, *args):
        plans.append(" | ".join(str(row["detail"]) for row in board._all(f"EXPLAIN QUERY PLAN {query}", *args)))
        return one(query, *args)

    monkeypatch.setattr(board, "_one", explained)
    board.teamwork()
    assert "SEARCH d USING INDEX sqlite_autoindex_tasks_1 (forum=? AND id=?)" in plans[3]  # 4 s for 2200 tasks
    assert "SEARCH a EXISTS USING INDEX sqlite_autoindex_posts_1 (forum=? AND id=?)" in plans[2]


def test_a_board_made_before_a_column_gets_it_when_it_opens(tmp_path):
    path = tmp_path / "swarm.db"
    Board(path).close()
    with sqlite3.connect(path) as db:
        db.execute("ALTER TABLE tasks DROP COLUMN failures")  # as on a board made before it
    board = Board(path)
    task = board.add_task("admin", "Find the NaN")
    board.update_task(task, failures=1)
    assert board.get_task(task)["failures"] == 1
    board.close()


def test_a_board_made_before_a_column_was_taken_out_goes_without_it_when_it_opens(tmp_path):
    path = tmp_path / "swarm.db"
    Board(path).close()
    with sqlite3.connect(path) as db:
        db.execute("ALTER TABLE tasks ADD COLUMN merge TEXT NOT NULL DEFAULT ''")  # what its owner said they merged
        db.execute(
            "INSERT INTO tasks (forum, id, title, created_by, created, updated) VALUES ('', 1, 'Fix it', 'admin', 0, 0)"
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
        first.add_task("admin", title)
    first.update_task(2, status="done")
    first.record_usage("admin", "opus", "admin", input_tokens=4000, usd=0.12)
    first.record_usage("worker-1", "opus", "claude", output_tokens=10, usd=0.03)
    first.record_gpu("pc13", 1800, True, 90, 300.0)
    first.record_gpu("pc13", 1800, False, 0, 20.0)  # no swarm server on it: not counted
    assert board.forum_settings(("owner", "status")) == {
        "first": {"owner": "ann", "status": "running"},
        "second": {"owner": "bob"},  # what it has
    }
    assert first.task_counts() == {"open": 2, "done": 1} and second.task_counts() == {}
    spent = board.spent_by_forum()
    assert spent["first"] == {"usd": 0.15, "gpu_hours": 0.5}
    assert (first.spend()["usd"], first.spend()["gpu_hours"]) == (0.15, 0.5)  # as spend totals them
    assert "second" not in spent and spent["~ann"]["usd"] == 5.0  # the subforums that spent, and each user's own use


def test_ranks_have_their_powers_and_the_admin_has_all():
    powers = PowersConfig()
    assert powers.allows(Actor("worker-1", "member"), "post")
    assert not powers.allows(Actor("worker-1", "member"), "assign")
    assert powers.allows(Actor("dispatcher", "staff"), "assign")
    assert not powers.allows(Actor("dispatcher", "staff"), "hear_appeal")
    assert not powers.allows(Actor("you", "viewer"), "post")
    for power in POWERS | ADMIN_ONLY:
        assert powers.allows(Actor("admin", "admin"), power)
    with pytest.raises(Forbidden, match=r"moderator \(staff\) may not accept"):
        powers.check(Actor("moderator", "staff"), "accept")


def test_the_config_cannot_give_away_the_admins_powers():
    with pytest.raises(ValueError, match="only the Admin has"):
        PowersConfig(staff=["post", "accept"])
    with pytest.raises(ValueError, match="not a power"):
        PowersConfig(member=["fly"])


def test_mentions_are_names_after_an_at_and_never_an_email():
    text = "@worker-1, @worker-10 and @admin: which loss? Mail jan@ijs.si, or @@nobody; (@scribe-1)."
    assert mentioned(text) == {"worker-1", "worker-10", "admin", "scribe-1"}
    assert mentioned("Ask @deep_inspector-2.") == {"deep_inspector-2"} and mentioned("no tags here") == set()


OLD_TABLES = """
CREATE TABLE posts (
    id INTEGER PRIMARY KEY, forum TEXT NOT NULL DEFAULT '', author TEXT NOT NULL, type TEXT NOT NULL, title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '', thread INTEGER, parent INTEGER, refs TEXT NOT NULL DEFAULT '[]',
    disputes TEXT NOT NULL DEFAULT '[]', task INTEGER, subforum TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'visible', verdict TEXT NOT NULL DEFAULT '', review TEXT NOT NULL DEFAULT '',
    pinned INTEGER NOT NULL DEFAULT 0, locked INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL,
    summary TEXT NOT NULL DEFAULT '', summarized INTEGER NOT NULL DEFAULT 0, topics TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX posts_thread ON posts(thread);
CREATE INDEX posts_forum ON posts(forum, id);
CREATE VIRTUAL TABLE posts_fts USING fts5(title, body, topics, content='posts', content_rowid='id');
CREATE TRIGGER posts_ai AFTER INSERT ON posts BEGIN
    INSERT INTO posts_fts(rowid, title, body, topics) VALUES (new.id, new.title, new.body, new.topics);
END;
CREATE TABLE votes (
    forum TEXT NOT NULL DEFAULT '', post INTEGER NOT NULL, voter TEXT NOT NULL, value INTEGER NOT NULL, created REAL NOT NULL,
    PRIMARY KEY (post, voter)
);
CREATE TABLE tasks (
    id INTEGER PRIMARY KEY, forum TEXT NOT NULL DEFAULT '', title TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT '', priority INTEGER NOT NULL DEFAULT 2, status TEXT NOT NULL DEFAULT 'open', assignee TEXT,
    created_by TEXT NOT NULL, parent INTEGER, subforum TEXT NOT NULL DEFAULT '', run TEXT, result INTEGER,
    created REAL NOT NULL, updated REAL NOT NULL, kind TEXT NOT NULL DEFAULT 'work', post INTEGER,
    model TEXT NOT NULL DEFAULT '', started REAL, heartbeat REAL, turns INTEGER NOT NULL DEFAULT 0,
    tokens INTEGER NOT NULL DEFAULT 0, usd REAL NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
    calls TEXT NOT NULL DEFAULT '[]', warned INTEGER NOT NULL DEFAULT 0, after TEXT NOT NULL DEFAULT '[]',
    closes TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX tasks_forum ON tasks(forum, status);
"""


def test_a_board_from_before_keeps_the_numbers_of_its_posts_and_tasks_and_numbers_the_new_ones_per_subforum(tmp_path):
    path = tmp_path / "board.db"
    db = sqlite3.connect(path)
    db.executescript(OLD_TABLES)
    rows = [(1, "a", "The loss is NaN", 1, None, "[]"), (2, "b", "The loader is slow", 2, None, "[5]"),
            (5, "a", "In epoch 3?", 1, 1, "[]")]  # fmt: skip  # 3 and 4 deleted with their subforum
    for number, forum, title, thread, parent, refs in rows:
        db.execute(
            "INSERT INTO posts (id, forum, author, type, title, thread, parent, refs, created) VALUES (?, ?, 'w', 'finding', ?, ?, ?, ?, 1)",
            (number, forum, title, thread, parent, refs),
        )
    db.execute("INSERT INTO votes (forum, post, voter, value, created) VALUES ('b', 2, 'w2', 1, 1)")
    for number, forum in ((1, "a"), (2, "b"), (3, "b")):
        db.execute(
            "INSERT INTO tasks (id, forum, title, created_by, created, updated) VALUES (?, ?, 'T', 'admin', 1, 1)",
            (number, forum),
        )
    db.commit()
    db.close()
    board = Board(path, 100, 1500)
    a, b = board.scope("a"), board.scope("b")
    assert [(post["id"], post["key"]) for post in reversed(a.latest_posts())] == [(1, 1), (5, 5)]  # as they were
    assert b.get_post(2)["elsewhere"] == ["f/a/5"]  # what it cites, by its number of before
    assert [post["id"] for post in a.thread(1)] == [1, 5] and [post["id"] for post in a.search("loss")] == [1]
    assert b.votes_on(2) == {"up": 1, "down": 0} and [task["id"] for task in b.tasks()] == [2, 3]
    assert a.post("w", "finding", "A new one") == 6 and b.post("w", "finding", "A new one") == 3  # on from there
    assert board.scope("c").post("w", "finding", "The first of c") == 1 and board.scope("c").add_task("admin", "T") == 1
    assert [post["id"] for post in a.search("new")] == [6]  # its words are found, as before
    board.close()
    again = Board(path, 100, 1500)  # once moved, it stays
    assert [post["id"] for post in again.scope("a").latest_posts()] == [6, 5, 1]
    again.close()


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
