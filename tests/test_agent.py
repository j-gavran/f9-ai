import json
from pathlib import Path
from typing import Any

import httpx2
import openai
import pytest

from f9_ai.agents import agent as agent_module
from f9_ai.agents.agent import (
    ELIDED,
    FULL,
    NOTES,
    NOTES_TOKENS,
    OVERFLOW_TRIES,
    OVERFLOWED,
    OVERRUN,
    REFUSED,
    REPORT_NOW,
    STOP_REPORT,
    TURN_LIMIT,
    Agent,
    AgentConfig,
    Directive,
    elide,
    preview,
    system_prompt,
)
from f9_ai.agents.model import Reply, ToolCall
from f9_ai.agents.runs import Run, RunStore
from f9_ai.agents.tools import Tools
from f9_ai.agents.transcript import run_events


class FakeModel:
    """Stand-in for `ModelClient` that returns scripted replies and records what it was sent and how."""

    n_ctx = 10_000

    def __init__(self, replies: list[Reply | Exception]) -> None:
        self.replies = replies
        self.sent: list[list[dict]] = []
        # With tools, tool calls allowed, thinking, and the output budget.
        self.calls: list[tuple[bool, bool, bool, int | None]] = []

    def chat(
        self,
        messages: list[dict],
        tools: list[dict],
        think: bool = True,
        max_tokens: int | None = None,
        calls: bool = True,
    ) -> Reply:
        self.sent.append([dict(message) for message in messages])
        self.calls.append((bool(tools), calls, think, max_tokens))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def too_long() -> openai.BadRequestError:
    """Return the error of a server whose context a request overflows, made with openai's own httpx."""
    response = httpx2.Response(400, request=httpx2.Request("POST", "http://127.0.0.1/v1/chat/completions"))
    return openai.BadRequestError("the request exceeds the available context size", response=response, body=None)


def too_long_for_vllm() -> openai.BadRequestError:
    """Return vLLM's error, as the CERN AI Gateway passes it on, of a request longer than the model's context."""
    response = httpx2.Response(400, request=httpx2.Request("POST", "http://127.0.0.1/v1/chat/completions"))
    message = "This model's maximum context length is 98304 tokens. However, you requested 99000 tokens."
    return openai.BadRequestError(message, response=response, body=None)


def exceeded(text: str = "Context size has been exceeded.") -> openai.APIError:
    """Return llama.cpp's error, as it streams, of a server that ran out of memory for the requests in progress."""
    request = httpx2.Request("POST", "http://127.0.0.1/v1/chat/completions")
    return openai.APIError(text, request=request, body=None)


def write_big(directory: Path, lines: int = 300) -> None:
    """Write big.txt: `lines` lines of 99 x, about 33 tokens each by the agent's estimate."""
    (directory / "big.txt").write_text(("x" * 99 + "\n") * lines)


def read_big(call: str, prompt_tokens: int = 100) -> Reply:
    """Return a reply that reads big.txt."""
    return Reply(tool_calls=[ToolCall(call, "read_file", json.dumps({"path": "big.txt"}))], prompt_tokens=prompt_tokens)


@pytest.fixture
def store(tmp_path: Path) -> RunStore:
    return RunStore(tmp_path / "runs")


def new_run(workdir: Path, mode: str = "read") -> Run:
    return Run.new("Look around.", mode, workdir, system_prompt(workdir, mode))


def test_loop_runs_tools_nudges_and_finishes(tmp_path, store):
    model = FakeModel(
        [
            Reply(reasoning="hmm", tool_calls=[ToolCall("c1", "list_dir", "{}")], prompt_tokens=10),
            Reply(content="", finish_reason="stop"),
            Reply(content="All done.", finish_reason="stop"),
        ]
    )
    run = new_run(tmp_path)
    final = Agent(run, model, Tools(tmp_path, "read"), store, AgentConfig(max_turns=5)).execute()

    assert final == "All done."
    assert (run.status, run.turns, run.max_turns, run.tool_calls) == ("done", 3, 5, 1)
    roles = [message["role"] for message in run.messages]
    assert roles == ["system", "user", "assistant", "tool", "assistant", "user", "assistant"]
    assert run.messages[2]["reasoning_content"] == "hmm"
    assert run.messages[2]["tool_calls"][0]["function"] == {"name": "list_dir", "arguments": "{}"}
    assert run.messages[3]["tool_call_id"] == "c1"
    assert run.messages[3]["content"].startswith(f"{tmp_path}:")
    saved = json.loads((store.directory / f"{run.id}.json").read_text())
    assert saved["status"] == "done"
    assert store.load(run.id[:15]).final == "All done."


def test_turn_limit_asks_for_a_report_without_tools(tmp_path, store):
    looping = [Reply(tool_calls=[ToolCall(f"c{i}", "list_dir", "{}")]) for i in range(2)]
    model = FakeModel([*looping, Reply(content="Unfinished.")])
    run = new_run(tmp_path)
    final = Agent(run, model, Tools(tmp_path, "read"), store, AgentConfig(max_turns=2)).execute()

    assert final == "Unfinished."
    assert run.status == "max_turns"
    assert model.sent[-1][-1] == {"role": "user", "content": TURN_LIMIT}
    assert model.calls[-1] == (True, True, True, None)  # the report: as a turn, so the server reads only what is new


class ReportingTools(Tools):
    """File tools plus a report tool that hands the run's report in, as a swarm's does; the first report fails."""

    def __init__(self, workdir: Path, mode: str) -> None:
        super().__init__(workdir, mode)
        self.reports: list[str] = []

    def finishes(self, name: str) -> bool:
        return name == "report"

    def schemas(self) -> list[dict[str, Any]]:
        report = {"name": "report", "description": "Hand the report in.", "parameters": {"type": "object"}}
        return [*super().schemas(), {"type": "function", "function": report}]

    def call(self, name: str, arguments: str) -> str:
        if name != "report":
            return super().call(name, arguments)
        self.reports.append(arguments)
        if len(self.reports) == 1:
            return "Error: outcome must be one of done, failed, blocked."
        return "Your report is in as #7. Your task is over: reply with one line, without tools."


def test_the_report_tool_runs_when_the_final_report_is_due(tmp_path, store):
    write = ToolCall("c2", "write_file", json.dumps({"path": "x", "content": "y"}))
    model = FakeModel(
        [
            Reply(tool_calls=[ToolCall("c0", "list_dir", "{}")]),
            Reply(tool_calls=[ToolCall("c1", "report", '{"outcome": "half"}')]),  # an error: refused once more
            Reply(tool_calls=[write, ToolCall("c3", "report", '{"outcome": "done", "title": "x is y"}')]),
            Reply(content="Reported."),
        ]
    )
    run = new_run(tmp_path, mode="write")
    tools = ReportingTools(tmp_path, "write")
    final = Agent(run, model, tools, store, AgentConfig(max_turns=1)).execute()
    assert (final, run.status, run.tool_calls) == ("Reported.", "max_turns", 3)
    assert tools.reports == ['{"outcome": "half"}', '{"outcome": "done", "title": "x is y"}']
    assert not (tmp_path / "x").exists()  # the other call of that reply is refused
    assert {"role": "tool", "tool_call_id": "c2", "content": REFUSED} in run.messages
    assert run.messages[-2]["content"].startswith("Your report is in as #7.")
    # The closing reply comes with the tools, which it may not call: the report is in.
    assert [(tools, calls, think) for tools, calls, think, _ in model.calls] == [
        (True, True, True),
        (True, True, True),
        (True, True, True),
        (True, False, True),
    ]


def test_the_run_ends_with_one_closing_reply_once_the_report_is_in(tmp_path, store):
    model = FakeModel(
        [
            Reply(tool_calls=[ToolCall("c0", "report", '{"outcome": "half"}')]),  # refused: the work goes on
            Reply(tool_calls=[ToolCall("c1", "report", '{"outcome": "done", "title": "x is y"}')]),
            Reply(content="Reported."),
            Reply(tool_calls=[ToolCall("c2", "list_dir", "{}")]),  # more work, never asked for
        ]
    )
    run = new_run(tmp_path)
    final = Agent(run, model, ReportingTools(tmp_path, "read"), store, AgentConfig(max_turns=10)).execute()
    assert (final, run.status, run.turns, len(model.replies)) == ("Reported.", "done", 3, 1)
    assert model.calls[-1] == (True, False, True, None)  # the closing reply: the tools, but no call, and thinking


def test_a_report_written_as_text_is_asked_for_once_more_with_the_report_tool(tmp_path, store):
    done = ToolCall("c1", "report", '{"outcome": "done", "title": "x is y"}')
    model = FakeModel([Reply(content="All good: x is y."), Reply(tool_calls=[done]), Reply(content="Reported.")])
    tools = ReportingTools(tmp_path, "read")
    tools.reports.append("")  # its first report goes through
    run = new_run(tmp_path)
    final = Agent(run, model, tools, store, AgentConfig(max_turns=10)).execute()
    assert (final, run.status, tools.reports[1:]) == ("Reported.", "done", ['{"outcome": "done", "title": "x is y"}'])
    assert any(message["content"].startswith("Hand that report in with the report tool") for message in run.messages)
    # At the turn limit too, once, and then what it wrote is its report.
    looping = [Reply(tool_calls=[ToolCall(f"l{i}", "list_dir", "{}")]) for i in range(2)]
    model = FakeModel([*looping, Reply(content="Unfinished."), Reply(content="Still unfinished.")])
    run = new_run(tmp_path)
    final = Agent(run, model, ReportingTools(tmp_path, "read"), store, AgentConfig(max_turns=2)).execute()
    assert (final, run.status, len(model.calls)) == ("Unfinished.", "max_turns", 4)  # what it wrote, not its answer
    # Back at work when asked, its later report is the one.
    work = Reply(tool_calls=[ToolCall("w0", "list_dir", "{}")])
    model = FakeModel([Reply(content="Half a report."), work, Reply(content="The whole report.")])
    run = new_run(tmp_path)
    final = Agent(run, model, ReportingTools(tmp_path, "read"), store, AgentConfig(max_turns=10)).execute()
    assert (final, run.status) == ("The whole report.", "done")


def test_a_report_waits_for_what_comes_first(tmp_path, store):
    work = Reply(tool_calls=[ToolCall("w0", "list_dir", "{}")])
    model = FakeModel(
        [Reply(content="Early."), work, Reply(content="Early again."), Reply(content="The whole report.")]
    )
    first = [["Check #3."], ["Check #3 still."], []]
    run = new_run(tmp_path)
    agent = Agent(run, model, Tools(tmp_path, "read"), store, AgentConfig(max_turns=9), None, lambda: first.pop(0))
    assert (agent.execute(), run.status, run.turns, first) == ("The whole report.", "done", 4, [])
    assert [message["content"] for message in run.messages if message["role"] == "user"][1:] == [
        "Check #3.", "Check #3 still.",
    ]  # fmt: skip
    model = FakeModel([Reply(content=f"Report {number}.") for number in range(4)])
    run = new_run(tmp_path)  # at its turn limit it ends whatever comes first
    limits = AgentConfig(max_turns=3)
    final = Agent(run, model, Tools(tmp_path, "read"), store, limits, None, lambda: ["Check #3."]).execute()
    assert (final, run.status) == ("Report 3.", "max_turns")


def test_a_cancelled_run_ends_at_once_without_a_report(tmp_path, store):
    def before_turn(run: Run) -> Directive:
        if run.turns == 1:
            return Directive(stop="Your task was cancelled.", cancelled=True)
        return Directive()

    model = FakeModel([Reply(tool_calls=[ToolCall("c0", "list_dir", "{}")])])
    run = new_run(tmp_path)
    Agent(run, model, Tools(tmp_path, "read"), store, AgentConfig(max_turns=5), before_turn=before_turn).execute()
    assert (run.status, run.turns, len(model.calls)) == ("cancelled", 1, 1)  # no turn spent on a report
    assert run.messages[-1] == {"role": "user", "content": "Your task was cancelled."}


def test_a_tool_call_while_the_report_is_due_is_refused_not_run(tmp_path, store):
    calls = [
        Reply(tool_calls=[ToolCall(f"c{i}", "write_file", json.dumps({"path": "x", "content": "y"}))])
        for i in range(1, 3)
    ]
    model = FakeModel([Reply(tool_calls=[ToolCall("c0", "list_dir", "{}")]), *calls, Reply(content="Unfinished.")])
    run = new_run(tmp_path, mode="write")
    final = Agent(run, model, Tools(tmp_path, "write"), store, AgentConfig(max_turns=1)).execute()
    assert (final, run.status, run.tool_calls) == ("Unfinished.", "max_turns", 1)
    assert not (tmp_path / "x").exists()  # refused, never run
    assert run.messages[6] == {"role": "tool", "tool_call_id": "c1", "content": REFUSED}
    # The last request writes the run out as text: no tool calls to imitate, and no tools.
    system, request = model.sent[-1]
    assert system["role"] == "system" and request["role"] == "user"
    assert request["content"].startswith("Look around.\n\nWhat you did so far, written out as text:")
    assert "You called list_dir()." in request["content"] and f"It returned:\n{tmp_path}:" in request["content"]
    assert "You called write_file(path='x', content=<1 chars>)." in request["content"]
    assert request["content"].endswith(REPORT_NOW)
    assert run.messages[-1] == {"role": "assistant", "content": "Unfinished."}  # the transcript keeps the report
    assert [(tools, calls, think) for tools, calls, think, _ in model.calls] == [
        (True, True, True),
        (True, True, True),
        (True, True, True),
        (False, True, False),
    ]


def test_a_full_context_hands_off_to_notes_and_goes_on(tmp_path, store, caplog):
    caplog.set_level("INFO", logger="f9_ai")
    write_big(tmp_path)
    notes = "DONE: read big.txt\nFACTS: it holds 3000 x\nCHANGED: nothing\nNEXT: report"
    model = FakeModel([read_big("c1"), Reply(content=notes, prompt_tokens=1100), Reply(content="It is all x.")])
    run = new_run(tmp_path)
    final = Agent(run, model, Tools(tmp_path, "read"), store, AgentConfig(compact_at=0.5, max_turns=10)).execute()
    assert (final, run.status, run.compactions) == ("It is all x.", "done", 1)
    assert model.sent[1][-1] == {"role": "user", "content": NOTES}
    assert model.calls[1] == (True, False, True, None)  # the notes: as a turn, but no call
    said = [line for line in caplog.messages if "notes" in line]  # as the log of a review shows it
    assert said[0].startswith("Context full, ") and said[0].endswith(" tokens: asking for handoff notes")
    assert said[1].startswith(f"Went on from {len(notes)} characters of notes") and said[1].endswith("(1/3)")
    assert [message["role"] for message in run.messages] == ["system", "user", "user", "assistant"]
    resumed = run.messages[2]["content"]
    assert resumed.startswith("Your notes from the earlier part of this task.") and notes in resumed
    assert "You have 9 turns left" in resumed
    # The transcript keeps what the model no longer sees, in order, and so does the timeline of the website.
    assert [message["role"] for message in run.earlier] == ["assistant", "tool", "user"]
    assert "x" * 99 in run.earlier[1]["content"]
    kinds = [event["kind"] for event in run_events(run)]
    assert kinds == ["user", "assistant", "tool", "user", "user", "assistant"]
    assert run.prompt_tokens == 100 + 1100


def test_a_run_keeps_how_long_its_model_read_and_wrote(tmp_path, store):
    timed = Reply(
        tool_calls=[ToolCall("c1", "list_dir", "{}")], timings={"prompt_ms": 1500, "predicted_ms": 4000}, seconds=9.0
    )
    model = FakeModel([timed, Reply(content="Done.", seconds=2.0)])  # as its server says, and by the clock else
    run = new_run(tmp_path)
    Agent(run, model, Tools(tmp_path, "read"), store, AgentConfig(max_turns=5)).execute()
    assert (run.read_s, run.write_s) == (1.5, 6.0)


def test_a_context_full_again_after_its_compactions_ends_the_run(tmp_path, store):
    write_big(tmp_path)
    replies = [read_big("c1"), Reply(content="NEXT: read it again"), read_big("c2"), Reply(content="Partial.")]
    model = FakeModel(replies)
    run = new_run(tmp_path)
    config = AgentConfig(compact_at=0.5, max_compactions=1)
    final = Agent(run, model, Tools(tmp_path, "read"), store, config).execute()
    assert (final, run.status, run.compactions) == ("Partial.", "full", 1)
    assert model.sent[-1][-1]["content"].endswith(FULL)
    assert model.calls[-1] == (True, True, True, None)


def test_notes_lost_to_thinking_are_asked_for_once_more_without_it(tmp_path, store):
    write_big(tmp_path)
    notes = "DONE: read big.txt\nNEXT: report"
    lost = Reply(reasoning="hmm " * 500, finish_reason="length")
    model = FakeModel([read_big("c1"), lost, Reply(content=notes), Reply(content="It is all x.")])
    run = new_run(tmp_path)
    final = Agent(run, model, Tools(tmp_path, "read"), store, AgentConfig(compact_at=0.5, max_turns=10)).execute()
    assert (final, run.compactions) == ("It is all x.", 1)
    assert model.calls[1:3] == [(True, False, True, None), (False, True, False, NOTES_TOKENS)]
    assert notes in run.messages[2]["content"]


def test_a_report_cut_off_in_its_reasoning_is_asked_for_once_more_without_thinking(tmp_path, store):
    looping = [Reply(tool_calls=[ToolCall(f"c{i}", "list_dir", "{}")]) for i in range(2)]
    lost = Reply(reasoning="hmm " * 500, finish_reason="length")
    model = FakeModel([*looping, lost, Reply(content="Unfinished.")])
    run = new_run(tmp_path)
    final = Agent(run, model, Tools(tmp_path, "read"), store, AgentConfig(max_turns=2)).execute()
    assert (final, run.status) == ("Unfinished.", "max_turns")
    assert [think for _, _, think, _ in model.calls] == [True, True, True, False]
    assert "reasoning_content" not in run.messages[-3]  # the reasoning that ate the budget is dropped
    assert model.sent[-1][-1] == {"role": "user", "content": STOP_REPORT}


@pytest.mark.parametrize("error", [too_long, exceeded], ids=["at once", "while streaming"])
def test_a_context_too_full_for_notes_has_its_old_outputs_shortened(tmp_path, store, error):
    write_big(tmp_path, lines=60)  # two reads fill the context
    model = FakeModel([read_big("c1"), read_big("c2", prompt_tokens=3500), error(), Reply(content="Done.")])
    run = new_run(tmp_path)
    final = Agent(run, model, Tools(tmp_path, "read"), store, AgentConfig(compact_at=0.5)).execute()
    assert (final, run.compactions) == ("Done.", 0)
    assert ELIDED in run.messages[3]["content"]  # the first read, older than the two latest messages
    assert ELIDED not in run.messages[5]["content"]


@pytest.mark.parametrize(
    "error", [too_long, exceeded, too_long_for_vllm], ids=["at once", "while streaming", "on the gateway"]
)
def test_a_request_that_does_not_fit_goes_again_with_old_outputs_shortened(tmp_path, store, monkeypatch, error):
    waits: list[float] = []
    monkeypatch.setattr(agent_module.time, "sleep", waits.append)
    write_big(tmp_path, lines=60)
    model = FakeModel([read_big("c1"), read_big("c2"), error(), Reply(content="Done.")])
    run = new_run(tmp_path)
    final = Agent(run, model, Tools(tmp_path, "read"), store, AgentConfig()).execute()
    assert (final, run.status, waits) == ("Done.", "done", [])  # shortened, without a wait
    assert ELIDED in run.messages[3]["content"] and ELIDED in model.sent[-1][3]["content"]


def test_a_request_the_server_cannot_hold_waits_for_the_other_runs_and_goes_again(tmp_path, store, monkeypatch):
    waits: list[float] = []
    monkeypatch.setattr(agent_module.time, "sleep", waits.append)
    model = FakeModel([exceeded(), exceeded(), Reply(content="Done.")])  # nothing old to shorten
    run = new_run(tmp_path)
    final = Agent(run, model, Tools(tmp_path, "read"), store, AgentConfig()).execute()
    assert (final, run.status, waits) == ("Done.", "done", [20.0, 40.0])
    model = FakeModel([exceeded("Compute error.")])
    with pytest.raises(openai.APIError, match="Compute error"):  # any other error of the server is no overflow
        Agent(new_run(tmp_path), model, Tools(tmp_path, "read"), store, AgentConfig()).execute()


def test_a_run_its_server_cannot_hold_ends_with_its_report_and_never_crashes(tmp_path, store, monkeypatch):
    monkeypatch.setattr(agent_module.time, "sleep", lambda seconds: None)
    model = FakeModel([*[exceeded() for _ in range(OVERFLOW_TRIES)], Reply(content="Half done: x is next.")])
    run = new_run(tmp_path)
    final = Agent(run, model, Tools(tmp_path, "read"), store, AgentConfig()).execute()
    assert (final, run.status) == ("Half done: x is next.", "full")
    assert model.sent[-1][-1]["content"].endswith(REPORT_NOW)  # the run written out as text, which is shorter
    model = FakeModel([exceeded() for _ in range(2 * OVERFLOW_TRIES)])
    run = new_run(tmp_path)
    final = Agent(run, model, Tools(tmp_path, "read"), store, AgentConfig()).execute()
    assert (final, run.status) == (OVERFLOWED, "full")


def test_the_model_is_told_to_wrap_up_five_turns_before_the_limit(tmp_path, store):
    looping = [Reply(tool_calls=[ToolCall(f"c{i}", "list_dir", "{}")]) for i in range(2)]
    model = FakeModel([*looping, Reply(content="Done.")])
    run = new_run(tmp_path)
    Agent(run, model, Tools(tmp_path, "read"), store, AgentConfig(max_turns=6)).execute()
    assert "Only 5 turns remain" not in json.dumps(model.sent[0])
    assert model.sent[1][-1]["content"].endswith(
        "Only 5 turns remain. Check only what is essential, then give your final report."
    )


def test_a_reply_cut_off_in_its_reasoning_goes_on_told_to_think_less_then_without_thinking(tmp_path, store):
    lost = Reply(reasoning="hmm " * 500, finish_reason="length")
    listing = Reply(tool_calls=[ToolCall("c1", "list_dir", "{}")])
    model = FakeModel([lost, listing, lost, Reply(content="Done.")])
    run = new_run(tmp_path)
    final = Agent(run, model, Tools(tmp_path, "read"), store, AgentConfig(max_turns=10)).execute()
    assert (final, run.status) == ("Done.", "done")
    assert "reasoning_content" not in run.messages[2]  # the reasoning that ate the budget is dropped
    assert model.sent[1][-1] == {"role": "user", "content": OVERRUN}
    # The turn after the first thinks still, as a turn without may have the server read the whole transcript
    # again; the one after the second does not.
    assert [think for _, _, think, _ in model.calls] == [True, True, True, False]


def test_a_tool_call_cut_off_in_its_arguments_stays_readable_for_the_server(tmp_path, store):
    cut = Reply(tool_calls=[ToolCall("c1", "read_file", '{"path": "big')], finish_reason="length")
    model = FakeModel([cut, Reply(content="Done.")])
    run = new_run(tmp_path)
    final = Agent(run, model, Tools(tmp_path, "read"), store, AgentConfig(max_turns=10)).execute()
    assert final == "Done."
    # llama.cpp fails every request whose transcript holds arguments that are no JSON; the tool says what was wrong.
    assert model.sent[1][2]["tool_calls"][0]["function"] == {"name": "read_file", "arguments": "{}"}
    assert model.sent[1][3]["content"].startswith("Error: arguments are not valid JSON")


def test_replies_cut_off_in_their_reasoning_too_often_end_the_run(tmp_path, store):
    lost = [Reply(reasoning="hmm", finish_reason="length") for _ in range(3)]
    model = FakeModel([*lost, Reply(content="What I have.")])
    run = new_run(tmp_path)
    final = Agent(run, model, Tools(tmp_path, "read"), store, AgentConfig(max_turns=10)).execute()
    assert (final, run.status) == ("What I have.", "done")
    assert model.sent[-1][-1]["content"].endswith(STOP_REPORT)
    assert [think for _, _, think, _ in model.calls] == [True, True, False, True]


def test_store_round_trip_and_lookup(tmp_path, store):
    run = new_run(tmp_path)
    run.host = "pc13"
    store.save(run)
    assert store.load(run.id) == run
    assert store.recent(5) == [run]
    with pytest.raises(ValueError, match="matches 0 runs"):
        store.load("19990101")


def test_agent_config_validates():
    with pytest.raises(ValueError, match=r"agent\.mode"):
        AgentConfig(mode="root")
    with pytest.raises(ValueError, match="compact_at"):
        AgentConfig(compact_at=1.5)
    with pytest.raises(ValueError, match="max_compactions must not be negative"):
        AgentConfig(max_compactions=-1)
    assert AgentConfig(max_turns="3").max_turns == 3


def test_elide_shortens_old_messages_once():
    messages = [
        {"role": "system", "content": "s"},
        {"role": "user", "content": "u" * 1000},
        {"role": "assistant", "content": "", "reasoning_content": "r"},
        {"role": "tool", "tool_call_id": "1", "content": "y" * 1000},
        {"role": "tool", "tool_call_id": "2", "content": "short"},
        *[{"role": "user", "content": "z" * 1000} for _ in range(6)],
    ]
    assert elide(messages) == 2
    assert "reasoning_content" not in messages[2]
    assert messages[3]["content"] == f"{'y' * 300}\n{ELIDED}"
    assert messages[1]["content"] == "u" * 1000
    assert messages[-1]["content"] == "z" * 1000
    assert elide(messages) == 0


def test_preview():
    assert preview('{"path": "a.py", "offset": 3}') == "path='a.py', offset=3"
    assert preview(json.dumps({"path": "a.py", "content": "x" * 50})) == "path='a.py', content=<50 chars>"
    assert preview(json.dumps({"command": "echo 1\necho 2"})) == "command='echo 1'..."
    assert preview("not json") == "not json"


def test_system_prompt_names_mode_and_tools(tmp_path):
    prompt = system_prompt(tmp_path, "write")
    assert f"Working directory: {tmp_path}." in prompt
    assert 'Permission mode "write"' in prompt
    tools = "read_file, list_dir, glob, grep, outline, find_module, git, write_file, edit_file, run"
    assert f"Tools available: {tools}." in prompt and "in a sandbox that changes nothing but its scratch" in prompt
    assert "No tools." in system_prompt(tmp_path, "none")
    assert prompt.isascii()


def test_runs_started_together_get_different_ids(tmp_path, store):
    # Several agents started at once with the same task used to share one transcript file.
    runs = [new_run(tmp_path) for _ in range(3)]
    assert len({run.id for run in runs}) == 3
    for run in runs:
        store.save(run)
    assert len(store.recent(10)) == 3


def test_a_resumed_run_gets_its_turns_counted_from_where_it_is(tmp_path, store):
    run = new_run(tmp_path)
    Agent(run, FakeModel([Reply(content="First.")]), Tools(tmp_path, "read"), store, AgentConfig(max_turns=5)).execute()
    run.messages.append({"role": "user", "content": "More."})
    Agent(
        run, FakeModel([Reply(content="Second.")]), Tools(tmp_path, "read"), store, AgentConfig(max_turns=5)
    ).execute()
    assert (run.turns, run.max_turns) == (2, 6)


def test_cached_prompt_tokens_are_counted_apart(tmp_path, store):
    replies = [
        Reply(tool_calls=[ToolCall("c1", "list_dir", "{}")], prompt_tokens=1000, cached_tokens=0),
        Reply(content="Done.", prompt_tokens=1200, cached_tokens=1000, completion_tokens=30),
    ]
    run = new_run(tmp_path)
    Agent(run, FakeModel(replies), Tools(tmp_path, "read"), store, AgentConfig(max_turns=5)).execute()
    assert (run.prompt_tokens, run.cached_tokens, run.completion_tokens) == (1200, 1000, 30)
    assert not run.cache_told


def test_a_run_knows_whether_its_server_ever_said_what_it_had_cached(tmp_path, store):
    replies = [  # some say it only once there is something to say
        Reply(tool_calls=[ToolCall("c1", "list_dir", "{}")], prompt_tokens=1000, cache_told=True),
        Reply(content="Done.", prompt_tokens=1200),
    ]
    run = new_run(tmp_path)
    Agent(run, FakeModel(replies), Tools(tmp_path, "read"), store, AgentConfig(max_turns=5)).execute()
    assert run.cache_told


def test_the_swarm_can_send_messages_and_stop_a_run(tmp_path, store):
    seen: list[int] = []

    def before_turn(run):
        seen.append(run.turns)
        if run.turns == 1:
            return Directive(messages=["[worker-2] The clamp is in losses.py."])
        if run.turns == 2:
            return Directive(stop="Your token budget is spent.")
        return Directive()

    replies = [
        Reply(tool_calls=[ToolCall("c1", "list_dir", "{}")]),
        Reply(tool_calls=[ToolCall("c2", "list_dir", "{}")]),
        Reply(content="Partial report."),
    ]
    run = new_run(tmp_path)
    model = FakeModel(replies)
    final = Agent(
        run, model, Tools(tmp_path, "read"), store, AgentConfig(max_turns=10), before_turn=before_turn
    ).execute()
    assert (final, run.status, seen) == ("Partial report.", "stopped", [0, 1, 2])
    assert run.messages[4] == {"role": "user", "content": "[worker-2] The clamp is in losses.py."}
    assert run.messages[-2]["content"].startswith("Your token budget is spent. Do not call any more tools.")
    assert model.sent[-1][-1]["role"] == "user"
    assert model.calls[-1] == (True, True, True, None)  # the report was asked for as a turn


def test_a_message_joins_the_task_rather_than_follow_it(tmp_path, store):
    run = new_run(tmp_path)
    Agent(
        run,
        FakeModel([Reply(content="Done.")]),
        Tools(tmp_path, "read"),
        store,
        AgentConfig(max_turns=3),
        before_turn=lambda run: Directive(messages=["Note from the Admin."]),
    ).execute()
    assert [message["role"] for message in run.messages] == ["system", "user", "assistant"]
    assert run.messages[1]["content"] == "Look around.\n\nNote from the Admin."


class PlanningTools(ReportingTools):
    """A planner's tools: creating a task is what it delivers, so it runs when the final report is due too."""

    def __init__(self, workdir: Path, mode: str) -> None:
        super().__init__(workdir, mode)
        self.created: list[str] = []
        self.reports.append("")  # its report goes in at the first try

    def at_end(self, name: str) -> bool:
        return name in ("report", "create_task")

    def call(self, name: str, arguments: str) -> str:
        if name == "create_task":
            self.created.append(arguments)
            return f"Created task #{len(self.created)}."
        return super().call(name, arguments)


def test_a_planner_still_creates_its_tasks_when_its_budget_runs_out(tmp_path, store):
    plans = [ToolCall(f"c{n}", "create_task", json.dumps({"title": f"Part {n}"})) for n in (1, 2)]
    look = ToolCall("c3", "list_dir", "{}")
    model = FakeModel(
        [
            Reply(tool_calls=[ToolCall("c0", "list_dir", "{}")]),
            Reply(tool_calls=[*plans, look]),  # the budget ran out as it planned
            Reply(tool_calls=[ToolCall("c4", "report", '{"body": "Created #1 and #2."}')]),
            Reply(content="Planned."),
        ]
    )
    run = new_run(tmp_path)
    tools = PlanningTools(tmp_path, "read")
    final = Agent(run, model, tools, store, AgentConfig(max_turns=1)).execute()
    assert (final, len(tools.created)) == ("Planned.", 2)
    assert {"role": "tool", "tool_call_id": "c3", "content": REFUSED} in run.messages  # no more looking around
