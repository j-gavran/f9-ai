"""The reviews of merge requests as the website shows them and the daemon serves them: the pages, the form with its
agents and their models, and the service account that a master adds.
"""

import argparse
import json
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

import httpx
import pytest
from test_daemon import ME, sign_in, swarm  # noqa: F401  the fixture
from test_master import call, logged, master  # noqa: F401  the fixture

from f9_ai import web
from f9_ai.cli import master as master_commands
from f9_ai.gitlab import GitLabError
from f9_ai.review import service_account as account_module
from f9_ai.review.forum import Forums
from f9_ai.review.reviews import Reviews
from f9_ai.swarm.codebase import CodeBase, Repo
from f9_ai.swarm.link import DaemonLink

FRONT = Path(web.__file__).with_name("front.html")
PROJECT = "grp/proj"
TOKEN = "glpat-not-a-real-token"  # noqa: S105  a stand-in
SCRIPT = FRONT.with_name("reviews.js")
# The page's other parts, as the reviews use them, and a form to fill in: the elements the test asks for by selector.
STAGE = """
let mounts = [], editing = false, front = {user: "bob", master: false};
const token = "t0k", document = {addEventListener: () => {}, getElementById: () => null};
const location = {hash: ""};
const forumLink = (forum) => `/f/${forum}/`;
let answers = {};
const kbApi = async (path) => { if (!(path in answers)) throw new Error(`No ${path}`); return answers[path]; };
const sent = [];
const api = async (path, data) => { sent.push([path, data]); return {id: "r9"}; };
function stage() {
  const parts = {}, on = {};
  return {on, parts, innerHTML: "", querySelector: (name) => (parts[name] ??= {innerHTML: "", hidden: false}),
    addEventListener: (kind, act) => { on[kind] = act; }};
}
// A change of field `field` of row `index` to `value`, or of setting `key`.
const field = (index, name, value) => ({target: {dataset: {field: name}, value, closest: () => ({dataset: {index}})}});
const setting = (key, value, type = "number") => ({target: {dataset: {key}, value, checked: value, type, closest: () => null}});
const press = (name, dataset = {}) => ({target: {closest: (asked) => asked === name ? {dataset} : null}});
"""


def run_page(tmp_path: Path, body: str) -> Any:
    """Run `body` in node after the reviews' script and the helpers it takes from the front page; return what it
    gives to `done`.
    """
    page = FRONT.read_text()
    helpers = [page[page.index("const esc = ") : page.index("\n", page.index("const esc = "))]]
    for name in ("ago", "compact", "plural", "kbMarkdown"):
        start = page.index(f"function {name}(")
        helpers.append(page[start : page.index("\n}\n", start) + 3])
    script = tmp_path / "reviews.js"
    script.write_text(
        "\n".join([*helpers, FRONT.with_name("math.js").read_text(), STAGE, SCRIPT.read_text()])
        + "\nconst done = (found) => process.stdout.write(JSON.stringify(found));\n(async () => {\n"
        + body
        + "\n})().catch((error) => { console.error(error); process.exit(1); });\n"
    )
    ran = subprocess.run(["node", str(script)], capture_output=True, text=True, check=False, timeout=60)
    assert ran.returncode == 0, ran.stderr
    return json.loads(ran.stdout)


needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")

OPTIONS = """
const options = {
  models: [{name: "m", backend: "local", efforts: [], effort: null}, {name: "c", backend: "cern", efforts: ["low", "high"], effort: "low"},
           {name: "claude", backend: "claude", efforts: ["low", "high", "max"], effort: null}],
  defaults: {agents: [{model: "m", effort: "", focus: ""}], lead: null, max_turns: 150, max_compactions: 5, compact_at: 0.8,
             max_tokens: 8192, remind_every: 5, checks: 3, lead_compact_tokens: 256000, command_minutes: 3, time_minutes: 180, run_code: true, submodules: true, post: true, on_lines: false,
             gpu: false, guidance: "", extra: []},
  claude: true, account: "f9ai", poll_minutes: 3, pc_share: 0.5};
"""


@needs_node
def test_the_form_gives_each_agent_a_model_and_an_effort_and_every_limit(tmp_path):
    found = run_page(
        tmp_path,
        OPTIONS
        + """
      const root = stage();
      const form = ReviewForm.mount(root, options, {});
      const rows = () => root.parts["[data-part=agents]"].innerHTML;
      const now = () => JSON.parse(JSON.stringify(form.value()));  // as it is sent
      const one = rows(), first = now(), html = root.innerHTML;
      root.on.input(field("0", "model", "c"));
      root.on.input(field("0", "effort", "high"));
      root.on.input(field("0", "focus", "The fit"));
      root.on.click(press("[data-add]"));
      const two = rows();
      root.on.input(field("lead", "model", "claude"));
      root.on.input(field("lead", "effort", "max"));
      root.on.input(field("1", "model", "m"));
      root.on.input(setting("max_turns", "40"));
      root.on.input(setting("post", false, "checkbox"));
      root.on.input(setting("discuss", true, "checkbox"));
      const both = now();
      root.on.click(press("[data-drop]", {drop: "0"}));
      done({one, first, html, two, both, last: now()});
    """,
    )
    assert found["first"]["agents"] == [{"model": "m", "effort": "", "focus": ""}]
    assert found["first"]["lead"] is None and "data-drop" not in found["one"]
    for key in (
        "max_turns",
        "time_minutes",
        "command_minutes",
        "compact_at",
        "max_compactions",
        "max_tokens",
        "remind_every",
        "checks",
        "lead_compact_tokens",
    ):
        assert f'data-key="{key}"' in found["html"]
    for key in ("run_code", "submodules", "post", "on_lines", "gpu"):
        assert f'type="checkbox" data-key="{key}"' in found["html"]
    assert "confine" not in found["html"]
    assert "Role" not in found["one"] and "<b>Agent</b>" in found["one"]  # the lead gives them
    assert "data-drop" in found["two"] and "<b>Lead</b>" in found["two"]
    both = found["both"]
    assert both["agents"] == [
        {"model": "c", "effort": "high", "focus": "The fit"},
        {"model": "m", "effort": "", "focus": ""},  # its model's own effort
    ]
    assert both["lead"] == {"model": "claude", "effort": "max"} and both["max_turns"] == "40" and not both["post"]
    assert (
        'data-key="discuss"' in found["two"] and 'data-key="discuss"' not in found["one"]
    )  # one has nobody to talk to
    assert both["discuss"] is True
    assert [agent["model"] for agent in found["last"]["agents"]] == ["m"] and found["last"]["lead"] is None


@needs_node
def test_the_form_takes_any_number_of_the_same_agent(tmp_path):
    found = run_page(
        tmp_path,
        OPTIONS
        + """
      const same = {model: "c", effort: "high", focus: ""}, other = {model: "m", effort: "", focus: ""};
      const root = stage(), rows = () => root.parts["[data-part=agents]"].innerHTML;
      const form = ReviewForm.mount(root, options, {agents: [same, other, same, same], lead: {model: "m", effort: ""}});
      const now = () => JSON.parse(JSON.stringify(form.value()));
      const like = rows(), again = now().agents, said = root.parts["[data-part=total]"].textContent;
      root.on.input(field("0", "count", "40"));
      const many = now().agents;
      root.on.input(field("0", "count", ""));  // as it is typed
      const typed = now().agents.length;
      root.on.click(press("[data-drop]", {drop: "1"}));
      const one = now(), alone = rows();
      root.on.input(field("0", "count", "2"));
      root.on.change(field("0", "count", "2"));
      done({like, again, said, many, typed, one, alone, two: now(), several: rows()});
    """,
    )
    same = {"model": "c", "effort": "high", "focus": ""}
    assert (
        found["like"].count('data-field="focus"') == 2
        and 'data-field="count" min="1" step="1" value="3"' in found["like"]
    )
    assert "<b>Agents</b>" in found["like"] and "<b>Agent</b>" in found["like"]
    assert [agent["model"] for agent in found["again"]] == ["c"] * 3 + ["m"] and found["said"] == "4 agents"
    assert found["many"][:40] == [same] * 40 and len(found["many"]) == 41 and found["typed"] == 2
    assert found["one"]["agents"] == [same] and found["one"]["lead"] is None and "<b>Lead</b>" not in found["alone"]
    assert found["two"]["agents"] == [same] * 2 and found["two"]["lead"] == {"model": "m", "effort": ""}
    assert "<b>Lead</b>" in found["several"] and "data-drop" not in found["several"]  # one row is always there


@needs_node
def test_the_form_takes_no_more_agents_of_a_model_than_run_at_once(tmp_path):
    found = run_page(
        tmp_path,
        OPTIONS
        + """
      const supply = {m: {agents: 0}, c: {agents: 3}, claude: {agents: 1}};
      const root = stage(), part = (name) => root.parts[`[data-part=${name}]`];
      const like = {agents: [{model: "m", effort: "", focus: ""}], lead: null};  // the masters took m away
      const form = ReviewForm.mount(root, {...options, supply}, like);
      const now = () => JSON.parse(JSON.stringify(form.value())).agents.map((agent) => agent.model);
      const first = now(), rows = part("agents").innerHTML;
      root.on.input(field("0", "count", "40"));
      const most = now();
      root.on.click(press("[data-add]"));  // no room on c: the next model that has some
      const added = now(), full = part("over").textContent;
      root.on.input(setting("discuss", true, "checkbox"));  // the lead, on c, now works beside them
      const talking = now(), over = part("over").textContent;
      root.on.input(field("lead", "model", "claude"));
      const both = part("over").textContent;
      done({first, rows, most, added, full, talking, over, both, html: root.innerHTML});
    """,
    )
    assert found["first"] == ["c"] and '<option value="m" disabled>m (none at once)</option>' in found["rows"]
    assert "c (3 at once)</option>" in found["rows"] and 'min="1" max="3" step="1"' in found["rows"]
    assert found["most"] == ["c"] * 3 and found["added"] == ["c"] * 3 + ["claude"] and found["full"] == ""
    assert found["talking"] == ["c"] * 2 + ["claude"] and found["over"] == ""
    assert found["both"].startswith("claude: 1 at once, and you picked 2, the lead too.")
    assert "at most 50% of its memory and cores together" in found["html"]


@needs_node
def test_the_form_puts_agents_up_for_hire_once_the_others_talk(tmp_path):
    found = run_page(
        tmp_path,
        OPTIONS
        + """
      const supply = {m: {agents: 9}, c: {agents: 3}, claude: {agents: 1}};
      const root = stage(), rows = () => root.parts["[data-part=agents]"].innerHTML;
      const two = {agents: [{model: "c", effort: "low", focus: ""}, {model: "m", effort: "", focus: ""}], lead: {model: "m", effort: ""}};
      const form = ReviewForm.mount(root, {...options, supply}, two);
      const now = () => JSON.parse(JSON.stringify(form.value()));
      const apart = rows();
      root.on.input(setting("discuss", true, "checkbox"));
      const none = now().extra, talking = rows();
      root.on.click(press("[data-hire]"));  // as the last agent
      root.on.input(field("x0", "model", "c"));
      root.on.input(field("x0", "effort", "high"));
      root.on.input(field("x0", "count", "9"));  // c runs 3 at once, and one of them is an agent
      const hired = now(), shown = rows();
      const again = ReviewForm.mount(stage(), {...options, supply}, hired).value();
      root.on.input(setting("discuss", false, "checkbox"));
      const quiet = now().extra;
      root.on.input(field("0", "count", "3"));
      root.on.input(setting("discuss", true, "checkbox"));  // no room for 2 and 3 of c
      const full = now();
      root.on.click(press("[data-drop]", {drop: "x0"}));
      done({apart, none, talking, hired, shown, again, quiet, full, dropped: now()});
    """,
    )
    assert "data-hire" not in found["apart"] and "data-hire" in found["talking"] and found["none"] == []
    assert found["hired"]["extra"] == [{"model": "c", "effort": "high"}] * 2
    assert [agent["model"] for agent in found["hired"]["agents"]] == ["c", "m"]  # theirs are left alone
    assert "<b>For hire</b>" in found["shown"] and found["shown"].count('data-field="focus"') == 2
    assert found["again"]["extra"] == found["hired"]["extra"] and found["quiet"] == []
    assert len(found["full"]["extra"]) == 1 and [agent["model"] for agent in found["full"]["agents"]] == ["c", "c", "m"]
    assert found["dropped"]["extra"] == [] and len(found["dropped"]["agents"]) == 3


@needs_node
def test_without_a_pledge_the_form_offers_no_claude_model(tmp_path):
    found = run_page(
        tmp_path,
        OPTIONS
        + """
      const root = stage();
      const like = {agents: [{model: "claude", effort: "max", focus: ""}], lead: null};  // another's review
      const form = ReviewForm.mount(root, {...options, claude: false}, like);
      done({rows: root.parts["[data-part=agents]"].innerHTML, html: root.innerHTML, value: form.value()});
    """,
    )
    assert '<optgroup label="Claude: you pledge 0% of Claude"><option value="claude" disabled>' in found["rows"]
    assert '<option value="c">c</option>' in found["rows"] and "your pledge</a> is 0%" in found["html"]
    assert found["value"]["agents"][0] == {"model": "m", "effort": "", "focus": ""}


@needs_node
def test_the_list_shows_the_merge_requests_with_their_reviews(tmp_path):
    found = run_page(
        tmp_path,
        """
      const now = Date.now() / 1000;
      const request = {project: "grp/proj", iid: 7, title: "Fix <the> fit", state: "opened", draft: true, author: "adoe", author_name: "Ann Doe",
        source: "fix", target: "main", created: now - 7200, updated: now - 60, url: "https://gitlab.cern.ch/grp/proj/-/merge_requests/7"};
      const review = {id: "r1", project: "grp/proj", iid: 7, title: "Fix <the> fit", status: "done", user: "bob", auto: 1, created: now - 50, agents: 3, usd: 0.4, note: 99};
      const projects = [{project: "grp/proj", checked: now - 60, error: "", refreshing: false, counts: {opened: 1, merged: 2}, guidance: "",
        rule: {user: "bob", since: now, polled: now, error: "", drafts: false, plan: {agents: [{model: "m"}]}}},
        {project: "grp/other", checked: now, error: "HTTP 404", refreshing: false, counts: {}, guidance: "", rule: null}];
      answers = {"/api/reviews": {projects, latest: [review], account: ""},
        "/api/reviews/requests": {requests: [{...request, review}, {...request, iid: 8, review: null}], count: 120, page: 1}};
      const list = await viewReviews();
      const rules = await viewReviewRules();
      answers["/api/reviews"] = {projects: [], latest: [], account: "f9ai"};
      answers["/api/reviews/requests"] = {requests: [], count: 0, page: 1};
      done({list, rules, empty: await viewReviews()});
    """,
    )
    listing = found["list"]
    assert '<a href="#/reviews" class="on">Reviews</a>' in listing and '<a href="#/code">Repositories</a>' in listing
    assert "Fix &lt;the&gt; fit" in listing and "<the>" not in listing
    assert '<a href="#/reviews/new/grp%2Fproj/7">Review again</a><a href="#/reviews/r1">Last review</a>' in listing
    assert '<a href="#/reviews/new/grp%2Fproj/8">Review</a>' in listing and "page 1 of 3" in listing
    assert 'data-review-refresh=""' in listing and "Automatic reviews: on for 1 of 2" in listing
    assert "grp/other: HTTP 404" in listing and "no service account on GitLab yet" in listing
    assert "by itself, for bob" in listing and "$0.40" in listing and "on GitLab</span>" in listing
    assert 'href="#/reviews/auto/grp%2Fproj"' in found["rules"] and "1 open, 2 merged, 0 closed" in found["rules"]
    assert "comment of f9ai" in found["empty"] and "None." in found["empty"]


@needs_node
def test_a_review_shows_its_agents_and_only_its_user_or_a_master_steers_it(tmp_path):
    found = run_page(
        tmp_path,
        """
      const now = Date.now() / 1000;
      const agent = {role: "physics", title: "Physics", model: "m", effort: "", focus: "", status: "done", report: "Found **it**.", why: "", usd: 0, runner: "f9pc18",
        stats: {turns: 3, tools: 1, prompt: 49162, cached: 366499, completion: 8900, read_s: 20, write_s: 100, compactions: 1, seconds: 130}};
      const item = {id: "r1", project: "grp/proj", iid: 7, title: "Fix", url: "https://gitlab.cern.ch/x", status: "done", user: "bob", auto: 0, created: now, ended: now, why: "",
        note: 0, request: {head: "a".repeat(40)}, final: "", agents: [agent, {...agent, role: "lead", title: "Lead", report: "All"}]};
      const show = async (changes) => { answers = {"/api/reviews/r1": {...item, ...changes}}; return viewReview("r1"); };
      const finished = await show({final: "**Verdict:** fine <script>x</script>\\n\\n```cpp\\nint a<b>;\\n```\\nIt reads `$HOME` and `$PATH`.\\n<details><summary>Verified</summary>\\n\\n- ran it\\n\\n</details>"});
      const running = await show({status: "reviewing"});
      const posted = await show({note: 99, forum: "review-proj-7-r1"});
      const hidden = await show({agents: [{...agent, stats: {...agent.stats, cached: 0, cache_told: false}}]});
      front = {user: "carol", master: false};
      const others = await show({}), othersRunning = await show({status: "reviewing"});
      front = {user: "carol", master: true};
      const ended = {...agent, position: 0, status: "killed", why: "bob killed it."}, live = {...agent, position: 1, status: "running", report: ""};
      const some = {status: "reviewing", agents: [ended, live, {...live, position: 2, status: "waiting", title: "Lead", role: "lead"}]};
      const killing = await show(some), early = await show({...some, status: "preparing"});
      front = {user: "carol", master: false};
      const barred = await show(some);
      front = {user: "carol", master: true};
      done({finished, running, posted, hidden, others, othersRunning, killing, early, barred, master: await show({status: "reviewing"}), missing: await viewReview("nope")});
    """,
    )
    done = found["finished"]
    assert "<strong>Verdict:</strong> fine &lt;script&gt;" in done and "<script>" not in done
    assert '<pre class="mono code">int a&lt;b&gt;;</pre>' in done and "<summary>Verified</summary>" in done
    assert "<code>$HOME</code> and <code>$PATH</code>" in done  # a shell's variables, no formula
    assert "49.2K tokens read, 366K from the cache, 8,900 written" in done
    assert "49.2K tokens read, cache not reported, 8,900 written" in found["hidden"]
    assert "read 2,458, wrote 89 tokens/s &middot; 1 compaction &middot; 2 min" in done
    assert "3 turns, 1 tool call on f9pc18" in done and done.count('<details class="skill">') == 1  # the lead's is it

    def acts(html: str) -> list[str]:
        return re.findall(r"data-review-act=\"\[&quot;r1&quot;,&quot;(\w+)&quot;\]\"", html)

    assert acts(done) == ["post"] and acts(found["running"]) == ["stop"] and acts(found["posted"]) == []
    assert 'href="https://gitlab.cern.ch/x#note_99"' in found["posted"]
    assert 'talked in <a href="/f/review-proj-7-r1/">f/review-proj-7-r1</a>' in found["posted"]
    assert "f/review" not in done
    assert acts(found["others"]) == [] and acts(found["othersRunning"]) == [] and acts(found["master"]) == ["stop"]
    assert "Run it again" in found["others"] and "Run it again" not in found["running"]
    assert "No /api/reviews/nope" in found["missing"]

    kills = re.findall(r"&quot;kill&quot;,(\d)\]\" data-ask=\"([^\"]*)\">Kill</button>", found["killing"])
    assert [position for position, _ in kills] == ["1", "2"]  # not the one that ended
    assert "Kill Physics?" in kills[0][1] and "No other lead" in kills[1][1] and "No other lead" not in kills[0][1]
    assert '<span class="pill small bad">killed</span>' in found["killing"] and "bob killed it." in found["killing"]
    assert "Kill</button>" not in found["early"] + found["barred"] + done


@needs_node
def test_the_page_shows_what_a_running_agent_does_and_the_whole_log_of_each(tmp_path):
    found = run_page(
        tmp_path,
        """
      const now = Date.now() / 1000;
      const agent = {agent: "a1", position: 0, role: "agent", title: "Agent", model: "m", effort: "", focus: "", status: "running", report: "", why: "", usd: 0,
        runner: "f9pc18", events: 0, steps: [], now: {line: "Waiting for m to load on pc16", draft: "", since: now},
        stats: {turns: 0, tools: 0, prompt: 0, cached: 0, completion: 0, read_s: 0, write_s: 0, compactions: 0, seconds: 0}};
      const item = {id: "r1", project: "grp/proj", iid: 7, title: "Fix <it>", url: "https://gitlab.cern.ch/x", status: "reviewing", user: "bob", auto: 0, created: now, ended: 0,
        why: "", note: 0, request: {head: "a".repeat(40)}, final: "", agents: []};
      const events = [{kind: "user", text: "Review it.\\nAll of it.", position: 0, at: now},
        {kind: "assistant", turn: 1, text: "I **run** it.", reasoning: "First <the> tests", calls: [{name: "bash", preview: "command='pytest'", arguments: '{"command": "pytest -x"}'}], position: 1, at: now},
        {kind: "tool", name: "bash", output: "[exit code 1]\\nE   ValueError\\n1 failed\\n", length: 38, position: 2, at: now}];
      const show = async (changes) => { answers = {"/api/reviews/r1": {...item, agents: [{...agent, ...changes}]}}; return viewReview("r1"); };
      const loading = await show({});
      const waiting = await show({status: "waiting"});
      const steps = (count) => ({events: count, steps: events.slice(0, count).map((event) => ({...event, calls: event.calls?.map((call) => ({...call, arguments: ""}))}))});
      const running = await show({...steps(2), now: {line: "-> bash(command='pytest')", draft: "", since: now}});
      const listens = (name, preview) => show({events: 1, steps: [{...events[1], calls: [{name, preview, arguments: ""}]}], now: {line: "-> wait()", draft: "", since: now}});
      const news = [await listens("wait", "seconds=240.0"), await listens("mcp__f9-ai__wait", "")];
      const full = {kind: "harness", text: "Context full, 236k of <262k> tokens: asking for handoff notes", position: 2, at: now};
      const compacting = await show({events: 3, steps: [...steps(2).steps, full], now: {line: "-> bash()", draft: "", since: now}});
      const thinking = await show({...steps(3), now: {line: "", draft: "So the <weight>", since: now}});
      const ended = await show({status: "done", steps: undefined, now: undefined, events: 3});
      const asked = [];
      const serve = (list, id) => { answers = new Proxy({}, {has: () => true, get: () => ({review: item, agent: {...agent, agent: id, ...steps(3)}, events: list})}); };
      serve(events.slice(0, 2), "a1");
      const first = await viewReviewPages(["r1", "log", "0"]);
      serve([{...events[1], text: "I **ran** it."}, events[2]], "a1");  // from the last one that the page has
      const grown = await viewReviewPages(["r1", "log", "0"]);
      serve([events[2], {...full, position: 3}], "a1");
      const noted = await viewReviewPages(["r1", "log", "0"]);
      serve([{...events[2], output: "[exit code 0]\\n2 passed"}, {...full, position: 3}], "a1");  // the page asks from its last step on, not from that line
      const later = await viewReviewPages(["r1", "log", "0"]);
      serve([{...events[0], text: "Again."}], "a2");  // a restart gave its place to another
      const other = await viewReviewPages(["r1", "log", "0"]);
      answers = {};
      done({loading, waiting, running, news, compacting, thinking, ended, first, grown, noted, later, other, missing: await viewReviewPages(["r1", "log", "7"])});
    """,
    )
    assert "What it does now" in found["loading"] and "Waiting for m to load on pc16" in found["loading"]
    assert "Waits for a free place on its model" in found["waiting"]
    running = found["running"]
    assert "Runs 1 tool call" in running and "bash(command=&#39;pytest&#39;)" in running.replace("'", "&#39;")
    assert "Thought: First &lt;the&gt; tests" in running and "Review it." in running and "<details" not in running
    assert '<a href="#/reviews/r1/log/0">Its log</a>' in running and "The whole log" in running
    told = "Context full, 236k of &lt;262k&gt; tokens: asking for handoff notes"
    assert "<b>F9 AI</b>" in found["compacting"] and told in found["compacting"]
    assert "Runs 1 tool call" in found["compacting"]  # what it does now follows its own last step
    assert found["noted"].count(told) == 1 and "1 failed" in found["noted"]
    assert found["later"].count(told) == 1 and "2 passed" in found["later"] and "1 failed" not in found["later"]
    assert "Waits for news from the other agents, 240 s at most <span" in found["news"][0]
    assert "Waits for news from the other agents <span" in found["news"][1] and "Runs 1 tool" not in "".join(
        found["news"]
    )
    assert "Thinks and writes" in found["thinking"] and "So the &lt;weight&gt;</pre>" in found["thinking"]
    assert (
        "bash gave 38 characters: [exit code 1] 1 failed<" in found["thinking"]
        and 'class="meta error"' in found["thinking"]
    )
    assert "does now" not in found["ended"] and "Its log" in found["ended"]
    first, grown = found["first"], found["grown"]
    assert "{&quot;command&quot;: &quot;pytest -x&quot;}</pre>" in first and "All of it.</pre>" in first
    assert "First &lt;the&gt; tests</pre>" in first and "<strong>run</strong>" in first and "Fix &lt;it&gt;" in first
    assert "<strong>ran</strong>" in grown and "<strong>run</strong>" not in grown and "Its task" in grown
    assert grown.count("<b>Turn 1</b>") == 1 and "1 failed\n</pre>" in grown
    assert "Again." in found["other"] and "Turn 1" not in found["other"]
    assert "No /api/reviews/r1/log/7" in found["missing"]


@pytest.fixture
def base(master, tmp_path):  # noqa: F811  the fixture of test_master
    """Return the daemon with a code base of one project on GitLab, with one merge request."""
    daemon = master.daemon
    daemon.code = CodeBase(tmp_path / "code", daemon.board, daemon.pool, None)
    remote = "ssh://git@gitlab.cern.ch:7999/grp/proj.git"
    daemon.code.repos[PROJECT] = Repo(PROJECT, f"https://gitlab.cern.ch/{PROJECT}", remote, "main", ME, time.time())
    daemon.reviews = Reviews(
        master.config, tmp_path, daemon.code, daemon.pool, daemon.board, daemon.subagents, Forums(daemon)
    )
    now = time.time()
    daemon.reviews.store.keep(PROJECT, [{
        "iid": 7, "title": "Fix the fit", "state": "opened", "draft": False, "author": "adoe", "author_name": "Ann Doe",
        "source": "fix", "target": "main", "created": now, "updated": now, "url": "https://gitlab.cern.ch/x",
    }])  # fmt: skip
    daemon.reviews.store.refreshed(PROJECT, now, "")
    return master


def test_the_daemon_serves_the_reviews_to_its_users_alone(base):
    front = call(base, base.bob, "/api/reviews").json()
    assert [item["project"] for item in front["projects"]] == [PROJECT] and front["account"] == ""
    found = httpx.get(f"{base.url}/api/reviews/requests", params={"token": base.bob, "text": "!7"}).json()
    assert found["count"] == 1 and found["requests"][0]["title"] == "Fix the fit"
    assert httpx.get(f"{base.url}/api/reviews", params={"token": "nobody"}).status_code in (401, 403)
    admin = base.daemon.board.scope(base.forum).token("admin")  # an agent of a subforum starts no review
    refused = call(base, admin, "/api/reviews", {"project": PROJECT, "iid": 7})
    assert refused.status_code in (401, 403), refused.text
    options = call(base, base.bob, "/api/reviews/options").json()
    assert options["claude"] is False and options["defaults"]["agents"][0]["model"] == "m"
    claude = {"project": PROJECT, "iid": 7, "plan": {"agents": [{"role": "general", "model": "claude"}]}}
    barred = call(base, base.bob, "/api/reviews", claude)
    assert barred.status_code == 400 and "you pledge 0%" in barred.json()["error"]
    assert call(base, base.bob, "/api/reviews/zzz").status_code == 404
    base.daemon.reviews = None
    assert call(base, base.bob, "/api/reviews").status_code == 404


def test_a_master_adds_the_service_account_whose_token_nobody_sees_again(base, monkeypatch, capsys):
    path = "/api/master/service-account/add"
    said: dict[str, Any] = {"/personal_access_tokens/self": {"scopes": ["api"], "expires_at": "2027-12-01"}}
    said["/user"] = {"username": "f9ai", "name": "F9 AI"}

    def get(settings: Any, token: str, where: str) -> tuple[Any, dict[str, str]]:
        if token != TOKEN:
            raise GitLabError("GitLab refused the token.")
        return said[where], {}

    monkeypatch.setattr(account_module, "get", get)
    assert call(base, base.bob, path, {"token": TOKEN, "reason": "mine"}).status_code == 403
    assert call(base, base.mine, path, {"token": TOKEN}).status_code == 400  # without a reason
    refused = call(base, base.mine, path, {"token": "wrong", "reason": "reviews"})
    assert refused.status_code == 400 and "refused the token" in refused.json()["error"]
    added = call(base, base.mine, path, {"token": TOKEN, "reason": "to post reviews"})
    assert added.json()["service_account"]["username"] == "f9ai" and TOKEN not in added.text
    seen = call(base, base.mine, "/api/master")
    assert seen.json()["service_account"]["added_by"] == ME and seen.json()["reviews"] is True
    assert TOKEN not in seen.text and TOKEN not in json.dumps(logged(base.daemon.board))
    assert (
        "added the service account f9ai on GitLab, which posts reviews: to post reviews" in logged(base.daemon.board)[0]
    )
    assert call(base, base.bob, "/api/reviews").json()["account"] == "f9ai"
    link = DaemonLink(base.config.daemon, [], base.config.state_dir, base=base.url)

    def run(action: str) -> str:
        args = argparse.Namespace(master_command="service-account", action=action, reason="a new one")
        assert master_commands._act(args, link, base.mine) == 0
        return capsys.readouterr().out

    assert "No service account posts reviews now." in run("remove")
    assert call(base, base.bob, "/api/reviews").json()["account"] == ""
    monkeypatch.setattr(master_commands.getpass, "getpass", lambda prompt: TOKEN)  # typed, not shown
    shown = run("add")
    assert "Reviews are posted by f9ai." in shown and TOKEN not in shown


def test_the_website_opens_the_reviews_under_the_code_base():
    page = FRONT.read_text()
    assert 'if (parts[0] === "reviews") return viewReviewPages(parts.slice(1));' in page
    assert '${codeTabs("code")}' in page and "serviceAccountCard(" in page
    assert re.search(r'location\.hash\.startsWith\("#/reviews/new/"\)|#\\/reviews\\/\(new\|auto\)', page)  # held still


@needs_node
def test_the_subforum_of_a_review_shows_no_admin_crew_or_tasks(tmp_path):
    site, front = FRONT.with_name("site.html").read_text(), FRONT.read_text()

    def function(page: str, name: str) -> str:
        start = page.index(f"function {name}(")
        return page[start : page.index("\n}\n", start) + 3]

    script = tmp_path / "page.js"
    script.write_text(
        """
      const esc = (text) => String(text ?? ""), ago = () => "now", plain = esc, markdown = esc, kept = () => "", token = "t";
      const statusPill = esc, forumLink = (forum) => `/f/${forum}/`, api = async () => [];
      let state = {review: "r1", started: Date.now() / 1000 - 60, time_limit_minutes: 10, wrap_up_percent: 80, spend: {usd: 0, gpu_hours: 0}};
      const agents = {physics: {name: "physics", rank: "agent", model: "m", status: "active"}};
      """
        + "\nasync ".join(["", function(site, "viewAgents")])
        + function(site, "budgets")
        + function(front, "forumCard")
        + """
      const card = {forum: "f", owner: "bob", status: "running", goal: "g", agents: 2, review: "r1"};
      const all = async () => [await viewAgents(), budgets(), forumCard({...card})];
      (async () => {
        const review = await all();
        state = {...state, review: ""};
        card.review = "";
        process.stdout.write(JSON.stringify({review, swarm: await all()}));
      })();
    """
    )
    ran = subprocess.run(["node", str(script)], capture_output=True, text=True, check=False, timeout=60)
    assert ran.returncode == 0, ran.stderr
    found = json.loads(ran.stdout)
    review, swarm_ = found["review"], found["swarm"]
    assert "physics" in review[0] and "Admin" not in review[0] and "Task" not in review[0]
    assert "Admin" in swarm_[0] and "<th>Task</th>" in swarm_[0]
    assert "Time: 1 min of 10 min" in review[1] and "$" not in review[1] and "$" in swarm_[1]
    assert 'the agents of a <a href="#/reviews/r1">review</a>' in review[2] and "no crew yet" not in review[2]
    assert "no crew yet" in swarm_[2] and "no tasks yet" in swarm_[2]
    for part in (
        'for (const tab of ["tasks", "costs", "report"])',
        "crewButton.hidden = Boolean(state.review)",
        "Stop the review",
    ):
        assert part in site


@needs_node
def test_the_timeline_of_a_review_draws_a_lane_per_agent_and_no_admin_or_dollars(tmp_path):
    def lane(agent: str, created: int, runs: list[dict[str, Any]], **more: Any) -> dict[str, Any]:
        found = {"task": None, "title": agent, "agent": agent, "model": "m", "effort": "high", "tier": "local"}
        ends: dict[str, Any] = {"end": None, "report": None, "outcome": "", "compactions": []}
        return {**found, "created": created, "runs": runs, **ends, **more}

    def post(number: int, author: str, title: str, created: int) -> dict[str, Any]:
        return {"id": number, "author": author, "type": "finding", "title": title, "created": created, "verdict": ""}

    data = {
        "review": True, "start": 0, "now": 3600, "closed": None, "usd_cap": 0, "sessions": [], "spend": [[0, 0.0]],
        "lanes": [
            lane("physics", 10, [{"start": 60, "end": 1200}], end=1200, report=4, outcome="done", compactions=[600, 900]),
            lane("running", 10, [{"start": 70, "end": 900}], end=900, outcome="failed"),
            lane("correctness-2", 10, []),
        ],
        "posts": [post(2, "physics", "Squared", 300), post(3, "running", "I see it <too>", 400),
                  post(4, "physics", "Report: Physics", 1200)],
        "links": [{"from": 2, "post": 3}],
        "messages": [{"from": "running", "to": "physics", "created": 500, "text": "Which bin?"}],
    }  # fmt: skip
    script = tmp_path / "timeline.js"
    script.write_text(
        FRONT.with_name("timeline.js").read_text()
        + """
const esc = (value) => String(value ?? "").replace(/[&<>"]/g, (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));
const document = {addEventListener() {}};
const given = DATA;
const api = async () => given.shift();
(async () => process.stdout.write(JSON.stringify([await viewTimeline(), await viewTimeline()])))();
""".replace("DATA", json.dumps([data, {**data, "lanes": []}]))
    )
    ran = subprocess.run(["node", str(script)], capture_output=True, text=True, check=False, timeout=60)
    assert ran.returncode == 0, ran.stderr
    html, empty = json.loads(ran.stdout)
    charts = re.findall(r"<svg .*?</svg>", html, re.DOTALL)
    assert len(charts) == 2  # the lanes and the agents at work: its spending is on the page of the review
    for chart in charts:
        ElementTree.fromstring(chart)  # noqa: S314  our own page's markup
    assert "Admin" not in html and "tnull" not in html and "#/tasks/" not in html and "Dollars" not in html
    assert re.findall(r'<g data-lane="(\d+)"><a href="([^"]+)">', html) == [
        ("0", "#/u/physics"), ("1", "#/u/running"), ("2", "#/u/correctness-2"),
    ]  # fmt: skip
    assert html.count('<rect class="tier-local"') == 2 and html.count('class="tl-end"') == 2
    assert html.count('class="tl-compact"') == 2 and html.count("physics compacted its context at") == 2
    assert "tl-key-compact" in html  # the legend says what the mark is
    assert "ended without a report" in html and "correctness-2 waits for its model" in html
    assert html.count('class="tl-link" data-a="0" data-b="1"') == 1 and "answered by #3 I see it" in html
    assert html.count('class="tl-message" data-a="1" data-b="0"') == 1 and "<too>" not in html
    assert "Nothing on the timeline yet: each agent of the review" in empty
