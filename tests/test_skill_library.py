"""The skill library, as the role library: the skills of the swarm and of its subforums, and those the Admins made,
kept beside the board for every subforum, found by meaning and by words, and given as they are; and the skills in the
prompt optimization, swarm-architect first.
"""

import json
import struct
import time
from pathlib import Path

import pytest
import yaml
from test_admin import CREW, MODELS, ROLES
from test_crew import FakeProcess
from test_daemon import ME, join, repository, runner, swarm, wait_for  # noqa: F401  the fixtures
from test_distill import board_with_work, write_out  # noqa: F401  the fixture
from test_master import call, master  # noqa: F401  the fixture
from test_shared_work import Script
from test_teamwork import ADMIN, Direct

from f9_swarm.cli.swarm import subforum_config
from f9_swarm.config import PromptsFile, load_config
from f9_swarm.swarm import executor as executor_module
from f9_swarm.swarm import lifecycle, member
from f9_swarm.swarm.admin import AdminTools, manual_of
from f9_swarm.swarm.board import BoardError
from f9_swarm.swarm.crew import TAKEN_SKILLS
from f9_swarm.swarm.distill import cap_of
from f9_swarm.swarm.hub import Hub, route
from f9_swarm.swarm.library import Library
from f9_swarm.swarm.powers import Actor, Forbidden
from f9_swarm.swarm.subagents import Subagent

HISTOS = "Book every histogram with its systematic variations. Run the closure test before you report."


def vec(*values):
    """Return a vector as the library keeps it."""
    return struct.pack(f"{len(values)}f", *values)


def test_the_library_keeps_a_skill_once_by_its_name_and_finds_it_by_words_and_by_meaning(tmp_path):
    library = Library(tmp_path / "library.db")
    assert library.add_skill("root-histos", "Histograms with ROOT.", HISTOS, ["worker"], [], "skills")
    assert not library.add_skill("root-histos", "Another", "Other know-how")  # a name is one skill
    library.add_skill("pytest", "Run the tests.", "Run pytest -q.", source="user", user="ann")
    with pytest.raises(ValueError, match="comes from one of skills, user, not 'admin'"):
        library.add_skill("root-histos-of-mine", "Mine.", "Book them.", source="admin")  # never kept
    library.used("root-histos", 2)
    assert [skill["name"] for skill in library.skills()] == ["root-histos", "pytest"]  # the most given first
    assert library.get_skill("root-histos")["agents"] == ["worker"]
    assert [skill["name"] for skill in library.search("closure systematic", kind="skill")] == ["root-histos"]
    assert library.search("closure systematic") == []  # the roles are another kind
    with pytest.raises(ValueError, match="comes from one of"):
        library.add_skill("x", "d", "i", source="elsewhere")
    if not library.vectors:
        return
    pending = library.unembedded(10, "skill")
    assert [text.split(":")[0] for _, text in pending] == ["root-histos", "pytest"]
    library.store_vectors([(pending[0][0], vec(1, 0)), (pending[1][0], vec(0, 1))], "embedder", "skill")
    assert library.unembedded(10, "skill") == [] and library.unembedded(10, "role") == []
    found = library.search("nothing like it", vec(0.1, 1.0), kind="skill")
    assert [skill["name"] for skill in found] == ["pytest", "root-histos"]  # by meaning, whatever their uses
    library.keep_vectors_of("another-embedder")
    assert len(library.unembedded(10, "skill")) == 2  # every skill is embedded anew
    library.close()


@pytest.fixture
def two(config_file, tmp_path, monkeypatch):
    """Return the hubs of two subforums, not serving, that share one library, with the library and the config file;
    their tasks' processes are fakes.
    """
    monkeypatch.setattr(executor_module, "popen", FakeProcess)
    path = config_file(models=MODELS, roles=ROLES, crew=CREW, swarm={"dir": str(tmp_path / "swarms")})
    library = Library(tmp_path / "library.db")
    hubs = []
    for number, goal in enumerate(("Find the NaN", "Book the histograms")):
        config = load_config(path)  # each its own, as the daemon has them
        directory = lifecycle.create(config.swarm, goal, tmp_path / f"user-{number}", 1.0, 10.0)
        hub = Hub(config, directory, path, library=library)
        hub.board.set("status", "running")
        hub.board.set("owner", f"user-{number}")
        hubs.append(hub)
    yield hubs, library, path
    for hub in hubs:
        hub.board.close()
    library.close()


def test_a_skill_an_admin_makes_up_stays_with_its_subforum(two, monkeypatch):
    (first, second), library, path = two
    made = route(first, ADMIN, "POST", "/api/skills", {}, {"name": "root-histos", "description": "Histograms with "
                 "ROOT, booked and closed.", "instructions": HISTOS})  # fmt: skip
    assert made == {"text": "Made the skill root-histos: give it with hire's skills."}
    assert library.get_skill("root-histos") is None  # it fits its subforum alone: the library never keeps it
    kept = json.loads(first.board.get(TAKEN_SKILLS))["root-histos"]
    assert kept["instructions"] == HISTOS and "root-histos" in first.config.skills
    with pytest.raises(BoardError, match="exists already"):
        first.crew.make_skill("admin", "root-histos", "Again", "Other")
    with pytest.raises(BoardError, match="name of letters"):
        first.crew.make_skill("admin", "no good", "Bad", "Bad")
    with pytest.raises(BoardError, match="needs a description"):
        first.crew.make_skill("admin", "empty", "", "Steps")
    with pytest.raises(Forbidden):
        route(first, Actor("worker-1", "member"), "POST", "/api/skills", {}, {"name": "x", "description": "d",
                                                                               "instructions": "i"})  # fmt: skip
    # The Admin of another subforum finds nothing of it, and cannot give it.
    assert "skill library" not in second.crew.describe()
    with pytest.raises(BoardError, match="There is no skill root-histos"):
        second.crew.hire("admin", "worker", "m", skills=["root-histos"])
    [hired] = first.crew.hire("admin", "worker", "m", skills=["root-histos"])  # its own subforum gives it
    assert first.board.actor(hired)["skills"] == ["root-histos"]
    fresh = load_config(path, lifecycle.files_of(first.directory))  # as a restart of the daemon loads it
    again = Hub(fresh, first.directory, path, board=first.board, library=library)
    assert again.config.skills["root-histos"].instructions == HISTOS  # the subforum keeps it, after a restart too
    taught = PromptsFile("v1", {"skills/root-histos.md": "Book them, then close them."})
    assert again.crew.skill_of("root-histos", kept).instructions == HISTOS
    again.config.prompts = taught  # a subforum of a version that optimized it
    assert again.crew.skill_of("root-histos", kept).instructions == "Book them, then close them."
    # Its agent's process, whose skills file lacks it, reads it through the hub.
    task = first.board.add_task("admin", "Book the histograms", role="worker", assignee=hired)
    first.board.update_task(task, status="working")
    fresh = load_config(path, lifecycle.files_of(first.directory))  # as the agent's process loads it
    assert "root-histos" not in fresh.skills
    told = []
    monkeypatch.setattr(member, "connect", lambda *args: Script())
    monkeypatch.setattr(member, "preamble", lambda agent, spec, skills, *args, **kwargs: told.extend(skills) or "You.")
    member.work(fresh, first.directory, Direct(first, Actor(hired, "member")), task, "m")
    assert [(skill.name, skill.instructions) for skill in told] == [("root-histos", HISTOS)]


def test_the_daemon_keeps_the_skills_of_the_swarm_and_forgets_those_admins_made_up(
    swarm,  # noqa: F811
    runner,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    daemon, config, _ = swarm
    forum = join(daemon, config, runner.token, repository(tmp_path / "a"))
    board = daemon.board.scope(forum)
    taken = {"root-histos": {"description": "Histograms.", "instructions": HISTOS, "tools": []}}
    board.set(TAKEN_SKILLS, json.dumps(taken))  # its Admin made it: the subforum keeps it
    library = daemon.library
    with library._lock:  # as a library of before kept it, with its revision
        library._db.execute(
            "INSERT INTO skills (name, description, instructions, source, forum, user, created)"
            " VALUES ('root-histos', 'Histograms.', ?, 'admin', ?, 'ann', 1.0)",
            (HISTOS, forum),
        )
        made = library._db.execute("SELECT id FROM skills WHERE name = 'root-histos'").fetchone()[0]
        library._db.execute("INSERT INTO pending_skills (skill) VALUES (?)", (made,))
        library._db.execute(
            "INSERT INTO revisions (kind, name, revision, description, text, by, created)"
            " VALUES ('skill', 'root-histos', 1, 'Histograms.', 'Book them.', 'ann', 1.0)"
        )
    library.add_skill("pytest", "Run the tests.", "Run pytest -q.", source="user", user="bob")  # a user's stays
    if library.vectors:
        monkeypatch.setattr(daemon.pool, "embed", lambda texts, query=False: [vec(1, 0) for _ in texts])
        daemon.embed_round("qwen3-embedding-0.6b")
        assert library.unembedded(10, "skill") == []
    with library._lock:
        library._db.execute("INSERT OR IGNORE INTO pending_skills (skill) VALUES (?)", (made,))
    assert daemon.seed_library() == 0  # nothing new, and the skill its Admin made left
    assert library.get_skill("root-histos") is None and library.history("skill", "root-histos") == []
    assert [skill["name"] for skill in daemon.library_page(ME)["skills"]] == ["pytest"]
    with library._lock:
        assert library._db.execute("SELECT COUNT(*) FROM pending_skills WHERE skill = ?", (made,)).fetchone()[0] == 0
        if library.vectors:
            assert library._db.execute("SELECT COUNT(*) FROM vec_skills WHERE rowid = ?", (made,)).fetchone()[0] == 0
    assert "root-histos" in daemon.hubs[forum].config.skills or json.loads(board.get(TAKEN_SKILLS))["root-histos"]


def test_a_version_of_the_prompts_stands_for_the_know_how_of_the_skills_it_has(config_file, tmp_path):
    skills = {
        "architect": {"description": "Design the swarm.", "instructions": "Hire planners first.", "agents": ["admin"]},
        "pytest": {"description": "Run the tests.", "instructions": "Run pytest.", "agents": ["worker"]},
    }
    path = config_file(roles={"worker": {"prompt": "You work."}}, crew={"models": ["claude"]}, skills=skills)
    folder = tmp_path / "forum"
    folder.mkdir()
    taught = {"skills/architect.md": "Design the crew from the areas of the goal.\n"}
    (folder / "prompts.yaml").write_text(yaml.safe_dump({"version": "v2", "files": taught}))
    config = load_config(path)
    found = load_config(path, lifecycle.files_of(folder))
    assert found.skills["architect"].instructions == "Design the crew from the areas of the goal."
    assert found.skills["pytest"].instructions == "Run pytest."  # what the version does not have stays
    assert "Design the crew from the areas of the goal." in manual_of(found)
    assert "Hire planners first." in manual_of(config)
    # `f9-swarm manual` reads the Admin's manual of the subforum, with its version.
    assert "Design the crew from the areas of the goal." in manual_of(subforum_config(config, path, str(folder)))
    assert cap_of("skills/architect.md", {"role_words": 10, "admin_words": 20, "skill_words": 30}) == 30


def test_a_distillation_optimizes_the_skills_when_asked(board_with_work, monkeypatch):  # noqa: F811
    daemon, _, _, _, _ = board_with_work
    daemon.library.add_skill("architect", "Design the swarm.", "Hire planners first.", ["admin"], [], "skills")
    started = []

    def start(user, data):
        agent = Subagent(f"pass{len(started)}", user, data["model"], data["mode"], "", data["effort"], data["task"],
                         copy=data["copy"], status="running", client=data["client"], cap_usd=data["cap_usd"])  # fmt: skip
        daemon.subagents.agents[agent.id] = agent
        started.append(data)
        return agent.shown()

    def finish(index, number):
        write_out(started[index]["copy"], {"skills/architect.md": "Design the crew from the areas.",
                                           "skills/unknown.md": "No such skill."})  # fmt: skip
        agent = daemon.subagents.agents[f"pass{index}"]
        agent.status, agent.ended = "done", time.time()
        wait_for(lambda: daemon.library.distillation(number)["status"] == "review")
        return {item["path"] for item in daemon.optimizer.distillations.review(number)["candidates"]}

    monkeypatch.setattr(daemon.subagents, "start", start)
    distillations = daemon.optimizer.distillations
    assert distillations.defaults()["skills"] is True and distillations.defaults()["skill_words"] > 4040
    number = distillations.start(ME, {"model": "claude", "skill_words": 1000})["id"]
    wait_for(lambda: len(started) == 1)
    assert "out/skills/<name>.md" in started[0]["task"] and "each skill under 1000" in started[0]["task"]
    corpus = Path(started[0]["copy"]) / "repo" / "corpus" / "prompts" / "skills"
    assert (corpus / "architect.md").read_text() == "Hire planners first."
    assert "- architect: Design the swarm. For the agents of admin" in (corpus / "INDEX.md").read_text()
    assert finish(0, number) == {"skills/architect.md"}  # a skill the swarm has, and none it does not
    distillations.reject(ME, number)
    other = distillations.start(ME, {"model": "claude", "skills": False})["id"]
    wait_for(lambda: len(started) == 2)
    assert "Write no skills/" in started[1]["task"]
    assert finish(1, other) == set()  # the skills stay as they are


def test_the_library_tab_shows_both_libraries_to_everyone_and_the_distillation_offers_the_skills():
    web = Path(__file__).resolve().parents[1] / "f9_swarm" / "web"
    page = (web / "front.html").read_text()
    view = page[page.index("async function viewLibrary(") : page.index("// A user adds a role or a skill")]
    assert "${libraryRoles(data.roles)}" in view and "${librarySkills(data.skills)}" in view
    assert 'id="add-role"' in view and 'id="add-skill"' in view  # every user adds to them
    assert (
        'if (parts[0] === "library") return parts[1] ? viewLibraryEntry(' in page
        and "Role library</h3>${library"
        not in (page[page.index("async function viewMaster(") : page.index("async function viewMasterCrew(")])
    )  # no longer on the Master page
    header = (web / "header.html").read_text()
    nav = header[header.index('<nav id="nav">') : header.index("</nav>")]
    assert [part.split(">")[-1] for part in nav.split("</a>")[:-1]] == [
        "Home", "Knowledge base", "Code base", "Swarms", "Compute", "Costs", "Pledges",
    ]  # fmt: skip  # no Library tab: the Swarms tab lists the library
    swarms = page[page.index("function viewForums(") : page.index("function viewTopics(")]
    assert (
        '<a href="#/library">List all roles and skills</a>' in swarms and '<a href="#/topics">All topics</a>' in swarms
    )
    side = page[page.index("function renderSide(") : page.index("async function route(")]
    assert "front.topics.slice(" not in side  # no cloud of every subforum's topics: All topics lists them
    roles = page[page.index("function libraryRoles(") : page.index("function librarySkills(")]
    assert "role.models" not in roles  # the roles list without the models they run on
    assert 'name="skills"' in page and "skills: form.elements.skills.checked" in page
    assert 'name="skill_words"' in page


def test_every_user_reads_the_library_and_adds_a_role_or_a_skill(master):  # noqa: F811
    seen = call(master, master.bob, "/api/library").json()  # bob is no master
    assert {"roles", "skills", "likes"} <= set(seen) and "worker" in seen["likes"]
    role = {"name": "root-expert", "like": "worker", "description": "", "prompt": "Knows ROOT. Books histograms."}
    added = call(master, master.bob, "/api/library/roles", role).json()
    assert (added["source"], added["user"], added["description"]) == ("user", "bob", "Knows ROOT")
    skill = {"name": "root-histos", "description": "Histograms with ROOT.", "instructions": HISTOS}
    assert call(master, master.bob, "/api/library/skills", skill).json()["instructions"] == HISTOS
    for path, wrong in (("roles", role), ("roles", {**role, "name": "other", "like": "nobody"}),
                        ("roles", {**role, "name": "other", "prompt": " "}), ("skills", skill),
                        ("skills", {**skill, "name": "bad name"}), ("skills", {**skill, "name": "x", "description": ""})):  # fmt: skip
        assert call(master, master.bob, f"/api/library/{path}", wrong).status_code == 400, (path, wrong)
    assert master.daemon.library.get_skill("root-histos")["source"] == "user"
    assert "added by bob" in AdminTools(Direct(master.daemon.hub_of(master.forum), ADMIN)).call(
        "skills", json.dumps({"query": "closure"})
    )
