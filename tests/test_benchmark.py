"""`f9-ai benchmark`: its requests and what it makes of the replies, its table, and how it picks, reserves and frees a
pc for each model.
"""

import argparse
import itertools
import os
import threading
from typing import Any

import pytest

from f9_ai.agents.model import Reply, ToolCall
from f9_ai.cli import benchmark as cli
from f9_ai.cli.main import main as f9_main
from f9_ai.compute import hosts
from f9_ai.compute.benchmark import (
    ANSWER_CHARS,
    ANSWER_TOKENS,
    HIDDEN,
    QUESTION,
    Bench,
    Result,
    missed,
    source_text,
    table,
    writing,
)
from f9_ai.compute.hosts import GpuInfo, HostState, HostUnavailable, ServerState, SlotState
from f9_ai.config import load_config
from f9_ai.swarm.client import HubError

TOOL_CALL = ToolCall(id="c1", name="read_file", arguments='{"path": "notes.txt"}')


class FakeChat:
    """A model server that answers each request with `answer(messages, tools, think, max_tokens)`."""

    def __init__(self, answer: Any, n_ctx: int = 100000) -> None:
        self.answer = answer
        self.n_ctx = n_ctx

    def chat(
        self,
        messages: list[dict],
        tools: list[dict],
        think: bool = True,
        max_tokens: int | None = None,
        calls: bool = True,
    ) -> Reply:
        return self.answer(messages, tools, think, max_tokens)


class Server:
    """What the fake answers: a tool call, a reply from the tool's result, or the reply to a task, with llama.cpp's
    timings; the part of a prompt that begins as one it read before, cached.
    """

    def __init__(self, codes: tuple[str, ...] = ()) -> None:
        self.codes = codes  # what it answers the question of the full-context check
        self.seen: list[str] = []
        self.lock = threading.Lock()
        self.limits: list[int | None] = []
        self.thinking: list[bool] = []  # of each request

    def __call__(self, messages: list[dict], tools: list[dict], think: bool, max_tokens: int | None) -> Reply:
        self.thinking.append(think)
        if tools:
            if messages[-1]["role"] == "tool":
                return Reply(content=f"The file says: {messages[-1]['content']}")
            return Reply(tool_calls=[TOOL_CALL])
        text = f"Thinking: {think}\n"  # first, as a template may put it, before the conversation's turns
        for message in messages:  # the thinking of the model's turns kept
            text += message.get("reasoning_content", "") + message["content"]
        prompt = len(text) // 3
        content = " ".join(self.codes) if text.endswith(QUESTION) else "done"
        with self.lock:
            common = 0
            for old in self.seen:
                common = max(common, len(os.path.commonprefix([text, old])))  # noqa: RUF071  text, not paths
            self.seen.append(text + content)  # what it holds once it answered
            self.limits.append(max_tokens)
        cached = common // 3
        timings = {
            "predicted_n": 400, "predicted_ms": 4000.0, "prompt_per_second": 2000.0, "cache_n": cached,
            "draft_n": 100, "draft_n_accepted": 25,
        }  # fmt: skip
        return Reply(
            content=content, prompt_tokens=prompt, cached_tokens=cached, completion_tokens=400, timings=timings
        )


def bench(answer: Any, slots: int = 1, n_ctx: int = 100000) -> tuple[Bench, list[FakeChat]]:
    """Return a benchmark of a fake server that answers with `answer`, and the clients it connected."""
    clients: list[FakeChat] = []

    def connect() -> FakeChat:
        clients.append(FakeChat(answer, n_ctx))
        return clients[-1]

    gpu = iter(range(1000, 100000, 1000))
    ram = itertools.chain([1500, None, 900], itertools.repeat(800))  # the pc could not tell once, then less was taken
    return Bench(Result("m", slots=slots), connect, lambda: (next(gpu), next(ram))), clients


def test_the_tool_check_passes_when_the_model_calls_the_tool_and_answers_from_what_it_returned():
    run, _ = bench(Server())
    assert run.check_tools() == "ok"


@pytest.mark.parametrize(
    ("first", "second", "found"),
    [
        (Reply(content="I cannot read files."), None, "no tool call"),
        (
            Reply(tool_calls=[ToolCall(id="c", name="read_file", arguments="{path:")]),
            None,
            "arguments not JSON: {path:",
        ),
        (Reply(tool_calls=[ToolCall(id="c", name="read_file", arguments='{"file": "notes.txt"}')]), None, "called"),
        (Reply(tool_calls=[TOOL_CALL]), Reply(content="I do not know."), "did not answer from the result"),
    ],
)
def test_the_tool_check_says_what_went_wrong(first, second, found):
    replies = iter([first, second])
    run, _ = bench(lambda messages, tools, think, max_tokens: next(replies))
    assert run.check_tools().startswith(found)


def test_speeds_come_from_the_timings_of_the_server_and_each_step_keeps_the_most_memory_seen():
    server = Server()
    run, clients = bench(server)
    run.run(full=False)
    result = run.result
    assert server.limits[0] == 1  # the server counted the tokens of samples of the files first
    assert abs(len(server.seen[4]) // 3 - 30000) < 100  # so the long context has the tokens it should
    assert all(server.thinking)  # every request thinks, the tool check's too, as agents' requests do
    assert result.context == 100000
    assert result.tools == "ok"
    assert result.short == result.long == 100.0  # 400 tokens in 4 s
    assert result.read == 2000.0
    assert 0 < result.reread < 100  # each later turn reads only its own task again
    assert result.accepted == 0.25
    assert result.gpu_mib == 3000  # three steps measured: the start, the short and the long context
    assert result.ram_mib == 1500  # the most RAM seen, at the start
    assert result.two is None and len(clients) == 1  # one slot: no two requests at once


def test_without_timings_the_clock_gives_the_writing_speed():
    assert writing([(Reply(completion_tokens=100), 2.0), (Reply(completion_tokens=50), 1.0)]) == 50.0
    assert writing([(Reply(), 2.0)]) is None


def test_two_requests_go_at_once_to_a_server_with_two_slots():
    both = threading.Barrier(2, timeout=10)  # each waits for the other: they are sent at once
    server = Server()

    def answer(messages, tools, think, max_tokens):
        if len(server.seen) >= 7:  # after the count of the samples, the three tasks at the short context and the long
            both.wait()
        return server(messages, tools, think, max_tokens)

    run, clients = bench(answer, slots=2)
    run.run(full=False)
    assert len(clients) == 3  # one of its own for each of the two requests
    assert run.result.two is not None and run.result.two > 0
    assert run.result.accepted == 0.25  # the drafts of the two count too


def test_the_full_context_check_counts_the_codes_the_model_found_near_the_end_of_its_context():
    server = Server(codes=(HIDDEN[0][1], HIDDEN[2][1]))
    run, _ = bench(server, n_ctx=40000)
    found = run.full_context()
    assert found.startswith("2/3 codes at ")
    assert int(found.rsplit(" ", 1)[1]) < 100  # the task after the question read only itself again, not the files
    asked = next(text for text in server.seen if QUESTION in text)
    assert 0.85 * 40000 < len(asked) // 3 < 0.95 * 40000  # the fill takes about 90 % of the slot
    assert all(code in asked for _, code in HIDDEN)
    assert server.limits[0] == 1  # the server counted the tokens of samples of the files first
    assert run.result.answer == repr(f"{HIDDEN[0][1]} {HIDDEN[2][1]}")  # what it answered instead, kept


def test_a_full_context_check_that_found_every_code_keeps_no_answer():
    run, _ = bench(Server(codes=tuple(code for _, code in HIDDEN)), n_ctx=40000)
    assert run.full_context().startswith("3/3 codes at ")
    assert run.result.answer == ""


def test_a_missed_answer_is_kept_on_one_line_and_short_or_says_why_there_was_none():
    assert missed(Reply(content="WORD-1,\n  WORD-2")) == repr("WORD-1, WORD-2")
    long = missed(Reply(content="x" * 1000))
    assert len(long) == ANSWER_CHARS + 2 and long.endswith("...'")
    assert missed(Reply(content="", finish_reason="length")) == (
        f"nothing: it was still thinking when its {ANSWER_TOKENS} tokens ran out"
    )
    assert missed(Reply(content=" ", finish_reason="stop")) == "nothing"


def test_a_step_that_fails_leaves_what_the_steps_before_it_measured():
    server = Server()

    def answer(messages, tools, think, max_tokens):
        if not tools and len(messages[0]["content"]) > 60000:  # the long context, past the samples and the short one
            raise HostUnavailable("m stopped on b: out of memory")
        return server(messages, tools, think, max_tokens)

    run, _ = bench(answer)
    with pytest.raises(HostUnavailable):
        run.run(full=False)
    assert run.result.short == 100.0 and run.result.long is None


def test_the_source_files_are_the_same_each_time_and_hide_the_codes_in_order():
    plain = source_text(60000)
    assert len(plain) == 60000 and plain == source_text(60000)
    hidden = source_text(60000, hide=True)
    places = [hidden.index(f"# The code to remember is {code}.\n") for _, code in HIDDEN]
    assert places == sorted(places)
    for (share, _), place in zip(HIDDEN, places, strict=True):
        assert abs(place / len(hidden) - share) < 0.02


def test_the_table_has_a_row_a_model_with_dashes_where_nothing_was_measured_and_the_errors_below():
    done = Result("big", pc="pc18", slots=2, context=262144, load_s=12.4, gpu_mib=21392, ram_mib=35840, read=3370.2,
                  short=103.0, long=98.2, accepted=0.5, two=199.5, reread=45, tools="ok")  # fmt: skip
    failed = Result("small", pc="pc16", error="small stopped on pc16: out of memory")
    lines = table([done, failed]).splitlines()
    assert lines[0].split("  ")[0].strip() == "model"
    assert lines[1].split() == [
        "big", "pc18", "2", "x", "262144", "12", "21392", "35840", "3370", "103", "98", "50%", "200", "45", "ok", "-",
    ]  # fmt: skip
    assert lines[2].split()[:4] == ["small", "pc16", "-", "-"]
    assert lines[3] == "small: small stopped on pc16: out of memory"
    assert lines[0].index("GPU MiB") == lines[1].index("21392")
    assert lines[0].index("RAM MiB") == lines[1].index("35840")


def test_the_table_shows_below_it_what_a_model_answered_when_it_missed_a_code():
    lost = Result("long", full="0/3 codes at 474029 tokens", answer=repr("OK."), error="long stopped")
    lines = table([lost]).splitlines()
    assert lines[2:] == ["long: answered the full-context check with 'OK.'", "long: long stopped"]


# The command: models, pcs, reservations.


def free(capacity: int = 1, used: int = 100) -> HostState:
    """Return the state of a pc whose GPU has `used` MiB taken, with a server of `capacity` slots when it answers."""
    slots = [SlotState(i, False, None, None, None, None, None, None) for i in range(capacity)]
    return HostState(
        servers={"m": ServerState(slots=slots), "small": ServerState()},
        gpus=[GpuInfo(0, "RTX 4090", used, 24564, 0)],
    )


class Daemon:
    """The F9 AI daemon as the benchmark asks it: who you are and the pcs out now; it keeps what it was sent."""

    def __init__(self, out: dict[str, Any] | None = None) -> None:
        self.out = out or {}
        self.posts: list[tuple[str, dict[str, Any]]] = []

    def get(self, path: str) -> Any:
        return {"user": "jang"} if path == "/api/user" else self.out

    def post(self, path: str, data: dict[str, Any]) -> Any:
        self.posts.append((path, data))
        return {"reservation": {"id": "r1", "pc": data.get("pc")}}


@pytest.fixture
def config(config_file):
    return load_config(config_file())


def test_only_chat_models_of_the_gpu_pcs_are_measured(config):
    assert [model.name for model in cli.chat_models(config, ["m"])] == ["m"]
    with pytest.raises(ValueError, match="not a chat model of the GPU pcs"):
        cli.chat_models(config, ["claude"])
    with pytest.raises(ValueError, match="not in the config"):
        cli.chat_models(config, ["nope"])


def test_a_model_goes_on_the_first_of_its_pcs_whose_gpu_is_free_and_that_no_one_else_holds(config, monkeypatch):
    found = {"a": free(used=20000), "b": free()}
    monkeypatch.setattr(cli, "probe_all", lambda candidates: [found[host.name] for host in candidates])
    pcs = config.make_hosts()
    model = config.model("m")
    assert cli.pick(pcs, model, None, {}, "jang").name == "b"  # a's GPU is in use
    other = {"out": {"b": ["*"]}, "reserved": {"b": {"user": "miham", "until": 0}}}
    with pytest.raises(HostUnavailable, match="No pc of m has a free GPU now"):
        cli.pick(pcs, model, None, other, "jang")
    assert cli.pick(pcs, model, None, {**other, "reserved": {"b": {"user": "jang", "until": 0}}}, "jang").name == "b"
    assert cli.pick(pcs, model, "a", {}, "jang").name == "a"  # named: the benchmark waits for its GPU
    with pytest.raises(HostUnavailable, match="miham reserved b"):
        cli.pick(pcs, model, "b", other, "jang")


def test_a_named_pc_is_waited_for_until_its_gpu_is_free_and_an_unreachable_one_fails_at_once(config, monkeypatch):
    states = iter([free(used=20000), free()])
    monkeypatch.setattr(hosts.Host, "probe", lambda host, with_log=False: next(states))
    monkeypatch.setattr(cli.time, "sleep", lambda seconds: None)
    host = config.make_hosts()[0]
    model = config.model("m")
    assert cli.free_gpu(host, model).gpu_used_mib == 100
    monkeypatch.setattr(hosts.Host, "probe", lambda host, with_log=False: HostState(error="ssh failed"))
    with pytest.raises(HostUnavailable, match="unreachable: ssh failed"):
        cli.free_gpu(host, model)


def test_the_server_takes_the_gpu_memory_used_since_it_started_and_the_ram_no_longer_available(config, monkeypatch):
    host = config.make_hosts()[0]
    before = free()
    before.ram_available_mib = 50000
    now = free(used=21000)
    now.ram_available_mib = 14000
    monkeypatch.setattr(hosts.Host, "probe", lambda host, with_log=False: now)
    assert cli.used_since(host, before) == (20900, 36000)
    now.ram_available_mib = None  # the pc cannot tell
    assert cli.used_since(host, before) == (20900, None)
    monkeypatch.setattr(hosts.Host, "probe", lambda host, with_log=False: HostState(error="ssh failed"))
    assert cli.used_since(host, before) == (None, None)


@pytest.fixture
def started(config, monkeypatch):
    """Fake the pcs and the servers: return what started and stopped where, and on which port."""
    done: list[tuple[str, str, int]] = []
    monkeypatch.setattr(cli, "probe_all", lambda candidates: [free() for _ in candidates])
    monkeypatch.setattr(hosts.Host, "probe", lambda host, with_log=False: free(capacity=2))
    monkeypatch.setattr(
        hosts.Server, "ensure", lambda server, state=None: done.append(("start", server.host.name, server.model.port))
    )
    monkeypatch.setattr(
        hosts.Server, "stop", lambda server: done.append(("stop", server.host.name, server.model.port)) or "stopped"
    )
    monkeypatch.setattr(cli, "ModelClient", lambda server, *args, **kwargs: FakeChat(Server()))
    return done


def test_each_model_is_measured_on_a_free_pc_on_a_port_of_its_own_then_stopped_and_no_pc_is_reserved(
    config, started, monkeypatch
):
    daemon = Daemon()
    monkeypatch.setattr(cli, "user_client", lambda config: daemon)
    result = Result("m")
    cli.measure(config, config.make_hosts(), config.model("m"), args(), daemon, "jang", result)
    assert started == [("stop", "a", cli.PORT), ("start", "a", cli.PORT), ("stop", "a", cli.PORT)]
    assert daemon.posts == []  # F9 AI's servers elsewhere on the pcs go on as they were
    assert result.pc == "a" and result.slots == 2 and result.two is not None and not result.error


def test_a_failed_benchmark_stops_its_server(config, started, monkeypatch):
    def broken(server, *args, **kwargs):
        raise HostUnavailable("m stopped on a: out of memory")

    monkeypatch.setattr(cli, "ModelClient", broken)
    daemon = Daemon()
    with pytest.raises(HostUnavailable):
        cli.measure(config, config.make_hosts(), config.model("m"), args(), daemon, "jang", Result("m"))
    assert started[-1] == ("stop", "a", cli.PORT)
    assert daemon.posts == []


def test_the_command_prints_the_table_and_fails_when_a_model_failed(config_file, started, monkeypatch, capsys):
    daemon = Daemon()
    monkeypatch.setattr(cli, "user_client", lambda config: daemon)
    path = str(config_file())
    assert f9_main(["benchmark", "m", "--config", path]) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[1].split()[:2] == ["m", "a"]

    def failing(*arguments, **kwargs):
        raise HubError("the daemon did not answer")

    monkeypatch.setattr(cli, "measure", failing)
    assert f9_main(["benchmark", "m", "--config", path]) == 1
    assert "m: the daemon did not answer" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        f9_main(["benchmark", "m", "--pc", "z", "--config", path])
    assert "Host 'z' is not in the config" in capsys.readouterr().err


def test_the_help_lists_the_chat_models_of_the_gpu_pcs_in_the_config_it_names(config_file, capsys):
    path = str(config_file())
    with pytest.raises(SystemExit) as stop:
        f9_main(["benchmark", "--config", path, "--help"])
    assert stop.value.code == 0
    out = capsys.readouterr().out
    assert out.split(f"models of {path}:\n")[1].split() == ["m", "small"]  # not the config's Claude model
    with pytest.raises(SystemExit):
        f9_main(["benchmark", "--config", "/no/such/config.yaml", "-h"])
    assert "bad config /no/such/config.yaml" in capsys.readouterr().out


def args(**changes: Any) -> argparse.Namespace:
    """Return the arguments of `f9-ai benchmark m`, with `changes`."""
    return argparse.Namespace(**{"models": ["m"], "pc": None, "full_context": False, **changes})
