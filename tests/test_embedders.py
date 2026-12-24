"""Several embedders, one on each 8 GB card: a batch is shared among those that answer, a search goes to the least
busy, and one that fails gives its part to another; and the runners' probes put together, so that a runner of an
older config, which knows fewer servers, hides none of them.
"""

import base64
import json
import struct
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from conftest import BASE

from f9_ai.compute import docling as docling_module
from f9_ai.compute import embed as embed_module
from f9_ai.compute.hosts import GpuInfo, HostState, HostUnavailable, ServerState
from f9_ai.config import load_config
from f9_ai.swarm.board import Board
from f9_ai.swarm.pool import (
    GPU_FAILED_SECONDS,
    LOCAL,
    PROBE_EVERY,
    PROBE_SECONDS,
    PROBE_WAIT,
    RERANK,
    Pool,
    embeds,
    state_to_json,
)
from f9_ai.swarm.runner import readiness


@pytest.fixture
def embedders(config_file, monkeypatch):
    """Return the config with an embedding model, and two fake servers of it, a and b, which the client knows."""
    config = load_config(config_file())
    model = SimpleNamespace(kind="embedding", name="embedder", dims=0, bulk_hosts=[])
    config.models["embedder"] = model
    monkeypatch.setattr(embed_module, "LocalModel", SimpleNamespace)
    servers = [SimpleNamespace(root=f"http://{name}", host=SimpleNamespace(name=name)) for name in ("a", "b")]
    monkeypatch.setitem(embed_module._servers, "embedder", list(servers))
    monkeypatch.setattr(embed_module, "_servers_of", lambda config, model: list(embed_module._servers["embedder"]))
    yield config, servers
    embed_module._busy.clear()


def answer(url, inputs):
    """Return the answer of an embedder at `url` to `inputs`: each vector the length of its text."""
    data = [{"index": index, "embedding": [float(len(text))]} for index, text in enumerate(inputs)]
    return httpx.Response(200, json={"data": data}, request=httpx.Request("POST", url))


def lengths(vectors):
    return [struct.unpack("f", vector)[0] for vector in vectors]


def test_a_batch_is_shared_among_the_embedders_and_a_search_goes_to_the_least_busy(embedders, monkeypatch):
    config, (a, _) = embedders
    sent = []

    def post(url, json, timeout):
        sent.append((url.split("/")[2], [len(text) for text in json["input"]]))
        time.sleep(0.05)  # each busy with its part a while
        return answer(url, json["input"])

    monkeypatch.setattr(embed_module.httpx, "post", post)
    texts = ["x" * n for n in (1, 2, 3, 4, 5)]
    assert lengths(embed_module.embed(config, texts)) == [1, 2, 3, 4, 5]  # in their order
    assert sorted(sent) == [("a", [1, 2, 3]), ("b", [4, 5])]  # each its part, at once
    sent.clear()
    embed_module._busy[a.root] = 1  # a works on a batch
    embed_module.embed(config, ["search"], query=True)
    assert [server for server, _ in sent] == ["b"]  # the search waits for none
    assert embed_module._parts(["1", "2"], 5) == [["1"], ["2"]] and embed_module._parts([], 3) == [[]]


def test_an_embedder_that_fails_gives_its_part_to_another_and_is_dropped(embedders, monkeypatch):
    config, (a, b) = embedders

    def post(url, json, timeout):
        if url.startswith(a.root):
            raise httpx.ConnectError("its tunnel went away", request=httpx.Request("POST", url))
        return answer(url, json["input"])

    monkeypatch.setattr(embed_module.httpx, "post", post)
    assert lengths(embed_module.embed(config, ["xx", "xxxx"])) == [2, 4]  # b did a's part too
    assert embed_module._servers["embedder"] == [b] and embed_module._busy == {a.root: 0, b.root: 0}


def test_the_embedders_are_the_servers_of_the_models_pcs_that_answer_the_first_pcs_first(config_file, monkeypatch):
    config = load_config(config_file())
    model = SimpleNamespace(kind="embedding", name="looked")

    class Fake:
        def __init__(self, name, up):
            self.root, self.host, self.up = f"http://{name}", SimpleNamespace(name=name), up

        def ensure(self):
            if not self.up:
                raise HostUnavailable(f"{self.host.name} has no room")

    servers = {"a": Fake("a", True), "b": Fake("b", False), "c": Fake("c", True)}
    hosts = [SimpleNamespace(name=name, servers={"looked": server}) for name, server in servers.items()]
    monkeypatch.setattr(type(config), "make_hosts", lambda self: hosts)
    monkeypatch.delitem(embed_module._servers, "looked", raising=False)
    monkeypatch.delitem(embed_module._looked, "looked", raising=False)
    assert embed_module._servers_of(config, model) == [servers["a"], servers["c"]]  # looked over at once
    assert embed_module._reasons["looked"] == "b has no room"
    servers["b"].up = True
    assert embed_module._servers_of(config, model) == [servers["a"], servers["c"]]  # not before SERVERS_SECONDS
    embed_module._looked["looked"] = time.monotonic() - embed_module.SERVERS_SECONDS - 1
    embed_module._servers_of(config, model)  # the work goes on, and the pcs are looked over beside it
    deadline = time.monotonic() + 5
    while "looked" in embed_module._looking and time.monotonic() < deadline:
        time.sleep(0.01)
    assert embed_module._servers["looked"] == [servers["a"], servers["b"], servers["c"]]
    for server in servers.values():
        server.up = False
    with pytest.raises(HostUnavailable, match="No pc serves looked now"):
        embed_module._servers_of(config, model)


def test_an_embedder_that_answers_takes_work_while_a_slow_pc_still_loads_its_own(config_file, monkeypatch):
    config = load_config(config_file())
    model = SimpleNamespace(kind="embedding", name="looked")
    loaded = threading.Event()

    class Fake:
        def __init__(self, name):
            self.root, self.host = f"http://{name}", SimpleNamespace(name=name)

        def ensure(self):
            if self.host.name == "a":
                assert loaded.wait(5)

    servers = {name: Fake(name) for name in ("a", "b", "c")}
    hosts = [SimpleNamespace(name=name, servers={"looked": server}) for name, server in servers.items()]
    monkeypatch.setattr(type(config), "make_hosts", lambda self: hosts)
    gone = Fake("z")  # on a pc out of the model since
    monkeypatch.setitem(embed_module._servers, "looked", [gone])
    monkeypatch.setitem(embed_module._looked, "looked", 0.0)
    monkeypatch.setitem(embed_module._reasons, "looked", "")
    thread = threading.Thread(target=embed_module._look, args=(config, model), daemon=True)
    thread.start()
    assert until(lambda: embed_module._servers["looked"] == [servers["b"], servers["c"]])  # a, the first, still loads
    loaded.set()
    thread.join(5)
    assert embed_module._servers["looked"] == [servers["a"], servers["b"], servers["c"]]  # the first pcs first


def until(done):
    """Return whether `done` came true within 5 seconds."""
    deadline = time.monotonic() + 5
    while not done() and time.monotonic() < deadline:
        time.sleep(0.01)
    return done()


def test_a_search_waits_for_no_reranking_server_to_start_which_its_pcs_start_beside_it(config_file, monkeypatch):
    config = load_config(config_file())
    model = SimpleNamespace(kind="rerank", name="ranked")
    loads = threading.Event()  # a server that starts takes its time to load

    class Fake:
        def __init__(self, name, up):
            self.root, self.host, self.up, self.started = f"http://{name}", SimpleNamespace(name=name), up, 0

        def ensure(self, start=True):
            if self.up:
                return
            if not start:
                raise HostUnavailable(f"ranked does not answer on {self.host.name} now.")
            loads.wait(5)
            self.up, self.started = True, self.started + 1

    servers = {"a": Fake("a", False), "b": Fake("b", True)}
    hosts = [SimpleNamespace(name=name, servers={"ranked": server}) for name, server in servers.items()]
    monkeypatch.setattr(type(config), "make_hosts", lambda self: hosts)
    monkeypatch.setitem(embed_module._servers, "ranked", [])  # a runner just started knows none
    monkeypatch.setitem(embed_module._looked, "ranked", 0.0)
    monkeypatch.setitem(embed_module._reasons, "ranked", "")
    started = time.monotonic()
    with pytest.raises(HostUnavailable, match="No server of ranked answers now: its pcs are looked over"):
        embed_module._servers_of(config, model, wait=False)
    assert time.monotonic() - started < 1  # the search keeps the order it has, at once
    loads.set()  # beside it, b answers and a starts
    assert until(lambda: "ranked" not in embed_module._looking)
    assert embed_module._servers["ranked"] == [servers["a"], servers["b"]] and servers["a"].started == 1
    assert embed_module._servers_of(config, model, wait=False) == [servers["a"], servers["b"]]
    servers["a"].up = False  # its owner needed the GPU
    loads.clear()
    started = time.monotonic()
    assert embed_module._servers_of(config, model, wait=False) == [servers["b"]]  # dropped, not started
    assert time.monotonic() - started < 1 and servers["a"].started == 1
    assert embed_module._servers["ranked"] == [servers["b"]]


def test_a_runner_that_starts_finds_the_servers_of_searches_beside_the_work_none_on_a_pc_out(config_file, monkeypatch):
    config = load_config(config_file())
    monkeypatch.setattr(embed_module, "LocalModel", SimpleNamespace)
    for name, kind in (("embedder", "embedding"), ("ranked", "rerank")):
        config.models[name] = SimpleNamespace(kind=kind, name=name)
    looks = threading.Event()  # the pcs answer slowly

    class Fake:
        def __init__(self, pc):
            self.host, self.checked = SimpleNamespace(name=pc), 0

        def ensure(self):
            looks.wait(5)
            self.checked += 1

    hosts = [SimpleNamespace(name=pc, servers={"embedder": Fake(pc), "ranked": Fake(pc)}) for pc in ("a", "b")]
    monkeypatch.setattr(type(config), "make_hosts", lambda self: hosts)
    for name in ("embedder", "ranked"):
        monkeypatch.setitem(embed_module._servers, name, [])  # a runner just started knows none
        monkeypatch.setitem(embed_module._looked, name, 0.0)
        monkeypatch.setitem(embed_module._reasons, name, "")
    started = time.monotonic()
    embed_module.find_servers(config, {"a": ["ranked"]})  # a master took pc a out of the reranking model
    embed_module.find_servers(config, {"a": ["ranked"]})  # a second while they look: no second look
    assert time.monotonic() - started < 1 and embed_module._looking >= {"embedder", "ranked"}
    looks.set()
    assert until(lambda: not embed_module._looking & {"embedder", "ranked"})
    assert embed_module._servers["embedder"] == [hosts[0].servers["embedder"], hosts[1].servers["embedder"]]
    assert embed_module._servers["ranked"] == [hosts[1].servers["ranked"]]
    assert [host.servers["embedder"].checked for host in hosts] == [1, 1]
    assert [host.servers["ranked"].checked for host in hosts] == [0, 1]


def probe(servers, error=None):
    """Return a probe of a pc, as a runner sends it, with `servers` up by name."""
    found = {name: ServerState(healthy=True, model=name) for name in servers}
    return state_to_json(HostState(servers=found, gpus=[GpuInfo(0, "RTX", 24000, 24564, 50)], error=error))


def test_the_probes_of_every_runner_make_one_in_which_an_older_runner_hides_no_server(tmp_path):
    board = Board(tmp_path / "board.db")
    pool = Pool({}, board, 1)
    host = SimpleNamespace(name="pc12")
    now = time.time()
    pool.probes = {
        "jang": (now - 30, [probe(["qwen3.8-27b-dynamic-v31"])], ["pc12"]),  # the current config
        "kristofs": (now, [probe(["qwen3.8-27b"])], ["pc12"]),  # an older config, which lacks the new model
    }
    [state] = pool.states([host])
    assert {name for name, server in state.servers.items() if server.healthy} == {
        "qwen3.8-27b-dynamic-v31", "qwen3.8-27b",
    }  # fmt: skip
    pool.probes["jang"] = (now - PROBE_SECONDS - 1, *pool.probes["jang"][1:])
    [state] = pool.states([host])
    assert set(state.servers) == {"qwen3.8-27b"}  # what no probe saw for long is gone
    pool.probes = {
        "jang": (now - 30, [probe(["qwen3.8-27b"])], ["pc12"]),
        "kristofs": (now, [probe([], "no ssh")], ["pc12"]),
    }
    [state] = pool.states([host])
    assert state.error is None and set(state.servers) == {"qwen3.8-27b"}  # a runner that reached it tells
    assert pool.states([SimpleNamespace(name="pc99")])[0].error == "no runner probed it yet"
    # Each runner's probe is kept by its user, as it reports in.
    pool.probes = {}
    for user, model in (("jang", "qwen3.8-27b-dynamic-v31"), ("kristofs", "qwen3.8-27b")):
        runner = pool.hello(user, "pc", {}, None)
        pool.poll(runner.token, {"processes": [], "probe": [probe([model])], "hosts": ["pc12"]}, 0)
    [state] = pool.states([host])
    assert set(pool.probes) == {"jang", "kristofs"} and set(state.servers) == {"qwen3.8-27b-dynamic-v31", "qwen3.8-27b"}
    board.close()


def test_one_runner_at_a_time_probes_the_pcs_for_every_user(tmp_path):
    board = Board(tmp_path / "board.db")
    pool = Pool({}, board, 1)
    runners = [pool.hello(user, "pc", {}, None) for user in ("jang", "miham", "andrazt")]
    ticketless = pool.hello("kristofs", "pc", {LOCAL: "no Kerberos ticket to reach the GPU pcs: run kinit"}, None)

    def asked(runner, report=None):
        return pool.poll(runner.token, report or {}, 0)["probe"]

    assert not asked(ticketless)  # it reaches no pc
    assert [asked(runner) for runner in runners] == [True, False, False]  # one probe a round, not one of each runner
    assert not asked(runners[0])  # asked already: its probe comes with a later poll
    old = probe(["m"])
    del old["servers"]["m"]["supervisor"]  # of a runner of an older version
    assert not asked(runners[0], {"probe": [old], "hosts": ["pc12"]})  # the next is due PROBE_EVERY from now
    assert not any(asked(runner) for runner in runners)
    assert pool.states([SimpleNamespace(name="pc12")])[0].servers["m"].supervisor is None
    pool.probe = (time.time() - PROBE_EVERY - 1, *pool.probe[1:])
    assert [asked(runner) for runner in reversed(runners)] == [True, False, False]  # any runner: the first to poll
    when, token = pool._asked
    pool._asked = (when - PROBE_WAIT - 1, token)  # the runner asked brought none in time: another is asked
    assert [asked(runner) for runner in runners] == [True, False, False]
    pool.bye(runners[0].token)  # the runner asked leaves: another is asked at once
    assert asked(runners[1]) and not asked(runners[2])
    board.close()


def test_the_runner_that_signed_in_last_embeds_its_code_is_the_newest(tmp_path, monkeypatch):
    board = Board(tmp_path / "board.db")
    pool = Pool({}, board, 1)
    asked = []

    def ask(forum, owner, job, timeout, missing, slack=True):
        asked.append(owner)
        return "done", 0, json.dumps([base64.b64encode(b"vect").decode() for _ in job["texts"]])

    monkeypatch.setattr(pool, "ask", ask)
    assert pool.embed(["text"]) is None  # no runner
    newer = pool.hello("jang", "pc18", {}, None)
    older = pool.hello("kristofs", "pc05", {}, None)
    older.started, newer.started = 100.0, 200.0  # kristofs's runner signed in before the update
    for runner in (newer, older):
        runner.ready[LOCAL] = None
    assert pool.embed(["text"]) == [b"vect"] and asked == ["jang"]
    newer.ready[LOCAL] = "no way to the GPU pcs"
    assert pool.embed(["text"]) == [b"vect"] and asked == ["jang", "kristofs"]  # one that reaches them
    assert pool._takes(older, "qwen3.5-9b") == 0  # a model that left the config: no runner takes it
    board.close()


def test_a_runner_embeds_only_with_the_embedding_model_of_the_daemon(tmp_path, config_file, monkeypatch):
    # The vectors of two models of as many numbers look alike: one that read the config before a change is not asked.
    models = {**BASE["models"], "small": {**BASE["models"]["small"], "kind": "embedding"}}
    config = load_config(config_file(models=models))
    board = Board(tmp_path / "board.db")
    pool = Pool(config.models, board, 1)
    asked = []

    def ask(forum, owner, job, timeout, missing, slack=True):
        asked.append(owner)
        return "done", 0, json.dumps([base64.b64encode(b"vect").decode() for _ in job["texts"]])

    monkeypatch.setattr(pool, "ask", ask)
    older = pool.hello("kristofs", "pc05", {}, None)  # of a version that does not say
    before = pool.hello("miham", "pc11", {embeds("other"): None}, None)
    assert pool.embed(["text"]) is None and pool.embed(["text"], query=True) is None and asked == []
    now = pool.hello("jang", "pc18", {name: why for name, why in readiness(config).items() if name != LOCAL}, None)
    now.started, older.started, before.started = 1.0, 2.0, 3.0
    assert pool.embed(["text"]) == [b"vect"] and asked == ["jang"]
    board.close()


def test_a_runner_that_fails_on_the_gpu_pcs_hands_the_work_on_and_is_asked_last_a_while(tmp_path, monkeypatch):
    board = Board(tmp_path / "board.db")
    pool = Pool({}, board, 1)
    asked = []
    slacks = []  # a search waits for the scores no longer than its time: not as long as a job may wait for a poll
    failing = {"jang"}

    def ask(forum, owner, job, timeout, missing, slack=True):
        asked.append(owner)
        if job["kind"] == "rerank":
            slacks.append(slack)
        if owner in failing:
            return "fail", None, "HostUnavailable: No pc serves the embedder now: pc02: Connection timed out"
        if job["kind"] == "rerank":
            return "done", 0, json.dumps([0.5 for _ in job["texts"]])
        return "done", 0, json.dumps([base64.b64encode(b"vect").decode() for _ in job["texts"]])

    monkeypatch.setattr(pool, "ask", ask)
    newer = pool.hello("jang", "pc18", {}, None)
    older = pool.hello("kristofs", "pc05", {}, None)
    older.started, newer.started = 100.0, 200.0
    assert pool.embed(["text"]) == [b"vect"] and asked == ["jang", "kristofs"]  # the newest fails: the next
    assert pool.embed(["text"]) == [b"vect"] and asked[2:] == ["kristofs"]  # and is asked last a while
    pool._gpu_failed["jang"] -= GPU_FAILED_SECONDS + 1
    failing.clear()
    assert pool.embed(["text"]) == [b"vect"] and asked[3:] == ["jang"]  # first again, after that while
    third = pool.hello("masak", "pc17", {}, None)
    third.started = 50.0
    failing.update({"jang", "kristofs", "masak"})
    assert pool.embed(["text"]) is None and asked[4:] == ["jang", "kristofs"]  # two fail: the pcs may be at fault
    failing.clear()
    assert pool.rerank("query", ["a", "b"]) is None and asked[6:] == []  # no runner of a version that reranks
    older.ready[RERANK] = None
    assert pool.rerank("query", ["a", "b"]) == [0.5, 0.5] and asked[6:] == ["kristofs"] and slacks == [False]
    board.close()


def test_a_search_waits_for_its_scores_no_longer_than_its_time(tmp_path):
    board = Board(tmp_path / "board.db")
    pool = Pool({}, board, 1)
    runner = pool.hello("jang", "pc18", {}, None)
    runner.ready[RERANK] = None
    started = time.monotonic()
    assert pool.rerank("query", ["a", "b"], timeout=0.2) is None  # the runner never takes the job
    assert time.monotonic() - started < 3  # not the 32 s a job may wait for a runner's poll
    board.close()


def test_the_reranking_model_scores_the_passages_in_their_order_another_server_when_one_fails(config_file, monkeypatch):
    config = load_config(config_file())
    with pytest.raises(RuntimeError, match="no reranking model"):
        embed_module.rerank(config, "x", ["y"])
    config.models["reranker"] = SimpleNamespace(kind="rerank", name="reranker")
    monkeypatch.setattr(embed_module, "LocalModel", SimpleNamespace)
    servers = [SimpleNamespace(root=f"http://{name}", host=SimpleNamespace(name=name)) for name in ("a", "b")]
    monkeypatch.setitem(embed_module._servers, "reranker", list(servers))
    waits = []

    def servers_of(config, model, wait=True):
        waits.append(wait)
        return list(embed_module._servers["reranker"])

    monkeypatch.setattr(embed_module, "_servers_of", servers_of)
    sent = []

    def post(url, json, timeout):
        sent.append((url, json))
        if url.startswith("http://a"):
            raise httpx.ConnectError("its tunnel went away", request=httpx.Request("POST", url))
        results = [{"index": 1, "relevance_score": 0.9}, {"index": 0, "relevance_score": 0.1}]  # the best first
        return httpx.Response(200, json={"results": results}, request=httpx.Request("POST", url))

    monkeypatch.setattr(embed_module.httpx, "post", post)
    assert embed_module.rerank(config, "q" * 3000, ["short", "y" * 3000]) == [0.1, 0.9]  # in their order
    assert [url for url, _ in sent] == ["http://a/v1/rerank", "http://b/v1/rerank"] and waits == [False, False]
    assert embed_module._servers["reranker"] == [servers[1]]  # the one that failed is dropped
    assert len(sent[1][1]["query"]) == len(sent[1][1]["documents"][1]) == embed_module.RERANK_CHARS  # cut to fit
    embed_module._busy.clear()


def test_the_8_gb_cards_embed_and_read_pdfs_alone(tmp_path):
    config = load_config(Path(__file__).resolve().parents[1] / "config.yaml")
    embedder = config.models["qwen3-embedding-4b"]
    assert embedder.hosts == ["pc11", "pc10", "pc02"] and "--parallel" in embedder.args
    assert embedder.args[embedder.args.index("--parallel") + 1] == "1"  # more slots bring nothing: more cards do
    small = [config.models[name] for name in ("granite-docling-258m", "qwen3-reranker-0.6b")]
    assert embedder.vram_mib + sum(model.vram_mib for model in small) + 1100 <= 8192  # pc02's desktop besides
    big = config.models["Qwen3.8-27B-72k-2-slots"].hosts
    assert sorted([*embedder.bulk_hosts, "pc17", "pc18"]) == sorted(big)  # the other 4090s join for a backlog
    assert embedder.dims == 1024


def test_the_embedder_and_docling_leave_out_the_pcs_out_of_their_model(config_file, monkeypatch):
    config = load_config(config_file())
    model = SimpleNamespace(kind="embedding", name="looked", hosts=["a", "b"], dims=0, bulk_hosts=[])
    config.models["looked"] = model
    monkeypatch.setattr(embed_module, "LocalModel", SimpleNamespace)
    servers = {name: SimpleNamespace(root=f"http://{name}", host=SimpleNamespace(name=name)) for name in ("a", "b")}
    for server in servers.values():
        server.ensure = lambda: None  # it answers
    hosts = [SimpleNamespace(name=name, servers={"looked": server}) for name, server in servers.items()]
    monkeypatch.setattr(type(config), "make_hosts", lambda self: hosts)
    monkeypatch.setitem(embed_module._servers, "looked", [servers["a"], servers["b"]])  # both answered before
    monkeypatch.setitem(embed_module._looked, "looked", time.monotonic())
    sent = []

    def post(url, json, timeout):
        sent.append(url.split("/")[2])
        time.sleep(0.05)  # each busy with its part a while
        return answer(url, json["input"])

    monkeypatch.setattr(embed_module.httpx, "post", post)
    out = {"a": ["*"]}  # as the daemon says: a is out of every model now
    assert lengths(embed_module.embed(config, ["x", "yy", "zzz"], out=out)) == [1, 2, 3] and set(sent) == {"b"}
    sent.clear()
    embed_module.embed(config, ["x", "yy"])
    assert set(sent) == {"a", "b"}  # and back on it, once it is in
    assert docling_module.servers_of(embed_module.leaving_out(config, "looked", out), model, 2) == [servers["b"]]
    embed_module._busy.clear()


def test_a_fast_embedder_takes_more_parts_of_a_batch_than_a_slow_one(embedders, monkeypatch):
    config, (_, b) = embedders
    sent = []

    def post(url, json, timeout):
        sent.append(url.split("/")[2])
        time.sleep(0.2 if url.startswith(b.root) else 0.01)  # b is slow
        return answer(url, json["input"])

    monkeypatch.setattr(embed_module.httpx, "post", post)
    texts = ["x" * n for n in range(1, 8 * embed_module.PART_TEXTS + 1)]
    assert lengths(embed_module.embed(config, texts)) == [float(len(text)) for text in texts]  # in their order
    assert len(sent) == 8 and sent.count("a") > sent.count("b") >= 1  # each part to the one that is free


def test_a_backlog_is_shared_with_the_bulk_pcs_and_a_search_is_not(embedders, monkeypatch):
    config, _ = embedders
    model = config.models["embedder"]
    model.bulk_hosts = ["c"]
    c = SimpleNamespace(root="http://c", host=SimpleNamespace(name="c"))
    monkeypatch.setitem(embed_module._servers, embed_module.bulk_key(model), [c])
    monkeypatch.setitem(embed_module._looked, embed_module.bulk_key(model), time.monotonic())  # looked over just now
    sent = []

    def post(url, json, timeout):
        sent.append(url.split("/")[2])
        time.sleep(0.05)
        return answer(url, json["input"])

    monkeypatch.setattr(embed_module.httpx, "post", post)
    texts = ["x"] * (3 * embed_module.PART_TEXTS)
    embed_module.embed(config, texts)
    assert set(sent) == {"a", "b"}  # as ever, on the model's own pcs
    sent.clear()
    embed_module.embed(config, texts, bulk=True)
    assert set(sent) == {"a", "b", "c"}  # a backlog, on its bulk pcs too
    sent.clear()
    embed_module.embed(config, ["search"], query=True, bulk=True)
    assert len(sent) == 1 and sent[0] in ("a", "b")  # a single text to the least busy of its own


def test_the_servers_of_the_bulk_pcs_stop_soon_when_idle_and_count_as_f9_ais_own(config_file, monkeypatch):
    models = {**BASE["models"], "small": {**BASE["models"]["small"], "kind": "embedding", "bulk_hosts": ["a"]}}
    config = load_config(config_file(models=models))
    model = config.models["small"]
    looks = []
    monkeypatch.setattr(embed_module, "_look", lambda config, model, key: looks.append((model, key)))
    monkeypatch.delitem(embed_module._looked, embed_module.bulk_key(model), raising=False)
    assert embed_module._bulk_servers(config, model) == []  # none yet: they are looked over beside the work
    deadline = time.monotonic() + 5
    while not looks and time.monotonic() < deadline:
        time.sleep(0.01)
    [(bulk, key)] = looks
    assert key == embed_module.bulk_key(model) and bulk.hosts == ["a"]
    [host] = embed_module._hosts_of(config, bulk, True)
    assert host.name == "a" and sorted(host.servers) == ["m", "small"]  # beside the models the pc serves
    assert host.servers["small"].settings()["idle_timeout"] == embed_module.BULK_IDLE
    assert [host.name for host in embed_module._hosts_of(config, model, False)] == ["b"]  # its own pcs, as ever
    config.swarm.skip_hosts.append("a")
    assert embed_module._hosts_of(config, bulk, True) == []


def test_a_vector_is_cut_to_the_models_dims_and_made_of_length_one_again(embedders, monkeypatch):
    config, _ = embedders
    config.models["embedder"].dims = 2

    def post(url, json, timeout):
        data = [{"index": 0, "embedding": [3.0, 4.0, 12.0]}]
        return httpx.Response(200, json={"data": data}, request=httpx.Request("POST", url))

    monkeypatch.setattr(embed_module.httpx, "post", post)
    assert embed_module.embed(config, ["x"]) == [struct.pack("2f", 0.6, 0.8)]
    assert embed_module.cut([1.0, 2.0], 0) == [1.0, 2.0] and embed_module.cut([1.0], 2) == [1.0]
