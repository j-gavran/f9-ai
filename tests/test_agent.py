import json
from pathlib import Path

import pytest

from local_agents import runs
from local_agents.agent import ELIDED, STEP_LIMIT, Agent, compact, preview, system_prompt
from local_agents.model import Reply, ToolCall
from local_agents.runs import Run
from local_agents.tools import Tools


class FakeModel:
    """Stand-in for `ModelClient` that returns scripted replies and records what it was sent."""

    n_ctx = 1000

    def __init__(self, replies: list[Reply]) -> None:
        self.replies = replies
        self.sent: list[list[dict]] = []

    def chat(self, messages: list[dict], tools: list[dict]) -> Reply:
        self.sent.append([dict(message) for message in messages])
        return self.replies.pop(0)


@pytest.fixture(autouse=True)
def runs_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(runs, "RUNS_DIR", tmp_path / "runs")
    return tmp_path / "runs"


def new_run(workdir: Path, mode: str = "read") -> Run:
    return Run.new("Look around.", mode, workdir, system_prompt(workdir, mode))


def test_loop_runs_tools_nudges_and_finishes(tmp_path, runs_dir):
    model = FakeModel(
        [
            Reply(reasoning="hmm", tool_calls=[ToolCall("c1", "list_dir", "{}")], prompt_tokens=10),
            Reply(content="", finish_reason="stop"),
            Reply(content="All done.", finish_reason="stop"),
        ]
    )
    run = new_run(tmp_path)
    final = Agent(run, model, Tools(tmp_path, "read"), max_steps=5).execute()

    assert final == "All done."
    assert (run.status, run.steps, run.tool_calls) == ("done", 3, 1)
    roles = [message["role"] for message in run.messages]
    assert roles == ["system", "user", "assistant", "tool", "assistant", "user", "assistant"]
    assert run.messages[2]["reasoning_content"] == "hmm"
    assert run.messages[2]["tool_calls"][0]["function"] == {"name": "list_dir", "arguments": "{}"}
    assert run.messages[3]["tool_call_id"] == "c1"
    assert run.messages[3]["content"].startswith(f"{tmp_path}:")
    saved = json.loads((runs_dir / f"{run.id}.json").read_text())
    assert saved["status"] == "done"
    assert Run.load(run.id[:15]).final == "All done."


def test_step_limit_asks_for_a_report_without_tools(tmp_path):
    looping = [Reply(tool_calls=[ToolCall(f"c{i}", "list_dir", "{}")]) for i in range(2)]
    model = FakeModel([*looping, Reply(content="Unfinished.")])
    run = new_run(tmp_path)
    final = Agent(run, model, Tools(tmp_path, "read"), max_steps=2).execute()

    assert final == "Unfinished."
    assert run.status == "max_steps"
    assert model.sent[-1][-1] == {"role": "user", "content": STEP_LIMIT}


def test_resume_appends_to_the_same_transcript(tmp_path):
    run = new_run(tmp_path)
    run.save()
    loaded = Run.load(run.id)
    assert loaded == run
    with pytest.raises(ValueError, match="matches 0 runs"):
        Run.load("19990101")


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
    assert "Tools available: read_file, list_dir, glob, grep, write_file, edit_file." in prompt
    assert "No tools." in system_prompt(tmp_path, "none")
    assert prompt.isascii()
