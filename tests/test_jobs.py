"""Long jobs that agents hand to the hub: a task of kind job that no agent takes, which the hub watches and ends when
its process ends, so that the work after it starts then.
"""

import json
import socket
import subprocess
import time

import pytest
from test_crew import ROLES, add_task, finish, make_swarm
from test_teamwork import ADMIN, Direct

from f9_ai.agents.tools import ToolsConfig
from f9_ai.swarm import jobs, member
from f9_ai.swarm.board import BoardError
from f9_ai.swarm.executor import LocalExecutor
from f9_ai.swarm.jobs import parse_probe, probe_command, ssh_name
from f9_ai.swarm.powers import Actor
from f9_ai.swarm.tools import SwarmTools, board_tools

HERE = socket.gethostname().split(".")[0]  # this pc, where the jobs of these tests run


@pytest.fixture
def hub(config_file, tmp_path, monkeypatch):
    """Return a hub with two workers that run commands, whose looks at jobs run here, as on its owner's runner."""
    roles = {**ROLES, "worker": {"mode": "full", "task_tokens": 1000, "task_minutes": 30}}
    hub = make_swarm(config_file, tmp_path, monkeypatch, roles, {"worker": ("m", 2)})
    monkeypatch.setattr(hub.crew.executor, "run", LocalExecutor().run)
    monkeypatch.setattr(hub.crew.executor, "can_run", lambda: True)
    yield hub
    hub.board.close()


def start_job(tmp_path, script):
    """Start `script` as an agent starts a long job, in a session of its own with its output in a file."""
    log = tmp_path / "job.log"
    with log.open("w") as output:
        process = subprocess.Popen(
            ["setsid", "nohup", "bash", "-c", script], stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT
        )
    return process, log


def at_work(hub, title):
    """Return a new work task, started, and its agent."""
    task = add_task(hub, title)
    hub.crew.schedule()
    return task, Actor(hub.board.get_task(task)["assignee"], "member")


def tools_of(hub, agent, task, workdir):
    client = Direct(hub, agent)
    return SwarmTools(workdir, "full", ToolsConfig(), client, client.get(f"/api/tasks/{task}"))


def job_of(hub):
    [job] = [task for task in hub.board.tasks() if task["kind"] == "job"]
    return job


def look(hub, job):
    hub.jobs.look(hub.board.get_task(job))
    return hub.board.get_task(job)


def items(hub):
    return [item for item in hub.board.inbox("admin") if item["kind"] == "job"]


def test_an_agent_hands_its_job_to_the_hub_and_the_work_after_it_starts_when_the_job_ends(hub, tmp_path):
    launch, agent = at_work(hub, "Train the ten folds")
    plot = hub.add_task(ADMIN, {"title": "Plot the losses", "role": "worker", "after": [launch]})
    process, log = start_job(tmp_path, "echo epoch 1; sleep 2; echo all folds done")
    tools = tools_of(hub, agent, launch, tmp_path)
    assert {"watch_job", "end_job"} <= {schema["function"]["name"] for schema in tools.schemas()}
    data = {"title": "Ten folds", "host": HERE, "pid": process.pid, "log": str(log), "done": "all folds done"}
    answer = tools.call("watch_job", json.dumps(data))
    job = job_of(hub)
    assert answer.startswith(f"The hub watches the job as task t{job['id']}: process {process.pid} on {HERE}")
    assert f"t{plot} wait for it too" in answer and answer.endswith("then report your task: do not wait for the job.")
    assert (job["status"], job["parent"], job["assignee"], job["created_by"]) == ("working", launch, None, agent.name)
    assert hub.board.get_task(plot)["after"] == sorted([launch, job["id"]])  # the work after the launch waits for it
    assert json.loads(hub.board.get(f"job:{job['id']}"))["started"] == pytest.approx(time.time(), abs=30)
    finish(hub, launch, "done", title="The ten folds train on pc18")
    hub.crew.schedule()
    hub.crew.recover()  # no agent takes it, and a restart of the hub leaves it be
    assert hub.board.get_task(job["id"])["status"] == "working" and hub.crew.work_left()
    assert look(hub, job["id"])["status"] == "working"  # it runs
    assert not hub.crew.ready(hub.board.get_task(plot))  # and the plot waits for it, though the launch reported
    # how it is doing, for every agent: graph_node, the ledger of the digests, the frontier and the website
    node = hub.crew.node(job["id"])
    assert f"The job, as the hub last saw it: process {process.pid} on {HERE}, running " in node
    assert "its log last grew" in node and f"Its log is {log}, which ended so then:\n```\nepoch 1\n```" in node
    assert f"t{job['id']} job, working, the hub watches it" in node
    assert (
        f"- the hub watches job t{job['id']} Ten folds: process {process.pid} on {HERE}, running " in hub.crew.ledger()
    )
    assert f"a job the hub watches, process {process.pid} on {HERE}, running " in hub.crew.frontier()
    [listed] = [task for task in Direct(hub, ADMIN).get("/api/tasks") if task["id"] == job["id"]]
    assert listed["job"].startswith(f"process {process.pid} on {HERE}, running ")
    process.wait()
    ended = look(hub, job["id"])
    post = hub.board.get_post(ended["result"])
    assert (ended["status"], post["title"], post["author"]) == ("done", "Job ended: Ten folds", "hub")
    assert "epoch 1\nall folds done" in post["body"]
    assert hub.crew.ready(hub.board.get_task(plot))  # its result is there to build on
    assert items(hub) == []


def test_a_job_whose_log_lacks_its_mark_fails_and_the_admin_hears_when_nothing_waits_for_it(hub, tmp_path):
    launch, agent = at_work(hub, "Train the ten folds")
    process, log = start_job(tmp_path, "echo epoch 1; sleep 1; echo CUDA out of memory")
    data = {"task": launch, "title": "Ten folds", "host": HERE, "pid": process.pid, "log": str(log), "done": "done"}
    job = hub.watch_job(agent, data)["id"]
    finish(hub, launch, "done", title="The ten folds train on pc18")
    hub.board.update_task(launch, status="done")
    assert hub.crew.work_left()  # the job keeps the goal open
    process.wait()
    failed = look(hub, job)  # the hub saw no start of it: the look finds it over at once
    post = hub.board.get_post(failed["result"])
    assert (failed["status"], post["title"]) == ("failed", "Job failed: Ten folds")
    assert "Its log lacks `done`, the text that marks its success." in post["body"]
    assert "CUDA out of memory" in post["body"]
    [item] = items(hub)
    assert item["subject"].startswith(f"Job t{job} (Ten folds) failed: Process {process.pid} on {HERE} ended.")
    assert item["post"] == failed["result"]
    assert not hub.crew.work_left()


def test_the_text_that_marks_a_jobs_success_counts_anywhere_in_its_log(hub, tmp_path):
    launch, agent = at_work(hub, "Train the ten folds")
    process, log = start_job(tmp_path, f"echo all folds done; head -c {2 * jobs.TAIL_BYTES} /dev/zero | tr '\\0' x")
    process.wait()
    data = {"task": launch, "title": "Ten folds", "host": HERE, "pid": process.pid, "log": str(log)}
    job = hub.watch_job(agent, {**data, "done": "all folds done"})["id"]
    ended = look(hub, job)
    assert ended["status"] == "done" and "all folds done" not in hub.board.get_post(ended["result"])["body"]


def test_a_quiet_job_gets_an_agent_to_look_into_it_which_starts_it_again_in_its_place(hub, tmp_path):
    launch, agent = at_work(hub, "Train the ten folds")
    process, log = start_job(tmp_path, "echo epoch 1; sleep 60")
    deadline = time.monotonic() + 30
    while "epoch 1" not in log.read_text() and time.monotonic() < deadline:  # a busy pc starts it late: else its
        time.sleep(0.05)  # first line comes between the looks, and its log was never quiet
    plot = hub.add_task(ADMIN, {"title": "Plot the losses", "role": "worker", "after": [launch]})
    data = {"task": launch, "title": "Ten folds", "host": HERE, "pid": process.pid, "log": str(log), "quiet": 0.01}
    job = hub.watch_job(agent, data)["id"]
    finish(hub, launch, "done", title="The ten folds train on pc18")
    again = None
    try:
        look(hub, job)  # the first look: its log counts as quiet from here
        time.sleep(1)
        look(hub, job)
        [tending] = [task for task in hub.board.tasks() if task["kind"] == "answer"]
        question = hub.board.get_post(tending["post"])
        assert question["author"] == "hub" and question["title"].startswith(f"How is job t{job} doing? Its log has not")
        assert (tending["role"], tending["priority"], tending["parent"], tending["tools"]) == (
            "worker",
            1,
            job,
            ["bash"],
        )
        assert tending["title"].startswith(f"Look into job t{job}: its log has not grown for ")
        assert f"with replaces t{job}, so that what waits for t{job} waits for it" in tending["detail"]
        assert "epoch 1" in tending["detail"]  # how its log ended at the hub's latest look
        look(hub, job)
        assert len([task for task in hub.board.tasks() if task["kind"] == "answer"]) == 1  # one look at a time
        hub.crew.schedule()
        tender = Actor(hub.board.get_task(tending["id"])["assignee"], "member")
        text = member.task_text(Direct(hub, tender), hub.board.get_task(tending["id"]))
        assert text.startswith(f"Task t{tending['id']}: Look into job t{job}: ") and "Then act:" in text
        process.kill()  # it was stuck: its agent stops it, and the hub ends it not while it looks into it
        process.wait()
        assert look(hub, job)["status"] == "working"
        assert "its process ended while an agent looks into it" in hub.crew.ledger()
        (tmp_path / "again").mkdir()
        again, log2 = start_job(tmp_path / "again", "sleep 60")
        restarted = {**data, "task": tending["id"], "pid": again.pid, "log": str(log2), "replaces": f"t{job}"}
        answer = hub.watch_job(tender, restarted)
        assert hub.board.get_task(job)["status"] == "cancelled"  # replaced
        assert hub.board.get_task(plot)["after"] == sorted([launch, answer["id"]]) and answer["moved"] == [plot]
        assert json.loads(hub.board.get(f"job:{job}"))["replaced_by"] == answer["id"]
    finally:
        for running in (process, again):
            if running is not None:
                running.kill()
                running.wait()


def test_a_job_that_runs_too_long_gets_a_look_and_one_the_hub_cannot_see_goes_to_the_admin(hub, tmp_path, monkeypatch):
    launch, agent = at_work(hub, "Train the ten folds")
    process, log = start_job(tmp_path, "echo epoch 1; sleep 60")
    try:
        data = {
            "task": launch, "title": "Ten folds", "host": HERE, "pid": process.pid, "log": str(log), "hours": 1e-4,
            "quiet": 0.01,
        }  # fmt: skip
        job = hub.watch_job(agent, data)["id"]

        def looks():
            return [task for task in hub.board.tasks() if task["kind"] == "answer"]

        time.sleep(1)
        look(hub, job)
        [tending] = looks()
        assert "longer than the 0.0001 h its agent said" in tending["title"] and items(hub) == []
        time.sleep(1)
        look(hub, job)
        assert looks() == [tending]  # its log is quiet now too, but one look at a time
        hub.board.update_task(tending["id"], status="done")
        look(hub, job)
        [_, quiet] = looks()
        assert "its log has not grown for" in quiet["title"]
        hub.board.update_task(quiet["id"], status="done")
        look(hub, job)
        assert len(looks()) == 2  # once for running long, and once for each quiet spell
        real = hub.crew.executor.run
        monkeypatch.setattr(hub.crew.executor, "run", lambda *args: ("timeout", None, "No runner of its owner runs."))
        look(hub, job)
        assert items(hub) == []  # not at once
        monkeypatch.setattr(jobs, "BLIND_MINUTES", 0.0)
        for _ in range(2):
            look(hub, job)
        [blind] = items(hub)
        assert blind["subject"].startswith("The hub cannot look") and "No runner of its owner runs." in blind["subject"]
        assert "not seen for" in hub.crew.node(job)
        monkeypatch.setattr(hub.crew.executor, "run", real)
        key = f"job:{job}"
        record = json.loads(hub.board.get(key))
        hub.board.set(key, json.dumps({**record, "started": record["started"] - 600}))  # as if another took its id
        assert look(hub, job)["status"] == "done"  # no text marks its success: its end is enough
    finally:
        process.kill()
        process.wait()


def test_an_agent_ends_a_job_that_did_what_it_was_for(hub, tmp_path):
    launch, agent = at_work(hub, "Train the ten folds")
    process, log = start_job(tmp_path, "echo epoch 9 converged; sleep 60")
    try:
        data = {"task": launch, "title": "Ten folds", "host": HERE, "pid": process.pid, "log": str(log), "done": "x"}
        job = hub.watch_job(agent, data)["id"]
        look(hub, job)
        tools = tools_of(hub, agent, launch, tmp_path)
        with pytest.raises(BoardError, match="Say why you end it"):
            hub.end_job(agent, job, {"outcome": "done", "why": " "})
        idle = Actor("worker-2" if agent.name == "worker-1" else "worker-1", "member")
        with pytest.raises(BoardError, match="End a job from a task of the work that you work on"):
            hub.end_job(idle, job, {"outcome": "done", "why": "It converged."})
        answer = tools.call("end_job", json.dumps({"job": f"t{job}", "outcome": "done", "why": "It converged."}))
        ended = hub.board.get_task(job)
        assert answer == f"Job t{job} is done, with your reason and the end of its log in #{ended['result']}."
        post = hub.board.get_post(ended["result"])
        assert ended["status"] == "done" and post["title"] == "Job ended: Ten folds"
        assert post["body"].startswith(f"{agent.name} ended it: It converged.") and "epoch 9 converged" in post["body"]
        with pytest.raises(BoardError, match="is done already"):
            hub.end_job(agent, job, {"outcome": "failed", "why": "Again"})
        assert tools.call("end_job", json.dumps({"job": "the training", "outcome": "done", "why": "x"})).startswith(
            "Error: the training is no task"
        )
    finally:
        process.kill()
        process.wait()


def test_a_job_comes_from_the_work_of_its_agent_and_runs_where_it_says(hub, tmp_path):
    launch, agent = at_work(hub, "Train the ten folds")
    other = Actor("worker-2" if agent.name == "worker-1" else "worker-1", "member")
    data = {"task": launch, "title": "Ten folds", "host": HERE, "pid": 4194000, "log": "/tmp/job.log"}
    with pytest.raises(BoardError, match="Hand over a job of the task you work on"):
        hub.watch_job(other, data)
    with pytest.raises(BoardError, match="is no process id"):
        hub.watch_job(agent, {**data, "pid": 0})
    with pytest.raises(BoardError, match="by its whole path"):
        hub.watch_job(agent, {**data, "log": "job.log"})
    with pytest.raises(BoardError, match="needs a title"):
        hub.watch_job(agent, {**data, "title": " "})
    asked = {name: value for name, value in data.items() if name != "task"}
    answer = tools_of(hub, agent, launch, tmp_path).call("watch_job", json.dumps(asked))
    assert answer.startswith(f"Error: No process 4194000 runs on {HERE}: give the id of the job's process")
    assert [task for task in hub.board.tasks() if task["kind"] == "job"] == []
    review = hub.board.add_task("hub", "Review it", role="worker", kind="review", assignee=other.name)
    hub.board.update_task(review, status="working")
    with pytest.raises(BoardError, match="A task of review starts no jobs"):
        hub.watch_job(other, {**data, "task": review})
    stray = hub.board.add_task("hub", "A job, as it is made", role="worker", kind="job")
    hub.crew.schedule()
    assert hub.board.get_task(stray)["status"] == "open"  # no agent takes a job, even before it is under way
    kinds = {kind for kind in ("work", "revise", "answer", "review", "dispatch", "discuss", "check")}
    assert {kind for kind in kinds if "watch_job" in board_tools(kind)} == {"work", "revise", "answer"}


def test_a_look_runs_on_the_jobs_pc_itself_or_over_ssh():
    hosts = {"pc18": "f9pc18.ijs.si", "pc12": "jang@f9pc12.ijs.si"}
    assert ssh_name(hosts, "pc18") == ssh_name(hosts, "F9PC18") == ssh_name(hosts, "f9pc18.ijs.si") == "f9pc18.ijs.si"
    assert ssh_name(hosts, "f9pc12") == "jang@f9pc12.ijs.si" and ssh_name(hosts, "lxplus") == "lxplus"
    command = probe_command("jang@f9pc12.ijs.si", 12, "/data0/my run.log", "all done")
    assert command.startswith('if [ "$(hostname -s)" = f9pc12 ]; then age=$(ps -o etimes= -p 12')
    assert "else ssh -o BatchMode=yes" in command and "'/data0/my run.log'" in command
    assert parse_probe("ssh: Could not resolve hostname f9pc12: Name or service not known") is None
    assert parse_probe(f"PS:42\nSIZE:812\n{jobs.SEPARATOR}\nepoch 3\n") == (42.0, False, "epoch 3", 812)
    assert parse_probe(f"PS:\nDONE:2\nSIZE:\n{jobs.SEPARATOR}\nall done\n") == (None, True, "all done", None)
