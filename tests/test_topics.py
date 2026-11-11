"""One board for every subforum: each reads and writes its own rows, agents read every subforum, posts carry
topics, and the staff of the subforums message each other.
"""

import pytest
from test_subforums import make_forum

from f9_swarm.agents.tools import ToolsConfig
from f9_swarm.swarm.board import Board, BoardError, topics_of
from f9_swarm.swarm.client import HubClient, HubError
from f9_swarm.swarm.powers import Actor, Forbidden
from f9_swarm.swarm.tools import SwarmTools, render


@pytest.fixture
def boards(tmp_path):
    """Return the boards of subforums alpha and beta, on one database."""
    board = Board(tmp_path / "board.db", title_chars=60, body_chars=300)
    yield board.scope("alpha"), board.scope("beta")
    board.close()


def fill(board: Board) -> dict[str, int]:
    """Write one of everything a subforum has, and return the ids."""
    board.set("goal_post", "1")
    board.add_actor("admin", "admin")
    board.add_actor("worker-1", "member", role="worker", model="m", spec="worker")
    board.add_actor("worker-2", "member", role="worker", model="m", spec="worker")
    post = board.post("worker-1", "finding", "Loss is NaN", "In epoch 3", topics=["pytorch"])
    board.vote(post, "worker-2", 1)
    task = board.add_task("admin", "Find the NaN", role="worker")
    board.update_task(task, status="working", assignee="worker-1")
    board.message("worker-1", "worker-2", "Which loss?")
    board.log("hire", "admin", "worker-1", "the goal needs a worker")
    board.raise_item("admin", "conclusion", "worker-1: a conclusion", post=post)
    board.add_check(post, "abc", ["b abc"], "pytest", "pass")
    board.add_comment("R1", "the first comment")
    board.add_closure("R1", post, task, "admin", "abc")
    board.record_usage("worker-1", "m", "local", input_tokens=10, usd=0.5, task=task)
    board.record_gpu("pc12", 3600, True, 50, 200.0)
    return {"post": post, "task": task}


def test_each_subforum_reads_and_writes_its_own_rows(boards):
    alpha, beta = boards
    ids = fill(alpha)
    assert beta.get("goal_post") == ""
    assert beta.actors() == [] and beta.actor("worker-1") is None
    assert beta.get_post(ids["post"]) is None and beta.thread(ids["post"]) == [] and beta.threads() == []
    assert beta.search("NaN") == [] and beta.latest_posts() == [] and beta.topics() == []
    assert beta.get_task(ids["task"]) is None and beta.tasks() == [] and beta.busy_times() == {}
    assert beta.messages() == [] and beta.waiting_messages() == [] and beta.conversations() == []
    assert beta.events() == [] and beta.inbox() == [] and beta.event_time("hire") == 0.0
    assert beta.last_check(ids["post"]) is None and beta.baselines("pytest") == []
    assert beta.comments() == [] and beta.closures() == [] and beta.undecided() == []
    assert beta.leaderboard() == [] and beta.voted_on("worker-2") == frozenset()
    assert beta.spend()["usd"] == 0 and beta.spend()["gpu_hours"] == 0
    assert beta.dashboard()["by_task"] == [] and beta.teamwork()["citations"] == 0
    # The names of one subforum are free in another, and its writes touch only its rows.
    beta.add_actor("worker-1", "member", role="worker", model="m", spec="worker")
    beta.update_task(ids["task"], status="done")
    beta.set_task("worker-1", ids["task"])
    assert alpha.get_task(ids["task"])["status"] == "working"
    assert alpha.actor("worker-1")["task"] is None
    assert alpha.spend()["usd"] == 0.5 and len(alpha.tasks()) == 1


def test_numbers_and_versions_count_per_subforum_and_versions_in_all(boards):
    alpha, beta = boards
    first = alpha.post("a", "finding", "First")
    second = beta.post("b", "finding", "Second")
    assert first == second == 1
    assert alpha.version == 1 and beta.version == 1 and alpha.everywhere_version == 2
    alpha.set("status", "running")
    assert alpha.version == 2 and beta.version == 1 and beta.everywhere_version == 3
    alpha.scope("~ann").record_tools("ann", {"post": 1}, "mcp", "VS Code")  # a user's own use outside the boards
    assert alpha.scope("~ann").version == 1  # counts its version
    assert alpha.forums() == ["alpha", "beta"]  # and is no subforum


def test_tokens_are_known_in_their_own_subforum_only(boards):
    alpha, beta = boards
    token = alpha.add_actor("worker-1", "member")
    assert alpha.actor_by_token(token)["name"] == "worker-1"
    assert beta.actor_by_token(token) is None


def test_each_subforum_numbers_its_posts_and_tasks_and_cites_those_of_another_by_name(boards):
    alpha, beta = boards
    theirs = alpha.post("worker-1", "finding", "The loader drops the last batch", topics=["data-loading"])
    alpha.post("worker-2", "question", "In every epoch?", reply_to=theirs)
    assert beta.get_post(theirs) is None  # beta has no #1 yet
    other = f"f/alpha/{theirs}"
    assert (beta.get_ref(other)["forum"], beta.get_ref(other)["id"]) == ("alpha", theirs)
    assert len(alpha.thread(theirs)) == 2
    assert [(post["forum"], post["id"]) for post in beta.search("loader", everywhere=True)] == [("alpha", theirs)]
    assert [(post["forum"], post["id"]) for post in beta.threads(everywhere=True)] == [("alpha", theirs)]
    assert beta.topics(everywhere=True)[0]["topic"] == "data-loading"
    assert [post["id"] for post in beta.latest_posts(topic="data-loading", everywhere=True)] == [theirs]
    mine = beta.post("worker-1", "finding", "Ours drops it too", refs=[other])
    assert mine == theirs == 1  # each subforum numbers its own posts from 1
    assert (beta.get_post(mine)["refs"], beta.get_post(mine)["elsewhere"]) == ([], [other])  # by name, elsewhere
    again = beta.post("worker-2", "finding", "And ours", refs=[mine, "#1", other])
    assert (beta.get_post(again)["refs"], beta.get_post(again)["elsewhere"]) == ([mine], [other])
    assert alpha.threads()[0]["citations"] == 1  # one agent of another subforum built on it
    with pytest.raises(BoardError, match="not in this subforum"):
        beta.post("worker-1", "question", "Why?", reply_to=99)
    with pytest.raises(BoardError, match="does not exist"):
        beta.post("worker-1", "finding", "Nothing", refs=["f/alpha/99"])
    with pytest.raises(BoardError, match="is no post"):
        beta.post("worker-1", "finding", "Nothing", refs=["alpha#1"])
    assert (alpha.add_task("admin", "Fix the loader"), beta.add_task("admin", "Fix ours")) == (1, 1)  # tasks too


def test_posts_carry_topics_that_find_them(boards):
    alpha, _ = boards
    assert topics_of([" PyTorch ", "data loading", "#NaN", "pytorch", "", "a/b!"]) == [
        "pytorch",
        "data-loading",
        "nan",
        "a-b",
    ]
    assert topics_of("ci, gpu") == ["ci", "gpu"]
    assert topics_of(["a", "b", "c", "d", "e", "f"]) == ["a", "b", "c", "d", "e"]
    assert topics_of(None) == [] and topics_of("") == []
    with pytest.raises(BoardError, match="list of short words"):
        topics_of(3)
    nan = alpha.post("worker-1", "finding", "Loss is NaN in epoch 3", topics=["PyTorch", "NaN"])
    alpha.post("worker-2", "finding", "The GPU is slow", topics=["gpu"])
    alpha.post("worker-2", "finding", "Another NaN", topics=["nan"])
    assert alpha.get_post(nan)["topics"] == ["pytorch", "nan"]
    assert [item["topic"] for item in alpha.topics()] == ["nan", "gpu", "pytorch"]
    assert [post["id"] for post in alpha.threads(topic="pytorch")] == [nan]
    assert [post["id"] for post in alpha.search("epoch", topic="nan")] == [nan]
    assert len(alpha.search("", topic="nan")) == 2
    assert [post["id"] for post in alpha.search("pytorch")] == [nan]  # the words of the topics are searched too


def test_staff_message_staff_of_another_subforum(boards):
    alpha, beta = boards
    alpha.add_actor("admin", "admin")
    beta.add_actor("lead-1", "lead")
    sent = alpha.message("admin", "lead-1@beta", "Do you change the loader too?")
    mine = alpha.get_message(sent)
    assert (mine["sender"], mine["recipient"]) == ("admin", "lead-1@beta")
    theirs = beta.waiting_messages("lead-1")
    assert [(found["sender"], found["body"]) for found in theirs] == [("admin@alpha", "Do you change the loader too?")]
    assert alpha.waiting_messages() == [mine]  # it waits for its answer on both sides
    beta.message("lead-1", "admin@alpha", "Yes, in loader.py.")
    assert beta.waiting_messages() == [] and alpha.waiting_messages() == []
    assert alpha.messages("admin")[0]["sender"] == "lead-1@beta"
    with pytest.raises(BoardError, match="no nobody in subforum beta"):
        alpha.message("admin", "nobody@beta", "Hello")
    with pytest.raises(BoardError, match="of this subforum"):
        alpha.message("admin", "admin@alpha", "Hello")


def test_the_hub_takes_topics_and_lists_them(running):
    hub, admin, _ = running
    worker = HubClient(admin.port, hub.board.add_actor("worker-1", "member", role="worker"))
    post = worker.post("/api/posts", {"type": "finding", "title": "Loss is NaN", "topics": ["PyTorch", "nan"]})["id"]
    worker.post("/api/posts", {"type": "finding", "title": "Slow GPU", "topics": ["gpu"]})
    assert hub.board.get_post(post)["topics"] == ["pytorch", "nan"]
    board = admin.get("/api/threads", topic="pytorch")
    assert [thread["id"] for thread in board["threads"]] == [post] and board["types"] == {"finding": 1}
    assert {item["topic"] for item in admin.get("/api/topics")} == {"pytorch", "nan", "gpu"}
    assert [found["id"] for found in worker.get("/api/search", q="", topic="nan")] == [post]
    assert {item["topic"] for item in admin.get("/api/state")["topics"]} == {"pytorch", "nan", "gpu"}


def test_agents_read_a_post_of_another_subforum_and_search_every_subforum(running):
    hub, admin, _ = running
    worker = HubClient(admin.port, hub.board.add_actor("worker-1", "member", role="worker"))
    other = hub.board.scope("beta")
    theirs = other.post("worker-9", "finding", "The loader drops a batch", topics=["data-loading"])
    other.post("worker-8", "finding", "Confirmed", reply_to=theirs)
    name = f"f/beta/{theirs}"
    found = worker.get(f"/api/read/{name}")
    assert found["forum"] == "beta" and len(found["posts"]) == 2
    assert worker.get(f"/api/posts/{name}")["title"] == "The loader drops a batch"
    assert worker.get("/api/search", q="loader") == []
    found = worker.get("/api/search", q="loader", everywhere=1)
    assert [(post["forum"], post["id"]) for post in found] == [("beta", theirs)]
    assert [item["topic"] for item in worker.get("/api/topics", everywhere=1)] == ["data-loading"]
    with pytest.raises(HubError, match="another subforum"):
        worker.post("/api/posts", {"type": "question", "title": "Why?", "reply_to": name})
    mine = worker.post("/api/posts", {"type": "finding", "title": "Ours too", "refs": [name]})["id"]
    assert (hub.board.get_post(mine)["refs"], hub.board.get_post(mine)["elsewhere"]) == ([], [name])
    reply = worker.post("/api/posts", {"type": "question", "title": "Which batch?", "reply_to": f"#{mine}"})["id"]
    assert hub.board.get_post(reply)["thread"] == mine


def test_an_agent_finds_and_reads_a_post_of_another_subforum_by_its_name(running):
    hub, admin, _ = running
    worker = HubClient(admin.port, hub.board.add_actor("worker-1", "member", role="worker"))
    theirs = hub.board.scope("beta").post("worker-9", "finding", "The loader drops a batch")
    mine = hub.board.post("worker-1", "finding", "The loader is slow")
    tools = SwarmTools(None, "none", ToolsConfig(), worker, {"kind": "work", "forum": hub.board.forum})
    found = tools._board_search("loader", everywhere=True).splitlines()
    assert sorted(found) == [
        f"#{mine} [finding] The loader is slow (worker-1)",
        f"f/beta/{theirs} [finding] The loader drops a batch (worker-9)",
    ]
    assert tools._board_read(f"f/beta/{theirs}") == f"f/beta/{theirs} [finding] The loader drops a batch -- by worker-9"
    assert tools._board_read(f"#{mine}").startswith(f"#{mine} [finding] The loader is slow -- by worker-1")


def test_only_the_staff_of_a_subforum_message_another(running):
    hub, admin, _ = running
    worker = HubClient(admin.port, hub.board.add_actor("worker-1", "member", role="worker"))
    other = hub.board.scope("beta")
    other.add_actor("admin", "admin")
    other.add_actor("worker-9", "member", role="worker")
    sent = admin.post("/api/messages", {"to": "admin@beta", "body": "We both touch loader.py."})["id"]
    assert hub.board.get_message(sent)["recipient"] == "admin@beta"
    item = other.inbox("admin")[0]
    assert item["kind"] == "message" and item["agent"] == "admin@" and "loader.py" in item["subject"]
    with pytest.raises(HubError, match="writes in its own subforum only"):
        worker.post("/api/messages", {"to": "admin@beta", "body": "Hello"})
    with pytest.raises(HubError, match="no Admin, lead or deputy of subforum beta"):
        admin.post("/api/messages", {"to": "worker-9@beta", "body": "Hello"})
    assert hub.coordinates(hub.board, "admin") and not hub.coordinates(hub.board, "worker-1")
    with pytest.raises(Forbidden):
        hub.message_across(Actor("worker-1", "member"), "admin@beta", "Hello")


def test_subforums_of_an_area_keep_their_topics(config_file, tmp_path, monkeypatch):
    hub = make_forum(config_file, tmp_path, monkeypatch)
    hub.crew.hire("admin", "lead", "claude")
    hub.open_subforum(Actor("admin", "admin"), "data", "Check the loader", ["Data Loading"])
    forum = hub.crew.subforums()["data"]
    assert forum["topics"] == ["data-loading"]
    assert hub.board.get_post(forum["post"])["topics"] == ["data-loading"]
    hub.board.close()


def test_a_post_for_a_model_names_its_topics_and_its_subforum():
    post = {"id": 7, "type": "finding", "title": "NaN", "author": "worker-1", "body": "", "topics": ["nan"]}
    assert render(post) == "#7 [finding] NaN -- by worker-1 [topics: nan]"
    assert render({**post, "forum": "beta"}, "alpha") == "f/beta/7 [finding] NaN -- by worker-1 [topics: nan]"
    assert render({**post, "forum": "alpha"}, "alpha") == "#7 [finding] NaN -- by worker-1 [topics: nan]"
    cites = {**post, "refs": [3], "elsewhere": ["f/beta/2"]}
    assert render(cites) == "#7 [finding] NaN -- by worker-1 (cites #3, f/beta/2) [topics: nan]"
