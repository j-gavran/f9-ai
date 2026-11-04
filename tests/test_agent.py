import json
from pathlib import Path

import pytest

from f9_swarm.agents.agent import ELIDED, TURN_LIMIT, Agent, AgentConfig, Directive, compact, preview, system_prompt
from f9_swarm.agents.model import Reply, ToolCall
from f9_swarm.agents.runs import Run, RunStore
from f9_swarm.agents.tools import Tools


class FakeModel:
    """Stand-in for `ModelClient` that returns scripted replies and records what it was sent."""

    n_ctx = 1000

    def __init__(self, replies: list[Reply]) -> None:
        self.replies = replies
        self.sent: list[list[dict]] = []

    def chat(self, messages: list[dict], tools: list[dict]) -> Reply:
        self.sent.append([dict(message) for message in messages])
        return self.replies.pop(0)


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


def test_compaction_kicks_in_over_budget(tmp_path, store):
    big = Reply(tool_calls=[ToolCall("c1", "read_file", json.dumps({"path": "big.txt"}))], prompt_tokens=900)
    (tmp_path / "big.txt").write_text("x" * 5000)
    filler = [Reply(tool_calls=[ToolCall(f"f{i}", "list_dir", "{}")], prompt_tokens=100) for i in range(4)]
    model = FakeModel([big, *filler, Reply(content="Done.", prompt_tokens=900)])
    run = new_run(tmp_path)
    Agent(run, model, Tools(tmp_path, "read"), store, AgentConfig(compact_at=0.5)).execute()
    assert ELIDED in run.messages[3]["content"]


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
    assert AgentConfig(max_turns="3").max_turns == 3


def test_compact_shortens_old_messages_once():
    messages = [
        {"role": "system", "content": "s"},
        {"role": "user", "content": "u" * 1000},
        {"role": "assistant", "content": "", "reasoning_content": "r"},
        {"role": "tool", "tool_call_id": "1", "content": "y" * 1000},
        {"role": "tool", "tool_call_id": "2", "content": "short"},
        *[{"role": "user", "content": "z" * 1000} for _ in range(6)],
    ]
    assert compact(messages) == 2
    assert "reasoning_content" not in messages[2]
    assert messages[3]["content"] == f"{'y' * 300}\n{ELIDED}"
    assert messages[1]["content"] == "u" * 1000
    assert messages[-1]["content"] == "z" * 1000
    assert compact(messages) == 0


def test_preview():
    assert preview('{"path": "a.py", "offset": 3}') == "path='a.py', offset=3"
    assert preview(json.dumps({"path": "a.py", "content": "x" * 50})) == "path='a.py', content=<50 chars>"
    assert preview(json.dumps({"command": "echo 1\necho 2"})) == "command='echo 1'..."
    assert preview("not json") == "not json"


def test_system_prompt_names_mode_and_tools(tmp_path):
    prompt = system_prompt(tmp_path, "write")
    assert f"Working directory: {tmp_path}." in prompt
    assert 'Permission mode "write"' in prompt
    assert (
        "Tools available: read_file, list_dir, glob, grep, outline, find_module, git, write_file, edit_file." in prompt
    )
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
    assert model.sent[-1][-1]["role"] == "user"  # the report was asked for without tools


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
