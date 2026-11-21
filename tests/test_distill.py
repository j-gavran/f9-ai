"""The distillation of the board into better prompts: the corpus it reads, its passes as subagents of a master, the
review of what they propose, and the versions of the prompts that the masters adopt.
"""

import json
import shutil
import stat
import subprocess
import time
from pathlib import Path

import pytest
from test_daemon import ME, join, repository, runner, swarm, wait_for  # noqa: F401  the fixtures
from test_integration import ADMIN
from test_master import call, master  # noqa: F401  the fixture
from test_shared_work import git

from f9_swarm.swarm.admin import MANUAL
from f9_swarm.swarm.board import BoardError
from f9_swarm.swarm.corpus import Scrubber
from f9_swarm.swarm.distill import prompts_of
from f9_swarm.swarm.library import Library
from f9_swarm.swarm.subagents import Subagent

FRONT = Path(__file__).resolve().parents[1] / "f9_swarm" / "web" / "front.html"


def test_the_corpus_takes_the_secrets_out_of_every_text():
    scrub = Scrubber(["Board-token-of-a-user-1234"])
    text = (
        "key sk-ant-api03-abcdefghijklmnopqrstuvwxyz and glpat-abcdefghijklmnop1234 then password=hunter2hunter2 "
        "with Authorization: Bearer abcdefghijklmnopqrstuvwx, KRB5CCNAME=FILE:/tmp/krb5cc_1234 and /tmp/krb5cc_99, "
        "F9_SWARM_TOKEN=abcdefgh12345678 and ?token=Board-token-of-a-user-1234 and\n"
        "-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n-----END OPENSSH PRIVATE KEY-----\n"
        "task_tokens: 150000, max_turns: 15"
    )
    scrubbed = scrub(text)
    for secret in ("sk-ant-api03", "glpat-abcd", "hunter2", "Bearer abcdef", "krb5cc_1234", "krb5cc_99",
                   "abcdefgh12345678", "Board-token-of-a-user", "OPENSSH PRIVATE KEY-----\nabc"):  # fmt: skip
        assert secret not in scrubbed
    assert "task_tokens: 150000, max_turns: 15" in scrubbed  # what only looks like a secret's name stays
    assert scrub.row({"title": "password=hunter2hunter2", "id": 3}) == {"title": "password=[secret]", "id": 3}


def accepted_result(daemon, forum, tmp_path, title="Make x two"):
    """Have worker-1, on Claude, do task `title` of `forum` on a branch of its own, and accept its conclusion; return
    the task and the conclusion.
    """
    board = daemon.board.scope(forum)
    hub = daemon.hubs[forum]
    repo = Path(board.get("workdir"))
    task = board.add_task("admin", title, "Make x two in calc.py.", role="worker")
    board.update_task(task, model="claude", assignee="worker-1", status="working")
    branch = f"swarm/{hub.directory.name}/t{task}-worker-1"
    tree = tmp_path / f"tree-{task}"
    git(repo, "worktree", "add", "-q", "-b", branch, str(tree), board.get("integration"))
    (tree / "calc.py").write_text(f"x = {task + 1}\n")  # x = 2 for the first task
    git(tree, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-am", title)
    git(repo, "worktree", "remove", "--force", str(tree))
    post = board.post("worker-1", "conclusion", title, body="x is two now.", task=task)
    hub.decide(ADMIN, {"posts": [post], "verdict": "accepted", "reason": "Checked."})
    return task, post


@pytest.fixture
def board_with_work(swarm, runner, tmp_path, monkeypatch):  # noqa: F811
    """Return the daemon, with a subforum whose result was accepted, with a wake and a task's run
    in its runs; and a benchmark's subforum.
    """
    daemon, config, _ = swarm
    daemon.config.daemon.subagents = str(tmp_path / "copies")
    forum = join(daemon, config, runner.token, repository(tmp_path / "a"))
    bench = join(daemon, config, runner.token, repository(tmp_path / "b"), goal="Bench the loader")
    board = daemon.board.scope(forum)
    task, post = accepted_result(daemon, forum, tmp_path)
    accepted_result(daemon, bench, tmp_path)
    board.update_task(task, run="20261112-120000-task-t1-x-abc123")
    board.add_evidence(post, {"test": "pytest -q: failed before, passed after"})
    runs = daemon.forums / forum / "runs"
    runs.mkdir(exist_ok=True)
    token = runner.token
    for name, words in (("20261112-120000-task-t1-x-abc123", "I made x two."),
                        ("20261112-110000-your-briefing-goal-def456", "I hired a worker."),
                        ("20261112-130000-summarize-for-the-admin-aaa111", "Two results wait.")):  # fmt: skip
        run = {
            "id": name, "created": "2026-11-12T12:00:00", "model": "claude", "status": "done", "turns": 2,
            "tool_calls": 1, "cost_usd": 0.5, "elapsed_s": 30, "final": words, "earlier": [],
            "messages": [
                {"role": "system", "content": "You are an agent."},
                {"role": "user", "content": f"Your briefing: use the token {token} to reach the board."},
                {"role": "assistant", "content": words, "tool_calls": [
                    {"id": "1", "function": {"name": "bash", "arguments": json.dumps({"command": "pytest -q"})}}]},
                {"role": "tool", "tool_call_id": "1", "content": "3 passed"},
            ],
        }  # fmt: skip
        (runs / f"{name}.json").write_text(json.dumps(run))
    return daemon, forum, bench, task, post


def test_the_corpus_has_the_board_with_its_labels_the_runs_and_the_prompts(board_with_work):
    daemon, forum, _, task, post = board_with_work
    found = daemon.optimizer.distillations.export_only(ME, {})
    out = Path(found["path"])
    assert (found["subforums"], found["wakes"], found["transcripts"]) == (1, 1, 3)  # never the benchmark's
    rows = {name: [json.loads(line) for line in (out / f"{name}.jsonl").read_text().splitlines()]
            for name in ("subforums", "tasks", "posts", "wakes", "events")}  # fmt: skip
    assert [row["forum"] for row in rows["subforums"]] == [forum] and rows["subforums"][0]["goal"]
    [work] = [row for row in rows["tasks"] if row["id"] == task]
    assert (work["result"]["verdict"], work["model"]) == ("accepted", "claude") and "merge" not in work
    assert "audit" not in work  # the board is the truth: the check, the reviews, the decision
    assert work["decision"]["author"] == "admin"
    [result] = [row for row in rows["posts"] if row["id"] == post]
    assert result["evidence"]["test"].startswith("pytest") and result["verdict"] == "accepted"
    assert rows["wakes"][0]["tools"] == {"bash": 1} and "[token]" in rows["wakes"][0]["briefing"]
    transcript = (out / "transcripts" / forum / "20261112-120000-task-t1-x-abc123.md").read_text()
    assert "I made x two." in transcript and "> bash(" in transcript and "3 passed" in transcript
    assert "[token]" in transcript  # the runner's token is out of it
    assert (out / "prompts" / "admin.md").read_text() == MANUAL
    assert (out / "prompts" / "roles" / "worker.md").read_text() == daemon.config.roles["worker"].prompt
    assert (out / "prompts" / "VERSION").read_text() == "config\n" and "1 subforums" in (out / "README.md").read_text()
    assert stat.S_IMODE((out / "tasks.jsonl").stat().st_mode) == 0o440  # read, never written by the passes
    again = daemon.optimizer.distillations.export_only(ME, {"transcripts": False})
    assert (again["subforums"], again["transcripts"]) == (1, 0)
    assert daemon.optimizer.distillations.export_only(ME, {"leave_out": forum})["subforums"] == 0


def write_out(copy, files):
    """Have a pass write `files` in the out/ of its copy `copy`."""
    for name, text in files.items():
        path = Path(copy) / "repo" / "out" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


def test_three_passes_and_a_fourth_propose_prompts_that_a_master_reviews_and_adopts(board_with_work, monkeypatch):
    daemon, _, _, _, _ = board_with_work
    started = []

    def start(user, data):
        agent = Subagent(f"pass{len(started)}", user, data["model"], data["mode"], "", data["effort"], data["task"],
                         copy=data["copy"], status="running", client=data["client"], cap_usd=data["cap_usd"])  # fmt: skip
        daemon.subagents.agents[agent.id] = agent
        started.append(data)
        return agent.shown()

    def end(index, used=2.0):
        agent = daemon.subagents.agents[f"pass{index}"]
        agent.used = (0, 0, 0, used, 1)
        agent.status, agent.ended = "done", time.time()

    monkeypatch.setattr(daemon.subagents, "start", start)
    distillations = daemon.optimizer.distillations
    with pytest.raises(BoardError, match="one pass, or three"):
        distillations.start(ME, {"passes": 2, "model": "claude"})
    daemon.pool.set_pledge(ME, 0.0, False)  # nobody pledges Claude: its passes would wait for good
    with pytest.raises(BoardError, match="No pass can run on claude: nobody pledges it"):
        distillations.start(ME, {"passes": 3, "model": "claude"})
    daemon.pool.set_pledge(ME, 50.0, False)
    daemon.pool.set_budget({})  # and none while the masters' budget gives it no agent
    with pytest.raises(BoardError, match="No pass can run on claude: the masters' budget gives it no agent"):
        distillations.start(ME, {"passes": 3, "model": "claude"})
    daemon.pool.set_budget({"claude": 2})
    found = distillations.start(ME, {"passes": 3, "model": "claude", "pass_usd": 5, "role_words": 60})
    number = found["id"]
    wait_for(lambda: daemon.library.distillation(number)["status"] == "distilling")
    with pytest.raises(BoardError, match="under way"):
        distillations.start(ME, {"model": "claude"})
    assert len(started) == 3 and {data["client"] for data in started} == {"distill"}
    for part in (  # every prompt judged by its own evidence, the Admin's by its wakes, each with a verdict
        "2. Judge every prompt by its own evidence:", "the Admin's manual, by the Admins' wakes (wakes.jsonl)",
        "up to $5 for this pass", "1. A verdict for every prompt of corpus/prompts/",
        "The Admin's manual needs 3 distinct wakes that show it, a skill 2 distinct subforums",
        "in a subforum without a check command, its work merged cleanly", "Missing data means unknown, not clean",
    ):  # fmt: skip
        assert part in " ".join(started[0]["task"].split())  # however its lines wrap
    assert {(data["mode"], data["cap_usd"], data["model"]) for data in started} == {("full", 5.0, "claude")}
    assert "Keep each role's or specialist's prompt under 60 words" in started[0]["task"]
    repo = Path(started[0]["copy"]) / "repo"
    assert (repo / "corpus" / "tasks.jsonl").is_file() and (repo / "out").is_dir()
    tracked = subprocess.run(["git", "-C", str(repo), "ls-files"], capture_output=True, text=True).stdout
    assert "corpus" not in tracked  # read, never in its patch
    worker = "You do one task. Run the test before and after your change."
    for index in range(3):
        write_out(started[index]["copy"], {"roles/worker.md": worker, "report.md": f"Pass {index}: [12/40]",
                                          "junk.txt": "no", "roles/nobody.md": "no"})  # fmt: skip
        end(index)
    wait_for(lambda: daemon.library.distillation(number)["status"] == "reconciling")
    fourth = Path(started[3]["copy"]) / "repo"
    assert (fourth / "out-1" / "roles" / "worker.md").read_text() == worker and (fourth / "out-3").is_dir()
    assert "Three independent passes" in started[3]["task"]
    reconcile = " ".join(started[3]["task"].split())
    assert "out/report.md starts with a verdict for every prompt of corpus/prompts/" in reconcile
    assert "All passes read the same corpus: never add their counts." in reconcile
    write_out(started[3]["copy"], {
        "roles/worker.md": worker, "specialists/root-expert.md": "Like: worker\nKnows ROOT.\n", "roles/nobody.md": "x",
        "admin.md": MANUAL, "report.md": "Kept: run the test [30/90].", "routing.md": "Inspector on another family.",
    })  # fmt: skip
    end(3, used=1.0)
    wait_for(lambda: daemon.library.distillation(number)["status"] == "review")
    review = distillations.review(number)
    assert review["usd"] == 7.0 and "# Report" in review["report"] and "# Routing" in review["report"]
    paths = {item["path"]: item for item in review["candidates"]}
    assert set(paths) == {"roles/worker.md", "specialists/root-expert.md"}  # what changes, and nothing else
    assert paths["roles/worker.md"]["current"] == daemon.config.roles["worker"].prompt
    # A master reviews: edits and accepts one, rejects the other; a prompt over its words is not accepted.
    with pytest.raises(BoardError, match="over its 60"):
        distillations.judge(ME, number, "roles/worker.md", "accepted", "word " * 61)
    edited = "You do one task. Run its test before and after your change, and say both results."
    distillations.judge(ME, number, "roles/worker.md", "accepted", edited)
    distillations.judge(ME, number, "specialists/root-expert.md", "accepted", None)
    assert distillations.adopt(ME, number, "sharper workers") == {"version": "v1"}
    assert daemon.library.distillation(number)["status"] == "adopted"
    assert daemon.library.version_files("v1") == {
        "roles/worker.md": f"{edited}\n", "specialists/root-expert.md": "Knows ROOT.\n",
    }  # fmt: skip
    assert daemon.library.get("root-expert")["prompt"] == "Knows ROOT."  # a new specialist joins the library
    assert daemon.library.active() == "config"  # until a master makes it the active one
    distillations.activate(ME, "v1")
    current = prompts_of(daemon.config, daemon.library, daemon.library.version_files("v1"))
    assert current["roles/worker.md"] == f"{edited}\n" and current["admin.md"] == MANUAL  # the rest as it was
    distillations.activate(ME, "config")
    assert daemon.library.active() == "config"
    with pytest.raises(BoardError):
        distillations.activate(ME, "v9")
    assert any("adopted the prompts of distillation" in event["reason"] for event in daemon.board.events(limit=30))


def test_a_distillation_stops_on_a_masters_word_and_at_a_restart(board_with_work, monkeypatch, tmp_path):
    daemon, _, _, _, _ = board_with_work
    stopped = []

    def start(user, data):
        agent = Subagent("only", user, data["model"], data["mode"], "", data["effort"], data["task"],
                         copy=data["copy"], status="running", client=data["client"], cap_usd=data["cap_usd"])  # fmt: skip
        daemon.subagents.agents[agent.id] = agent
        return agent.shown()

    monkeypatch.setattr(daemon.subagents, "start", start)
    monkeypatch.setattr(daemon.subagents, "stop", lambda user, agent: stopped.append(agent))
    number = daemon.optimizer.distillations.start(ME, {"model": "claude"})["id"]
    wait_for(lambda: daemon.library.distillation(number)["status"] == "distilling")
    assert daemon.optimizer.distillations.stop(ME, number)["status"] == "stopped" and stopped == ["only"]
    library = Library(tmp_path / "library.db")
    library.update_distillation(library.add_distillation(ME, {}), status="distilling")
    assert library.stop_unfinished() == 1 and library.distillations()[0]["error"].startswith("The daemon restarted")
    library.close()


def test_a_subagent_stops_at_its_cap_of_dollars(swarm, tmp_path):  # noqa: F811
    daemon, _, _ = swarm
    agent = Subagent("capped", ME, "claude", "none", "", "", "Think.", status="running", cap_usd=1.0)
    daemon.subagents.agents[agent.id] = agent
    assert daemon.subagents.progress(agent.token, {"usd": 0.5}) == {"stop": None}
    assert "your cap of $1.00" in daemon.subagents.progress(agent.token, {"usd": 1.2})["stop"]


def test_only_a_master_reads_and_reviews_a_distillation(master):  # noqa: F811
    assert call(master, master.bob, "/api/optimize/distill/1").status_code == 403
    assert call(master, master.mine, "/api/optimize/distill/1").status_code == 400  # no such distillation
    assert call(master, master.mine, "/api/optimize/versions/config").json() == {"name": "config", "files": {}}
    assert call(master, master.mine, "/api/optimize/versions/v7").status_code == 404


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_the_review_shows_what_a_prompt_loses_and_gains_sentence_by_sentence(tmp_path):
    page = FRONT.read_text()
    source = page[page.index("function promptDiff(") : page.index("async function viewDistillation(")]
    script = tmp_path / "diff.js"
    script.write_text(
        "const esc = (text) => text;\n" + source
        + "\nprocess.stdout.write(promptDiff('Keep this. Drop that. Keep the end.', 'Keep this. Add one. Keep the end.'));\n"
    )  # fmt: skip
    done = subprocess.run(["node", str(script)], capture_output=True, text=True, check=True, timeout=60)
    assert (
        done.stdout
        == '<div class="prompt-diff">Keep this. <del>Drop that.</del> <ins>Add one.</ins> Keep the end.</div>'
    )
    assert 'parts[1] === "distill" ? viewDistillation(Number(parts[2])) : viewOptimize()' in page
    assert "${distillSection(data)}" in page and "data-activate=" in page
