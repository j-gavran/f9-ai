"""Stand-in for `claude -p --output-format stream-json`: prints a scripted session as stream events.

It writes its arguments to $FAKE_CLAUDE_ARGS, and $FAKE_CLAUDE_END picks the ending: success (default),
error (a failed result) or crash (no result, an error on stderr and exit code 1).
"""

import json
import os
import sys


def emit(event):
    sys.stdout.write(json.dumps(event) + "\n")
    sys.stdout.flush()


if __name__ == "__main__":
    with open(os.environ["FAKE_CLAUDE_ARGS"], "w") as f:
        json.dump(sys.argv[1:], f)
    end = os.environ.get("FAKE_CLAUDE_END", "success")
    if end == "crash":
        sys.stderr.write("Error: not logged in\n")
        sys.exit(1)
    emit({"type": "system", "subtype": "init", "session_id": "s1"})
    # One turn with a text block and a tool call, streamed as two events with the same message id.
    emit({"type": "assistant", "message": {"id": "msg1", "content": [{"type": "text", "text": "Looking."}]}})
    tool = {"type": "tool_use", "id": "t1", "name": "Grep", "input": {"pattern": "def main"}}
    emit({"type": "assistant", "message": {"id": "msg1", "content": [tool]}})
    result = {"type": "tool_result", "tool_use_id": "t1", "content": [{"type": "text", "text": "cli.py:12"}]}
    emit({"type": "user", "message": {"content": [result]}})
    emit({"type": "assistant", "message": {"id": "msg2", "content": [{"type": "text", "text": "main is in cli.py."}]}})
    usage = {
        "input_tokens": 40,
        "cache_creation_input_tokens": 900,
        "cache_read_input_tokens": 12000,
        "output_tokens": 75,
    }
    if end == "error":
        emit({"type": "result", "subtype": "error_max_budget_usd", "is_error": True, "result": "", "usage": usage})
    else:
        emit(
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "result": "main is in cli.py.",
                "total_cost_usd": 0.0042,
                "usage": usage,
                "num_turns": 2,
            }
        )
