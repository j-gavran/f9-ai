"""Stand-in for `claude -p --output-format stream-json`: prints a scripted session as stream events.

It writes its arguments to $FAKE_CLAUDE_ARGS, and $FAKE_CLAUDE_END picks the ending: success (default),
error (a failed result), crash (no result, an error on stderr and exit code 1), limit (the login's usage limit met,
as Claude Code tells it: a rejected rate_limit_event, then a result that says so), limit-text (the result alone),
limit-crash (no result, the limit on stderr) or rejected-done (a rejected rate_limit_event, and a session that ends
well all the same).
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
    if "--json-schema" in sys.argv:
        # A single-shot call: one result, with the answer of $FAKE_CLAUDE_OUTPUT as its structured output.
        if end == "crash":
            sys.stderr.write("Error: not logged in\n")
            sys.exit(1)
        output = json.loads(os.environ.get("FAKE_CLAUDE_OUTPUT", "{}"))
        usage = {
            "input_tokens": 2,
            "cache_creation_input_tokens": 1300,
            "cache_read_input_tokens": 0,
            "output_tokens": 90,
        }
        result = {"type": "result", "subtype": "success", "is_error": False, "total_cost_usd": 0.0004}
        emit({**result, "usage": usage, "result": json.dumps(output), "structured_output": output})
        sys.exit(0)
    if end == "crash":
        sys.stderr.write("Error: not logged in\n")
        sys.exit(1)
    if end == "limit-crash":
        sys.stderr.write("Error: Claude AI usage limit reached\n")
        sys.exit(1)
    emit({"type": "system", "subtype": "init", "session_id": "s1"})
    # One turn with a text block and a tool call, streamed as two events with the same message id.
    # Every event of a response carries its usage, as Claude Code streams them.
    first = {"input_tokens": 30, "cache_creation_input_tokens": 800, "cache_read_input_tokens": 0, "output_tokens": 40}
    emit(
        {
            "type": "assistant",
            "message": {"id": "msg1", "content": [{"type": "text", "text": "Looking."}], "usage": first},
        }
    )
    tool = {"type": "tool_use", "id": "t1", "name": "Grep", "input": {"pattern": "def main"}}
    emit({"type": "assistant", "message": {"id": "msg1", "content": [tool], "usage": first}})
    result = {"type": "tool_result", "tool_use_id": "t1", "content": [{"type": "text", "text": "cli.py:12"}]}
    emit({"type": "user", "message": {"content": [result]}})
    emit({"type": "assistant", "message": {"id": "msg2", "content": [{"type": "text", "text": "main is in cli.py."}]}})
    usage = {
        "input_tokens": 40,
        "cache_creation_input_tokens": 900,
        "cache_read_input_tokens": 12000,
        "output_tokens": 75,
    }
    if end in ("limit", "rejected-done"):
        info = {"status": "rejected", "resetsAt": 1800000000, "rateLimitType": "five_hour", "isUsingOverage": False}
        emit({"type": "rate_limit_event", "rate_limit_info": info, "uuid": "u1", "session_id": "s1"})
    if end in ("limit", "limit-text"):
        said = "You've hit your limit · resets 3am (Europe/Ljubljana)"
        emit({"type": "result", "subtype": "success", "is_error": True, "result": said, "usage": usage})
    elif end == "error":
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
