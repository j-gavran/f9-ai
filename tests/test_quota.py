"""The share of their Claude quota that users pledge: what their runner reads of it, and what the daemon's pool starts
on their login once that much is used, or once an agent on it met a usage limit.
"""

import json
import time
from types import SimpleNamespace

import pytest

from f9_swarm.agents.claude import ClaudeModel, UsageLimit
from f9_swarm.cern.gateway import CernModel
from f9_swarm.swarm import quota
from f9_swarm.swarm.board import Board
from f9_swarm.swarm.pool import Pool
from f9_swarm.swarm.quota import (
    HOLD_SECONDS,
    LIMIT_EXIT,
    QUOTA_SECONDS,
    REFUSED_SECONDS,
    SOON_SECONDS,
    QuotaError,
    QuotaReader,
    blocked,
    hold,
    parse,
    tell,
    told,
)
from f9_swarm.swarm.quota import fetch as ask_anthropic  # the real one: the tests' own refuses

NOW = 1_800_000_000.0
SOON = "2027-01-15T09:00:00+00:00"  # in an hour of NOW
LATER = "2027-01-21T08:00:00+00:00"  # in six days
# Anthropic's answer, as it came for a Team seat, with fewer of its keys.
ANSWER = {
    "five_hour": {"utilization": 2.0, "resets_at": SOON, "limit_dollars": None},
    "seven_day": {"utilization": 4.0, "resets_at": LATER},
    "seven_day_opus": None,
    "seven_day_sonnet": {"utilization": 30, "resets_at": LATER},  # of an older answer
    "extra_usage": {"is_enabled": False},
    "limits": [
        {"kind": "session", "percent": 2, "resets_at": SOON, "scope": None},
        {"kind": "weekly_all", "percent": 4, "resets_at": LATER, "scope": None},
        {"kind": "weekly_scoped", "percent": 0, "resets_at": LATER, "scope": {"model": {"display_name": "Fable"}}},
        {"kind": "weekly_scoped", "percent": True, "scope": {"model": {"display_name": "Odd"}}},
    ],
}


def at(pct, resets=NOW + 3600):
    """Return a window of a reading: `pct` used, until `resets`."""
    return {"pct": float(pct), "resets": resets}


def test_a_reading_has_the_windows_of_anthropics_answer():
    reading = parse(ANSWER, NOW)
    assert reading == {
        "read": NOW,
        "windows": {
            "five_hour": at(2, NOW + 3600), "seven_day": at(4, quota.moment(LATER)), "sonnet": at(30, quota.moment(LATER)),
            "fable": at(0, quota.moment(LATER)),
        },
        "error": "",
    }  # fmt: skip
    assert quota.moment("2027-01-15T09:00:00Z") == NOW + 3600 and quota.moment("soon") == 0.0
    assert parse({"limits": "none", "five_hour": "full"}, NOW)["windows"] == {}  # what it cannot read, it leaves out


def test_a_login_takes_no_agent_once_the_share_pledged_is_used():
    reading = {"read": NOW, "windows": {"five_hour": at(49), "seven_day": at(10)}}
    assert blocked(reading, None, 50, "claude-opus", NOW) is None
    reading["windows"]["five_hour"] = at(50)
    why = blocked(reading, None, 50, "claude-opus", NOW)
    assert why is not None and why.startswith("its 5-hour use is at 50%, and the swarm stops at 50%, until ")
    assert blocked(reading, None, 60, "claude-opus", NOW) is None  # a larger share
    assert blocked(reading, None, 50, "claude-opus", NOW + 3600) is None  # the window reset
    reading["windows"] = {"seven_day": at(80, 0.0)}  # a window whose reset Anthropic did not say counts while read
    assert "weekly use is at 80%" in str(blocked(reading, None, 50, "claude-opus", NOW))
    reading["windows"] = {"five_hour": at(10), "fable": at(70, NOW + 86400 * 3)}  # Fable's weekly share
    assert "Fable weekly use is at 70%" in str(blocked(reading, None, 50, "claude-fable", NOW))
    assert blocked(reading, None, 50, "claude-opus", NOW) is None  # another model's share
    assert blocked(reading, None, 100, "claude-fable", NOW) is None  # the owner's own use: until it is all spent
    assert blocked(None, None, 1, "claude-opus", NOW) is None  # nothing read: the dollars and the limits still hold


def test_a_login_whose_agent_met_a_usage_limit_takes_none_until_it_resets():
    limit = hold({"window": "five_hour", "resets": NOW + 7200, "text": "hit"}, NOW)
    assert limit == {"window": "five_hour", "share": "", "until": NOW + 7200, "since": NOW}
    why = blocked(None, limit, 50, "claude-sonnet", NOW)
    assert why is not None and why.startswith("it met its 5-hour usage limit, until ")
    assert blocked(None, limit, 100, "claude-sonnet", NOW + 7199) is not None  # the owner's own too
    assert blocked(None, limit, 50, "claude-sonnet", NOW + 7200) is None
    opus = hold({"window": "seven_day_opus", "resets": NOW + 86400}, NOW)  # Opus's weekly share alone
    assert "Opus weekly usage limit" in str(blocked(None, opus, 50, "claude-opus", NOW))
    assert blocked(None, opus, 50, "claude-sonnet", NOW) is None
    for said in (None, {}, {"resets": NOW - 5}, {"resets": True}):  # it does not say when: half an hour
        assert hold(said, NOW)["until"] == NOW + HOLD_SECONDS
    assert blocked(None, hold(None, NOW), 50, "claude-opus", NOW).startswith("it met its usage limit, until ")


def test_the_runner_reads_the_quota_with_its_logins_token_and_tells_the_numbers_alone(tmp_path, monkeypatch):
    login = tmp_path / "login"
    login.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(login))
    token = "sk-ant-oat01-secret"  # noqa: S105  a stand-in
    asked = []

    def ask(given):
        asked.append(given)
        return ANSWER

    reader = QuotaReader(ask)
    reader.read(NOW)
    assert asked == [] and reader.reading["error"] == "Claude Code is not logged in here"
    (login / ".credentials.json").write_text(
        json.dumps({"claudeAiOauth": {"accessToken": token, "expiresAt": (NOW + 3600) * 1000}})
    )
    reader.read(NOW)
    assert asked == [token] and reader.reading == parse(ANSWER, NOW) and reader.next_at == NOW + QUOTA_SECONDS
    assert token not in json.dumps(reader.reading)  # what goes to the daemon
    reader.soon()  # an agent met the limit: read again as soon as Anthropic may be asked
    assert reader.next_at == NOW + SOON_SECONDS
    reader.read(NOW + 3600 - 30)  # the token expires within a minute: Claude Code renews it, never the runner
    assert len(asked) == 1 and "expired" in reader.reading["error"]
    assert reader.reading["windows"] == parse(ANSWER, NOW)["windows"]  # what it knew stays, with why it is old

    def refused(given):
        raise QuotaError("Anthropic asks to wait", refused=True)

    reader = QuotaReader(refused)
    reader.read(NOW)
    assert reader.next_at == NOW + REFUSED_SECONDS == reader.refused and reader.reading["windows"] == {}
    reader.soon()
    assert reader.next_at == NOW + REFUSED_SECONDS  # an hour all the same: Anthropic counts the requests of an hour
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "a long-lived token")
    reader = QuotaReader(ask)
    reader.read(NOW)
    assert asked[-1] == "a long-lived token"
    monkeypatch.setenv("ANTHROPIC_API_KEY", "a key")
    reader.read(NOW)
    assert asked[-1] == "a long-lived token" and "no quota of a login" in reader.reading["error"]


def test_a_reading_asks_anthropic_as_claude_codes_usage_does(monkeypatch):
    calls = []

    def get(url, headers, timeout):
        calls.append((url, headers))
        return answers.pop(0)

    monkeypatch.setattr(quota.httpx, "get", get)
    answers = [
        SimpleNamespace(status_code=200, json=lambda: ANSWER),
        SimpleNamespace(status_code=429, json=dict),
        SimpleNamespace(status_code=401, json=dict),
        SimpleNamespace(status_code=200, json=lambda: ["no object"]),
    ]
    assert ask_anthropic("tok") == ANSWER
    assert calls[0] == (
        "https://api.anthropic.com/api/oauth/usage",
        {"Authorization": "Bearer tok", "anthropic-beta": "oauth-2025-04-20", "User-Agent": "quota-reader/1.0"},
    )
    with pytest.raises(QuotaError, match="too often") as refused:
        ask_anthropic("tok")
    assert refused.value.refused
    for why in ("HTTP 401", "no object"):
        with pytest.raises(QuotaError, match=why) as failed:
            ask_anthropic("tok")
        assert not failed.value.refused and "tok" not in str(failed.value)


def test_an_agent_at_the_limit_leaves_it_for_its_runner(tmp_path, monkeypatch):
    monkeypatch.delenv("TMPDIR", raising=False)
    limit = UsageLimit("The Claude login met its usage limit.", "five_hour", NOW)
    assert not tell(limit) and told(tmp_path) is None  # no runner's scratch to leave it in
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    assert tell(limit)
    assert told(tmp_path) == {"window": "five_hour", "resets": NOW, "text": "The Claude login met its usage limit."}


def pool_of(tmp_path, share=50.0):
    """Return a pool of Claude and CERN models, whose user pledges them with `share` of their Claude quota, and their
    runner.
    """
    board = Board(tmp_path / "board.db")
    models = {
        "opus": ClaudeModel(name="opus", family="claude-opus", id="claude-opus-x"),
        "fable": ClaudeModel(name="fable", family="claude-fable", id="claude-fable-x"),
        "glm": CernModel(name="glm", family="glm", id="glm-x", context=32768),
    }
    pool = Pool(models, board)
    board.set_pledge("ann", {"opus": 5, "fable": 1, "glm": 2}, 0.0, share)
    return pool, pool.hello("ann", "pc18", {}, None)


def test_a_claude_pledge_takes_no_agent_past_its_share_of_the_quota(tmp_path):
    pool, runner = pool_of(tmp_path)
    assert runner.quota_pct == 50.0 and pool.poll(runner.token, {}, 0)["quota"]  # its runner reads the quota
    assert pool.admits("a", "ann", "opus", None)
    now = time.time()
    reading = {"read": now, "windows": {"five_hour": at(60, now + 3600), "seven_day": at(20, now + 86400)}}
    pool.poll(runner.token, {"quota": reading}, 0)
    assert not pool.admits("a", "ann", "opus", None) and pool.admits("a", "ann", "glm", None)  # CERN goes on
    listed = pool.listing()[0]
    assert listed["quota"] == reading and listed["quota_pct"] == 50.0
    assert listed["quota_why"].startswith("its 5-hour use is at 60%, and the swarm stops at 50%")
    supply = pool.supply()["opus"]
    assert (supply["online"], supply["free"]) == (0, 0)
    assert supply["why"].startswith("the Claude login of ann: its 5-hour use is at 60%")
    # The Admin's wake, on its owner's login: while any quota is left, whatever the share.
    assert pool.start("a", "ann", "wake", "m", [], {}, tmp_path / "log", "opus", True, own=True) == "ann"
    with pytest.raises(RuntimeError, match="the Claude login of ann: its 5-hour use is at 60%"):
        pool.start("a", "ann", "t1", "m", [], {}, tmp_path / "log", "opus", False)
    pool.set_pledge("ann", {"opus": 5, "fable": 1, "glm": 2}, 0, 70)  # a larger share: at once
    assert runner.quota_pct == 70.0 and pool.admits("a", "ann", "opus", None)
    assert pool.board.pledge_of("ann")["quota_pct"] == 70.0
    reading["windows"] = {"five_hour": at(10, now + 3600), "fable": at(90, now + 86400)}  # Fable's share is spent
    pool.poll(runner.token, {"quota": reading}, 0)
    assert not pool.admits("a", "ann", "fable", None) and pool.admits("a", "ann", "opus", None)
    reading["windows"] = {"seven_day": at(100, now + 86400)}  # all of the week
    pool.poll(runner.token, {"quota": reading}, 0)
    with pytest.raises(RuntimeError, match=r"No runner can take a process on opus .*weekly use is at 100%"):
        pool.start("a", "ann", "wake2", "m", [], {}, tmp_path / "log", "opus", True, own=True)
    pool.set_pledge("ann", {"glm": 2}, 0, 70)  # Claude no more: its runner reads the quota no more
    assert not pool.poll(runner.token, {}, 0)["quota"] and pool.listing()[0]["quota"] is None


def test_an_agent_at_the_usage_limit_keeps_its_login_off_until_the_limit_resets(tmp_path):
    pool, runner = pool_of(tmp_path, share=100.0)
    assert runner.quota_pct == 100.0  # the share of its pledge, from its hello
    pool.start("a", "ann", "t1", "m", [], {}, tmp_path / "log", "opus", False)
    pool.start("a", "ann", "t2", "m", [], {}, tmp_path / "log", "glm", False)
    pool.poll(runner.token, {"exits": {"a/t2": LIMIT_EXIT}}, 0)  # a CERN process that ends so holds nothing
    assert runner.limit is None
    resets = time.time() + 3600
    pool.poll(
        runner.token, {"exits": {"a/t1": LIMIT_EXIT}, "limits": {"a/t1": {"window": "five_hour", "resets": resets}}}, 0
    )
    assert pool.processes["a/t1"].code == LIMIT_EXIT and runner.limit["until"] == resets
    assert not pool.admits("a", "ann", "opus", None) and not pool.admits("a", "ann", "fable", None)
    assert pool.admits("a", "ann", "glm", None)
    assert pool.listing()[0]["quota_why"].startswith("it met its 5-hour usage limit, until ")
    runner.limit["until"] = time.time() - 1  # it reset
    assert pool.admits("a", "ann", "opus", None)
    pool.start("a", "ann", "t3", "m", [], {}, tmp_path / "log", "opus", False)
    pool.poll(runner.token, {"exits": {"a/t3": LIMIT_EXIT}}, 0)  # it said nothing of the limit: half an hour
    assert runner.limit["until"] == pytest.approx(time.time() + HOLD_SECONDS, abs=5)
    assert not pool.admits("a", "ann", "opus", None)
    early = runner.limit["until"]
    pool._hold(runner, {"window": "five_hour", "resets": time.time() + 60})  # an earlier end never shortens a hold
    assert runner.limit["until"] == early


class Ended:
    """The executor of a runner whose processes ended, with their codes."""

    def __init__(self, codes):
        self.codes = dict(codes)

    def keys(self):
        return list(self.codes)

    def poll(self, key):
        return self.codes[key]

    def forget(self, key):
        del self.codes[key]


def test_the_runner_tells_the_daemon_the_limit_a_process_met_and_reads_the_quota_soon(config_file, tmp_path):
    from f9_swarm.config import load_config
    from f9_swarm.swarm.runner import Runner

    runner = Runner(load_config(config_file()), None, "")
    runner.scratch = tmp_path / "scratch"
    for key in ("f-t1", "f-t2"):
        (runner.scratch / key).mkdir(parents=True)
    (runner.scratch / "f-t1" / quota.LIMIT_FILE).write_text(json.dumps({"window": "five_hour", "resets": NOW}))
    runner.quota.asked, runner.quota.next_at = NOW, NOW + QUOTA_SECONDS
    runner.executor = Ended({"f/t1": LIMIT_EXIT, "f/t2": 0})
    runner.quota.reading = parse(ANSWER, NOW)  # read before, while the daemon asked for it
    runner.collect()
    assert runner.exits == {"f/t1": LIMIT_EXIT, "f/t2": 0} and not (runner.scratch / "f-t1").exists()
    assert runner.limits == {"f/t1": {"window": "five_hour", "resets": NOW}}
    assert runner.quota.next_at == NOW + SOON_SECONDS  # what is left, read again soon
    report = runner.report()
    assert report["limits"] == runner.limits and "quota" not in report  # the daemon did not ask for the quota
    runner.read_quota = True
    runner.quota.next_at = time.time() + 3600  # not yet time to read again
    assert runner.report()["quota"] == parse(ANSWER, NOW)
