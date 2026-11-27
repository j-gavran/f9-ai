"""CERN's GitLab as its users see it, read only, with a personal access token of theirs: what login keeps, the agents'
tools, who may use whose token, and that nothing but GET requests ever goes to GitLab.
"""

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
from f9_ai.gitlab import GUIDE, SPECS, GitLabConfig, GitLabError, GitLabTools, gitlab_tools, whoami
from f9_ai.swarm import mcp as mcp_module
from f9_ai.swarm import member
from f9_ai.swarm import runner as runner_module
from f9_ai.swarm.board import Board
from f9_ai.swarm.client import HubClient
from f9_ai.swarm.mcp import BoardServer
from f9_ai.swarm.pool import GITLAB, Pool
from f9_ai.swarm.resources import ResourceTools
from f9_ai.swarm.roles import CrewAgent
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
    "head_pipeline": {"status": "success", "web_url": "https://gitlab.cern.ch/atlas/athena/-/pipelines/7"},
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
    assert first.endswith("Why 2?\n[comments from 2 on: pass offset 1]")
    rest = tools.call("gitlab_merge_request", {"merge_request": "303", "project": "atlas/athena", "offset": 1})
    assert "Its discussion, 2 comment(s), from 2:\n[2] Ann Doe" in rest and "Why 2?" not in rest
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


def test_nothing_but_gets_goes_to_gitlab_and_the_token_to_gitlab_alone(gitlab):
    tools = GitLabTools(SETTINGS, TOKEN)
    gitlab.answers.update({API: [ITEM], f"{API}/303": DETAILS, f"{API}/303/diffs": DIFFS, f"{API}/303/notes": NOTES})
    for name, arguments in (
        ("gitlab_merge_requests", {"project": "atlas/athena"}),
        ("gitlab_merge_request", {"merge_request": ADDRESS}),
        ("gitlab_merge_request_diff", {"merge_request": ADDRESS}),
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
    agent_spec = CrewAgent("worker-1", "worker", "m", None, "work", "read", 10, 1000, 30.0, "")
    actor = {"name": "worker-1", "level": "member", "score": 0.0, "factor": 1.0}
    rule = member.preamble(actor, agent_spec, [], "Digest", gitlab=list(SPECS))
    assert "You can read CERN's GitLab with gitlab_merge_requests" in rule and "You cannot post, comment" in rule
    assert "GitLab" not in member.preamble(actor, agent_spec, [], "Digest")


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
