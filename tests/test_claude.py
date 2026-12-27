import json
import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from f9_ai.agents.agent import Directive, system_prompt
from f9_ai.agents.claude import (
    ClaudeConfig,
    ClaudeModel,
    ClaudeSession,
    SessionOptions,
    UsageLimit,
    note_hook,
    session_command,
)
from f9_ai.agents.runs import Run, RunStore

FAKE_CLAUDE = Path(__file__).with_name("fake_claude.py")
MODEL = ClaudeModel(name="haiku", family="claude", id="claude-test")
OPUS = ClaudeModel(
    name="opus", family="claude-opus", id="claude-test", input_usd=5.0, output_usd=25.0, cache_read_usd=0.5
)
SECOND = (110 * 5.0 + 800 * 0.5 + 20 * 25.0) / 1e6  # what the second turn of the fake costs on it


@pytest.fixture
def claude(tmp_path, monkeypatch):
    """Return a `ClaudeConfig` whose command is the fake, and the file the fake writes its arguments to."""
    command = tmp_path / "claude"
    command.write_text(f'#!/bin/sh\nexec {sys.executable} {FAKE_CLAUDE} "$@"\n')
    command.chmod(command.stat().st_mode | stat.S_IEXEC)
    arguments = tmp_path / "arguments.json"
    monkeypatch.setenv("FAKE_CLAUDE_ARGS", str(arguments))
    monkeypatch.setenv("FAKE_CLAUDE_PROMPT", str(tmp_path / "prompt.txt"))  # what it read on its input
    return ClaudeConfig(command=str(command), run_usd=0.5), arguments


def new_run(workdir: Path, mode: str = "read") -> Run:
    return Run.new("Where is main?", mode, workdir, system_prompt(workdir, mode))


def test_the_session_is_confined_to_the_tools_of_its_mode():
    config = ClaudeConfig()
    read = session_command(config, MODEL, "read", "medium")
    # Bash for the read-only git commands alone; the web tools in every mode with tools.
    assert read[read.index("--tools") + 1] == "Read,Glob,Grep,WebSearch,WebFetch,Bash"
    allowed = read[read.index("--allowedTools") + 1].split(",")
    assert allowed[:5] == ["Read", "Glob", "Grep", "WebSearch", "WebFetch"] and "Bash" not in allowed
    assert {"Bash(git show *)", "Bash(git diff *)", "Bash(git status)"} <= set(allowed)
    assert not any("push" in name or "branch" in name or "commit" in name for name in allowed)
    assert read[read.index("--model") + 1] == "claude-test"
    bare = session_command(config, MODEL, "read", "medium", SessionOptions(leave=["WebSearch"]))
    assert bare[bare.index("--tools") + 1] == "Read,Glob,Grep,WebFetch,Bash"  # such as on a model of F9 AI's own
    assert "WebSearch" not in bare[bare.index("--allowedTools") + 1].split(",")
    assert read[read.index("--effort") + 1] == "medium"
    assert "--max-budget-usd" not in read  # claude.run_usd 0: no cap of its own
    capped = session_command(ClaudeConfig(run_usd=2.5), MODEL, "read", None)
    assert capped[capped.index("--max-budget-usd") + 1] == "2.5"
    assert {"--restricted", "--strict-mcp-config", "--no-session-persistence"} <= set(read)
    assert read[read.index("--permission-prompts") + 1] == "none"
    full = session_command(config, MODEL, "full", None)
    assert "Bash" in full[full.index("--tools") + 1]
    assert "Bash(git push *)" in full
    assert "--effort" not in full
    none = session_command(config, MODEL, "none", None)
    assert none[none.index("--tools") + 1] == ""
    assert "--allowedTools" not in none


def test_webfetch_reads_every_site_some_domains_or_none_as_the_config_says():
    def tools(domains):
        command = session_command(ClaudeConfig(web_domains=domains), MODEL, "full", None)
        return command[command.index("--tools") + 1].split(","), command[command.index("--allowedTools") + 1].split(",")

    named, allowed = tools(["*"])  # bare WebFetch: every site, and the sandbox's network stays closed to Bash
    assert {"WebSearch", "WebFetch"} <= set(named) and {"WebSearch", "WebFetch"} <= set(allowed)
    named, allowed = tools(["arxiv.org", "*.cern.ch"])
    assert "WebFetch" in named and "WebFetch" not in allowed
    assert {"WebFetch(domain:arxiv.org)", "WebFetch(domain:*.cern.ch)", "WebSearch"} <= set(allowed)
    named, allowed = tools([])
    assert "WebFetch" not in named and not any(name.startswith("WebFetch") for name in allowed)
    assert "WebSearch" in named and "WebSearch" in allowed
    with pytest.raises(ValueError, match="web_domains must be a list"):
        ClaudeConfig(web_domains="*")


def test_a_session_is_recorded_like_a_local_run(claude, tmp_path):
    config, arguments = claude
    store = RunStore(tmp_path / "runs")
    run = new_run(tmp_path)
    final = ClaudeSession(config, MODEL, "low").execute(run, store)

    assert final == "main is in cli.py."
    assert arguments.with_name("prompt.txt").read_text() == "Where is main?"  # on its input
    assert "Where is main?" not in json.loads(arguments.read_text())
    assert (run.status, run.turns, run.tool_calls) == ("done", 2, 1)
    roles = [message["role"] for message in run.messages]
    assert roles == ["system", "user", "assistant", "tool", "assistant"]
    assert run.messages[2]["content"] == "Looking."
    assert run.messages[2]["tool_calls"][0]["function"] == {"name": "Grep", "arguments": '{"pattern": "def main"}'}
    assert run.messages[3] == {"role": "tool", "tool_call_id": "t1", "content": "cli.py:12"}
    assert (run.prompt_tokens, run.cached_tokens, run.completion_tokens) == (940, 12000, 75)
    assert (run.compactions, run.read_s, run.write_s) == (1, 0.0, 2.5)  # its requests' time: it says no more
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


def test_a_session_at_its_logins_usage_limit_says_which_and_until_when(claude, tmp_path, monkeypatch):
    config, _ = claude
    store = RunStore(tmp_path / "runs")
    monkeypatch.setenv("FAKE_CLAUDE_END", "limit")  # Claude Code tells the limit met, then ends with what it says
    with pytest.raises(UsageLimit, match="You've hit your limit") as met:
        ClaudeSession(config, MODEL).execute(new_run(tmp_path), store)
    assert (met.value.window, met.value.resets, met.value.extra) == ("five_hour", 1800000000.0, False)  # refused
    monkeypatch.setenv("FAKE_CLAUDE_END", "limit-text")  # an older Claude Code, which says it in words alone
    with pytest.raises(UsageLimit) as met:
        ClaudeSession(config, MODEL).execute(new_run(tmp_path), store)
    assert (met.value.window, met.value.resets) == ("", 0.0)
    monkeypatch.setenv("FAKE_CLAUDE_END", "limit-crash")  # no result: what it said on stderr
    with pytest.raises(UsageLimit, match="usage limit reached"):
        ClaudeSession(config, MODEL).execute(new_run(tmp_path), store)
    monkeypatch.setenv("FAKE_CLAUDE_END", "rejected-done")  # a request refused, and the session ended well
    run = new_run(tmp_path)
    assert ClaudeSession(config, MODEL).execute(run, store) == "main is in cli.py." and run.status == "done"
    monkeypatch.setenv("FAKE_CLAUDE_END", "error")  # an end of its own, not a limit
    with pytest.raises(RuntimeError) as other:
        ClaudeSession(config, MODEL).execute(new_run(tmp_path), store)
    assert not isinstance(other.value, UsageLimit)


def test_a_session_on_extra_usage_pays_what_its_options_allow_and_stops_there(claude, tmp_path, monkeypatch):
    config, _ = claude
    store = RunStore(tmp_path / "runs")
    monkeypatch.setenv("FAKE_CLAUDE_END", "overage")  # its first turn on the subscription; then the 5 hours are spent
    run = new_run(tmp_path)  # of its user's own, outside the swarm: no cap of its own
    assert ClaudeSession(config, OPUS).execute(run, store) == "main is in cli.py."
    assert run.extra_usd == pytest.approx(SECOND) and run.cost_usd == 0.0042  # its second turn alone, paid so
    run = new_run(tmp_path)
    assert ClaudeSession(config, OPUS, options=SessionOptions(extra_usd=1.0)).execute(run, store) != ""
    assert run.extra_usd == pytest.approx(SECOND) and store.load(run.id).extra_usd == pytest.approx(SECOND)
    run = new_run(tmp_path)
    with pytest.raises(UsageLimit, match=r"may pay \$0 of extra usage") as met:
        ClaudeSession(config, OPUS, options=SessionOptions(extra_usd=0.0)).execute(run, store)
    assert (met.value.window, met.value.resets, met.value.extra) == ("five_hour", 1800000000.0, True)
    assert run.extra_usd == 0.0 and run.turns == 1  # it stopped as Claude Code said that the requests are paid
    run = new_run(tmp_path)
    with pytest.raises(UsageLimit) as met:
        ClaudeSession(config, OPUS, options=SessionOptions(extra_usd=SECOND / 2)).execute(run, store)
    assert met.value.extra and SECOND / 2 <= run.extra_usd <= SECOND  # past it by the request it was in, at most
    monkeypatch.setenv("FAKE_CLAUDE_END", "overage-reset")  # the 5 hours reset after its second turn
    run = new_run(tmp_path)
    assert ClaudeSession(config, OPUS, options=SessionOptions(extra_usd=1.0)).execute(run, store) != ""
    assert run.turns == 3 and run.extra_usd == pytest.approx(SECOND)  # its third turn on the subscription again
    monkeypatch.setenv("FAKE_CLAUDE_END", "rejected-done")  # a limit met, with no extra usage: nothing paid
    run = new_run(tmp_path)
    assert ClaudeSession(config, OPUS, options=SessionOptions(extra_usd=0.0)).execute(run, store) != ""
    assert run.extra_usd == 0.0


def test_a_session_on_a_key_of_anthropics_api_pays_every_token(claude, tmp_path, monkeypatch):
    config, _ = claude
    store = RunStore(tmp_path / "runs")
    monkeypatch.setenv("FAKE_CLAUDE_END", "key")  # as its first event says
    run = new_run(tmp_path)
    assert ClaudeSession(config, OPUS, options=SessionOptions(extra_usd=1.0)).execute(run, store) != ""
    assert run.extra_usd == run.cost_usd == 0.0042  # all of it, as Claude Code counts it
    run = new_run(tmp_path)
    with pytest.raises(UsageLimit, match="key of Anthropic's API") as met:
        ClaudeSession(config, OPUS, options=SessionOptions(extra_usd=0.0)).execute(run, store)
    assert (met.value.window, met.value.resets, met.value.extra, run.turns) == ("", 0.0, True, 0)  # before a request


def test_the_board_comes_as_mcp_tools(tmp_path):
    options = SessionOptions(
        instructions="Be a worker.", mcp_config=tmp_path / "mcp.json", mcp_tools=["mcp__swarm__post"]
    )
    command = session_command(ClaudeConfig(), MODEL, "read", None, options)
    assert command[command.index("--mcp-config") + 1] == str(tmp_path / "mcp.json")
    allowed = command[command.index("--allowedTools") + 1]
    assert allowed.startswith("Read,Glob,Grep,WebSearch,WebFetch,mcp__swarm__post,Bash(git diff)")
    assert command[command.index("--tools") + 1] == "Read,Glob,Grep,WebSearch,WebFetch,Bash"  # built-in tools only
    assert command[command.index("--append-system-prompt") + 1] == "Be a worker."
    assert "--strict-mcp-config" in command  # no other MCP server than the board


def test_the_hub_can_stop_a_session(claude, tmp_path):
    config, _ = claude
    store = RunStore(tmp_path / "runs")
    run = new_run(tmp_path)
    turns = []

    def before_turn(run):
        turns.append(run.turns)
        return Directive(stop="Your budget is spent.")

    final = ClaudeSession(config, MODEL, before_turn=before_turn).execute(run, store)
    assert run.status == "stopped"
    assert final == "Stopped: Your budget is spent.\n\nLooking."
    assert turns == [1]


def test_a_session_reads_what_it_is_told_after_its_next_tool_once(claude, tmp_path):
    config, _ = claude
    notes = tmp_path / "it's a note.json"
    options = SessionOptions(notes=notes)
    told = [["Read the forum."], ["Read it now."]]  # the first not read yet: the second takes its place
    session = ClaudeSession(config, MODEL, None, options, lambda run: Directive(messages=told.pop(0) if told else []))
    session.execute(new_run(tmp_path), RunStore(tmp_path / "runs"))
    assert told == []
    hooks = note_hook(notes, "ask the daemon", tmp_path / "gate.txt")["hooks"]
    assert hooks["Stop"] == [{"hooks": [{"type": "command", "command": "ask the daemon"}]}]
    [hook] = hooks["PostToolUse"]
    [command] = hook["hooks"]

    def after_a_tool() -> str:
        return subprocess.run(["sh", "-c", command["command"]], capture_output=True, text=True, check=True).stdout

    said = {"hookEventName": "PostToolUse", "additionalContext": "Read it now."}
    assert json.loads(after_a_tool()) == {"hookSpecificOutput": said}
    assert after_a_tool() == ""  # and nothing after the next


def test_a_session_uses_no_tool_of_claude_code_while_its_gate_is_shut(tmp_path):
    gate = tmp_path / "a scratch" / "gate.txt"
    gate.parent.mkdir()
    [hook] = note_hook(tmp_path / "note.json", "true", gate)["hooks"]["PreToolUse"]
    held = [name for name in ("Read", "Grep", "Bash", "WebSearch", "WebFetch") if re.search(hook["matcher"], name)]
    assert held == ["Read", "Grep", "Bash", "WebSearch", "WebFetch"]
    for name in ("mcp__f9-ai__message", "mcp__f9-ai__bash", "ToolSearch"):  # ours see to it themselves
        assert not re.search(hook["matcher"], name)
    [command] = hook["hooks"]

    def before_a_tool() -> tuple[int, str]:
        done = subprocess.run(["sh", "-c", command["command"]], capture_output=True, text=True, check=False)
        return done.returncode, done.stderr

    assert before_a_tool() == (0, "")
    gate.write_text("Answer first.")
    assert before_a_tool() == (2, "Answer first.")  # which refuses the tool, and tells the model why
    gate.unlink()
    assert before_a_tool() == (0, "")


PRICED = ClaudeModel(name="haiku", family="claude", id="claude-test", input_usd=1.0, output_usd=5.0, cache_read_usd=0.1)


def test_a_session_stopped_before_its_result_is_metered_as_it_went(claude, tmp_path):
    config, arguments = claude
    run = new_run(tmp_path)
    written = []  # the tokens it wrote, as the meter had them at each turn

    def before_turn(run):
        written.append(run.completion_tokens)
        return Directive(stop="Your budget is spent." if run.turns == 2 else None)

    ClaudeSession(config, PRICED, before_turn=before_turn).execute(run, RunStore(tmp_path / "runs"))
    assert run.status == "stopped"
    # Its first response's tokens as its start gave them, then whole, as its end did before the second's turn.
    assert written == [1, 40] and "--include-partial-messages" in json.loads(arguments.read_text())
    assert (run.prompt_tokens, run.cached_tokens, run.completion_tokens) == (830, 0, 40)  # its first response
    assert run.cost_usd == round((830 * 1.0 + 40 * 5.0) / 1e6, 6)  # at the model's prices: no result said


def test_a_session_reads_anywhere_as_a_local_agent_does_and_writes_only_in_its_own_folders(tmp_path):
    config = ClaudeConfig()
    options = SessionOptions(write_dirs=["/tmp/scratch/t3/"])
    write = session_command(config, MODEL, "write", None, options, tmp_path)
    assert write[write.index("--add-dir") + 1] == "/"  # the file tools read the whole filesystem
    allowed = write[write.index("--allowedTools") + 1].split(",")
    assert f"Edit(/{tmp_path.resolve()}/**)" in allowed and "Edit(//tmp/scratch/t3/**)" in allowed  # and edit there
    assert "Edit" not in allowed and "Write" not in allowed  # an edit elsewhere needs a prompt, which is refused
    assert {"Edit", "Write"} <= set(write[write.index("--tools") + 1].split(","))
    assert write[write.index("--disallowedTools") + 1 :][:2] == ["Bash(git push *)", "Bash(sudo *)"]
    read = session_command(config, MODEL, "read", None, options, tmp_path)
    assert read[read.index("--add-dir") + 1] == "/"
    assert not any(name.startswith("Edit") for name in read[read.index("--allowedTools") + 1].split(","))
    assert "--add-dir" not in session_command(config, MODEL, "none", None, options, tmp_path)  # no file tools


def test_a_task_longer_than_linux_takes_as_an_argument_goes_whole_on_the_input(claude, tmp_path):
    config, arguments = claude
    task = "".join(f"Item {number}: a long briefing of an Admin with many items waiting.\n" for number in range(4000))
    assert len(task.encode()) > 131072  # Linux refuses one argument longer than 128 KiB with E2BIG
    run = Run.new(task, "read", tmp_path, system_prompt(tmp_path, "read"))
    assert ClaudeSession(config, MODEL, "low").execute(run, RunStore(tmp_path / "runs")) == "main is in cli.py."
    assert arguments.with_name("prompt.txt").read_text() == task


def test_a_session_edits_in_the_working_directory_of_its_run_not_where_its_process_stands(claude, tmp_path):
    config, arguments = claude
    work = tmp_path / "worktree"
    work.mkdir()
    ClaudeSession(config, MODEL, "low").execute(new_run(work, "write"), RunStore(tmp_path / "runs"))
    given = json.loads(arguments.read_text())
    allowed = given[given.index("--allowedTools") + 1].split(",")
    assert [name for name in allowed if name.startswith("Edit")] == [f"Edit(/{work.resolve()}/**)"]
