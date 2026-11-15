import json
import time

import pytest
from test_crew import ROLES, STAFF, add_task, end_processes, finish, make_swarm

from f9_swarm.agents.tools import ToolsConfig
from f9_swarm.swarm import member
from f9_swarm.swarm.admin import MANUAL, AdminTools
from f9_swarm.swarm.board import BoardError
from f9_swarm.swarm.client import HubError
from f9_swarm.swarm.hub import NotFound, route
from f9_swarm.swarm.powers import Actor
from f9_swarm.swarm.roles import spec_of
from f9_swarm.swarm.tools import SwarmTools, render

ADMIN = Actor("admin", "admin")


class Direct:
    """A client of the hub that calls its routes directly, as `actor`."""

    def __init__(self, hub, actor):
        self.hub = hub
        self.actor = actor

    def get(self, path, **query):
        return route(self.hub, self.actor, "GET", path, query, {})

    def post(self, path, data, timeout=None):  # in this process: no time to wait for
        return route(self.hub, self.actor, "POST", path, {}, data)


@pytest.fixture
def team(config_file, tmp_path, monkeypatch):
    """Return a hub with three workers on Claude, a reviewer on another family, and a dispatcher."""
    roster = {"worker": ("claude", 3), "reviewer": ("small", 1), "dispatcher": ("m", 1)}
    hub = make_swarm(config_file, tmp_path, monkeypatch, {**ROLES, **STAFF}, roster)
    yield hub
    hub.board.close()


def working(hub, kind):
    """Schedule, and return the newest task of `kind` that is working."""
    hub.crew.schedule()
    return max(task["id"] for task in hub.board.tasks("working") if task["kind"] == kind)


def number(text):
    """Return the number after the task of a tool's answer, such as 4 of 'Created task t4.'."""
    return int(text.split("task t")[1].split(",")[0].rstrip("."))


def beat(hub, name, task):
    """Return the news that agent `name` hears at its next turn on `task`."""
    return hub.crew.heartbeat(Actor(name, "member"), {"task": task, "turns": 1})["messages"]


def test_a_working_agent_hears_what_concerns_it_and_its_topic(team):
    me, other = Actor("worker-1", "member"), Actor("worker-2", "member")
    team.post(other, {"type": "finding", "title": "The focal loss underflows somewhere"})  # in the digest, not news
    time.sleep(0.01)
    task = add_task(team, "Find where the focal loss underflows")
    team.crew.schedule()
    mine = team.post(me, {"type": "finding", "title": "log of zero in the focal term"})
    assert beat(team, "worker-1", task) == []
    reply = team.post(other, {"type": "finding", "title": "Only in float16", "reply_to": mine})
    built = team.post(other, {"type": "proposal", "title": "Clamp it at 1e-7", "refs": [mine]})
    mention = team.post(other, {"type": "question", "title": "@worker-1 which epoch?"})
    near = team.post(other, {"type": "finding", "title": "The focal loss underflows at epoch 3 in float16"})
    team.post(other, {"type": "finding", "title": "The data loader is slow"})  # another topic
    team.post(other, {"type": "action", "title": "Moved the focal loss underflow notes"})  # actions are no news
    team.message(other, {"to": "worker-1", "body": "I take the scheduler"})
    later = add_task(team, "Check the focal loss underflows with the clamp")
    team.crew.schedule()
    news = beat(team, "worker-1", task)
    assert news[0] == (
        "[message #1 from worker-2] I take the scheduler\n(Answer it before you report: message to worker-2 with "
        "reply_to 1.)"
    )
    assert news[1:5] == [
        f"[worker-2 replied to your #{mine} in #{reply}] Only in float16",
        f"[worker-2 built on your #{mine} in #{built}] Clamp it at 1e-7",
        f"[worker-2 mentions you in #{mention}] @worker-1 which epoch? (read it with board_read, and answer in its thread what it asks of you)",
        f"[worker-2 started task t{later} on your topic] Check the focal loss underflows with the clamp",
    ]  # the task shares more of the topic than the finding does, so it comes first
    assert news[5:] == [
        f"[on your topic: #{near} [finding] The focal loss underflows at epoch 3 in float16 (by worker-2)]",
        "[hub] Does a post on your topic change your work? Then build on it and cite it; where your evidence differs, "
        "reply in its thread.",
    ]
    assert beat(team, "worker-1", task) == []  # heard once
    guidance = team.post(ADMIN, {"type": "guidance", "title": "Use float32 for the loss"})
    assert beat(team, "worker-1", task) == [f"[the Admin's guidance #{guidance}] Use float32 for the loss"]
    for number in range(5):
        team.post(other, {"type": "finding", "title": f"The focal loss underflows on run {number}"})
    assert len(beat(team, "worker-1", task)) == 4  # the closest few per turn, and the ask
    team.board.set("goal", "Make the focal loss finite")
    team.post(other, {"type": "finding", "title": "The focal loss of the validation set is fine"})
    assert beat(team, "worker-1", task) == []  # the goal's words are in every task: no tie to its topic


def test_a_task_to_unblock_an_agent_reads_the_blocker_and_its_thread(team):
    blocker = team.post(Actor("worker-2", "member"), {"type": "blocker", "title": "The data is on a dead disk"})
    task = team.board.add_task("hub", f"Unblock #{blocker}", role="worker", kind="answer", post=blocker)
    text = member.task_text(Direct(team, ADMIN), team.board.get_task(task))
    assert text.startswith(f"Task t{task}: worker-2 is blocked, #{blocker}, and no agent helped. Find or do what it")
    assert f"#{blocker} [blocker] The data is on a dead disk -- by worker-2" in text


class OverHttp(Direct):
    """Direct, with the hub's refusals raised as a client over HTTP raises them."""

    def get(self, path, **query):
        try:
            return super().get(path, **query)
        except (NotFound, BoardError) as e:
            raise HubError(str(e)) from e


def test_a_review_reads_the_posts_its_conclusion_cites_in_any_subforum(team):
    elsewhere = f"f/other/{team.board.scope('other').post('worker-9', 'finding', 'The loader drops the last batch')}"
    refs = [elsewhere, 1]  # and the goal, #1 of this subforum
    conclusion = team.post(Actor("worker-1", "member"), {"type": "conclusion", "title": "Fixed", "refs": refs})
    review = team.board.add_task("hub", f"Review #{conclusion}", role="reviewer", kind="review", post=conclusion)
    text = member.task_text(OverHttp(team, ADMIN), team.board.get_task(review))
    cited = text.split("The posts it cites:\n")[1]
    assert cited.startswith("#1 [goal] Find the NaN -- by admin")
    assert f"{elsewhere} [finding] The loader drops the last batch -- by worker-9" in cited
    decide = team.board.add_task("hub", f"Decide #{conclusion}", role="reviewer", kind="decide", post=conclusion)
    assert cited in member.task_text(OverHttp(team, ADMIN), team.board.get_task(decide))
    team.board.delete_forum("other")
    text = member.task_text(OverHttp(team, ADMIN), team.board.get_task(review))  # no crash of the review
    assert "loader" not in text and "#1 [goal]" in text
    missing = member.cited_posts(OverHttp(team, ADMIN), {"refs": [], "elsewhere": [elsewhere]}, "")
    assert missing == f"{elsewhere}: not on the board any more"


def test_a_task_waits_for_the_tasks_it_builds_on_and_starts_with_their_results(team):
    fix = add_task(team, "Fix the focal loss")
    check = add_task(team, "Check the scheduler")
    merge = team.add_task(
        ADMIN, {"title": "Merge the fixes and run the tests", "role": "worker", "after": [fix, check]}
    )
    with pytest.raises(BoardError, match="There is no task t99 to wait for"):
        team.add_task(ADMIN, {"title": "Wait for nothing", "after": [99]})
    assert set(team.crew.schedule()) == {fix, check}  # the merge waits
    assert team.crew.plan_waits() == [fix, check]  # and so does all the open work: the plan is laid
    assert not [task for task in team.board.tasks() if task["kind"] == "dispatch"]  # no work made up meanwhile
    finish(team, fix, title="Clamped p in the focal loss")
    assert merge not in team.crew.schedule()  # the check still works
    finish(team, check, "failed", title="The scheduler is constant")
    assert team.crew.plan_waits() == []  # blocked work needs a plan, not a wait
    team.crew.check_blocked()  # as the hub's tick does, before it schedules
    team.crew.check_blocked()  # once for each failed task
    assert merge not in team.crew.schedule()  # blocked: the result of the check is not there to build on
    [replan] = [task for task in team.board.tasks() if task["kind"] == "dispatch"]
    assert replan["title"] == f"Plan around t{check}, which failed"
    assert f"t{merge} Merge the fixes and run the tests" in replan["detail"] and "rewire" in replan["detail"]
    with pytest.raises(BoardError, match=f"Task t{merge} would then wait for itself"):
        team.rewire(Actor("dispatcher-1", "staff"), merge, {"add": [f"t{merge}"], "reason": "A loop"})
    team.rewire(Actor("dispatcher-1", "staff"), merge, {"remove": [f"t{check}"], "reason": "The check is not needed"})
    assert team.board.get_task(merge)["after"] == [fix]
    assert merge in team.crew.schedule()
    digest = team.crew.digest(Actor(team.board.get_task(merge)["assignee"], "member"), merge)
    assert "Your task builds on the results of these tasks, each whole up to 1500 characters" in digest
    assert f"- task t{fix} review: #" in digest and "[conclusion] Clamped p in the focal loss (by worker-1)" in digest
    assert f"- task t{check} failed" not in digest
    assert team.board.teamwork()["building_on_others"] == 0  # not until it reports
    finish(team, merge, title="Merged the fix")
    assert team.board.teamwork()["building_on_others"] == 1
    alone = team.board.get_task(merge)["assignee"]
    again = team.add_task(ADMIN, {"title": "Merge again", "role": "worker", "to": alone, "after": [merge]})
    team.crew.schedule()
    finish(team, again, title="Merged it again")
    assert team.board.teamwork()["building_on_others"] == 1  # on its own result only


def test_the_staff_and_the_admin_create_tasks_that_wait_for_others(team):
    planning = team.crew.dispatch("Plan the work")
    team.crew.schedule()
    client = Direct(team, Actor("dispatcher-1", "staff"))
    tools = SwarmTools(team.directory, "none", ToolsConfig(), client, team.board.get_task(planning))
    first = number(tools.call("create_task", json.dumps({"title": "Fix it", "detail": "Tests pass", "role": "worker"})))
    merge = {"title": "Merge", "detail": "All pass", "role": "worker", "after": [first]}
    assert team.board.get_task(number(tools.call("create_task", json.dumps(merge))))["after"] == [first]
    admin = AdminTools(Direct(team, ADMIN))
    answer = admin.call("add_task", json.dumps({"title": "Report", "detail": "Sum it up", "after": [first, first]}))
    assert team.board.get_task(number(answer))["after"] == [first]


def test_a_planner_chains_the_tasks_it_creates_in_one_turn_by_their_names(team):
    planning = team.crew.dispatch("Plan the work")
    team.crew.schedule()
    client = Direct(team, Actor("dispatcher-1", "staff"))
    tools = SwarmTools(team.directory, "none", ToolsConfig(), client, team.board.get_task(planning))

    def create(**fields):
        return tools.call("create_task", json.dumps({"detail": "Done when it builds", "role": "worker", **fields}))

    answer = create(title="Write the outline", name="outline")
    outline = number(answer)
    assert answer == f"Created task t{outline}, named outline."
    slides = number(create(title="Write the slides", name="Slides", after=["outline"]))  # before it knows the number
    assert team.board.get_task(slides)["after"] == [outline]
    notes = number(create(title="Write the notes", after=["slides", f"t{outline}"]))  # a name, or a number as t12
    assert team.board.get_task(notes)["after"] == sorted([outline, slides])
    with pytest.raises(BoardError, match="No task you created in this task is named outlne"):
        create(title="Check it", after=["outlne"])
    with pytest.raises(BoardError, match=f"You named t{outline} outline already"):
        create(title="Outline again", name="outline")
    with pytest.raises(BoardError, match="Name a task with a short word"):
        create(title="Odd", name="t7")
    admin = AdminTools(Direct(team, ADMIN))
    first = number(admin.call("add_task", json.dumps({"title": "Look at it", "detail": "x", "name": "outline"})))
    merged = number(admin.call("add_task", json.dumps({"title": "Merge", "detail": "y", "after": ["outline"]})))
    assert team.board.get_task(merged)["after"] == [first]  # the Admin's names are its own
    later = team.crew.dispatch("Plan the rest")
    other = SwarmTools(team.directory, "none", ToolsConfig(), client, team.board.get_task(later))
    asked = {"title": "Rehearse", "detail": "x", "role": "worker", "after": ["slides"]}
    with pytest.raises(BoardError, match="named slides, nor one of the Admin's"):  # each planning names afresh
        other.call("create_task", json.dumps(asked))
    shared = {"title": "Time the talk", "detail": "x", "role": "worker", "after": ["outline"]}
    timed = number(other.call("create_task", json.dumps(shared)))
    assert team.board.get_task(timed)["after"] == [first]  # the Admin's name: what several areas wait for


def test_a_task_is_written_t12_and_never_cited_as_a_post(team):
    me = Actor("worker-1", "member")
    task = team.add_task(ADMIN, {"title": "Find the NaN", "role": "worker"})
    with pytest.raises(BoardError, match=f"t{task} is a task, not a post"):
        team.post(me, {"type": "finding", "title": "The loss is NaN at epoch 3", "refs": [f"t{task}"]})
    with pytest.raises(BoardError, match=f"Your title names t{task}"):
        team.post(me, {"type": "finding", "title": f"t{task} is done"})
    assert team.post(me, {"type": "finding", "title": "T2K data is not ours"})  # a capital T is no task


def test_a_question_nobody_answers_becomes_a_task_for_another_worker(team):
    tasks = [add_task(team, f"Task {number}") for number in range(3)]
    team.crew.schedule()  # each worker has one
    asker = Actor("worker-1", "member")
    question = team.post(asker, {"type": "question", "title": "Which epoch first shows NaN?"})
    answered = team.post(asker, {"type": "question", "title": "Is the clamp in place?"})
    team.post(
        Actor("worker-2", "member"), {"type": "finding", "title": "Yes, since the first run", "reply_to": answered}
    )
    team.crew.check_questions()
    assert not [task for task in team.board.tasks() if task["kind"] == "answer"]  # it waits answer_minutes
    team.settings.answer_minutes = 0
    team.crew.check_questions()
    team.crew.check_questions()  # one task per question
    asked = [(task["post"], task["role"]) for task in team.board.tasks() if task["kind"] == "answer"]
    assert asked == [(question, "worker")]
    finish(team, tasks[0])
    team.crew.schedule()  # the asker is idle now, but does not answer its own question
    assert not [task for task in team.board.tasks("working") if task["kind"] == "answer"]
    finish(team, tasks[1])
    answer = working(team, "answer")
    assert team.board.get_task(answer)["assignee"] == "worker-2"
    reply = finish(team, answer, "answered", title="Epoch 3, see the log")["post"]
    assert team.board.get_post(reply)["parent"] == question
    assert team.board.events("worker-2")[0]["kind"] == "helped"  # the newest: a help, not a task's work
    measures = team.board.teamwork()
    assert (measures["questions"], measures["answered"]) == (2, 2)
    news = beat(team, "worker-3", tasks[2])
    assert all("Epoch 3" not in line for line in news)  # not its post, nor its topic
    later = add_task(team, "Task 4")
    team.crew.schedule()
    assert f"[worker-2 replied to your #{question} in #{reply}] Epoch 3, see the log" in beat(team, "worker-1", later)
    other = team.post(asker, {"type": "question", "title": "Who wrote the loader?"})
    team.crew.check_questions()
    finish(team, working(team, "answer"), "unknown", title="The history does not say")
    items = [item for item in team.board.inbox("admin") if item["kind"] == "question"]
    assert [item["post"] for item in items] == [other]
    assert items[0]["subject"].startswith(f"Nobody could answer #{other}; worker-2 tried: The history does not say")


def test_a_fix_waits_for_the_process_of_the_work_it_fixes_whose_worktree_it_takes(team):
    task = add_task(team, "Find the NaN")
    team.crew.schedule()
    worker = Actor(team.board.get_task(task)["assignee"], "member")
    report = {"task": task, "outcome": "done", "title": "Blame the scheduler", "body": "Checked."}
    team.crew.report(worker, report, team.post)  # its process still ends, and removes the worktree when it does
    finish(team, working(team, "review"), "challenge", title="The scheduler is constant")
    team.crew.schedule()
    [fix] = [found for found in team.board.tasks() if found["kind"] == "revise"]
    assert team.board.get_task(fix["id"])["status"] == "open"
    end_processes()
    team.crew.schedule()
    assert team.board.get_task(fix["id"])["status"] == "working"


def test_a_challenged_conclusion_goes_back_to_be_fixed_once(team):
    task = add_task(team, "Find the NaN")
    team.crew.schedule()
    first = finish(team, task, title="Blame the scheduler")["post"]
    finish(team, working(team, "review"), "challenge", title="The scheduler is constant")
    assert team.board.inbox("admin") == []
    fix = working(team, "revise")
    assert team.board.get_task(fix)["parent"] == task
    revised = finish(team, fix, title="Clamp p in the focal loss")["post"]
    assert team.board.get_post(first)["verdict"] == "revised"
    assert team.board.get_post(revised)["refs"] == [first]
    review = working(team, "review")
    assert team.board.get_task(review)["post"] == revised
    finish(team, review, "challenge", title="No run shows it")  # a revision goes back no more
    assert [task["post"] for task in team.board.tasks() if task["kind"] == "revise"] == [first]
    assert [(item["kind"], item["post"]) for item in team.board.inbox("admin")] == [("contested", revised)]
    team.decide(ADMIN, {"posts": [revised], "verdict": "accepted", "reason": "The 10-epoch run stays finite"})
    assert (team.board.get_task(fix)["status"], team.board.get_task(task)["status"]) == ("done", "done")
    events = {(event["kind"], event["subject"]) for event in team.board.events(limit=100)}
    assert ("review_right", "reviewer-1") in events  # its first challenge led to the fix
    reviser = team.board.get_task(fix)["assignee"]
    assert ("contributed", "worker-1") in events and reviser != "worker-1"  # the fix built on its work
    assert team.board.teamwork()["revised"] == team.board.teamwork()["revised_accepted"] == 1


def test_the_admin_has_a_contested_fix_fixed_again_and_its_acceptance_ends_the_whole_chain(team):
    task = add_task(team, "Find the NaN")
    team.crew.schedule()
    finish(team, task, title="Blame the scheduler")
    finish(team, working(team, "review"), "challenge", title="The scheduler is constant")
    fix = working(team, "revise")
    revised = finish(team, fix, title="Clamp p in the focal loss")["post"]
    finish(team, working(team, "review"), "challenge", title="No run shows it")  # a fix goes back no more: up
    with pytest.raises(BoardError, match="is no conclusion to fix"):
        team.add_task(ADMIN, {"title": "Fix the goal", "fixes": team.board.latest_posts("goal")[0]["id"]})
    again = team.add_task(ADMIN, {"title": f"Fix #{revised}: show a run", "detail": "Run 10 epochs.", "fixes": revised})
    found = team.board.get_task(again)
    assert (found["kind"], found["post"], found["parent"], found["role"]) == ("revise", revised, fix, "worker")
    team.crew.schedule()
    second = finish(team, again, title="The 10-epoch run stays finite")["post"]
    assert team.board.get_post(revised)["verdict"] == "revised"
    assert [item for item in team.board.inbox("admin") if item["post"] == revised] == []  # its item closed
    team.decide(ADMIN, {"posts": [second], "verdict": "accepted", "reason": "The run is in the log"})
    assert [team.board.get_task(number)["status"] for number in (again, fix, task)] == ["done", "done", "done"]
    with pytest.raises(BoardError, match="is revised already"):
        team.add_task(ADMIN, {"title": "Fix it once more", "fixes": revised})


@pytest.mark.parametrize(
    ("outcome", "said", "status"), [("holds", "#{} holds", "done"), ("failed", "Could not fix #{}", "failed")]
)
def test_a_defended_or_hopeless_conclusion_goes_on_up_with_its_answer(team, outcome, said, status):
    task = add_task(team, "Find the NaN")
    team.crew.schedule()
    conclusion = finish(team, task, title="Clamp p")["post"]
    finish(team, working(team, "review"), "challenge", title="No run shows it")
    fix = working(team, "revise")
    answer = finish(team, fix, outcome, title="The run is in the log")["post"]
    reply = team.board.get_post(answer)
    assert (reply["title"], reply["parent"]) == (f"{said.format(conclusion)}: The run is in the log", conclusion)
    assert team.board.get_task(fix)["status"] == status
    item = team.board.inbox("admin")[0]
    assert (item["kind"], item["post"]) == ("contested", conclusion)  # no other reviewer: to the Admin


def test_another_reviewer_gives_a_disputed_conclusion_a_second_opinion_for_the_admin(team):
    team.crew.hire("admin", "reviewer", "claude")
    task = add_task(team, "Find the NaN")
    team.crew.schedule()
    conclusion = finish(team, task, title="Clamp p")["post"]
    finish(team, working(team, "review"), "challenge", title="No run shows it")
    finish(team, working(team, "revise"), "holds", title="The run is in the log")
    assert team.board.inbox("admin") == []  # not yet: a second opinion first
    opinion = working(team, "opinion")
    found = team.board.get_task(opinion)
    assert (found["title"], found["post"], found["assignee"]) == (
        f"Second opinion on #{conclusion}",
        conclusion,
        "reviewer-2",
    )
    review = team.board.get_post(finish(team, opinion, "endorse", title="The log shows the run")["post"])
    assert (review["type"], review["review"], review["parent"]) == ("review", "endorse", conclusion)
    [item] = team.board.inbox("admin")
    assert (item["kind"], item["post"]) == ("conclusion", conclusion)
    assert item["subject"].startswith(f"reviewer-2, a second opinion: #{conclusion} holds: The log shows the run")


def test_an_accepted_conclusion_credits_those_it_built_on(team):
    measure = add_task(team, "Measure the loss per epoch")
    team.crew.schedule()
    finding = team.post(Actor("worker-3", "member"), {"type": "finding", "title": "NaN from epoch 3"})
    finish(team, measure, title="The loss is finite until epoch 3")
    fix = team.add_task(ADMIN, {"title": "Fix the loss", "role": "worker", "after": [measure]})
    team.crew.schedule()
    assert team.board.get_task(fix)["assignee"] == "worker-2"
    conclusion = finish(team, fix, title="Clamp p", refs=[finding, 1])["post"]  # 1 is the Admin's goal
    team.decide(ADMIN, {"posts": [conclusion], "verdict": "accepted", "reason": "The run stays finite"})
    credited = sorted(event["subject"] for event in team.board.events(limit=100) if event["kind"] == "contributed")
    assert credited == ["worker-1", "worker-3"]  # its task's result and the finding it cites; not its own, nor the goal
    assert team.board.teamwork()["citations"] == 1


def test_the_preamble_asks_for_teamwork(team):
    actor = team.board.actor("worker-1")
    spec = spec_of(team.config.roles, actor)
    text = member.preamble(actor, spec, [], "Digest")
    rules = text.split("\nRules\n")[1].split("\n\nDigest\n")[0]
    assert [line.split(".")[0] for line in rules.splitlines() if line[:1].isdigit()] == [str(n) for n in range(1, 11)]
    assert "1. Post each result as a finding as soon as you have it" in rules and "Helping counts as much" in rules
    assert len(text) - len(spec.prompt) < 3200  # a short prompt, which small models follow
    assert "leaderboard" not in text and "score" not in text and "standing" not in text  # not for the agents
    assert "split_task" in text and "You work alone" not in text
    assert "8. Write math in LaTeX: $\\sigma = 1.2 \\pm 0.3$ pb in a line, $$...$$ on lines of its own." in text
    assert "Write math in LaTeX" in MANUAL  # the Admin's too
    assert "never another checkout, never the main branch" in text


def test_a_title_that_names_posts_by_number_goes_back_once(team):
    me = Actor("worker-1", "member")
    loss = team.post(me, {"type": "finding", "title": "The loss is NaN at epoch 3"})
    with pytest.raises(BoardError, match=f"Your title names #{loss}: say the result itself in plain words"):
        team.post(me, {"type": "finding", "title": f"Re #{loss}: also in float16"})
    again = team.post(me, {"type": "finding", "title": f"Re #{loss}: also in float16"})  # sent again, it goes in
    assert team.board.get_post(again)["title"] == f"Re #{loss}: also in float16"
    assert team.post(ADMIN, {"type": "guidance", "title": f"Build on #{loss}"})  # the Admin writes as it likes


def test_a_report_whose_title_names_a_post_goes_back_before_anything_changes(team):
    task = team.add_task(ADMIN, {"title": "Find the NaN", "role": "worker"})
    team.crew.schedule()
    agent = Actor(team.board.get_task(task)["assignee"], "member")
    data = {"task": task, "outcome": "done", "title": "Fixed as #1 asks", "body": "Clamped p."}
    with pytest.raises(BoardError, match="Your title names #1"):
        team.crew.report(agent, data, team.post)
    assert (team.board.get_task(task)["status"], team.board.actor(agent.name)["score"]) == ("working", 0)
    assert team.crew.report(agent, data, team.post)["status"] == "review"  # sent again, it goes in
    other = team.add_task(ADMIN, {"title": "Find the other NaN", "role": "worker"})
    team.crew.schedule()
    agent = Actor(team.board.get_task(other)["assignee"], "member")
    made = {"task": other, "outcome": "done", "title": "Fixed as #1 asks", "body": "x", "fallback": True}
    assert team.crew.report(agent, made, team.post)["status"] == "review"  # made for it, when its run ended


def test_an_agent_reads_what_the_posts_a_post_names_are(team):
    me = Actor("worker-1", "member")
    loss = team.post(me, {"type": "finding", "title": "The loss is NaN at epoch 3"})
    slow = team.post(me, {"type": "finding", "title": "The data loader is slow"})
    body = f"Since the NaN of #{loss}; task #{slow} is another thing."
    reply = team.post(
        Actor("worker-2", "member"), {"type": "finding", "title": "Only in float16", "body": body, "reply_to": loss}
    )
    read = Direct(team, me).get(f"/api/read/{reply}")
    named = read["posts"][-1]
    assert named["named"] == {str(loss): "The loss is NaN at epoch 3"}  # task #N names a task, not a post
    assert render(named).endswith(f"\n(#{loss}: The loss is NaN at epoch 3)")
    assert Direct(team, me).get(f"/api/posts/{reply}")["named"] == {str(loss): "The loss is NaN at epoch 3"}
