import time

import pytest

from f9_swarm.swarm.board import Board, BoardError, mentioned
from f9_swarm.swarm.lease import Lease, LeaseTaken
from f9_swarm.swarm.powers import ADMIN_ONLY, POWERS, Actor, Forbidden, PowersConfig


@pytest.fixture
def board(tmp_path):
    board = Board(tmp_path / "swarm.db", title_chars=40, body_chars=200)
    yield board
    board.close()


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
    with pytest.raises(BoardError, match="Post 99 does not exist"):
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


def test_one_swarm_holds_the_lease_until_it_goes_stale(tmp_path):
    lease = Lease(tmp_path / "state" / "swarm.lease", stale_after=60)
    assert lease.holder() is None
    lease.acquire("swarm-a")
    assert lease.holder()["swarm"] == "swarm-a"
    assert lease.held_by_other() is None  # held, but by you
    with pytest.raises(LeaseTaken, match="Only one swarm runs at a time"):
        lease.acquire("swarm-b")
    lease.renew("swarm-a")
    lease.release("swarm-b")  # not the holder, nothing happens
    assert lease.holder() is not None
    lease.release("swarm-a")
    assert lease.holder() is None


def test_a_stale_lease_is_free_and_another_users_lease_is_not(tmp_path):
    path = tmp_path / "swarm.lease"
    path.write_text('{"user": "anja", "host": "f9pc11", "pid": 1, "swarm": "theirs", "started": 0, "renewed": 0}')
    lease = Lease(path, stale_after=60)
    assert lease.holder() is None  # renewed long ago
    lease.acquire("mine")
    path.write_text(path.read_text().replace('"user": "' + lease.holder()["user"], '"user": "anja'))
    assert lease.held_by_other()["user"] == "anja"


def test_mentions_are_names_after_an_at_and_never_an_email():
    text = "@worker-1, @worker-10 and @admin: which loss? Mail jan@ijs.si, or @@nobody; (@scribe-1)."
    assert mentioned(text) == {"worker-1", "worker-10", "admin", "scribe-1"}
    assert mentioned("Ask @deep_inspector-2.") == {"deep_inspector-2"} and mentioned("no tags here") == set()
