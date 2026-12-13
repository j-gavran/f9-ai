"""One board for every subforum: each reads and writes its own rows, a swarm reads its own board alone, and posts
carry topics.
"""

import json

import pytest

from f9_ai.agents.tools import ToolsConfig
from f9_ai.swarm.board import Board, BoardError, topics_of
from f9_ai.swarm.client import HubClient, HubError
from f9_ai.swarm.tools import SwarmTools, render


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
    board.add_actor("worker-1", "agent", model="m")
    board.add_actor("worker-2", "agent", model="m")
    post = board.post("worker-1", "finding", "Loss is NaN", "In epoch 3", topics=["pytorch"])
    task = board.add_task("Find the NaN", "", "worker-1")
    board.update_task(task, status="working")
    board.message("worker-1", "worker-2", "Which loss?")
    board.log("hire", "admin", "worker-1", "the goal needs a worker")
    board.raise_item("conclusion", "worker-1: a conclusion", post=post)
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
    assert beta.get_task(ids["task"]) is None and beta.tasks() == [] and beta.task_counts() == {}
    assert beta.messages() == [] and beta.waiting_messages() == [] and beta.conversations() == []
    assert beta.events() == [] and beta.inbox() == [] and beta.event_time("hire") == 0.0
    assert beta.spend()["usd"] == 0 and beta.spend()["gpu_hours"] == 0
    assert beta.dashboard()["by_task"] == [] and beta.agents() == []
    # The names of one subforum are free in another, and its writes touch only its rows.
    beta.add_actor("worker-1", "agent", model="m")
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
    token = alpha.add_actor("worker-1", "agent")
    assert alpha.actor_by_token(token)["name"] == "worker-1"
    assert beta.actor_by_token(token) is None


def test_each_subforum_numbers_its_own_posts_and_tasks_and_finds_and_cites_its_own_alone(boards):
    alpha, beta = boards
    theirs = alpha.post("worker-1", "finding", "The loader drops the last batch", topics=["data-loading"])
    alpha.post("worker-2", "question", "In every epoch?", reply_to=theirs)
    assert beta.get_post(theirs) is None and len(alpha.thread(theirs)) == 2  # beta has no #1 yet
    assert beta.search("loader") == [] and beta.search("", topic="data-loading") == []  # nor finds alpha's
    assert beta.threads() == [] and beta.topics() == [] and beta.latest_posts() == []
    mine = beta.post("worker-1", "finding", "Ours drops it too")
    assert mine == theirs == 1  # each subforum numbers its own posts from 1
    again = beta.post("worker-2", "finding", "And ours", refs=[mine, "#1"])
    assert beta.get_post(again)["refs"] == [mine]
    with pytest.raises(BoardError, match="is no post: name one as #12, of your subforum"):
        beta.post("worker-1", "finding", "Nothing", refs=["f/alpha/1"])  # another subforum's: none to cite
    with pytest.raises(BoardError, match="Post #99 does not exist"):
        beta.post("worker-1", "question", "Why?", reply_to=99)
    with pytest.raises(BoardError, match="Post #99 does not exist"):
        beta.post("worker-1", "finding", "Nothing", refs=[99])
    assert (alpha.add_task("Fix the loader", "", "worker-1"), beta.add_task("Fix ours", "", "worker-1")) == (1, 1)
    # A post of a board made before that cited another subforum cites it no more: a swarm reads its own board.
    keys = [alpha.get_post(theirs)["key"], beta.get_post(mine)["key"]]  # read before the write takes the lock
    with beta._write() as db:
        db.execute("UPDATE posts SET refs = ? WHERE forum = 'beta' AND id = ?", (json.dumps(keys), again))
    assert beta.get_post(again)["refs"] == [mine]
    # The website's front page alone shows every subforum's topics and their threads, for the people who read it.
    assert beta.topics(everywhere=True)[0]["topic"] == "data-loading"
    found = beta.threads(topic="data-loading", everywhere=True)
    assert [(post["forum"], post["id"]) for post in found] == [("alpha", theirs)]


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


def test_the_hub_takes_topics_and_lists_them(running):
    hub, admin, _ = running
    worker = HubClient(admin.port, hub.board.add_actor("worker-1", "agent"))
    post = worker.post("/api/posts", {"type": "finding", "title": "Loss is NaN", "topics": ["PyTorch", "nan"]})["id"]
    worker.post("/api/posts", {"type": "finding", "title": "Slow GPU", "topics": ["gpu"]})
    assert hub.board.get_post(post)["topics"] == ["pytorch", "nan"]
    board = admin.get("/api/threads", topic="pytorch")
    assert [thread["id"] for thread in board["threads"]] == [post] and board["types"] == {"finding": 1}
    assert {item["topic"] for item in admin.get("/api/topics")} == {"pytorch", "nan", "gpu"}
    assert [found["id"] for found in worker.get("/api/search", q="", topic="nan")] == [post]
    assert {item["topic"] for item in admin.get("/api/state")["topics"]} == {"pytorch", "nan", "gpu"}


def test_agents_search_read_and_cite_the_posts_of_their_own_swarm_alone(running):
    hub, admin, _ = running
    worker = HubClient(admin.port, hub.board.add_actor("worker-1", "agent"))
    theirs = hub.board.scope("beta").post("worker-9", "finding", "The loader drops a batch", topics=["data-loading"])
    assert worker.get("/api/search", q="loader") == [] and worker.get("/api/search", q="loader", everywhere=1) == []
    assert worker.get("/api/topics", everywhere=1) == []  # the noise of other swarms stays out
    with pytest.raises(HubError):
        worker.get(f"/api/read/f/beta/{theirs}")
    with pytest.raises(HubError, match="is no post: name one as #12"):
        worker.post("/api/posts", {"type": "finding", "title": "Ours too", "refs": [f"f/beta/{theirs}"]})
    with pytest.raises(HubError, match="is no post: name one as #12"):
        worker.post("/api/posts", {"type": "question", "title": "Which batch?", "reply_to": f"f/beta/{theirs}"})
    mine = worker.post("/api/posts", {"type": "finding", "title": "Ours drops a batch too", "topics": ["data-loading"]})
    assert [post["id"] for post in worker.get("/api/search", q="batch")] == [mine["id"]]
    assert [item["topic"] for item in worker.get("/api/topics")] == ["data-loading"]
    reply = worker.post("/api/posts", {"type": "question", "title": "Which batch?", "reply_to": f"#{mine['id']}"})["id"]
    assert hub.board.get_post(reply)["thread"] == mine["id"]
    assert [post["id"] for post in worker.get(f"/api/read/{mine['id']}")["posts"]] == [mine["id"], reply]


def test_an_agents_tools_find_and_read_the_posts_of_its_own_swarm_alone(running):
    hub, admin, _ = running
    worker = HubClient(admin.port, hub.board.add_actor("worker-1", "agent"))
    hub.board.scope("beta").post("worker-9", "finding", "The loader drops a batch")
    mine = hub.board.post("worker-1", "finding", "The loader is slow")
    tools = SwarmTools(None, "none", ToolsConfig(), worker, {"forum": hub.board.forum})
    assert (
        tools.call("board_search", json.dumps({"query": "loader"}))
        == f"#{mine} [finding] The loader is slow (worker-1)"
    )
    assert tools.call("board_read", json.dumps({"post": mine})).startswith(
        f"#{mine} [finding] The loader is slow -- by"
    )
    said = tools.call("board_read", json.dumps({"post": "f/beta/1"}))  # as a swarm named another's post before
    assert said == "Error: 'f/beta/1' is no post: name one as #12, of your subforum."  # an answer: its run goes on


def test_a_post_for_a_model_names_its_topics_and_what_it_cites():
    post = {"id": 7, "type": "finding", "title": "NaN", "author": "worker-1", "body": "", "topics": ["nan"]}
    assert render(post) == "#7 [finding] NaN -- by worker-1 [topics: nan]"
    assert render({**post, "refs": [3, 5]}) == "#7 [finding] NaN -- by worker-1 (cites #3, #5) [topics: nan]"
