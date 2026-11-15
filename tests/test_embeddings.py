"""The board by meaning: the vectors of its posts and tasks, for its search, its news and the planners' duplicates."""

import base64
import json
import struct
import threading
import time
from types import SimpleNamespace

import httpx
import pytest
from test_crew import ROLES, STAFF, make_swarm
from test_daemon import ME, wait_for
from test_teamwork import ADMIN, Direct, beat

from f9_swarm.compute import embed as embed_module
from f9_swarm.config import load_config
from f9_swarm.swarm import hub as hub_module
from f9_swarm.swarm.board import Board, BoardError
from f9_swarm.swarm.pool import Pool
from f9_swarm.swarm.powers import Actor


@pytest.fixture
def team(config_file, tmp_path, monkeypatch):
    """Return a hub with three workers on Claude, a reviewer on another family, and a dispatcher."""
    roster = {"worker": ("claude", 3), "reviewer": ("small", 1), "dispatcher": ("m", 1)}
    hub = make_swarm(config_file, tmp_path, monkeypatch, {**ROLES, **STAFF}, roster)
    yield hub
    hub.board.close()


def vec(*values):
    """Return a vector as the board keeps it."""
    return struct.pack(f"{len(values)}f", *values)


# What each text is about, for a fake embedding model: a vector along the axes of its concepts, whatever its words.
CONCEPTS = {
    "loss": ("underflow", "blow up", "blows up", "focal"),  # not the words of the goal, "Find the NaN"
    "loader": ("loader", "slow", "input pipeline"),
    "median": ("median", "middle"),
}


def meaning(text):
    """Return the fake vector of `text`: one axis per concept it names, and a little of the rest."""
    text = text.lower()
    values = [1.0 if any(word in text for word in words) else 0.0 for words in CONCEPTS.values()]
    return vec(*values, 0.05)


def test_the_board_keeps_the_vectors_of_posts_and_tasks_per_subforum(tmp_path):
    board = Board(tmp_path / "board.db", 100, 1500).scope("a")
    other = board.scope("b")
    assert board.vectors  # sqlite-vec loads
    mine = board.post("worker-1", "finding", "The loss is NaN", "At epoch 3.")
    theirs = other.post("worker-2", "finding", "The loader is slow")
    assert mine == theirs  # each subforum numbers its own posts: the vectors go by the board's keys
    hidden = board.post("worker-1", "finding", "Noise")
    board.update_post(hidden, state="hidden")
    key_mine, key_theirs = board.get_post(mine)["key"], other.get_post(theirs)["key"]
    assert [row["ref"] for row in board.unembedded("post", 10)] == [key_theirs, key_mine]  # the newest first, visible
    assert board.unembedded("post", 10)[1]["text"] == "The loss is NaN\n\nAt epoch 3."
    assert board.nearest("post", vec(1, 0, 0), 5) == [] and board.vector_of("post", mine) is None  # none yet
    version = board.everywhere_version
    board.store_vectors("post", [(key_mine, "a", vec(1, 0, 0)), (key_theirs, "b", vec(0.9, 0.1, 0))], "small")
    assert board.everywhere_version == version  # nothing the website shows changed
    assert board.unembedded("post", 10) == []
    assert [ref for ref, _ in board.nearest("post", vec(1, 0, 0), 5)] == [mine]  # of its subforum alone, by its id
    near = board.nearest_posts(vec(1, 0, 0), 5, everywhere=True)
    assert [(post["forum"], post["id"]) for post, _ in near] == [("a", mine), ("b", theirs)]
    assert near[0][1] == pytest.approx(1.0)
    assert board.vector_of("post", mine) == vec(1, 0, 0) and other.vector_of("post", theirs) == vec(0.9, 0.1, 0)
    task = board.add_task("admin", "Find the NaN")
    board.store_vectors("task", [(board.get_task(task)["key"], "a", vec(0, 1, 0))], "small")
    assert board.nearest("task", vec(0, 1, 0), 5) == [(task, pytest.approx(1.0))]
    board.store_vectors("post", [(key_mine, "a", vec(1, 0, 0, 0))], "large")  # another model: everything anew
    assert board.vector_of("task", task) is None and [row["ref"] for row in board.unembedded("post", 10)] == [
        key_theirs
    ]
    board.delete_forum("a")
    assert board.nearest_posts(vec(1, 0, 0, 0), 5, everywhere=True) == []  # its vectors go with it
    other.store_vectors("post", [(key_theirs, "b", vec(0, 0, 1, 0))], "large")
    other.keep_vectors_of("large")  # the model that made them: they stay
    assert other.vector_of("post", theirs) == vec(0, 0, 1, 0)
    other.keep_vectors_of("renamed")  # another model, with nothing new to embed: they go all the same
    assert other.vector_of("post", theirs) is None and [row["ref"] for row in other.unembedded("post", 10)] == [
        key_theirs
    ]
    other.store_vectors("post", [(key_theirs, "b", vec(0, 0, 1))], "renamed")
    assert other.nearest("post", vec(0, 0, 1), 5) == [(theirs, pytest.approx(1.0))]


def test_a_search_finds_posts_by_meaning_and_by_words(team, monkeypatch):
    worker = Actor("worker-1", "member")
    blow = team.post(worker, {"type": "finding", "title": "The focal term underflows at epoch 3"})
    slow = team.post(worker, {"type": "finding", "title": "The data loader is slow"})
    team.post(worker, {"type": "finding", "title": "The median of two values"})
    rows = team.board.unembedded("post", 10)
    team.board.store_vectors("post", [(row["ref"], row["forum"], meaning(row["text"])) for row in rows], "fake")
    asked = []

    def fake(texts, query=False):
        asked.append(query)
        return [meaning(text) for text in texts]

    monkeypatch.setattr(team, "embed", fake)
    found = Direct(team, worker).get("/api/search", q="why does training blow up")
    assert found[0]["id"] == blow and asked == [True]  # no word in common, the closest in meaning first
    assert Direct(team, worker).get("/api/search", q="loader")[0]["id"] == slow
    drops = team.post(worker, {"type": "finding", "title": "The loader drops a batch"})
    other = team.board.scope("other")
    for number in range(1, slow):
        other.post("worker-9", "finding", f"Note {number}")
    assert other.post("worker-9", "finding", "Their loader is slow") == slow  # the same number in another subforum
    found = {(post["forum"], post["id"]) for post in Direct(team, worker).get("/api/search", q="loader", everywhere=1)}
    assert {(team.board.forum, slow), (team.board.forum, drops), ("other", slow)} <= found  # by words and meaning
    monkeypatch.setattr(team, "embed", lambda texts, query=False: None)  # no embedding model now
    assert Direct(team, worker).get("/api/search", q="why does training blow up") == []  # by words alone


def test_a_planners_task_that_reads_like_one_of_the_subforum_is_held_back_once(team, monkeypatch):
    monkeypatch.setattr(team, "embed", lambda texts, query=False: [meaning(text) for text in texts])
    monkeypatch.setattr(hub_module, "embedding_model", lambda models: SimpleNamespace(name="fake"))
    for number in range(3):  # the board numbers the tasks of every subforum: here a task's key is not its number
        team.board.scope("other").add_task("admin", f"Theirs {number}")
    known = team.add_task(ADMIN, {"title": "Fix the median for even counts", "role": "worker"})  # the Admin's: no hold
    key = team.board.get_task(known)["key"]
    team.board.store_vectors("task", [(key, team.board.forum, meaning("Fix the median for even counts"))], "fake")
    plan = team.add_task(ADMIN, {"title": "Plan the fixes", "role": "dispatcher"})
    team.crew.schedule()
    planner = Direct(team, Actor(team.board.get_task(plan)["assignee"], "staff"))
    same = {"title": "Median: take the middle two", "detail": "For an even count.", "role": "worker", "parent": plan}
    with pytest.raises(BoardError, match=rf"Not created yet: it reads like task t{known} \[working\] Fix the median"):
        planner.post("/api/tasks", same)
    created = planner.post("/api/tasks", same)["id"]  # said again, unchanged: other work
    assert team.board.vector_of("task", created) == meaning("Median: take the middle two\n\nFor an even count.")
    other = {"title": "Speed up the input pipeline", "detail": "", "role": "worker", "parent": plan}
    assert planner.post("/api/tasks", other)["id"]  # not like any: created at once
    for task in (known, created):
        team.crew.cancel(task, "admin", "Not needed")
    again = {"title": "Median of the middles", "detail": "Even counts.", "role": "worker", "parent": plan}
    assert planner.post("/api/tasks", again)["id"]  # a cancelled task holds nothing back
    monkeypatch.setattr(team, "embed", lambda texts, query=False: None)
    assert planner.post("/api/tasks", {**again, "title": "Median once more"})[
        "id"
    ]  # without vectors, the planner's own reading


def test_an_agent_hears_of_the_posts_and_tasks_closest_in_meaning_to_its_task(team):
    task = team.add_task(ADMIN, {"title": "Find why training blows up", "role": "worker"})
    team.crew.schedule()
    me = team.board.get_task(task)["assignee"]
    other = Actor(next(name for name in ("worker-1", "worker-2", "worker-3") if name != me), "member")
    time.sleep(0.01)
    near = team.post(other, {"type": "finding", "title": "NaN from log(0) in the focal term"})  # no word in common
    far = team.post(other, {"type": "finding", "title": "The data loader is slow"})
    team.board.store_vectors(
        "post", [(near, team.board.forum, meaning("nan focal")), (far, team.board.forum, meaning("loader"))], "fake"
    )
    assert beat(team, me, task) == []  # its task has no vector yet: by words, and none is shared
    team.post(other, {"type": "finding", "title": "Another NaN in the focal term"})
    team.board.store_vectors("task", [(task, team.board.forum, meaning("training blows up"))], "fake")
    rows = team.board.unembedded("post", 10)
    team.board.store_vectors("post", [(row["ref"], row["forum"], meaning(row["text"])) for row in rows], "fake")
    news = beat(team, me, task)
    assert len(news) == 2 and news[0].startswith("[on your topic: #") and "Another NaN in the focal term" in news[0]
    assert news[1].startswith("[hub] Does a post on your topic change your work?")  # it asks
    assert all("loader" not in line for line in news)


def test_the_pool_has_a_runner_that_reaches_the_gpu_pcs_embed_and_takes_its_vectors_at_once(tmp_path):
    board = Board(tmp_path / "board.db", 100, 1500)
    pool = Pool({}, board)
    runner = pool.hello(ME, "pc18", {"local": "No Kerberos ticket"}, None)
    assert pool.embed(["a"]) is None  # no runner reaches the GPU pcs
    pool.poll(runner.token, {"ready": {}, "cern_ends": None}, 0)
    found = []
    thread = threading.Thread(target=lambda: found.append(pool.embed(["a", "b"], query=True)))
    thread.start()
    wait_for(lambda: runner.jobs)
    [job] = pool.poll(runner.token, {}, 0)["jobs"]
    assert (job["kind"], job["texts"], job["query"]) == ("embed", ["a", "b"], True)
    vectors = [base64.b64encode(vec(1, 0)).decode(), base64.b64encode(vec(0, 1)).decode()]
    impostor = [base64.b64encode(vec(5, 5)).decode()] * 2
    pool.result("someone else", job["id"], ["done", 0, json.dumps(impostor)])  # only its runner answers it
    pool.result(runner.token, job["id"], ["done", 0, json.dumps(vectors)])
    thread.join(10)
    assert found == [[vec(1, 0), vec(0, 1)]]
    thread = threading.Thread(target=lambda: found.append(pool.embed(["c"])))
    thread.start()
    wait_for(lambda: runner.jobs)
    [job] = pool.poll(runner.token, {}, 0)["jobs"]
    pool.result(runner.token, job["id"], ["fail", None, "HostUnavailable: No pc serves qwen3-embedding-0.6b now"])
    thread.join(10)
    assert found[-1] is None


def test_the_embedding_model_embeds_texts_in_their_order_and_searches_as_questions(config_file, monkeypatch):
    config = load_config(config_file())
    with pytest.raises(RuntimeError, match="no embedding model"):
        embed_module.embed(config, ["a"])
    config.models["qwen3-embedding-0.6b"] = SimpleNamespace(kind="embedding", name="qwen3-embedding-0.6b")
    monkeypatch.setattr(embed_module, "LocalModel", SimpleNamespace)
    monkeypatch.setattr(embed_module, "_servers_of", lambda config, model: [SimpleNamespace(root="http://127.0.0.1:1")])
    sent = []

    def post(url, json, timeout):
        sent.append(json["input"])
        data = [{"index": 1, "embedding": [0.0, 1.0]}, {"index": 0, "embedding": [1.0, 0.0]}]
        return httpx.Response(200, json={"data": data}, request=httpx.Request("POST", url))

    monkeypatch.setattr(embed_module.httpx, "post", post)
    assert embed_module.embed(config, ["first", "second"], query=True) == [vec(1, 0), vec(0, 1)]
    assert sent[0][0].startswith("Instruct: ") and sent[0][0].endswith("Query: first")
    assert embed_module.embed(config, ["first", "second"]) == [vec(1, 0), vec(0, 1)] and sent[1] == ["first", "second"]


def test_a_text_too_long_for_the_embedders_context_is_cut_to_fit_and_the_others_keep_theirs(config_file, monkeypatch):
    config = load_config(config_file())
    config.models["qwen3-embedding-0.6b"] = SimpleNamespace(kind="embedding", name="qwen3-embedding-0.6b")
    monkeypatch.setattr(embed_module, "LocalModel", SimpleNamespace)
    monkeypatch.setattr(embed_module, "_servers_of", lambda config, model: [SimpleNamespace(root="http://127.0.0.1:1")])
    sent = []

    def post(url, json, timeout):  # as llama.cpp: a token each two characters, as code makes, and a context of 100
        sent.append([len(text) for text in json["input"]])
        request = httpx.Request("POST", url)
        longest = max(len(text) // 2 for text in json["input"])
        if longest > 100:
            error = {"code": 400, "type": "exceed_context_size_error", "n_prompt_tokens": longest, "n_ctx": 100}
            return httpx.Response(400, json={"error": error}, request=request)
        data = [{"index": index, "embedding": [float(len(text))]} for index, text in enumerate(json["input"])]
        return httpx.Response(200, json={"data": data}, request=request)

    monkeypatch.setattr(embed_module.httpx, "post", post)
    vectors = embed_module.embed(config, ["short", "x" * 600, "also short"])
    assert sent[0] == [5, 600, 10]  # the batch, refused
    assert [struct.unpack("f", vector)[0] for vector in vectors] == [5.0, 180.0, 10.0]  # 600 cut to 0.9 of the context
    assert sent[1:] == [[5], [600], [180], [10]]  # then each alone, the long one refused and cut to fit

    def refused(url, json, timeout):
        return httpx.Response(400, json={"error": {"type": "invalid_request"}}, request=httpx.Request("POST", url))

    monkeypatch.setattr(embed_module.httpx, "post", refused)
    with pytest.raises(httpx.HTTPStatusError):  # any other refusal is the caller's to hear
        embed_module.embed(config, ["short"])
