import pytest
from test_crew import ADMIN, Direct, finish, make_swarm, start

from f9_ai.agents.tools import ToolsConfig
from f9_ai.swarm.board import BoardError
from f9_ai.swarm.crew import message_line
from f9_ai.swarm.hub import route
from f9_ai.swarm.powers import Actor, Forbidden
from f9_ai.swarm.tools import SwarmTools


@pytest.fixture
def team(config_file, tmp_path, monkeypatch):
    """Return a hub whose Admin starts agents on Claude, which needs no slot."""
    hub = make_swarm(config_file, tmp_path, monkeypatch, {"admin": {"model": "claude"}, "models": ["claude"]})
    yield hub
    hub.board.close()


def at_work(hub):
    """Start three agents, each on its task, and return the first one's task and the three agents."""
    tasks = [start(hub, title, model="claude") for title in ("Find the NaN", "Check the loader", "Read the logs")]
    assert hub.crew.schedule() == tasks
    return tasks[0], *(Actor(hub.board.get_task(task)["assignee"], "agent") for task in tasks)


def test_an_agent_answers_the_messages_to_it_before_it_reports(team):
    task, agent, other, _ = at_work(team)
    asked = team.message(other, {"to": agent.name, "body": "Which loss do you check?"})
    with pytest.raises(BoardError, match="Answer the messages that wait for you first") as refused:
        finish(team, task)
    assert f"- #{asked} from {other.name}: Which loss do you check?" in str(refused.value)
    answer = team.message(agent, {"to": other.name, "body": "The focal loss.", "reply_to": asked})
    assert team.board.get_message(asked)["answer"] == answer
    assert team.board.get_message(answer)["reply_to"] == asked
    assert team.crew.unanswered(other.name) == []  # an answer needs no answer
    assert finish(team, task)["status"] == "done"


def test_a_report_made_for_an_agent_goes_in_while_its_messages_wait_whose_sender_hears_when_it_retires(team):
    task, agent, other, _ = at_work(team)
    asked = team.message(other, {"to": agent.name, "body": "Which loss do you check?"})
    assert finish(team, task, "failed", fallback=True)["status"] == "failed"
    assert [found["id"] for found in team.crew.unanswered(agent.name)] == [asked]
    team.retire_done()  # its task is over: the Admin starts a new agent for a new task
    assert team.board.actor(agent.name)["status"] == "retired" and team.crew.unanswered(agent.name) == []
    [notice] = [found for found in team.board.messages(other.name) if found["sender"] == "hub"]
    assert notice["body"] == f"{agent.name} retired before it answered your message #{asked}: it no longer exists."


def test_an_agent_finds_in_its_digest_the_messages_sent_to_it_before_it_started(team):
    first, second = start(team, "Find the NaN", model="claude"), start(team, "Check the loader", model="claude")
    agent, sender = (Actor(team.board.get_task(task)["assignee"], "agent") for task in (first, second))
    asked = team.message(sender, {"to": agent.name, "body": "Which loss do you check?"})
    team.crew.schedule()
    digest = team.crew.digest(agent, first)
    assert "Messages that wait for your answer: answer each with message" in digest
    assert f"- #{asked} from {sender.name}: Which loss do you check?" in digest


def test_the_next_message_back_answers_and_an_answer_is_checked(team):
    _, agent, other, third = at_work(team)
    first = team.message(other, {"to": agent.name, "body": "Which loss?"})
    second = team.message(other, {"to": agent.name, "body": "And which epoch?"})
    back = team.message(agent, {"to": other.name, "body": "The focal loss, at epoch 3."})  # no reply_to
    assert team.board.get_message(back)["reply_to"] == second  # it answers the latest of them
    assert [team.board.get_message(found)["answer"] for found in (first, second)] == [back, back]
    again = team.message(agent, {"to": other.name, "body": "Did that help?"})
    assert team.board.get_message(again)["reply_to"] is None  # nothing waited: a new question
    assert [found["id"] for found in team.crew.unanswered(other.name)] == [again]
    with pytest.raises(BoardError, match=f"Message #{first} is no message of {third.name} to you"):
        team.message(agent, {"to": third.name, "body": "Yes.", "reply_to": first})
    with pytest.raises(BoardError, match="A message goes to another agent"):
        team.message(agent, {"to": agent.name, "body": "Note to self."})
    with pytest.raises(Forbidden, match="Only the Admin writes to all the agents at once"):
        team.message(agent, {"to": "all", "body": "Stop."})
    asked = team.board.message("admin", agent.name, "Report by noon.")
    assert [found["id"] for found in team.crew.unanswered(agent.name)] == [asked]
    team.retire("hub", other.name, "Its task is over.")
    assert team.crew.unanswered(other.name) == []  # a retired agent never answers: nothing waits for it
    late = team.message(third, {"to": agent.name, "body": "Can you share the log?"})
    team.retire("hub", third.name, "Its task is over.")
    assert late not in [found["id"] for found in team.crew.unanswered(agent.name)]  # its sender is gone


def test_a_retired_agent_gets_no_messages_and_the_senders_of_those_that_waited_for_it_hear_so(team):
    task, agent, other, third = at_work(team)
    asked = team.message(ADMIN, {"to": agent.name, "body": "Which loss?"})
    later = team.message(other, {"to": agent.name, "body": "And the epoch?"})
    team.message(third, {"to": agent.name, "body": "Which batch?"})
    team.retire("hub", third.name, "Its task is over.")  # which hears of nothing, as it is gone too
    viewer = Actor("viewer", "viewer")
    assert route(team, viewer, "GET", "/api/state", {}, {})["messages_waiting"] == 3
    team.retire("hub", agent.name, "Its model left F9 AI's config.")  # its Admin hears of it
    assert route(team, viewer, "GET", "/api/state", {}, {})["messages_waiting"] == 0  # no mark of waiting on the site
    conversations = route(team, viewer, "GET", "/api/conversations", {}, {})
    assert [entry["waiting"] for entry in conversations if agent.name in entry["people"]] == [0, 0, 0]
    assert team.board.waiting_messages() == [] and team.crew.unanswered(agent.name) == []
    told = {found["recipient"]: found for found in team.board.messages("hub") if found["sender"] == "hub"}
    assert told[other.name]["kind"] == "notice" and told[other.name]["body"] == (
        f"{agent.name} retired before it answered your message #{later}: it no longer exists."
    )
    assert (
        told["admin"]["body"] == f"{agent.name} retired before it answered your message #{asked}: it no longer exists."
    )
    [item] = [item for item in team.board.inbox() if item["kind"] == "retired"]
    assert item["subject"] == told["admin"]["body"] and item["agent"] == agent.name
    assert told[other.name]["id"] in [found["id"] for found in team.board.unseen(other.name)[0]]  # in its news
    assert third.name not in told
    for sender, to in ((other, agent.name), (ADMIN, agent.name), (ADMIN, f"t{task}")):
        with pytest.raises(BoardError, match=f"{agent.name} is retired and no longer exists: no message reaches it"):
            team.message(sender, {"to": to, "body": "Still there?"})
    done = team.message(ADMIN, {"to": other.name, "body": "Done?"})
    team.owner_retire(Actor("ann", "user"), other.name)  # by its owner, on the website
    notice = f"{other.name} retired before it answered your message #{done}: it no longer exists."
    assert team.board.messages("hub")[0]["body"] == notice
    assert [item["agent"] for item in team.board.inbox() if item["kind"] == "retired"] == [agent.name, other.name]


def test_an_agent_hears_its_messages_and_is_reminded_of_those_that_wait(team):
    task, agent, other, _ = at_work(team)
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
            {"id": 6, "sender": "m", "recipient": "x", "body": "I hid #9.", "kind": "notice", "reply_to": None}
        ),
        message_line(
            {"id": 7, "sender": "d", "recipient": "all", "body": "Merge first.", "kind": "message", "reply_to": None}
        ),
    ]
    assert lines == [
        "[w answers your message #3 in #4] The focal one.",
        "[notice from m] I hid #9.",
        "[message from d to all] Merge first.",
    ]


def test_the_tools_send_answers_and_read_the_conversations(team):
    task, agent, other, _ = at_work(team)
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
    _, agent, other, _ = at_work(team)
    team.message(other, {"to": agent.name, "body": "Which loss?"})
    team.message(other, {"to": agent.name, "body": "And the epoch?"})
    shout = team.message(ADMIN, {"to": "all", "body": "Merge first."})
    viewer = Actor("viewer", "viewer")
    found = route(team, viewer, "GET", "/api/conversations", {}, {})
    assert [(entry["people"], entry["count"], entry["waiting"], entry["latest"]["id"]) for entry in found] == [
        (["admin", "all"], 1, 0, shout),
        (sorted([agent.name, other.name]), 2, 2, shout - 1),
    ]
    mine = route(team, agent, "GET", "/api/conversations", {"with": "admin"}, {})
    assert [entry["people"] for entry in mine] == [sorted([agent.name, other.name])]  # an agent sees its own
    between = route(team, viewer, "GET", "/api/messages", {"with": agent.name, "and": other.name}, {})
    assert [message["body"] for message in between] == ["And the epoch?", "Which loss?"]
    assert route(team, viewer, "GET", "/api/state", {}, {})["messages_waiting"] == 2


def test_a_message_to_the_admin_waits_in_its_inbox_until_it_answers(team):
    _, agent, other, _ = at_work(team)
    asked = team.message(agent, {"to": "admin", "body": "Shall I also check\nthe data loader?"})
    [item] = team.board.inbox()
    assert (item["kind"], item["agent"]) == ("message", agent.name)
    assert item["subject"] == f"#{asked} from {agent.name}: Shall I also check the data loader?"
    team.message(ADMIN, {"to": other.name, "body": "Take the scheduler next."})
    assert len(team.board.inbox()) == 1  # a message to another agent answers nothing
    answer = team.message(ADMIN, {"to": agent.name, "body": "Yes.", "reply_to": asked})
    assert team.board.inbox() == []
    [resolved] = [item for item in team.board.inbox(resolved=True) if item["kind"] == "message"]
    assert resolved["resolution"] == f"answered in message #{answer}"


def test_an_agent_hears_of_the_posts_that_tag_its_exact_name(team):
    task, agent, other, third = at_work(team)
    tag = team.post(third, {"type": "question", "title": f"@{agent.name} which loss? and @{other.name}"})
    near = team.post(third, {"type": "finding", "title": f"Not for @{agent.name}0, a name it starts"})
    news = team.crew.heartbeat(agent, {"task": task, "turns": 1})["messages"]
    assert news[0].startswith(f"[{third.name} mentions you in #{tag}] @{agent.name} which loss?")
    assert not any(f"#{near}]" in line for line in news if "mentions you" in line)  # only its exact name
