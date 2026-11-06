import pytest
from test_crew import ROLES, STAFF, add_task, finish, make_swarm
from test_teamwork import Direct

from f9_swarm.agents.tools import ToolsConfig
from f9_swarm.swarm.board import BoardError
from f9_swarm.swarm.crew import message_line
from f9_swarm.swarm.hub import _route
from f9_swarm.swarm.powers import Actor, Forbidden
from f9_swarm.swarm.tools import SwarmTools

ADMIN = Actor("admin", "admin")


@pytest.fixture
def team(config_file, tmp_path, monkeypatch):
    """Return a hub with three workers and a dispatcher."""
    hub = make_swarm(
        config_file, tmp_path, monkeypatch, {**ROLES, **STAFF}, {"worker": ("m", 3), "dispatcher": ("m", 1)}
    )
    yield hub
    hub.board.close()


def at_work(hub):
    """Start a task, and return it, its agent and another worker."""
    task = add_task(hub, "Find the NaN")
    hub.crew.schedule()
    agent = hub.board.get_task(task)["assignee"]
    other = next(name for name in ("worker-1", "worker-2", "worker-3") if name != agent)
    return task, Actor(agent, "member"), Actor(other, "member")


def test_an_agent_answers_the_messages_to_it_before_it_reports(team):
    task, agent, other = at_work(team)
    asked = team.message(other, {"to": agent.name, "body": "Which loss do you check?"})
    with pytest.raises(BoardError, match="Answer the messages that wait for you first") as refused:
        finish(team, task)
    assert f"- #{asked} from {other.name}: Which loss do you check?" in str(refused.value)
    answer = team.message(agent, {"to": other.name, "body": "The focal loss.", "reply_to": asked})
    assert team.board.get_message(asked)["answer"] == answer
    assert team.board.get_message(answer)["reply_to"] == asked
    assert team.crew.unanswered(other.name) == []  # an answer needs no answer
    assert finish(team, task)["status"] == "review"


def test_a_report_made_for_an_agent_goes_in_while_its_messages_wait(team):
    task, agent, other = at_work(team)
    team.message(other, {"to": agent.name, "body": "Which loss do you check?"})
    assert finish(team, task, "failed", fallback=True)["status"] == "failed"
    [waiting] = team.crew.unanswered(agent.name)  # for its next task
    task = team.add_task(ADMIN, {"title": "Find the NaN again", "role": "worker", "to": agent.name})
    team.crew.schedule()
    assert team.board.get_task(task)["assignee"] == agent.name
    digest = team.crew.digest(agent, task)
    assert "Messages that wait for your answer: answer each with message" in digest
    assert f"- #{waiting['id']} from {other.name}: Which loss do you check?" in digest


def test_the_next_message_back_answers_and_an_answer_is_checked(team):
    _, agent, other = at_work(team)
    first = team.message(other, {"to": agent.name, "body": "Which loss?"})
    second = team.message(other, {"to": agent.name, "body": "And which epoch?"})
    back = team.message(agent, {"to": other.name, "body": "The focal loss, at epoch 3."})  # no reply_to
    assert team.board.get_message(back)["reply_to"] == second  # it answers the latest of them
    assert [team.board.get_message(found)["answer"] for found in (first, second)] == [back, back]
    again = team.message(agent, {"to": other.name, "body": "Did that help?"})
    assert team.board.get_message(again)["reply_to"] is None  # nothing waited: a new question
    assert [found["id"] for found in team.crew.unanswered(other.name)] == [again]
    third = Actor(
        next(name for name in ("worker-1", "worker-2", "worker-3") if name not in (agent.name, other.name)), "member"
    )
    with pytest.raises(BoardError, match=f"Message #{first} is no message of {third.name} to you"):
        team.message(agent, {"to": third.name, "body": "Yes.", "reply_to": first})
    with pytest.raises(BoardError, match="A message goes to another agent"):
        team.message(agent, {"to": agent.name, "body": "Note to self."})
    with pytest.raises(Forbidden, match="may not nudge"):
        team.message(agent, {"to": other.name, "body": "Stop.", "kind": "instruction"})
    told = team.message(
        Actor("dispatcher-1", "staff"), {"to": agent.name, "body": "Take #7 next.", "kind": "instruction"}
    )
    asked = team.board.message("admin", agent.name, "Report by noon.")
    assert [found["id"] for found in team.crew.unanswered(agent.name)] == [asked]  # an instruction waits for nothing
    assert told not in [found["id"] for found in team.board.waiting_messages()]
    team.retire(ADMIN, other.name, "Done.")
    assert [found["id"] for found in team.crew.unanswered(other.name)] == [again]
    late = team.message(third, {"to": agent.name, "body": "Can you share the log?"})
    team.retire(ADMIN, third.name, "Done.")
    assert late not in [found["id"] for found in team.crew.unanswered(agent.name)]  # its sender is gone


def test_an_agent_hears_its_messages_and_is_reminded_of_those_that_wait(team):
    task, agent, other = at_work(team)
    asked = team.message(other, {"to": agent.name, "body": "Which loss?"})
    news = team.crew.heartbeat(agent, {"task": task, "turns": 1})["messages"]
    assert news[0] == (
        f"[message #{asked} from {other.name}] Which loss?\n(Answer it before you report: message to {other.name} "
        f"with reply_to {asked}.)"
    )

    def reminders(turns):
        news = team.crew.heartbeat(agent, {"task": task, "turns": turns})["messages"]
        return [line for line in news if "wait for your answer" in line]

    assert reminders(4) == []
    assert reminders(5) == [
        "[hub] 1 message(s) wait for your answer, which you send before you report, with message and reply_to:\n"
        f"- #{asked} from {other.name}: Which loss?"
    ]
    lines = [
        message_line(
            {"id": 4, "sender": "w", "recipient": "x", "body": "The focal one.", "kind": "message", "reply_to": 3}
        ),
        message_line(
            {"id": 5, "sender": "d", "recipient": "x", "body": "Take #7.", "kind": "instruction", "reply_to": None}
        ),
        message_line(
            {"id": 6, "sender": "m", "recipient": "x", "body": "I hid #9.", "kind": "notice", "reply_to": None}
        ),
        message_line(
            {"id": 7, "sender": "d", "recipient": "all", "body": "Merge first.", "kind": "message", "reply_to": None}
        ),
    ]
    assert lines == [
        "[w answers your message #3 in #4] The focal one.",
        "[instruction from d] Take #7.",
        "[notice from m] I hid #9.",
        "[message from d to all] Merge first.",
    ]


def test_the_tools_send_answers_and_read_the_conversations(team):
    task, agent, other = at_work(team)
    asked = team.message(other, {"to": agent.name, "body": "Which loss?"})
    tools = SwarmTools(team.directory, "none", ToolsConfig(), Direct(team, agent), team.board.get_task(task))
    assert tools.at_end("message")  # an answer may still go out when the report is due
    assert tools.call("messages", "{}") == f"#{asked} {other.name} to {agent.name}, waits for your answer: Which loss?"
    sent = tools.call("message", f'{{"to": "{other.name}", "text": "The focal one.", "reply_to": {asked}}}')
    assert sent == f"Sent message #{asked + 1} to {other.name}."
    assert tools.call("messages", "{}").splitlines() == [
        f"#{asked} {other.name} to {agent.name}: Which loss?",
        f"#{asked + 1} {agent.name} to {other.name}, answers #{asked}: The focal one.",
    ]


def test_the_conversations_count_their_messages_and_what_waits(team):
    _, agent, other = at_work(team)
    team.message(other, {"to": agent.name, "body": "Which loss?"})
    team.message(other, {"to": agent.name, "body": "And the epoch?"})
    shout = team.message(Actor("dispatcher-1", "staff"), {"to": "all", "body": "Merge first."})
    viewer = Actor("viewer", "viewer")
    found = _route(team, viewer, "GET", "/api/conversations", {}, {})
    assert [(entry["people"], entry["count"], entry["waiting"], entry["latest"]["id"]) for entry in found] == [
        (["dispatcher-1", "all"], 1, 0, shout),
        (sorted([agent.name, other.name]), 2, 2, shout - 1),
    ]
    mine = _route(team, agent, "GET", "/api/conversations", {"with": "dispatcher-1"}, {})
    assert [entry["people"] for entry in mine] == [sorted([agent.name, other.name])]  # an agent sees its own
    between = _route(team, viewer, "GET", "/api/messages", {"with": agent.name, "and": other.name}, {})
    assert [message["body"] for message in between] == ["And the epoch?", "Which loss?"]
    assert _route(team, viewer, "GET", "/api/state", {}, {})["messages_waiting"] == 2
