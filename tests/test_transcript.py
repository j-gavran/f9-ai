from f9_ai.agents.runs import Run
from f9_ai.agents.transcript import RUN_ID, run_events


def test_a_transcript_is_a_timeline_of_turns_and_tool_outputs():
    run = Run(id="20261104-100000-done", created="", mode="full", workdir="/w", host="a", status="done", messages=[])
    run.messages = [
        {"role": "system", "content": "prompt"},
        {"role": "user", "content": "Fix the tests."},
        {
            "role": "assistant",
            "content": "",
            "reasoning_content": "look first",
            "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "bash", "arguments": '{"command": "pytest"}'}}
            ],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "[exit code 0]\n3 passed"},
        {"role": "assistant", "content": "All fixed."},
    ]
    events = run_events(run)
    assert [event["kind"] for event in events] == ["user", "assistant", "tool", "assistant"]  # the prompt left out
    assert (
        events[1]["calls"] == [{"name": "bash", "preview": "command='pytest'", "arguments": '{"command": "pytest"}'}]
        and events[1]["reasoning"] == "look first"
    )
    assert events[2] == {"kind": "tool", "name": "bash", "output": "[exit code 0]\n3 passed", "length": 22}
    assert (events[3]["turn"], events[3]["text"]) == (2, "All fixed.")
    assert RUN_ID.match(run.id) and not RUN_ID.match("../etc")
