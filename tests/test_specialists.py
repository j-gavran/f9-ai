import json
import time
from pathlib import Path

import pytest
import yaml
from test_crew import ROLES, add_task, make_swarm
from test_teamwork import ADMIN, Direct

from f9_swarm.agents.tools import ToolsConfig
from f9_swarm.cli import main as cli
from f9_swarm.compute import hosts
from f9_swarm.compute.hosts import HostState
from f9_swarm.config import load_config
from f9_swarm.swarm import lifecycle, member
from f9_swarm.swarm.admin import AdminTools
from f9_swarm.swarm.board import BoardError
from f9_swarm.swarm.powers import Actor
from f9_swarm.swarm.roles import spec_of
from f9_swarm.swarm.tools import SwarmTools

SPECIALISTS = {
    "numerics": {
        "description": "Knows floating point: traces where a loss turns NaN.",
        "prompt": "You trace where a loss turns NaN, step by step through its floating point.",
        "models": ["claude"],
    },
    "auditor": {"description": "Audits the numbers of a conclusion.", "like": "reviewer", "models": ["small", "m"]},
}
SKILLS = {
    "kahan": {"description": "Sum floats exactly.", "instructions": "Use math.fsum.", "agents": ["numerics"]},
    "bisect": {"description": "Find the commit that broke a test.", "instructions": "Use git bisect run.", "agents": ["worker"]},
    "plots": {"description": "Plot with matplotlib.", "instructions": "Save PNG files; never call show()."},
}  # fmt: skip


@pytest.fixture
def hub(config_file, tmp_path, monkeypatch):
    """Return a hub with a worker, the specialists and the skills above."""
    roster = {"worker": ("m", 1)}
    hub = make_swarm(config_file, tmp_path, monkeypatch, ROLES, roster, specialists=SPECIALISTS, skills=SKILLS)
    yield hub
    hub.board.close()


def test_the_admin_hires_a_specialist_by_name_on_its_models(hub):
    with pytest.raises(BoardError, match="A numerics works on claude, not on m"):
        hub.crew.hire("admin", "numerics", "m")
    with pytest.raises(BoardError, match="Role numerics exists already"):
        hub.crew.hire("admin", "numerics", "claude", like="worker", prompt="Another job")
    assert hub.crew.hire("admin", "numerics", "claude") == ["numerics-1"]
    spec = hub.crew.spec_of("numerics-1")
    assert (spec.role, spec.kinds, spec.mode) == ("numerics", ["work"], "read")  # like a worker, by default
    assert spec.prompt.endswith("You trace where a loss turns NaN, step by step through its floating point.")
    assert hub.crew.made_roles() == {}  # a specialist is no role the Admin made
    assert hub.crew.hire("admin", "auditor", "small") == ["auditor-1"]
    assert hub.crew.spec_of("auditor-1").kinds == ["review"]
    assert hub.crew.spec_of("auditor-1").prompt.endswith(
        "Audits the numbers of a conclusion."
    )  # no prompt: the description
    special = add_task(hub, "Trace the NaN", role="numerics")
    general = add_task(hub, "General work")
    hub.crew.schedule()
    assert hub.board.get_task(special)["assignee"] == "numerics-1"  # tasks that name it go to it alone
    assert hub.board.get_task(general)["assignee"] == "worker-1"
    with pytest.raises(BoardError, match="A numerics works on claude, not on m"):
        hub.promote(ADMIN, "numerics-1", "Fast and right", None, "m")
    text = hub.crew.describe()
    assert "- numerics (like worker; on claude): Knows floating point: traces where a loss turns NaN." in text
    assert "- auditor (like reviewer; on small, m): Audits the numbers of a conclusion." in text
    # The Admin still makes up roles of its own, besides the specialists.
    assert hub.crew.hire("admin", "tracer", "m", like="worker", prompt="Trace it.") == ["tracer-1"]
    assert hub.crew.made_roles() == {"tracer": ("worker", "Trace it.")}


def test_agents_have_the_skills_of_their_role_and_those_the_admin_gives(hub):
    assert hub.board.actor("worker-1")["skills"] == ["bisect"]
    with pytest.raises(BoardError, match="There is no skill dance: give one of kahan, bisect, plots"):
        hub.crew.hire("admin", "worker", "m", skills=["dance"])
    with pytest.raises(BoardError, match="skills must be a list of skill names"):
        Direct(hub, ADMIN).post("/api/agents", {"role": "worker", "model": "m", "skills": "plots"})
    hire = {"role": "numerics", "model": "claude", "skills": ["plots"]}
    assert AdminTools(Direct(hub, ADMIN)).call("hire", json.dumps(hire)) == "Hired numerics-1."
    assert hub.board.actor("numerics-1")["skills"] == ["kahan", "plots"]
    assert hub.crew.hire("admin", "tracer", "m", like="worker", prompt="Trace it.", skills=["kahan"]) == ["tracer-1"]
    assert hub.board.actor("tracer-1")["skills"] == ["kahan"]  # a role the Admin made has the skills it gives
    text = hub.crew.describe()
    assert "- kahan (for numerics): Sum floats exactly." in text and "- plots: Plot with matplotlib." in text
    assert "- numerics-1: numerics on claude; skills kahan, plots;" in text
    actor = {**hub.board.actor("numerics-1"), "level": "normal", "factor": 1.0}
    skills = [hub.config.skills["kahan"], hub.config.skills["plots"]]
    text = member.preamble(actor, spec_of(hub.config.roles, actor), skills, "Digest")
    assert "\n\nYour skills\n\nkahan: Sum floats exactly.\nUse math.fsum.\n\nplots: Plot with matplotlib.\n" in text
    assert "Your skills" not in member.preamble(actor, spec_of(hub.config.roles, actor), [], "Digest")


def test_start_takes_the_specialists_and_skills_files_by_path(config_file, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(hosts.Host, "probe", lambda host, with_log=False: HostState(error="no ssh in tests"))
    swarm = {"dir": str(tmp_path / "swarms"), "refresh": 0.2}
    path = config_file(roles={"worker": {}}, crew={"models": ["m"]}, swarm=swarm)
    config = ["--config", str(path)]
    mine = tmp_path / "mine"
    mine.mkdir()
    specialists = {"numerics": {"description": "Knows floating point.", "models": ["m"]}}
    (mine / "specialists.yaml").write_text(yaml.safe_dump(specialists))
    skills = {"kahan": {"description": "Sum floats exactly.", "instructions": "Use math.fsum.", "agents": ["numerics"]}}
    (mine / "skills.yaml").write_text(yaml.safe_dump(skills))
    with pytest.raises(SystemExit):
        cli.main(["start", "Find the NaN", "--specialists", str(mine / "nope.yaml"), *config])
    error = capsys.readouterr().err
    assert f"The specialists file {mine / 'nope.yaml'} does not exist." in error and "Traceback" not in error
    with pytest.raises(SystemExit):
        cli.main(["start", "Find the NaN", "--crew", "crew.yaml", *config])  # the crew is picked on the website
    assert "unrecognized arguments: --crew" in capsys.readouterr().err
    monkeypatch.chdir(mine)  # a relative path is relative to where the command runs
    files = ["--specialists", "specialists.yaml", "--skills", "skills.yaml"]
    assert cli.main(["start", "Find the NaN", "--admin", "manual", *files, *config]) == 0
    try:
        directory = lifecycle.current(load_config(path).swarm)
        assert isinstance(directory, Path)
        for name in ("specialists", "skills"):
            assert (directory / f"{name}.yaml").read_text() == (mine / f"{name}.yaml").read_text()
        (mine / "specialists.yaml").write_text("{}\n")  # a later change of the file does not reach the swarm
        capsys.readouterr()
        assert cli.main(["agents", *config]) == 0
        out = capsys.readouterr().out
        assert "- numerics (like worker; on m): Knows floating point." in out
        assert "- kahan (for numerics): Sum floats exactly." in out
        assert "- claude" not in out  # the crew file of the config offers m alone
        assert cli.main(["hire", "numerics", "--model", "m", *config]) == 0
        assert "Hired numerics-1." in capsys.readouterr().out
        assert cli.main(["hire", "worker", "--model", "m", "--skill", "kahan", *config]) == 0
        assert cli.main(["agents", *config]) == 0
        out = capsys.readouterr().out
        assert "- numerics-1: numerics on m; skills kahan;" in out and "- worker-1: worker on m; skills kahan;" in out
    finally:
        assert cli.main(["stop", *config]) == 0


def test_a_task_for_a_busy_specialist_falls_back_to_its_role(config_file, tmp_path, monkeypatch):
    specialists = {"physicist": {"description": "Checks the physics of a fit.", "models": ["claude"]}}
    hub = make_swarm(config_file, tmp_path, monkeypatch, ROLES, {"worker": ("m", 1)}, specialists=specialists)
    hub.crew.hire("admin", "physicist", "claude")
    first = hub.add_task(Actor("admin", "admin"), {"title": "Check the fit", "role": "physicist"})
    second = hub.add_task(Actor("admin", "admin"), {"title": "Check the pull plot", "role": "physicist"})
    hub.crew.schedule()
    assert hub.board.get_task(first)["assignee"] == "physicist-1"
    assert hub.board.get_task(second)["status"] == "open"  # it waits for the physicist, though worker-1 is idle
    hub.board.update_task(second, status="open")  # its wait starts now
    hub.crew.schedule()
    assert hub.board.get_task(second)["status"] == "open"
    with hub.board._write() as db:  # it waited longer than fallback_minutes
        db.execute(
            "UPDATE tasks SET updated = ? WHERE id = ?", (time.time() - hub.settings.fallback_minutes * 60 - 1, second)
        )
    hub.crew.schedule()
    assert hub.board.get_task(second)["assignee"] == "worker-1"
    assert hub.board.events()[0]["reason"].startswith(
        f"Task t{second} waited 10 minutes for a physicist: worker-1, a worker"
    )
    digest = hub.crew.digest(Actor("worker-1", "member"), second)
    assert (
        "This task was meant for a physicist, and none was free, so it is yours: work as one would. Checks the physics"
        in digest
    )
    hub.board.close()


def test_a_task_for_busy_workers_falls_back_to_a_specialist_like_them_that_costs_nothing(
    config_file, tmp_path, monkeypatch
):
    specialists = {
        "tracer": {"description": "Knows the code base.", "models": ["m"]},
        "numerics": {"description": "Knows floating point.", "models": ["claude"]},
    }
    hub = make_swarm(config_file, tmp_path, monkeypatch, ROLES, {"worker": ("small", 1)}, specialists=specialists)
    hub.crew.hire("admin", "tracer", "m")
    hub.crew.hire("admin", "numerics", "claude")
    first = add_task(hub, "Fix the loader")
    second = add_task(hub, "Fix the writer")
    hub.crew.schedule()
    assert hub.board.get_task(first)["assignee"] == "worker-1"
    assert hub.board.get_task(second)["status"] == "open"  # it waits for a worker first
    # The tracer takes it once it waited: neither an item to hire for it, nor a plan for the tracer.
    assert hub.crew.backlog() == {}
    assert [actor["name"] for actor in hub.crew.unoccupied()] == ["numerics-1"]
    with hub.board._write() as db:  # it waited longer than fallback_minutes
        db.execute(
            "UPDATE tasks SET updated = ? WHERE id = ?", (time.time() - hub.settings.fallback_minutes * 60 - 1, second)
        )
    hub.board.set_task("tracer-1", first)  # busy for a while
    assert hub.crew.backlog() == {"worker": 1}  # numerics-1 costs money: it takes no routine work
    hub.crew.schedule()
    assert hub.board.get_task(second)["status"] == "open"
    hub.board.set_task("tracer-1", None)
    hub.crew.schedule()
    assert hub.board.get_task(second)["assignee"] == "tracer-1"
    assert hub.board.events()[0]["reason"].startswith(
        f"Task t{second} waited 10 minutes for a worker: tracer-1, a tracer"
    )
    hub.board.close()


def test_a_crew_of_specialists_takes_the_workers_tasks_at_once(config_file, tmp_path, monkeypatch):
    # The Admin hired specialists tailored to the work and no worker: a task for a worker goes to one at once, on
    # any model, since no worker would ever take it.
    hub = make_swarm(config_file, tmp_path, monkeypatch, ROLES, {})
    hub.crew.hire("admin", "framer", "claude", like="worker", prompt="Writes LaTeX frames.")
    first = add_task(hub, "Write the title frame")
    assert hub.crew.backlog() == {}  # no item to hire a worker for it
    hub.crew.schedule()
    assert hub.board.get_task(first)["assignee"] == "framer-1"
    assert (
        hub.board.events()[0]["reason"]
        == f"Task t{first} is for a worker, and the crew has none: framer-1, a framer, takes it."
    )
    hub.crew.hire("admin", "worker", "small")
    hub.board.set_task("worker-1", first)  # with a worker, its tasks wait for it first, as ever
    second = add_task(hub, "Write the last frame")
    hub.board.set_task("framer-1", None)
    hub.crew.schedule()
    assert hub.board.get_task(second)["status"] == "open"
    hub.board.close()


def test_every_agent_has_a_profile_the_others_read(config_file, tmp_path, monkeypatch):
    roles = {
        **ROLES,
        "worker": {"mode": "read", "description": "Does the work, with the evidence."},
        "reviewer": {"kinds": ["review"], "prompt": "You review conclusions. You check every number."},
    }
    hub = make_swarm(
        config_file, tmp_path, monkeypatch, roles, {"worker": ("m", 1), "reviewer": ("small", 1)},
        specialists=SPECIALISTS, skills=SKILLS,
    )  # fmt: skip
    hub.crew.hire("admin", "numerics", "claude")
    hub.crew.hire("admin", "tracer", "m", like="worker", prompt="Traces where the loss turns NaN.")
    abouts = {profile["name"]: profile["about"] for profile in hub.crew.profiles()}
    assert abouts == {
        "worker-1": "Does the work, with the evidence.",  # its role's description
        "reviewer-1": "You review conclusions.",  # without one, the first sentence of its prompt
        "numerics-1": "Knows floating point: traces where a loss turns NaN.",  # the specialist's
        "tracer-1": "Traces where the loss turns NaN.",  # the prompt of a role the Admin made
    }
    task = add_task(hub, "Find the NaN")
    hub.crew.schedule()
    agent = Actor(hub.board.get_task(task)["assignee"], "member")
    tools = SwarmTools(hub.directory, "none", ToolsConfig(), Direct(hub, agent), hub.board.get_task(task))
    crew = tools.call("profiles", "{}")
    assert (
        f"- {agent.name}, worker on m, working on task t{task} (Find the NaN): Does the work, with the evidence."
        in crew
    )
    assert "- numerics-1, numerics on claude, idle: Knows floating point" in crew and "score" not in crew
    one = tools.call("profiles", '{"agent": "numerics-1"}')
    assert one == (
        "numerics-1: numerics (member) on claude, idle.\nDoes: Knows floating point: traces where a loss turns NaN.\n"
        "Skills: kahan"
    )
    assert tools.call("profiles", '{"agent": "nobody"}') == "No agent nobody in the crew."
    digest = hub.crew.digest(agent, task)
    assert "The crew, by role; read a profile with the profiles tool, and tag an agent with @name" in digest
    assert "- numerics (numerics-1; reads files): Knows floating point: traces where a loss turns NaN." in digest
    assert "- reviewer (reviewer-1; reads files): You review conclusions." in digest
    assert (
        "- worker (work, read tools, member): Does the work, with the evidence." in hub.crew.describe()
    )  # for the Admin
