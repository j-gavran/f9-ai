"""The transcript of a run as a timeline, for the website: the task, the model's turns with their tool calls, and the
tool outputs, with those that compactions took out of the model's view.
"""

import re
from typing import Any

from f9_ai.agents.agent import preview
from f9_ai.agents.runs import Run
from f9_ai.agents.tools import truncate

RUN_ID = re.compile(r"^[\w.-]+$")  # the id of a run, as a file name it is safe to look up
MAX_SHOWN = 6000  # chars of a tool output or reasoning sent to the page


def run_events(run: Run) -> list[dict[str, Any]]:
    """Return the transcript as events for the timeline: tasks, model turns and tool outputs, with those that
    compactions took out of the model's view.
    """
    names = {}
    events: list[dict[str, Any]] = []
    turn = 0
    # The system prompt is the same for every run, and what compactions took out came after the task.
    for message in [*run.messages[1:2], *run.earlier, *run.messages[2:]]:
        role = message["role"]
        if role == "user":
            events.append({"kind": "user", "text": message["content"]})
        elif role == "assistant":
            turn += 1
            calls = []
            for call in message.get("tool_calls") or []:
                names[call["id"]] = call["function"]["name"]
                arguments = call["function"]["arguments"]
                shown = {"preview": preview(arguments), "arguments": truncate(arguments, MAX_SHOWN)}
                calls.append({"name": call["function"]["name"], **shown})
            reasoning = truncate(message.get("reasoning_content") or "", MAX_SHOWN)
            events.append(
                {"kind": "assistant", "turn": turn, "text": message["content"], "reasoning": reasoning, "calls": calls}
            )
        elif role == "tool":
            output = message["content"]
            name = names.get(message["tool_call_id"], "tool")
            events.append({"kind": "tool", "name": name, "output": truncate(output, MAX_SHOWN), "length": len(output)})
    return events


def with_lines(events: list[dict[str, Any]], lines: list[list[Any]]) -> list[dict[str, Any]]:
    """Return `events` of a run with `lines` of its log between them, each after as many events as it says."""
    found = []
    for count, event in enumerate(events, 1):
        found.append(event)
        found.extend({"kind": "harness", "text": text} for before, text in lines if before == count)
    return found
