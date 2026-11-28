"""What users pledge of their Claude subscription: a share of its week, all of its 5 hours, and the dollars a day of
extra usage once it is spent; what their runner reads of it, and what the daemon's pool starts on their login.
"""

import json
import time
from types import SimpleNamespace

import pytest

from f9_ai.agents.claude import ClaudeModel, UsageLimit
from f9_ai.cern.gateway import CernModel
from f9_ai.swarm import quota
from f9_ai.swarm.board import YOURS, Board
from f9_ai.swarm.pool import SWARM_USE, Pool
from f9_ai.swarm.quota import (
    EXTRA_VARIABLE,
    HOLD_SECONDS,
    LIMIT_EXIT,
    QUOTA_SECONDS,
    REFUSED_SECONDS,
    SOON_SECONDS,
    QuotaError,
    QuotaReader,
    allowance,
    attribute,
    blocked,
    hold,
    parse,
    tell,
    told,
)
from f9_ai.swarm.quota import fetch as ask_anthropic  # the real one: the tests' own refuses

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


def test_a_reading_has_the_windows_of_anthropics_answer_and_the_accounts_extra_usage():
    reading = parse(ANSWER, NOW)
    assert reading == {
        "read": NOW,
        "windows": {
            "five_hour": at(2, NOW + 3600), "seven_day": at(4, quota.moment(LATER)), "sonnet": at(30, quota.moment(LATER)),
            "fable": at(0, quota.moment(LATER)),
        },
        "extra": {"enabled": False, "limit": None, "used": None, "currency": ""},
        "error": "",
    }  # fmt: skip
    assert quota.moment("2027-01-15T09:00:00Z") == NOW + 3600 and quota.moment("soon") == 0.0
    assert parse({"limits": "none", "five_hour": "full"}, NOW)["windows"] == {}  # what it cannot read, it leaves out
    on = {"is_enabled": True, "monthly_limit": 5000, "used_credits": 1234.0, "utilization": 24.68, "currency": "USD"}
    assert parse({"extra_usage": on}, NOW)["extra"] == {
        "enabled": True,
        "limit": 50.0,
        "used": 12.34,
        "currency": "USD",
    }
    assert parse({"extra_usage": None}, NOW)["extra"] is None  # a plan without it


def test_a_login_takes_no_agent_once_the_swarm_used_the_share_of_the_week_pledged():
    reading = {"read": NOW, "windows": {"five_hour": at(99), "seven_day": at(95, NOW + 86400)}}

    def swarm(**used):
        return {name: {"swarm": float(pct)} for name, pct in used.items()}

    assert blocked(reading, None, 50, "claude-opus", NOW, swarm=swarm(seven_day=10)) is None  # its user used 85%
    assert blocked(reading, None, 50, "claude-opus", NOW) is None  # nothing counted of the swarm yet
    why = blocked(reading, None, 50, "claude-opus", NOW, swarm=swarm(seven_day=50))
    assert why is not None and why.startswith("F9 AI's weekly use is at 50%, and it stops at 50%, until ")
    assert blocked(reading, None, 60, "claude-opus", NOW, swarm=swarm(seven_day=50)) is None  # a larger share
    assert blocked(reading, None, 50, "claude-opus", NOW + 86400, swarm=swarm(seven_day=50)) is None  # a new week
    reading["windows"] = {"seven_day": at(80, 0.0)}  # a window whose reset Anthropic did not say counts while read
    assert "weekly use is at 80%" in str(blocked(reading, None, 50, "claude-opus", NOW, swarm=swarm(seven_day=80)))
    reading["windows"] = {"five_hour": at(10), "fable": at(70, NOW + 86400 * 3)}  # Fable's weekly share
    fable = swarm(fable=70)
    assert "F9 AI's Fable weekly use is at 70%" in str(blocked(reading, None, 50, "claude-fable", NOW, swarm=fable))
    assert blocked(reading, None, 50, "claude-opus", NOW, swarm=fable) is None  # another model's share
    assert blocked(reading, None, 100, "claude-fable", NOW, swarm=fable) is None  # the owner's own: until all spent
    assert blocked(None, None, 1, "claude-opus", NOW) is None  # nothing read: the limits still hold


def test_the_swarm_counts_what_it_used_of_a_week_and_never_its_users_own_use():
    week = NOW + 86400

    def reading(five, seven, resets=week):
        return {"read": NOW, "windows": {"five_hour": at(five), "seven_day": at(seven, resets)}}

    first = attribute({}, reading(5, 90), ran=False)  # the first reading: where the account is
    assert first == {"seven_day": {"seen": 90.0, "swarm": 0.0, "resets": week}}  # no window of the 5 hours
    own = attribute(first, reading(9, 93), ran=False)  # its user's own use: no agent of the swarm ran
    assert own["seven_day"]["swarm"] == 0.0 and own["seven_day"]["seen"] == 93.0
    ran = attribute(own, reading(20, 96.5), ran=True)  # an agent of the swarm ran: the rise is the swarm's
    assert ran["seven_day"]["swarm"] == 3.5
    assert attribute(ran, reading(20, 96.0), ran=True)["seven_day"]["swarm"] == 3.5  # a fall is no use
    anew = attribute(ran, reading(1, 2, resets=week + 7 * 86400), ran=True)  # a new week: counted from nothing
    assert anew["seven_day"] == {"seen": 2.0, "swarm": 2.0, "resets": week + 7 * 86400}


def test_a_spent_subscription_goes_on_on_extra_usage_while_an_agent_may_pay():
    extra = {"enabled": True, "limit": 50.0, "used": 10.0, "currency": "USD"}
    reading = {"read": NOW, "windows": {"five_hour": at(100), "seven_day": at(20, NOW + 86400)}, "extra": extra}
    why = blocked(reading, None, 50, "claude-opus", NOW)
    assert why is not None and why.startswith("its 5-hour limit is used up, until ")
    assert why.endswith(", and its user pledges no extra usage")
    assert blocked(reading, None, 50, "claude-opus", NOW, 0.5) is None  # an agent may pay half a dollar of it
    assert blocked(reading, None, 50, "claude-opus", NOW, 0.005) is not None  # less than a cent is none
    spent = "the swarm spent the $5 of extra usage a day its user pledges"
    assert str(blocked(reading, None, 50, "claude-opus", NOW, 0.0, spent)).endswith(f", and {spent}")
    assert blocked(reading, None, 50, "claude-opus", NOW + 3600) is None  # the 5 hours reset: the subscription again
    reading["windows"]["seven_day"] = at(100, NOW + 86400)  # the week spent, past any share: extra usage all the same
    assert blocked(reading, None, 50, "claude-opus", NOW + 3600, 0.5) is None
    reading["extra"] = {**extra, "enabled": False}
    assert str(blocked(reading, None, 50, "claude-opus", NOW, 0.5)).endswith(", and extra usage is off for its account")
    reading["extra"] = {**extra, "used": 50.0}
    assert "its account spent the $50 of extra usage of its month" in str(blocked(reading, None, 50, "x", NOW, 0.5))
    reading["extra"] = None  # not said: Claude Code tries it, and tells when Anthropic refuses
    assert blocked(reading, None, 50, "claude-opus", NOW, 0.5) is None
    keyed = {"read": NOW, "windows": {}, "extra": None, "key": True, "error": ""}  # every token paid
    why = blocked(keyed, None, 50, "claude-opus", NOW)
    assert why == "it runs on a key of Anthropic's API, which pays every token, and its user pledges no extra usage"
    assert blocked(keyed, None, 50, "claude-opus", NOW, 1.0) is None


def test_a_login_whose_agent_met_a_limit_has_its_subscription_spent_until_it_resets():
    limit = hold({"window": "five_hour", "resets": NOW + 7200, "text": "hit"}, NOW)  # Anthropic refused it more
    assert limit == {"window": "five_hour", "share": "", "until": NOW + 7200, "since": NOW, "extra": False}
    why = blocked(None, limit, 50, "claude-sonnet", NOW, 1.0)
    assert why is not None and why.startswith("it met its 5-hour limit, until ")
    assert why.endswith(", and Anthropic refused it extra usage")  # whatever it may pay
    assert blocked(None, limit, 100, "claude-sonnet", NOW + 7199) is not None  # the owner's own too
    assert blocked(None, limit, 50, "claude-sonnet", NOW + 7200) is None
    paid = hold({"window": "five_hour", "resets": NOW + 7200, "extra": True}, NOW)  # it stopped at what it could pay
    assert paid["extra"] and blocked(None, paid, 50, "claude-sonnet", NOW, 1.0) is None  # others go on, so
    assert str(blocked(None, paid, 50, "claude-sonnet", NOW)).endswith(", and its user pledges no extra usage")
    opus = hold({"window": "seven_day_opus", "resets": NOW + 86400}, NOW)  # Opus's weekly share alone
    assert "Opus weekly limit" in str(blocked(None, opus, 50, "claude-opus", NOW, 1.0))
    assert (
        blocked(None, opus, 50, "claude-sonnet", NOW) is None
        and blocked(None, opus, 50, "claude-sonnet", NOW, 1.0) is None
    )
    for said in (None, {}, {"resets": NOW - 5}, {"resets": True}):  # it does not say when: half an hour
        assert hold(said, NOW)["until"] == NOW + HOLD_SECONDS
    assert blocked(None, hold(None, NOW), 50, "claude-opus", NOW).startswith("it met its limit, until ")


def test_a_process_may_pay_what_its_pool_gave_it(monkeypatch):
    monkeypatch.delenv(EXTRA_VARIABLE, raising=False)
    assert allowance() is None  # outside the swarm: no cap of its own
    for given, found in (("0.5", 0.5), ("0", 0.0), ("-1", 0.0), ("nan", 0.0), ("lots", None)):
        monkeypatch.setenv(EXTRA_VARIABLE, given)
        assert allowance() == found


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
    reader.read(NOW)  # every token paid: nothing to ask
    assert asked[-1] == "a long-lived token" and len(asked) == 2
    assert reader.reading == {"read": NOW, "windows": {}, "extra": None, "key": True, "error": ""}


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
    said = {"window": "five_hour", "resets": NOW, "extra": False, "text": "The Claude login met its usage limit."}
    assert told(tmp_path) == said
    assert tell(UsageLimit("It may pay no more.", "five_hour", NOW, extra=True)) and told(tmp_path)["extra"] is True


def pool_of(tmp_path, share=50.0):
    """Return a pool of Claude and CERN models, whose user pledges `share` of the week of their Claude subscription and
    their CERN models, and their runner; the masters' budget gives opus five agents at once, fable one and glm two.
    """
    board = Board(tmp_path / "board.db")
    models = {
        "opus": ClaudeModel(name="opus", family="claude-opus", id="claude-opus-x"),
        "fable": ClaudeModel(name="fable", family="claude-fable", id="claude-fable-x"),
        "glm": CernModel(name="glm", family="glm", id="glm-x", context=32768),
    }
    pool = Pool(models, board)
    board.set_pledge("ann", share, True)
    pool.set_budget({"opus": 5, "fable": 1, "glm": 2})
    return pool, pool.hello("ann", "pc18", {}, None)


def test_a_pledge_pays_for_the_agents_of_f9_ai_not_the_admins_wake_and_a_restart_forgets_none(tmp_path):
    pool, runner = pool_of(tmp_path)
    pool.poll(runner.token, {}, 0)
    week = time.time() + 86400

    def read(seven):  # now: after what the pool saw before it, and before what it sees after
        pool.poll(runner.token, {"quota": {"read": time.time(), "windows": {"seven_day": at(seven, week)}}}, 0)
        return pool.listing()[0]["swarm_use"]

    assert read(10) == {"seven_day": 0.0}  # where the account is
    pool.start("a", "ann", "wake", "m", [], {}, tmp_path / "log", "opus", True, own=True)  # its Admin's wake
    assert read(12) == {"seven_day": 0.0}  # on its owner's own account: no pledge pays for it
    pool.start("a", "ann", "t1", "m", [], {}, tmp_path / "log", "opus", False)  # an agent the pledge pays for
    pool.poll(runner.token, {"exits": {"a/t1": 0, "a/wake": 0}}, 0)  # both end before the next reading
    pool, runner = pool_of(tmp_path)  # and the daemon restarts, or the runner does
    assert read(15) == {"seven_day": 3.0}  # what the agent used before it counts all the same
    assert read(16) == {"seven_day": 3.0}  # and then no agent ran
    kept = json.loads(pool.board.scope(f"{YOURS}ann").get(SWARM_USE))
    # An agent ran after the last reading, then the runner was off for half an hour.
    kept.update(read=time.time() - 3 * QUOTA_SECONDS, ran=time.time() - 2.5 * QUOTA_SECONDS)
    pool.board.scope(f"{YOURS}ann").set(SWARM_USE, json.dumps(kept))
    pool, runner = pool_of(tmp_path)
    assert read(40) == {"seven_day": 3.0}  # what the account used while it was off is its user's own


def test_a_claude_pledge_takes_no_agent_once_the_swarm_used_its_share_of_the_week(tmp_path):
    pool, runner = pool_of(tmp_path)
    assert runner.quota_pct == 50.0 and pool.poll(runner.token, {}, 0)["quota"]  # its runner reads the quota
    assert pool.admits("a", "ann", "opus", None)
    week = time.time() + 86400
    times = iter(range(-1000, 0, 100))  # each reading after the one before, all before now

    def read(seven, **shares):
        windows = {
            "five_hour": at(10, week),
            "seven_day": at(seven, week),
            **{n: at(p, week) for n, p in shares.items()},
        }
        reading = {"read": time.time() + next(times), "windows": windows}
        pool.poll(runner.token, {"quota": reading}, 0)
        return reading

    read(90)  # its user used 90% of the week themselves: the first reading says where the account is
    read(95)  # and 5% more, while no agent of the swarm ran
    assert pool.admits("a", "ann", "opus", None) and pool.listing()[0]["swarm_use"] == {"seven_day": 0.0}
    pool.start("a", "ann", "t1", "m", [], {}, tmp_path / "log", "opus", False)  # an agent of the swarm on the login
    read(99)
    assert pool.listing()[0]["swarm_use"] == {"seven_day": 4.0} and pool.admits("a", "ann", "opus", None)
    pool.signal("a", "t1", "kill")
    pool.poll(runner.token, {"exits": {"a/t1": 0}}, 0)
    pool, runner = pool_of(tmp_path)  # another week, and another restart of the daemon: the count goes on
    assert runner.swarm["windows"]["seven_day"]["swarm"] == 4.0
    week += 7 * 86400
    read(5)  # a new week: counted from nothing, but where the account was is known
    pool.start("a", "ann", "t2", "m", [], {}, tmp_path / "log", "opus", False)
    reading = read(55)
    assert not pool.admits("a", "ann", "opus", None) and pool.admits("a", "ann", "glm", None)  # CERN goes on
    listed = pool.listing()[0]
    assert listed["quota"] == reading and listed["quota_pct"] == 50.0 and listed["cern"] is True
    assert listed["quota_why"].startswith("F9 AI's weekly use is at 50%, and it stops at 50%")
    supply = pool.supply()["opus"]
    assert (supply["online"], supply["free"]) == (0, 0)
    assert supply["why"].startswith("the Claude login of ann: F9 AI's weekly use is at 50%")
    # The Admin's wake, on its owner's login: while any of the week is left, whatever the share.
    assert pool.start("a", "ann", "wake", "m", [], {}, tmp_path / "log", "opus", True, own=True) == "ann"
    with pytest.raises(RuntimeError, match="the Claude login of ann: F9 AI's weekly use is at 50%"):
        pool.start("a", "ann", "t1", "m", [], {}, tmp_path / "log", "opus", False)
    pool.set_pledge("ann", 70, True)  # a larger share: at once
    assert runner.quota_pct == 70.0 and pool.admits("a", "ann", "opus", None)
    assert pool.board.pledge_of("ann")["quota_pct"] == 70.0
    read(55, fable=10)
    read(56, fable=90)  # the swarm's agents ran on Fable: its weekly share is spent
    assert not pool.admits("a", "ann", "fable", None) and pool.admits("a", "ann", "opus", None)
    reading = read(100)  # all of the week

    with pytest.raises(RuntimeError, match=r"No runner can take .*weekly limit is used up, .*pays nothing beyond"):
        pool.start("a", "ann", "wake2", "m", [], {}, tmp_path / "log", "opus", True, own=True)
    pool.set_pledge("ann", 0, True)  # Claude no more: its runner reads the quota no more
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
    why = pool.listing()[0]["quota_why"]
    assert why.startswith("it met its 5-hour limit, until ") and why.endswith(", and Anthropic refused it extra usage")
    runner.limit["until"] = time.time() - 1  # it reset
    assert pool.admits("a", "ann", "opus", None)
    pool.start("a", "ann", "t3", "m", [], {}, tmp_path / "log", "opus", False)
    pool.poll(runner.token, {"exits": {"a/t3": LIMIT_EXIT}}, 0)  # it said nothing of the limit: half an hour
    assert runner.limit["until"] == pytest.approx(time.time() + HOLD_SECONDS, abs=5)
    assert not pool.admits("a", "ann", "opus", None)
    early = runner.limit["until"]
    pool._hold(runner, {"window": "five_hour", "resets": time.time() + 60})  # an earlier end never shortens a hold
    assert runner.limit["until"] == early


def test_the_swarm_pays_nothing_beyond_a_subscription_and_a_claude_agent_goes_to_the_least_used_pledge(tmp_path):
    pool, runner = pool_of(tmp_path)
    now = time.time()
    spent = {"read": now, "windows": {"five_hour": at(100, now + 3600), "seven_day": at(20, now + 86400)}}
    pool.poll(runner.token, {"quota": spent}, 0)
    assert not pool.admits("a", "ann", "opus", None)  # the 5 hours spent: no extra usage
    assert pool.listing()[0]["quota_why"].endswith(", and F9 AI pays nothing beyond a subscription")
    spent["windows"]["five_hour"] = at(40, now + 3600)  # the 5 hours reset: the subscription again
    pool.poll(runner.token, {"quota": spent}, 0)
    log = tmp_path / "log"
    assert pool.start("a", "ann", "t1", "m", [], {}, log, "opus", False) == "ann"
    assert runner.jobs[-1]["env"][EXTRA_VARIABLE] == "0"  # it stops itself if the subscription is spent again
    pool.start("a", "ann", "c1", "m", [], {}, log, "glm", False)  # a CERN model: nothing of the kind
    assert EXTRA_VARIABLE not in runner.jobs[-1]["env"]
    pool.board.set_pledge("bob", 80.0, False)  # a second pledge of Claude, and no CERN
    bob = pool.hello("bob", "pc17", {}, None)
    assert pool.start("a", "ann", "t2", "m", [], {}, log, "opus", False) == "bob"  # none used: he runs no agent yet
    assert pool.start("a", "ann", "c2", "m", [], {}, log, "glm", False) == "ann"  # her CERN models alone
    bob.swarm = {"read": now, "windows": {"seven_day": {"seen": 60.0, "swarm": 40.0, "resets": now + 86400}}}
    assert pool.start("a", "ann", "t3", "m", [], {}, log, "opus", False) == "ann"  # 40% of his week used, none of hers
    assert pool.admits("a", "ann", "opus", None) and not pool.admits("a", "ann", "glm", None)  # 2 of 2 run on glm
    pool.set_budget({"opus": 3, "glm": 2})  # a smaller budget: what runs finishes
    assert not pool.admits("a", "ann", "opus", None) and pool.supply()["opus"]["free"] == 0
    with pytest.raises(RuntimeError, match="No runner can take a process on opus"):
        pool.start("a", "ann", "t4", "m", [], {}, log, "opus", False)
    assert pool.start("a", "ann", "wake", "m", [], {}, log, "opus", True, own=True) == "ann"  # its own: no budget's
    pool.set_budget({"glm": 2})
    assert pool.supply()["fable"]["why"] == "the masters' budget gives it no agent"


def test_every_pledge_drains_at_the_same_rate_whatever_its_size_or_what_is_left_of_it(tmp_path):
    pool, ann = pool_of(tmp_path)  # 50% of her week
    pool.board.set_pledge("bob", 10.0, False)
    bob = pool.hello("bob", "pc17", {}, None)
    now = time.time()

    def week(used):
        return {"read": now, "windows": {"seven_day": {"seen": used, "swarm": used, "resets": now + 86400}}}

    ann.swarm, bob.swarm = week(5.0), week(2.0)  # 45% of hers left and 8% of his, but he gave less
    log = tmp_path / "log"
    assert pool.start("a", "ann", "t1", "m", [], {}, log, "opus", False) == "bob"
    ann.swarm = week(2.0)  # as much of each, while the readings lag: the one that runs fewer agents now, in turn
    found = [pool.start("a", "ann", f"t{n}", "m", [], {}, log, "opus", False) for n in range(2, 6)]
    assert found == ["ann", "ann", "bob", "ann"]  # 3 and 2 of the 5 that run: the owner first of equals
    assert pool.start("b", "bob", "wake", "m", [], {}, log, "opus", True, own=True) == "bob"  # his own: no pledge's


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
    from f9_ai.config import load_config
    from f9_ai.swarm.runner import Runner

    runner = Runner(load_config(config_file()), None, "")
    runner.scratch = tmp_path / "scratch"
    for key in ("f/t1", "f/t2"):
        runner.scratch_of(key).mkdir(parents=True)
    (runner.scratch_of("f/t1") / quota.LIMIT_FILE).write_text(json.dumps({"window": "five_hour", "resets": NOW}))
    runner.quota.asked, runner.quota.next_at = NOW, NOW + QUOTA_SECONDS
    runner.executor = Ended({"f/t1": LIMIT_EXIT, "f/t2": 0})
    runner.quota.reading = parse(ANSWER, NOW)  # read before, while the daemon asked for it
    runner.collect()
    assert runner.exits == {"f/t1": LIMIT_EXIT, "f/t2": 0} and not runner.scratch_of("f/t1").exists()
    assert runner.limits == {"f/t1": {"window": "five_hour", "resets": NOW}}
    assert runner.quota.next_at == NOW + SOON_SECONDS  # what is left, read again soon
    report = runner.report()
    assert report["limits"] == runner.limits and "quota" not in report  # the daemon did not ask for the quota
    runner.read_quota = True
    runner.quota.next_at = time.time() + 3600  # not yet time to read again
    assert runner.report()["quota"] == parse(ANSWER, NOW)
