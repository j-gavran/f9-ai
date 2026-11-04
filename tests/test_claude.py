import json
import stat
import sys
from pathlib import Path

import pytest

from f9_swarm.agents.agent import system_prompt
from f9_swarm.agents.claude import ClaudeConfig, ClaudeModel, ClaudeSession, session_command
from f9_swarm.agents.runs import Run, RunStore

FAKE_CLAUDE = Path(__file__).with_name("fake_claude.py")
MODEL = ClaudeModel(name="haiku", family="claude", id="claude-test")


@pytest.fixture
def claude(tmp_path, monkeypatch):
    """Return a `ClaudeConfig` whose command is the fake, and the file the fake writes its arguments to."""
    command = tmp_path / "claude"
    command.write_text(f'#!/bin/sh\nexec {sys.executable} {FAKE_CLAUDE} "$@"\n')
    command.chmod(command.stat().st_mode | stat.S_IEXEC)
    arguments = tmp_path / "arguments.json"
    monkeypatch.setenv("FAKE_CLAUDE_ARGS", str(arguments))
    return ClaudeConfig(command=str(command), budget_usd=0.5), arguments


def new_run(workdir: Path, mode: str = "read") -> Run:
    return Run.new("Where is main?", mode, workdir, system_prompt(workdir, mode))


def test_the_session_is_confined_to_the_tools_of_its_mode():
    config = ClaudeConfig()
    read = session_command(config, MODEL, "read", "medium")
    assert read[read.index("--tools") + 1] == "Read,Glob,Grep"
    assert read[read.index("--allowedTools") + 1] == "Read,Glob,Grep"
    assert read[read.index("--model") + 1] == "claude-test"
    assert read[read.index("--effort") + 1] == "medium"
    assert read[read.index("--max-budget-usd") + 1] == "1"
    assert {"--restricted", "--strict-mcp-config", "--no-session-persistence"} <= set(read)
    assert read[read.index("--permission-prompts") + 1] == "none"
    full = session_command(config, MODEL, "full", None)
    assert "Bash" in full[full.index("--tools") + 1]
    assert "Bash(git push *)" in full
    assert "--effort" not in full
    none = session_command(config, MODEL, "none", None)
    assert none[none.index("--tools") + 1] == ""
    assert "--allowedTools" not in none


def test_a_session_is_recorded_like_a_local_run(claude, tmp_path):
    config, arguments = claude
    store = RunStore(tmp_path / "runs")
    run = new_run(tmp_path)
    final = ClaudeSession(config, MODEL, "low").execute(run, store)

    assert final == "main is in cli.py."
    assert json.loads(arguments.read_text())[-1] == "Where is main?"
    assert (run.status, run.turns, run.tool_calls) == ("done", 2, 1)
    roles = [message["role"] for message in run.messages]
    assert roles == ["system", "user", "assistant", "tool", "assistant"]
    assert run.messages[2]["content"] == "Looking."
    assert run.messages[2]["tool_calls"][0]["function"] == {"name": "Grep", "arguments": '{"pattern": "def main"}'}
    assert run.messages[3] == {"role": "tool", "tool_call_id": "t1", "content": "cli.py:12"}
    assert (run.prompt_tokens, run.cached_tokens, run.completion_tokens) == (940, 12000, 75)
    assert run.cost_usd == 0.0042
    assert store.load(run.id).final == "main is in cli.py."


def test_a_failed_session_raises(claude, tmp_path, monkeypatch):
    config, _ = claude
    store = RunStore(tmp_path / "runs")
    monkeypatch.setenv("FAKE_CLAUDE_END", "error")
    run = new_run(tmp_path)
    with pytest.raises(RuntimeError, match="error_max_budget_usd"):
        ClaudeSession(config, MODEL).execute(run, store)
    assert run.status == "error"
    monkeypatch.setenv("FAKE_CLAUDE_END", "crash")
    with pytest.raises(RuntimeError, match="not logged in"):
        ClaudeSession(config, MODEL).execute(new_run(tmp_path), store)
