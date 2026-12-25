"""CERN's GitLab as its users see it, read only, with a personal access token of theirs: what login keeps, the agents'
tools, who may use whose token, and that nothing but GET requests ever goes to GitLab.
"""

import json
import re
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from f9_ai import gitlab as gitlab_module
from f9_ai.agents.tools import ToolsConfig
from f9_ai.cli import daemon as cli_daemon
from f9_ai.cli import main as cli
from f9_ai.cli import tool_list
from f9_ai.config import load_config
from f9_ai.gitlab import (
    GUIDE,
    REQUEST_DETAILS,
    REQUESTS_PAGE,
    SPECS,
    GitLabConfig,
    GitLabError,
    GitLabTools,
    gitlab_tools,
    whoami,
)
from f9_ai.swarm import mcp as mcp_module
from f9_ai.swarm import runner as runner_module
from f9_ai.swarm.board import Board
from f9_ai.swarm.client import HubClient
from f9_ai.swarm.mcp import BoardServer
from f9_ai.swarm.pool import GITLAB, Pool
from f9_ai.swarm.resources import ResourceTools
from f9_ai.swarm.tools import SwarmTools

SETTINGS = GitLabConfig()
TOKEN = "glpat-not-a-real-token"  # noqa: S105  a stand-in
API = "/api/v4/projects/atlas%2Fathena/merge_requests"
ADDRESS = "https://gitlab.cern.ch/atlas/athena/-/merge_requests/303"
ITEM = {
    "iid": 303, "title": "Fix the fit", "state": "opened", "draft": False, "author": {"username": "adoe"},
    "source_branch": "fix-fit", "target_branch": "main", "updated_at": "2026-11-27T09:30:00Z", "web_url": ADDRESS,
    "references": {"short": "!303", "full": "atlas/athena!303"},
}  # fmt: skip
DETAILS = {
    **ITEM, "detailed_merge_status": "not_approved", "author": {"name": "Ann Doe", "username": "adoe"},
    "created_at": "2026-11-20T10:00:00Z", "labels": ["physics"], "milestone": {"title": "v2"},
    "head_pipeline": {"id": 7, "status": "success", "web_url": "https://gitlab.cern.ch/atlas/athena/-/pipelines/7"},
    "description": "The fit used the wrong **range**.",
}  # fmt: skip
DIFFS = [
    {"old_path": "src/fit.py", "new_path": "src/fit.py", "diff": "@@ -1,2 +1,2 @@\n-x = 1\n+x = 2\n y = 3\n"},
    {"old_path": "tests/test_fit.py", "new_path": "tests/test_fit.py", "diff": "@@ -0,0 +1 @@\n+assert fit() == 2\n",
     "new_file": True},
]  # fmt: skip
NOTES = [
    {"system": True, "body": "added 1 commit", "author": {"name": "Ann Doe", "username": "adoe"},
     "created_at": "2026-11-21T08:00:00Z"},
    {"system": False, "body": "Why 2?", "author": {"name": "Bob Roe", "username": "broe"},
     "created_at": "2026-11-21T09:15:00Z", "position": {"new_path": "src/fit.py", "new_line": 1}},
    {"system": False, "body": "The range ends at 2.", "author": {"name": "Ann Doe", "username": "adoe"},
     "created_at": "2026-11-21T10:00:00Z"},
]  # fmt: skip


class GitLab:
    """GitLab's API as it answers a token: its answers by path, and what it was asked, by whom and how."""

    def __init__(self) -> None:
        self.answers: dict[str, Any] = {}
        self.asked: list[tuple[str, str, str, str, dict[str, str]]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.raw_path.decode().split("?")[0]
        token = request.headers.get("PRIVATE-TOKEN", "")
        self.asked.append((request.method, request.url.host, token, path, dict(request.url.params)))
        found = self.answers.get(path)
        if isinstance(found, httpx.Response):
            return found
        if found is None:
            return httpx.Response(404, json={"message": "404 Not Found"})
        if isinstance(found, str):  # a job's log, or a file's text
            return httpx.Response(200, text=found)
        body, headers = found if isinstance(found, tuple) else (found, {})
        return httpx.Response(200, json=body, headers=headers)


@pytest.fixture
def gitlab(monkeypatch):
    """Return GitLab's API as the tools reach it, a stand-in that answers in this process."""
    server = GitLab()
    real = httpx.Client
    monkeypatch.setattr(
        gitlab_module.httpx, "Client", lambda **kwargs: real(transport=httpx.MockTransport(server), **kwargs)
    )
    return server


def test_the_gitlab_config_keeps_the_token_in_the_private_folder(tmp_path):
    with pytest.raises(ValueError, match="https URL"):
        GitLabConfig(url="http://gitlab.cern.ch")
    with pytest.raises(ValueError, match="a file name"):
        GitLabConfig(token_file="secrets/gitlab.token")  # noqa: S106  a name, not a password
    assert SETTINGS.token(tmp_path) is None and gitlab_tools(SETTINGS, tmp_path) is None  # no token: no tools
    (tmp_path / "gitlab.token").write_text(f"{TOKEN}\n")
    found = gitlab_tools(SETTINGS, tmp_path)
    assert SETTINGS.token(tmp_path) == TOKEN and found is not None and found.token == TOKEN
    assert SETTINGS.owns(ADDRESS) and not SETTINGS.owns("https://gitlab.cern.ch.example.org/atlas/athena")


def test_login_keeps_a_gitlab_token_that_reads_alone(gitlab):
    gitlab.answers["/api/v4/user"] = {"name": "Ann Doe", "username": "adoe"}
    for scopes in (["api"], ["read_api", "write_repository"], ["read_repository"], []):
        gitlab.answers["/api/v4/personal_access_tokens/self"] = {"scopes": scopes}
        with pytest.raises(GitLabError, match="F9 AI keeps a token that reads alone: make one at https://gitlab"):
            whoami(SETTINGS, TOKEN)
    gitlab.answers["/api/v4/personal_access_tokens/self"] = {"scopes": ["read_repository", "read_api"]}
    assert whoami(SETTINGS, TOKEN) == "Ann Doe"
    gitlab.answers["/api/v4/personal_access_tokens/self"] = httpx.Response(401, json={"message": "401 Unauthorized"})
    with pytest.raises(GitLabError, match="does not take the token: it expired, or was revoked"):
        whoami(SETTINGS, TOKEN)


def test_login_asks_for_your_gitlab_token_and_keeps_it_yours_alone(config_file, tmp_path, monkeypatch, capsys):
    config = load_config(config_file(cern={"private_dir": str(tmp_path / "private"), "proxy": ""}))
    (tmp_path / "private").mkdir()
    checked = []
    monkeypatch.setattr(cli_daemon, "gitlab_whoami", lambda settings, token: checked.append(token) or "Ann Doe")
    assert cli_daemon.ask_gitlab(config, lambda question: "", str) == "GitLab is not added; `f9-ai login` asks again."
    said = cli_daemon.ask_gitlab(config, lambda question: "y", lambda question: f" {TOKEN} ")
    out = capsys.readouterr().out
    path = tmp_path / "private" / "gitlab.token"
    assert f"Make a personal access token at {SETTINGS.tokens}" in out
    assert "click Generate legacy token, tick read_api alone" in out
    assert said.startswith(f"GitLab is added, with your token in {path}: GitLab knows it as Ann Doe, and it reads")
    assert path.read_text() == f"{TOKEN}\n" and stat.S_IMODE(path.stat().st_mode) == 0o600 and checked == [TOKEN]
    assert TOKEN not in said and TOKEN not in out  # never shown
    assert (
        cli_daemon.ask_gitlab(config, lambda question: "", str)
        == "Your agents read GitLab's merge requests as you, read only."
    )
    assert (
        cli_daemon.ask_gitlab(config, lambda question: "n", str).startswith("GitLab is removed") and not path.exists()
    )

    def refused(settings, token):
        raise GitLabError("The token's scopes are api, and F9 AI keeps a token that reads alone.")

    monkeypatch.setattr(cli_daemon, "gitlab_whoami", refused)
    said = cli_daemon.ask_gitlab(config, lambda question: "y", lambda question: "a token that writes")
    assert said.startswith("GitLab is not added: The token's scopes are api") and not path.exists()


def test_gitlab_merge_requests_lists_a_projects_or_those_of_every_project_you_can_see(gitlab):
    tools = GitLabTools(SETTINGS, TOKEN)
    gitlab.answers[API] = ([ITEM], {"x-total-pages": "3", "x-next-page": "2"})
    assert tools.call("gitlab_merge_requests", {"project": "https://gitlab.cern.ch/atlas/athena.git"}) == (
        "The opened merge requests of atlas/athena, the last updated first, page 1 of 3:\n"
        f"!303 [opened] Fix the fit: by adoe, fix-fit -> main, updated 2026-11-27, {ADDRESS}\n"
        "[page 2 has the next]"
    )
    asked = gitlab.asked[-1][4]
    assert asked == {"order_by": "updated_at", "sort": "desc", "per_page": "20", "page": "1", "state": "opened"}
    gitlab.answers["/api/v4/merge_requests"] = [ITEM]
    found = tools.call("gitlab_merge_requests", {"state": "all", "search": "fit", "author": "@adoe"})
    assert found.startswith("The merge requests of the projects you can see") and "\natlas/athena!303 [opened]" in found
    assert gitlab.asked[-1][4] == {
        "order_by": "updated_at", "sort": "desc", "per_page": "20", "page": "1", "search": "fit",
        "author_username": "adoe", "scope": "all",
    }  # fmt: skip
    gitlab.answers[API] = []
    found = tools.call("gitlab_merge_requests", {"project": "atlas/athena", "state": "merged"})
    assert found == "GitLab has no merged merge request of atlas/athena that matches."
    with pytest.raises(GitLabError, match="Give the state as opened, merged, closed, all, not open"):
        tools.call("gitlab_merge_requests", {"state": "open"})
    with pytest.raises(GitLabError, match="names no project of GitLab"):
        tools.call("gitlab_merge_requests", {"project": "athena"})


def test_gitlab_merge_request_reads_its_description_changes_and_discussion(gitlab, monkeypatch):
    tools = GitLabTools(SETTINGS, TOKEN)
    gitlab.answers[f"{API}/303"] = DETAILS
    gitlab.answers[f"{API}/303/diffs"] = DIFFS
    gitlab.answers[f"{API}/303/notes"] = NOTES
    assert tools.call("gitlab_merge_request", {"merge_request": f"{ADDRESS}/diffs"}) == (
        "!303 of atlas/athena: Fix the fit\nState: opened, not approved\n"
        "Author: Ann Doe (adoe); opened 2026-11-20, updated 2026-11-27\nBranches: fix-fit -> main\n"
        "Labels: physics; milestone: v2\nPipeline: success, https://gitlab.cern.ch/atlas/athena/-/pipelines/7\n"
        f"Address: {ADDRESS}\n\nDescription:\nThe fit used the wrong **range**.\n\n"
        "The files it changes, 2:\n  modified src/fit.py (+1 -1)\n  added    tests/test_fit.py (+1 -0)\n\n"
        "Its discussion, 2 comment(s):\n[1] Bob Roe (broe), 2026-11-21 09:15, on src/fit.py line 1:\nWhy 2?\n"
        "[2] Ann Doe (adoe), 2026-11-21 10:00:\nThe range ends at 2."
    )  # GitLab's own note, "added 1 commit", is left out
    monkeypatch.setattr(gitlab_module, "LISTED", 1)  # the comments in parts
    first = tools.call("gitlab_merge_request", {"merge_request": "!303", "project": "atlas/athena"})
    assert first.endswith(
        "Its discussion, 2 comment(s), page 1 of 2:\n[1] Bob Roe (broe), 2026-11-21 09:15, on "
        "src/fit.py line 1:\nWhy 2?\n[page 2 has the next comments]"
    )
    rest = tools.call("gitlab_merge_request", {"merge_request": "303", "project": "atlas/athena", "page": 2})
    assert "Its discussion, 2 comment(s), page 2 of 2:\n[2] Ann Doe" in rest and "Why 2?" not in rest
    with pytest.raises(GitLabError, match=re.escape("Give the project of merge request !303 too, or its address.")):
        tools.call("gitlab_merge_request", {"merge_request": "303"})
    with pytest.raises(GitLabError, match="names no merge request"):
        tools.call("gitlab_merge_request", {"merge_request": "the fit", "project": "atlas/athena"})
    with pytest.raises(GitLabError, match="GitLab has nothing at /projects/atlas%2Fathena/merge_requests/304 that"):
        tools.call("gitlab_merge_request", {"merge_request": "304", "project": "atlas/athena"})


def test_gitlab_merge_request_diff_reads_its_changes_by_file_and_offset(gitlab, monkeypatch):
    tools = GitLabTools(SETTINGS, TOKEN)
    gitlab.answers[f"{API}/303/diffs"] = DIFFS
    whole = tools.call("gitlab_merge_request_diff", {"merge_request": ADDRESS})
    assert whole == (
        "The changes of !303 of atlas/athena:\n"
        "diff --git a/src/fit.py b/src/fit.py\n--- a/src/fit.py\n+++ b/src/fit.py\n@@ -1,2 +1,2 @@\n-x = 1\n+x = 2\n"
        " y = 3\ndiff --git a/tests/test_fit.py b/tests/test_fit.py\n--- /dev/null\n+++ b/tests/test_fit.py\n"
        "@@ -0,0 +1 @@\n+assert fit() == 2\n"
    )
    one = tools.call("gitlab_merge_request_diff", {"merge_request": ADDRESS, "file": "tests/test_fit.py"})
    assert one.startswith("The changes of !303 of atlas/athena, in tests/test_fit.py:\n") and "src/fit.py" not in one
    with pytest.raises(GitLabError, match=re.escape("changes no file nope.py: gitlab_merge_request lists the files")):
        tools.call("gitlab_merge_request_diff", {"merge_request": ADDRESS, "file": "nope.py"})
    monkeypatch.setattr(gitlab_module, "READ_CHARS", 40)
    part = tools.call("gitlab_merge_request_diff", {"merge_request": ADDRESS})
    assert part.endswith("more characters: pass offset 40]")
    assert tools.call("gitlab_merge_request_diff", {"merge_request": ADDRESS, "offset": 40}).startswith(
        "The changes of !303 of atlas/athena:\n a/src/fit.py\n+++ b/src/fit.py"
    )


PROJECT = "/api/v4/projects/atlas%2Fathena"
PIPELINE = {"id": 7, "status": "failed", "ref": "fix-fit", "sha": "abcdef1234567890", "created_at": "2026-11-27T08:00:00Z",
            "web_url": "https://gitlab.cern.ch/atlas/athena/-/pipelines/7"}  # fmt: skip
JOBS = [
    {"id": 9875, "stage": "build", "name": "wheel", "status": "success"},
    {"id": 9876, "stage": "test", "name": "pytest", "status": "failed", "failure_reason": "script_failure"},
]
JOB = {"id": 9876, "stage": "test", "name": "pytest", "status": "failed", "failure_reason": "script_failure",
       "web_url": "https://gitlab.cern.ch/atlas/athena/-/jobs/9876"}  # fmt: skip
LOG = (
    "section_start:1700000000:step_script\r\x1b[0K\x1b[32;1m$ pytest\x1b[0;m\n"
    "collecting 10%\rcollecting 100%\r\n"
    "2026-11-27T15:58:24.880875Z 00O \x1b[31mFAILED tests/test_fit.py::test_range - assert 1 == 2\x1b[0m\n"
    "section_end:1700000060:step_script\r\x1b[0K\n"
)
ISSUE = {
    "iid": 12, "title": "The fit's range is wrong", "state": "opened", "author": {"name": "Bob Roe", "username": "broe"},
    "created_at": "2026-11-19T10:00:00Z", "updated_at": "2026-11-26T10:00:00Z", "labels": ["bug"],
    "assignees": [{"username": "adoe"}], "description": "It ends at 1.",
    "web_url": "https://gitlab.cern.ch/atlas/athena/-/issues/12", "references": {"short": "#12", "full": "atlas/athena#12"},
}  # fmt: skip
COMMIT = {"short_id": "abcdef12", "committed_date": "2026-11-27T08:00:00Z", "author_name": "Ann Doe",
          "title": "Fix the fit's range"}  # fmt: skip


def test_gitlab_pipeline_lists_the_jobs_and_gitlab_job_log_reads_one_from_its_end(gitlab, monkeypatch):
    tools = GitLabTools(SETTINGS, TOKEN)
    gitlab.answers.update(
        {f"{API}/303": DETAILS, f"{PROJECT}/pipelines/7": PIPELINE, f"{PROJECT}/pipelines/7/jobs": JOBS}
    )
    assert tools.call("gitlab_pipeline", {"merge_request": ADDRESS}) == (  # the merge request's head pipeline
        "Pipeline 7 of atlas/athena: failed, of fix-fit at abcdef12, 2026-11-27, "
        "https://gitlab.cern.ch/atlas/athena/-/pipelines/7\nIts jobs, 2: 1 success, 1 failed\n"
        "  build/wheel [success] id 9875\n  test/pytest [failed, script_failure] id 9876\n"
        "[gitlab_job_log reads a job's log by its id]"
    )
    gitlab.answers[f"{PROJECT}/pipelines"] = [{"id": 7}]  # the latest of a branch
    assert tools.call("gitlab_pipeline", {"project": "atlas/athena", "ref": "fix-fit"}).startswith("Pipeline 7 of")
    assert gitlab.asked[-3][4] == {"per_page": "1", "ref": "fix-fit"}
    monkeypatch.setattr(gitlab_module, "JOBS_LISTED", 1)  # a pipeline of many jobs: those that did not succeed
    many = tools.call("gitlab_pipeline", {"pipeline": "https://gitlab.cern.ch/atlas/athena/-/pipelines/7"})
    assert "  test/pytest [failed, script_failure] id 9876\n" in many and "wheel" not in many
    gitlab.answers.update({f"{PROJECT}/jobs/9876": JOB, f"{PROJECT}/jobs/9876/trace": LOG})
    log = tools.call("gitlab_job_log", {"job": "https://gitlab.cern.ch/atlas/athena/-/jobs/9876"})
    assert log == (
        "Job 9876 of atlas/athena, test/pytest: failed, script_failure, https://gitlab.cern.ch/atlas/athena/-/jobs/9876\n"
        "$ pytest\ncollecting 100%\nFAILED tests/test_fit.py::test_range - assert 1 == 2\n\n"
    )  # plain: no colours, no markers of GitLab's sections, no steps of a progress line
    monkeypatch.setattr(gitlab_module, "READ_CHARS", 20)
    end = tools.call("gitlab_job_log", {"job": "9876", "project": "atlas/athena"})
    assert end.splitlines()[1] == "[59 characters before: pass offset 39]" and end.endswith("assert 1 == 2\n\n")
    start = tools.call("gitlab_job_log", {"job": "9876", "project": "atlas/athena", "offset": 0})
    assert start.splitlines()[1] == "$ pytest" and start.endswith("[59 more characters: pass offset 20]")


def test_gitlab_issue_reads_one_or_lists_them(gitlab):
    tools = GitLabTools(SETTINGS, TOKEN)
    gitlab.answers.update({f"{PROJECT}/issues/12": ISSUE, f"{PROJECT}/issues/12/notes": NOTES[1:]})
    assert tools.call("gitlab_issue", {"issue": "https://gitlab.cern.ch/atlas/athena/-/issues/12"}) == (
        "#12 of atlas/athena: The fit's range is wrong\n"
        "State: opened; by Bob Roe (broe); opened 2026-11-19, updated 2026-11-26\n"
        "Labels: bug; assigned to adoe\nAddress: https://gitlab.cern.ch/atlas/athena/-/issues/12\n\n"
        "Description:\nIt ends at 1.\n\nIts discussion, 2 comment(s):\n"
        "[1] Bob Roe (broe), 2026-11-21 09:15, on src/fit.py line 1:\nWhy 2?\n"
        "[2] Ann Doe (adoe), 2026-11-21 10:00:\nThe range ends at 2."
    )
    assert tools.call("gitlab_issue", {"issue": "#12", "project": "atlas/athena"}).startswith("#12 of atlas/athena")
    gitlab.answers["/api/v4/issues"] = [ISSUE]
    listed = tools.call("gitlab_issue", {"search": "range", "state": "all"})
    assert listed == (
        "The issues of the projects you can see, the last updated first, page 1:\n"
        "atlas/athena#12 [opened] The fit's range is wrong: by broe, updated 2026-11-26, "
        "https://gitlab.cern.ch/atlas/athena/-/issues/12"
    )
    assert gitlab.asked[-1][4]["scope"] == "all" and "state" not in gitlab.asked[-1][4]
    with pytest.raises(GitLabError, match="Give the state as opened, closed, all, not merged"):
        tools.call("gitlab_issue", {"state": "merged"})


def test_gitlab_search_finds_code_in_a_project_and_projects_across_gitlab(gitlab):
    tools = GitLabTools(SETTINGS, TOKEN)
    hit = {"path": "src/fit.py", "startline": 3, "data": "def fit():\n    return range(1, 2)\n"}
    gitlab.answers[f"{PROJECT}/search"] = [hit]
    assert tools.call("gitlab_search", {"query": "range", "project": "atlas/athena"}) == (
        "The code of atlas/athena that match 'range', page 1:\nsrc/fit.py:3: def fit(): | return range(1, 2)"
    )
    assert gitlab.asked[-1][4] == {"scope": "blobs", "search": "range", "per_page": "20", "page": "1"}
    gitlab.answers[f"{PROJECT}/search"] = [COMMIT]
    found = tools.call("gitlab_search", {"query": "range", "project": "atlas/athena", "scope": "commits"})
    assert found.endswith("abcdef12 2026-11-27 Ann Doe: Fix the fit's range")
    project = {"path_with_namespace": "atlas/athena", "description": "The ATLAS software.",
               "last_activity_at": "2026-11-27T08:00:00Z", "web_url": "https://gitlab.cern.ch/atlas/athena"}  # fmt: skip
    gitlab.answers["/api/v4/search"] = [project]
    assert tools.call("gitlab_search", {"query": "athena"}) == (
        "The projects you can see that match 'athena', page 1:\n"
        "atlas/athena: The ATLAS software. (active 2026-11-27), https://gitlab.cern.ch/atlas/athena"
    )
    with pytest.raises(GitLabError, match=re.escape("Search code in a project: give project.")):
        tools.call("gitlab_search", {"query": "range", "scope": "code"})
    gitlab.answers[f"{PROJECT}/search"] = []
    found = tools.call("gitlab_search", {"query": "nothing", "project": "atlas/athena", "scope": "issues"})
    assert found == "GitLab finds no issues of atlas/athena for 'nothing'."


def test_gitlab_file_reads_a_file_or_lists_a_folder_at_a_ref(gitlab):
    tools = GitLabTools(SETTINGS, TOKEN)
    gitlab.answers.update(
        {PROJECT: {"default_branch": "main"}, f"{PROJECT}/repository/files/src%2Ffit.py/raw": "x = 2\n"}
    )
    assert tools.call("gitlab_file", {"project": "atlas/athena", "path": "src/fit.py"}) == (
        "src/fit.py of atlas/athena at main:\nx = 2\n"
    )  # at its default branch
    assert gitlab.asked[-1][4] == {"ref": "main"}
    blob = "https://gitlab.cern.ch/atlas/athena/-/blob/fix-fit/src/fit.py"  # an address, with its branch
    assert tools.call("gitlab_file", {"project": blob}).startswith("src/fit.py of atlas/athena at fix-fit:")
    gitlab.answers[f"{PROJECT}/repository/tree"] = [
        {"name": "src", "type": "tree"},
        {"name": "README.md", "type": "blob"},
    ]
    assert tools.call("gitlab_file", {"project": "atlas/athena", "ref": "v1.0"}) == (
        "The folder / of atlas/athena at v1.0:\n  src/\n  README.md"
    )
    assert tools.call("gitlab_file", {"project": "atlas/athena", "path": "src", "ref": "v1.0"}).startswith(
        "The folder src of atlas/athena at v1.0:"
    )  # no file of that name: a folder
    gitlab.answers[f"{PROJECT}/repository/files/logo.png/raw"] = "\x89PNG\x00\x01"
    assert tools.call("gitlab_file", {"project": "atlas/athena", "path": "logo.png", "ref": "main"}) == (
        "logo.png of atlas/athena at main is a binary file."
    )


def test_gitlab_commits_of_a_branch_a_file_or_a_merge_request(gitlab):
    tools = GitLabTools(SETTINGS, TOKEN)
    gitlab.answers[f"{PROJECT}/repository/commits"] = ([COMMIT], {"x-next-page": "2"})
    assert tools.call("gitlab_commits", {"project": "atlas/athena", "ref": "main", "path": "src/fit.py"}) == (
        "The commits of atlas/athena at main, of src/fit.py, the newest first, page 1:\n"
        "abcdef12 2026-11-27 Ann Doe: Fix the fit's range\n[page 2 has the next]"
    )
    assert gitlab.asked[-1][4] == {"per_page": "20", "page": "1", "ref_name": "main", "path": "src/fit.py"}
    gitlab.answers[f"{API}/303/commits"] = [COMMIT]
    assert tools.call("gitlab_commits", {"merge_request": ADDRESS}).startswith("The commits of !303 of atlas/athena")


def test_the_gitlab_tools_stay_lean_and_the_guide_names_every_one():
    tools = {name: {"name": name, "description": text, "parameters": schema} for name, (text, schema) in SPECS.items()}
    assert len(json.dumps(tools)) < 4000  # every agent of a user with a token carries them with each request
    assert all(name in GUIDE for name in SPECS) and all(len(text) < 150 for text, _ in SPECS.values())


def test_nothing_but_gets_goes_to_gitlab_and_the_token_to_gitlab_alone(gitlab):
    tools = GitLabTools(SETTINGS, TOKEN)
    gitlab.answers.update({API: [ITEM], f"{API}/303": DETAILS, f"{API}/303/diffs": DIFFS, f"{API}/303/notes": NOTES})
    gitlab.answers.update({f"{PROJECT}/pipelines/7": PIPELINE, f"{PROJECT}/pipelines/7/jobs": JOBS})
    gitlab.answers.update({f"{PROJECT}/jobs/9876": JOB, f"{PROJECT}/jobs/9876/trace": LOG})
    gitlab.answers.update({f"{PROJECT}/issues/12": ISSUE, f"{PROJECT}/issues/12/notes": NOTES, f"{PROJECT}/search": []})
    gitlab.answers.update({PROJECT: {"default_branch": "main"}, f"{PROJECT}/repository/tree": [{"name": "a"}]})
    gitlab.answers[f"{PROJECT}/repository/commits"] = [COMMIT]
    for name, arguments in (
        ("gitlab_merge_requests", {"project": "atlas/athena"}),
        ("gitlab_merge_request", {"merge_request": ADDRESS}),
        ("gitlab_merge_request_diff", {"merge_request": ADDRESS}),
        ("gitlab_pipeline", {"merge_request": ADDRESS}),
        ("gitlab_job_log", {"job": "9876", "project": "atlas/athena"}),
        ("gitlab_issue", {"issue": "12", "project": "atlas/athena"}),
        ("gitlab_search", {"query": "fit", "project": "atlas/athena"}),
        ("gitlab_file", {"project": "atlas/athena"}),
        ("gitlab_commits", {"project": "atlas/athena"}),
    ):
        tools.call(name, arguments)
    assert {(method, host, token) for method, host, token, _, _ in gitlab.asked} == {("GET", "gitlab.cern.ch", TOKEN)}
    asked = len(gitlab.asked)
    gitlab.answers[API] = httpx.Response(302, headers={"location": "https://example.org/collect"})
    with pytest.raises(GitLabError, match="GitLab answered HTTP 302"):  # followed nowhere, the token with it
        tools.call("gitlab_merge_requests", {"project": "atlas/athena"})
    assert len(gitlab.asked) == asked + 1 and gitlab.asked[-1][1] == "gitlab.cern.ch"
    assert not any(name.startswith(("post", "put", "patch", "delete")) for name in dir(GitLabTools))


def test_gitlab_is_called_on_the_runner_of_the_user_whose_work_it_is_with_their_token(config_file, tmp_path):
    pool = Pool({}, Board(tmp_path / "board.db"))
    pool.hello("ann", "pc18", {GITLAB: None}, None)
    pool.hello("bob", "pc14", {GITLAB: "no GitLab token: `f9-ai login` adds it"}, None)
    assert pool.serves("ann", "gitlab") and not pool.serves("bob", "gitlab") and not pool.serves("carol", "gitlab")
    assert pool.through_tool("bob", "gitlab", "gitlab_merge_requests", {}, 1.0) == (
        "fail", "bob has no runner with GitLab now: their own runner calls it, with their token.",
    )  # fmt: skip  # nobody else's runner, nor its token, serves bob's work
    config = load_config(config_file(cern={"private_dir": str(tmp_path / "private"), "proxy": ""}))
    (tmp_path / "private").mkdir()
    running = runner_module.Runner(config, None, "")
    with pytest.raises(GitLabError, match=re.escape("has no GitLab token here: `f9-ai login` adds it.")):
        running.call_service("gitlab", "gitlab_merge_requests", {})  # no token: nothing goes to GitLab


def test_the_agents_tools_carry_gitlabs_when_they_may_read_it(tmp_path, gitlab):
    gitlab.answers[API] = [ITEM]
    task = {"id": 1, "kind": "work"}
    agent = SwarmTools(tmp_path, "read", ToolsConfig(), None, task, gitlab=GitLabTools(SETTINGS, TOKEN))
    names = [schema["function"]["name"] for schema in agent.schemas()]
    assert set(SPECS) <= set(names) and GUIDE in agent.instructions()
    found = agent.call("gitlab_merge_requests", '{"project": "atlas/athena"}')
    assert found.startswith("The opened merge requests of atlas/athena")
    assert agent.call("gitlab_merge_request", '{"merge_request": "303"}') == (
        "Error: Give the project of merge request !303 too, or its address."
    )
    without = SwarmTools(tmp_path, "read", ToolsConfig(), None, task)
    assert "gitlab_merge_request" not in [schema["function"]["name"] for schema in without.schemas()]
    assert GUIDE not in without.instructions()
    sources = ResourceTools(Path(tmp_path), "none", ToolsConfig(), None)
    sources.gitlab = GitLabTools(SETTINGS, TOKEN)  # your own Claude Code's, with your own token
    assert (
        set(SPECS) <= {schema["function"]["name"] for schema in sources.schemas()} and GUIDE in sources.instructions()
    )


def test_a_claude_agent_gets_gitlabs_tools_from_its_boards_server_as_its_owner_sees_them(tmp_path):
    posted: list[tuple[str, dict[str, Any]]] = []
    tools = {name: [text, schema] for name, (text, schema) in SPECS.items()}
    task = {"id": 3, "kind": "review", "title": "Review the fit"}
    answers = {"/api/tasks/3": task, "/api/state": {"workdir": str(tmp_path)}, "/api/relay/gitlab": {"tools": tools}}

    def get(path: str, **params: Any) -> Any:
        return answers.get(path, {"tools": {}})

    def post(path: str, data: dict[str, Any], timeout: float = 0) -> Any:
        posted.append((path, data))
        return {"text": "!303 of atlas/athena: Fix the fit"}

    client = SimpleNamespace(token="not-a-token", get=get, post=post)  # noqa: S106  the agent's, with the daemon
    served = mcp_module.tools_of(tmp_path, ["3"], client)  # the board's server of its Claude session
    assert set(SPECS) <= {schema["function"]["name"] for schema in served.schemas()}
    assert (
        served.call("gitlab_merge_request", f'{{"merge_request": "{ADDRESS}"}}') == "!303 of atlas/athena: Fix the fit"
    )
    assert posted == [("/api/relay/gitlab", {"name": "gitlab_merge_request", "arguments": {"merge_request": ADDRESS}})]


def test_claude_code_sees_gitlabs_tools_only_when_you_added_a_token(config_file, tmp_path, monkeypatch, capsys):
    path = str(config_file(cern={"private_dir": str(tmp_path / "private"), "proxy": ""}))
    (tmp_path / "private").mkdir()
    served: list[tuple[set[str], str]] = []

    class Served(BoardServer):
        def serve(self, reader: Any, writer: Any) -> None:  # what Claude Code lists of `f9-ai mcp`
            served.append(({entry["name"] for entry in self.tool_list()}, self.tools.instructions()))

    monkeypatch.setattr(cli, "user_client", lambda config: HubClient(0, ""))  # logged in
    monkeypatch.setattr(cli, "atlas_tools", lambda config: None)
    monkeypatch.setattr(tool_list, "atlas_tools", lambda config: None)
    monkeypatch.setattr(cli, "BoardServer", Served)
    assert cli.main(["mcp", "--config", path]) == 0
    names, instructions = served[-1]
    assert not any(name.startswith("gitlab_") for name in names) and GUIDE not in instructions
    for command in ("list-all-tools", "list-all-mcp-tools"):  # nor do the listings
        assert cli.main([command, "--config", path]) == 0
        out = capsys.readouterr().out
        assert [line for line in out.splitlines() if "GitLab" in line or "gitlab_" in line] == [
            "  GitLab's tools are not listed: you added no GitLab token at f9-ai login."
        ]
    (tmp_path / "private" / "gitlab.token").write_text(TOKEN)  # login added yours
    assert cli.main(["mcp", "--config", path]) == 0
    names, instructions = served[-1]
    assert set(SPECS) <= names and GUIDE in instructions
    for command in ("list-all-tools", "list-all-mcp-tools"):
        assert cli.main([command, "--config", path]) == 0
        out = capsys.readouterr().out
        assert "GitLab's tools are not listed" not in out
        assert all(f"\n    {name} " in out for name in SPECS), command


def test_the_daemon_reads_the_merge_requests_of_a_project_page_by_page(gitlab):
    tools = GitLabTools(SETTINGS, TOKEN)
    item = {**ITEM, "created_at": "2026-11-20T10:00:00Z", "author": {"name": "Ann Doe", "username": "adoe"}}
    gitlab.answers[API] = ([item], {"x-next-page": "3"})
    asked = {"project": "atlas/athena", "page": 2, "updated_after": "2026-11-01T00:00:00Z", "state": "opened"}
    page = json.loads(tools.call(REQUESTS_PAGE, asked))
    assert page["next"] == 3 and page["items"] == [{
        "iid": 303, "title": "Fix the fit", "state": "opened", "draft": False, "author": "adoe",
        "author_name": "Ann Doe", "source": "fix-fit", "target": "main", "created": 1795168800.0,
        "updated": 1795771800.0, "url": ADDRESS,
    }]  # fmt: skip
    params = gitlab.asked[-1][-1]
    assert params["sort"] == "asc" and params["page"] == "2" and params["updated_after"] == asked["updated_after"]
    assert params["state"] == "opened" and "created_after" not in params
    gitlab.answers[API] = ([], {"x-next-page": ""})
    assert json.loads(tools.call(REQUESTS_PAGE, {"project": "atlas/athena"})) == {"items": [], "next": None}
    assert "state" not in gitlab.asked[-1][-1]  # of every state
    assert not {REQUESTS_PAGE, REQUEST_DETAILS} & set(SPECS)  # the daemon's alone: no agent is offered them


def test_a_review_starts_from_the_text_and_the_two_commits_of_a_merge_request(gitlab):
    tools = GitLabTools(SETTINGS, TOKEN)
    one = f"{API}/303"
    gitlab.answers[one] = {**DETAILS, "diff_refs": {"base_sha": "b" * 40, "head_sha": "a" * 40}}
    asked = {"project": "atlas/athena", "merge_request": "303"}
    found = json.loads(tools.call(REQUEST_DETAILS, asked))
    assert (found["head"], found["base"], found["iid"]) == ("a" * 40, "b" * 40, 303)
    assert found["description"] == "The fit used the wrong **range**." and found["author_name"] == "Ann Doe"
    gitlab.answers[one] = {**DETAILS, "diff_refs": None}  # GitLab still prepares the diff of a new one
    assert json.loads(tools.call(REQUEST_DETAILS, asked))["head"] == ""
    assert {(method, path) for method, _, _, path, _ in gitlab.asked} == {("GET", one)}  # its agents read the rest
