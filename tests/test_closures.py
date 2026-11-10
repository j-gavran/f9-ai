import pytest
from test_checks import tasks_of
from test_integration import ADMIN, accept, make_team
from test_shared_work import call, git, work
from test_teamwork import Direct

from f9_swarm.swarm.admin import briefing
from f9_swarm.swarm.board import BoardError
from f9_swarm.swarm.checks import facts
from f9_swarm.swarm.closures import labels_of, read_file
from f9_swarm.swarm.powers import Actor

COMMENTS = [
    {"label": "EB1:M1", "text": "x must be two"},
    {"label": "EB1:M2", "text": "Add z | and say why"},
    {"label": "EB1:m3", "text": "A typo"},
]


@pytest.fixture
def team(config_file, tmp_path, monkeypatch):
    """Return a hub whose workers change files in a git repository, with the comments of a review registered."""
    hub = make_team(config_file, tmp_path, monkeypatch, roster={"scribe": ("small", 1)})
    Direct(hub, ADMIN).post("/api/closures", {"comments": COMMENTS})
    yield hub
    hub.board.close()


def done(hub, monkeypatch, task, path, content):
    """Have a worker do `task`, writing `content` to `path`, and the hub check it; return its conclusion."""
    work(
        hub, monkeypatch, task,
        call("write_file", path=path, content=content),
        call("report", outcome="done", title=hub.board.get_task(task)["title"], body="Done."),
    )  # fmt: skip
    assert hub.checker.step()
    return hub.board.get_task(task)["result"]


def test_accepted_work_closes_its_review_comments_in_a_table(team, monkeypatch):
    hub = team
    with pytest.raises(BoardError, match="No review comment EB1:M9: the comments are EB1:M1, EB1:M2, EB1:m3"):
        hub.add_task(ADMIN, {"title": "Fix it", "role": "worker", "closes": "EB1:M9"})  # a typo, refused
    task = hub.add_task(ADMIN, {"title": "Make x two", "role": "worker", "closes": "EB1:M1"})
    later = hub.add_task(ADMIN, {"title": "Add z", "role": "worker", "closes": ["EB1:M2"], "after": [task]})
    hub.crew.schedule()
    agent = hub.board.get_task(task)["assignee"]
    digest = hub.crew.digest(Actor(agent, "member"), task)
    assert "Your task closes these review comments: say in your report how" in digest
    assert "- EB1:M1: x must be two" in digest
    conclusion = done(hub, monkeypatch, task, "calc.py", "x = 2\ny = 1\n")
    assert (
        f"task t{task} (work) by {agent} on m; it closes EB1:M1"
        in facts(hub.board, hub.directory, hub.board.get_post(conclusion))["lines"]
    )
    accept(hub, conclusion)
    [closure] = hub.board.closures()
    integration = git(hub.board.get("workdir"), "rev-parse", hub.board.get("integration")).strip()
    assert (closure["label"], closure["post"], closure["decider"], closure["merge"]) == (
        "EB1:M1", conclusion, "admin", integration,
    )  # fmt: skip
    found = Direct(hub, Actor(agent, "member")).get("/api/closures")  # every agent may read it
    assert [row["state"] for row in found["comments"]] == ["closed", "in progress", "open"]
    assert found["table"].splitlines() == [
        "| Comment | Text | State | Closed by | Commit |",
        "|---|---|---|---|---|",
        f"| EB1:M1 | x must be two | closed | #{conclusion} Make x two ({agent}, accepted by admin) | {integration[:10]} |",
        f"| EB1:M2 | Add z \\| and say why | in progress | tasks t{later} | - |",
        "| EB1:m3 | A typo | open | - | - |",
    ]
    assert "Review comments: 1 of 3 closed, 1 in progress, 1 open: EB1:m3 (`f9-swarm closures`" in briefing(hub.crew, 5)
    assert f"## The review comments\n\n{found['table']}" in hub.report()
    assert "closure table of the review comments" in hub.board.get_task(hub.crew.draft("report"))["detail"]


def test_a_split_and_a_fix_close_what_their_task_closes(config_file, tmp_path, monkeypatch):
    hub = make_team(config_file, tmp_path, monkeypatch, roster={"worker": ("m", 3)})
    task = hub.add_task(ADMIN, {"title": "Make x two", "role": "worker", "closes": "EB1:M1,EB1:M2"})
    hub.crew.schedule()
    agent = hub.board.get_task(task)["assignee"]
    part = hub.add_task(Actor(agent, "member"), {"title": "Check y", "parent": task})
    assert hub.board.get_task(part)["closes"] == ["EB1:M1", "EB1:M2"]  # a part closes what its task closes
    named = hub.add_task(Actor(agent, "member"), {"title": "Check z", "parent": task, "closes": ["EB1:M2"]})
    assert hub.board.get_task(named)["closes"] == ["EB1:M2"]
    conclusion = done(hub, monkeypatch, task, "calc.py", "x = (\n")  # fails nothing without a check: on to review
    assert hub.crew.revise(conclusion, "x is not valid Python.", "it does not parse")
    [fix] = tasks_of(hub, "revise", conclusion)
    assert fix["closes"] == ["EB1:M1", "EB1:M2"]
    # Before the Admin registers the comments, the labels come as they are used.
    assert [comment["label"] for comment in hub.board.comments()] == ["EB1:M1", "EB1:M2"]
    hub.board.close()


def test_the_admin_names_what_an_acceptance_closes(team, monkeypatch):
    hub = team
    task = hub.add_task(ADMIN, {"title": "Make x two", "role": "worker", "closes": "EB1:M1"})
    hub.crew.schedule()
    conclusion = done(hub, monkeypatch, task, "calc.py", "x = 2\ny = 1\n")
    data = {"posts": [conclusion], "verdict": "accepted", "reason": "It fixes both.", "closes": ["EB1:M1", "EB1:m3"]}
    hub.decide(ADMIN, data)
    assert [closure["label"] for closure in hub.board.closures()] == ["EB1:M1", "EB1:m3"]
    other = hub.add_task(ADMIN, {"title": "Add z", "role": "worker", "closes": "EB1:M2"})
    hub.crew.schedule()
    conclusion = done(hub, monkeypatch, other, "z.py", "z = 1\n")
    hub.decide(ADMIN, {**data, "posts": [conclusion], "closes": []})  # closes nothing, whatever its task says
    assert [closure["label"] for closure in hub.board.closures()] == ["EB1:M1", "EB1:m3"]
    with pytest.raises(BoardError, match="No review comment EB1:X"):
        hub.decide(ADMIN, {**data, "closes": "EB1:X"})


def test_comment_labels_and_files_are_checked(tmp_path):
    assert labels_of("EB1:M2, EB1:m3,EB1:M2") == ["EB1:M2", "EB1:m3"]
    assert labels_of(None) == [] and labels_of("") == []
    for bad in ("EB1 M2", "-M2", "x" * 41):
        with pytest.raises(BoardError, match="is no comment label"):
            labels_of(bad)
    file = tmp_path / "comments.txt"
    file.write_text("# The comments of EB round 1\n\nEB1:M1: x must be two\nEB1:M2:  Add z: and say why\n")
    assert read_file(file) == [("EB1:M1", "x must be two"), ("EB1:M2", "Add z: and say why")]
    file.write_text("EB1:M1 x must be two\n")
    with pytest.raises(BoardError, match=r"comments\.txt:1: a comment line is `LABEL: text`"):
        read_file(file)
