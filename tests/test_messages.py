import pytest
from test_crew import ROLES, STAFF, add_task, finish, make_swarm
from test_teamwork import Direct

from f9_ai.agents.tools import ToolsConfig
from f9_ai.swarm.board import BoardError
from f9_ai.swarm.crew import message_line
from f9_ai.swarm.hub import route
from f9_ai.swarm.powers import Actor, Forbidden
from f9_ai.swarm.tools import SwarmTools, board_tools

ADMIN = Actor("admin", "admin")


@pytest.fixture
def team(config_file, tmp_path, monkeypatch):
    """Return a hub with three workers on Claude, which needs no slot, and a dispatcher."""
    hub = make_swarm(
        config_file, tmp_path, monkeypatch, {**ROLES, **STAFF}, {"worker": ("claude", 3), "dispatcher": ("m", 1)}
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
    assert team.crew.unanswered(other.name) == []  # a retired agent never answers: nothing waits for it
    late = team.message(third, {"to": agent.name, "body": "Can you share the log?"})
    team.retire(ADMIN, third.name, "Done.")
    assert late not in [found["id"] for found in team.crew.unanswered(agent.name)]  # its sender is gone


def test_a_retired_agent_gets_no_messages_and_the_senders_of_those_that_waited_for_it_hear_so(team):
    task, agent, other = at_work(team)
    asked = team.message(ADMIN, {"to": agent.name, "body": "Which loss?"})
    later = team.message(other, {"to": agent.name, "body": "And the epoch?"})
    third = Actor(
        next(name for name in ("worker-1", "worker-2", "worker-3") if name not in (agent.name, other.name)), "member"
    )
    team.message(third, {"to": agent.name, "body": "Which batch?"})
    team.retire(ADMIN, third.name, "Done.")  # which hears of nothing, as it is gone too
    viewer = Actor("viewer", "viewer")
    assert route(team, viewer, "GET", "/api/state", {}, {})["messages_waiting"] == 3
    team._retire("hub", agent.name, "Its model left F9 AI's config.")  # not by the Admin, which hears it then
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
    [item] = [item for item in team.board.inbox("admin") if item["kind"] == "crew"]
    assert item["subject"] == told["admin"]["body"] and item["agent"] == agent.name
    assert told[other.name]["id"] in [found["id"] for found in team.board.unseen(other.name)[0]]  # in its news
    assert third.name not in told
    for sender, to in ((other, agent.name), (ADMIN, agent.name), (ADMIN, f"t{task}")):
        with pytest.raises(BoardError, match=f"{agent.name} is retired and no longer exists: no message reaches it"):
            team.message(sender, {"to": to, "body": "Still there?"})
    done = team.message(ADMIN, {"to": other.name, "body": "Done?"})
    team.retire(ADMIN, other.name, "Done.")  # by the Admin, which knows it: a notice, and nothing in its inbox
    notice = f"{other.name} retired before it answered your message #{done}: it no longer exists."
    assert team.board.messages("hub")[0]["body"] == notice
    assert [item["agent"] for item in team.board.inbox("admin") if item["kind"] == "crew"] == [agent.name]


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
    found = route(team, viewer, "GET", "/api/conversations", {}, {})
    assert [(entry["people"], entry["count"], entry["waiting"], entry["latest"]["id"]) for entry in found] == [
        (["dispatcher-1", "all"], 1, 0, shout),
        (sorted([agent.name, other.name]), 2, 2, shout - 1),
    ]
    mine = route(team, agent, "GET", "/api/conversations", {"with": "dispatcher-1"}, {})
    assert [entry["people"] for entry in mine] == [sorted([agent.name, other.name])]  # an agent sees its own
    between = route(team, viewer, "GET", "/api/messages", {"with": agent.name, "and": other.name}, {})
    assert [message["body"] for message in between] == ["And the epoch?", "Which loss?"]
    assert route(team, viewer, "GET", "/api/state", {}, {})["messages_waiting"] == 2


def test_an_idle_agent_gets_a_task_to_answer_its_messages(team):
    _, agent, other = at_work(team)  # the other worker is idle
    asked = team.message(agent, {"to": other.name, "body": "Which loss did you check?"})
    team.crew.check_replies()
    team.crew.check_replies()  # one at a time
    [task] = [task for task in team.board.tasks() if task["kind"] == "reply"]
    assert (task["title"], task["assignee"], task["priority"]) == ("Answer your messages", other.name, 1)
    assert f"- #{asked} from {agent.name}: Which loss did you check?\n\nThen report" in task["detail"]
    busy = team.message(Actor("dispatcher-1", "staff"), {"to": agent.name, "body": "And you?"})
    team.crew.check_replies()
    assert [found["assignee"] for found in team.board.tasks() if found["kind"] == "reply"] == [other.name]
    assert busy in [message["id"] for message in team.crew.unanswered(agent.name)]  # it answers in its own task
    team.crew.schedule()
    assert team.board.get_task(task["id"])["status"] == "working"
    budget = team.crew.budget(other.name, "reply")
    assert budget["tokens"] == team.crew.spec_of(other.name).task_tokens // 4  # a short task
    with pytest.raises(BoardError, match="Answer the messages that wait for you first"):
        finish(team, task["id"])
    team.message(other, {"to": agent.name, "body": "The focal loss.", "reply_to": asked})
    assert finish(team, task["id"]) == {"post": None, "status": "done"}


def test_the_deputy_answers_with_its_moderation_tools_reads_the_leaderboard_and_calls_rounds():
    deputy = ["decide", "moderate"]
    assert {"nudge", "mute", "reject_post", "leaderboard", "round"} <= set(board_tools("reply", deputy))
    assert {"leaderboard", "round"} <= set(board_tools("decide", deputy)) and "round" in board_tools("moderate", deputy)
    assert "mute" not in board_tools("reply", ["decide"])  # a role that decides alone does not moderate
    worker = set(board_tools("reply", ["work"]))
    assert "leaderboard" not in worker and "split_task" not in worker and "message" in worker and "round" not in worker


def test_a_message_to_the_admin_waits_in_its_inbox_until_it_answers(team):
    _, agent, other = at_work(team)
    asked = team.message(agent, {"to": "admin", "body": "Shall I also check\nthe data loader?"})
    [item] = team.board.inbox("admin")
    assert (item["kind"], item["agent"], item["stakes"]) == ("message", agent.name, 2)
    assert item["subject"] == f"#{asked} from {agent.name}: Shall I also check the data loader?"
    team.message(ADMIN, {"to": other.name, "body": "Take the scheduler next."})
    assert len(team.board.inbox("admin")) == 1  # a message to another agent answers nothing
    answer = team.message(ADMIN, {"to": agent.name, "body": "Yes.", "reply_to": asked})
    assert team.board.inbox("admin") == []
    [resolved] = [item for item in team.board.inbox("admin", resolved=True) if item["kind"] == "message"]
    assert resolved["resolution"] == f"answered in message #{answer}"


def test_an_agent_hears_its_exact_name_and_answers_the_posts_that_tag_it(team):
    task, agent, other = at_work(team)  # agent works, other is idle
    third = next(name for name in ("worker-1", "worker-2", "worker-3") if name not in (agent.name, other.name))
    tag = team.post(
        Actor(third, "member"), {"type": "question", "title": f"@{agent.name} which loss? and @{other.name}"}
    )
    near = team.post(Actor(third, "member"), {"type": "finding", "title": f"Not for @{agent.name}0, a name it starts"})
    news = team.crew.heartbeat(agent, {"task": task, "turns": 1})["messages"]
    assert news[0].startswith(f"[{third} mentions you in #{tag}] @{agent.name} which loss?")
    assert not any(f"#{near}]" in line for line in news if "mentions you" in line)  # only its exact name
    team.crew.check_replies()
    [reply] = [found for found in team.board.tasks() if found["kind"] == "reply"]
    assert (reply["assignee"], reply["title"]) == (other.name, "Answer the posts that mention you")
    assert f"- #{tag} [question] @{agent.name} which loss? and @{other.name} (by {third})" in reply["detail"]
    assert "A mention that asks nothing of you needs no reply." in reply["detail"]
    team.board.update_task(reply["id"], status="done")
    team.crew.check_replies()
    assert len([found for found in team.board.tasks() if found["kind"] == "reply"]) == 1  # each mention once
    team.post(Actor(third, "member"), {"type": "finding", "title": f"@{other.name}: the loss is focal"})
    team.board.message(third, other.name, "And the epoch?")
    team.crew.check_replies()
    newest = max((found for found in team.board.tasks() if found["kind"] == "reply"), key=lambda found: found["id"])
    assert newest["title"] == "Answer your messages and the posts that mention you"
    team.crew.schedule()
    team.crew.report(agent, {"task": task, "outcome": "done", "title": "Done", "body": "Checked."}, team.post)
    team.crew.check_replies()  # the mention it heard at work gets no task of its own
    assert not [found for found in team.board.tasks() if found["kind"] == "reply" and found["assignee"] == agent.name]
