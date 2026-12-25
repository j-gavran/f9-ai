import datetime as dt
import json
import math
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from f9_ai.swarm import layout

SITE = Path(__file__).resolve().parents[1] / "f9_ai" / "web" / "site.html"
FRONT = SITE.with_name("front.html")
SORTS = SITE.with_name("sorts.js")

# What the board makes of texts in Markdown: every text is escaped, and links go only to the web or the board.
CASES = [
    ('<script>alert(1)</script> & "q"', "<p>&lt;script&gt;alert(1)&lt;/script&gt; &amp; &quot;q&quot;</p>"),
    (
        "## Plan\nFirst line\nsecond line\n\nWith #12 and snake_case_name.",
        '<h4>Plan</h4><p>First line<br>second line</p><p>With <a href="#/p/12">#12</a> and snake_case_name.</p>',
    ),
    ("Task #3 waits for #4, as task #5 does.", '<p>Task #3 waits for <a href="#/p/4">#4</a>, as task #5 does.</p>'),
    (  # an image of the knowledge base shows, with the reader's token, but not in code
        'See ![The *plot* "x"](kb:pdf-x_1.2/pages/page-05.png), `![no](kb:a/b.png)` and ![up](kb:../x/../../y.png)',
        '<p>See <a href="/api/knowledge/documents/pdf-x_1.2/raw?file=pages%2Fpage-05.png&amp;token=a-_k_-z" '
        'target="_blank" rel="noopener"><img class="kb-image" '
        'src="/api/knowledge/documents/pdf-x_1.2/raw?file=pages%2Fpage-05.png&amp;token=a-_k_-z" '
        'alt="The *plot* &quot;x&quot;" title="The *plot* &quot;x&quot;"></a>, <code>![no](kb:a/b.png)</code> and '
        "![up](kb:../x/../../y.png)</p>",  # no document is named ..
    ),
    (
        "**bold**, `a_b < c`, _it_, *it2*, ~~gone~~ and **`load_crew`**",
        "<p><strong>bold</strong>, <code>a_b &lt; c</code>, <em>it</em>, <em>it2</em>, <del>gone</del> and "
        "<strong><code>load_crew</code></strong></p>",
    ),
    ("- a\n  - b\n  - c\n- d", "<ul><li><p>a</p><ul><li>b</li><li>c</li></ul></li><li>d</li></ul>"),
    ("3. third\n4. fourth", '<ol start="3"><li>third</li><li>fourth</li></ol>'),
    ("text\n- an item after a paragraph", "<p>text</p><ul><li>an item after a paragraph</li></ul>"),
    ("```python\nx = 1 < 2\n```\nafter", '<pre class="mono code">x = 1 &lt; 2</pre><p>after</p>'),
    (
        "| a | b |\n|---|:-:|\n| **2** | #7 |",
        '<table><tr><th>a</th><th>b</th></tr><tr><td><strong>2</strong></td><td><a href="#/p/7">#7</a></td></tr></table>',
    ),
    ("> quoted\n> second", "<blockquote><p>quoted<br>second</p></blockquote>"),
    ("---", "<hr>"),
    (
        "[GitLab](https://gitlab.cern.ch/x?a=1&b=2), [post](#/p/4) and https://example.org/a.",
        '<p><a href="https://gitlab.cern.ch/x?a=1&amp;b=2" target="_blank" rel="noopener">GitLab</a>, '
        '<a href="#/p/4">post</a> and <a href="https://example.org/a" target="_blank" rel="noopener">'
        "https://example.org/a</a>.</p>",
    ),
    ("[bad](javascript:alert(1))", "<p>[bad](javascript:alert(1))</p>"),
    (
        "@worker-2, see #4; mail jan@ijs.si, not `@code`.",
        '<p><a class="mention" href="#/u/worker-2">@worker-2</a>, see <a href="#/p/4">#4</a>; mail jan@ijs.si, '
        "not <code>@code</code>.</p>",
    ),
    (
        "Not f/beta-2/12, a post of another swarm, which no swarm reads; https://e.org/f/beta/12 is a link.",
        '<p>Not f/beta-2/12, a post of another swarm, which no swarm reads; <a href="https://e.org/f/beta/12" '
        'target="_blank" rel="noopener">https://e.org/f/beta/12</a> is a link.</p>',
    ),
    (
        'a [x](https://e.org/"onmouseover=alert(1)) b',
        '<p>a <a href="https://e.org/&quot;onmouseover=alert(1" target="_blank" rel="noopener">x</a>) b</p>',
    ),
]


def render(texts: list[str], tmp_path: Path) -> list[str]:
    """Return what the board's `markdown` makes of `texts`, run in node: the math, and the helpers of the page's
    script, from `esc` to the first function that calls the hub.
    """
    page = SITE.read_text()
    helpers = 'const token = "a-_k_-z";\n' + page[page.index("const esc = ") : page.index("async function api(")]
    helpers = (SITE.parent / "math.js").read_text() + "\n" + helpers  # the math, which the page has before
    script = tmp_path / "markdown.js"
    script.write_text(f"{helpers}\nprocess.stdout.write(JSON.stringify({json.dumps(texts)}.map(markdown)));\n")
    done = subprocess.run(["node", str(script)], capture_output=True, text=True, check=True, timeout=60)
    return json.loads(done.stdout)


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_the_board_renders_markdown_and_escapes_everything_else(tmp_path):
    texts = []
    expected = []
    for text, html in CASES:
        texts.append(text)
        expected.append(html)
    assert render(texts, tmp_path) == expected


def test_a_post_links_the_posts_of_its_board_it_cites():
    page = SITE.read_text()
    shown = page[page.index("function renderPost(") :]
    assert 'const refs = (post.refs || []).map((id) => `<a href="#/p/${id}">#${id}</a>`).join(" ");' in shown
    assert "elsewhere" not in page and "ELSEWHERE" not in page  # no swarm cites another's


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_the_boards_sort_threads_hot_new_top_and_active(tmp_path):
    now = time.time()
    threads = [
        {"id": 1, "created": now - 48 * 3600, "active": now - 60, "citations": 9},  # old, the most cited, active now
        {"id": 2, "created": now - 600},  # the newest, which nobody cites yet
        {"id": 3, "created": now - 5 * 3600, "active": now - 3600, "citations": 6},  # the hot
    ]
    script = tmp_path / "sorts.js"
    script.write_text(
        f"{SORTS.read_text()}\nconst threads = {json.dumps(threads)};\n"
        "const order = (name) => threads.slice().sort(SORTS[name]).map((thread) => thread.id);\n"
        "process.stdout.write(JSON.stringify({hot: order('hot'), new: order('new'), top: order('top'), "
        "active: order('active'), named: ['top', '', undefined, 'constructor', 'active'].map(sortOf)}));\n"
    )
    done = subprocess.run(["node", str(script)], capture_output=True, text=True, check=True, timeout=60)
    assert json.loads(done.stdout) == {
        "hot": [3, 2, 1],  # the agents that cite it, fading with the hours since the thread began
        "new": [2, 3, 1],
        "top": [1, 3, 2],
        "active": [1, 2, 3],
        "named": ["top", "hot", "hot", "hot", "active"],
    }
    for page in (SITE.read_text(), FRONT.read_text()):  # a board and a topic sort with them, as the address names
        assert "SORTS[sort]" in page and "const SORTS" not in page
    topic = (
        'return viewTopic(sortOf(parts[2]), decodeURIComponent(parts[1] || ""), decodeURIComponent(parts[3] || ""));'
    )
    assert topic in FRONT.read_text()  # a topic, its sort and its tag
    assert "viewBoard" not in FRONT.read_text()  # no view of every post: Home draws what the swarm does


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_a_board_shows_the_threads_of_a_tag_a_page_at_a_time(tmp_path):
    page = SITE.read_text()
    esc = page[page.index("const esc = ") :].split("\n", 1)[0]
    script = tmp_path / "tags.js"
    script.write_text(
        "const document = {addEventListener() {}};\n"  # the pages' clicks, which a test does not make
        f"{esc}\n{(SITE.parent / 'pages.js').read_text()}\n{SORTS.read_text()}\n"
        """const chips = (html) => [...html.split('<div class="tabs tags">')[1].matchAll(/<a href="([^"]*)" class="(on)?">(.*?)<\\/a>/g)]
  .map((m) => [m[1], m[2] || "", m[3].replace(/<[^>]+>/g, "")]);
const tabs = boardTabs({finding: 30, conclusion: 12, question: 1}, "#/f/train%20set/", "top", "conclusion");
const sorts = [...tabs.split('<div class="tabs tags">')[0].matchAll(/<a href="([^"]*)" class="(on)?">/g)].map((m) => [m[1], m[2] || ""]);
const threads = Array.from({length: 12}, (_, i) => ({id: i + 1}));
const first = boardPage(threads, {conclusion: 12}, "#/f/x/", "top", "conclusion");
const capped = boardPage(threads.slice(0, 10), {finding: 30, question: 2}, "#/", "new", "");
const hostile = boardTabs({}, "#/", "hot", '"><img src=x>');
process.stdout.write(JSON.stringify({sorts, chips: chips(tabs), gone: chips(boardTabs({finding: 2}, "#/", "hot", "blocker")),
  shown: first.shown.map((thread) => thread.id), pages: first.controls.includes("1&ndash;10 of 12"), note: first.note,
  capped: capped.note, hostile: hostile.includes("<img")}));
"""
    )
    done = subprocess.run(["node", str(script)], capture_output=True, text=True, check=True, timeout=60)
    found = json.loads(done.stdout)
    assert found["sorts"] == [  # each sort keeps the tag
        ["#/f/train%20set/hot/conclusion", ""], ["#/f/train%20set/new/conclusion", ""],
        ["#/f/train%20set/top/conclusion", "on"], ["#/f/train%20set/active/conclusion", ""],
    ]  # fmt: skip
    assert found["chips"] == [  # each tag keeps the sort, the most used first, after All
        ["#/f/train%20set/top", "", "All 43"], ["#/f/train%20set/top/finding", "", "finding 30"],
        ["#/f/train%20set/top/conclusion", "on", "conclusion 12"], ["#/f/train%20set/top/question", "", "question 1"],
    ]  # fmt: skip
    assert found["gone"] == [
        ["#/hot", "", "All 2"],
        ["#/hot/finding", "", "finding 2"],
        ["#/hot/blocker", "on", "blocker 0"],
    ]
    assert found["shown"] == list(range(1, 11)) and found["pages"]  # a page at a time, with the next
    assert found["note"] == ""  # every thread of the tag listed
    assert found["capped"] == '<div class="meta">The latest 10 active of 32: search for the others.</div>'
    assert not found["hostile"]  # a tag from the address is escaped
    board = page[page.index("async function viewBoard(") : page.index("// The crew: its owner picks it here")]
    assert "boardTabs(types, base, sort, tag)" in board and "shown.map(" in board  # a page of the board's threads
    for address in (  # the whole board's and a topic's, each with its sort and its tag
        'return viewBoard(parts[0], "", decodeURIComponent(parts[1] || ""));',
        'return viewBoard(sortOf(parts[2]), decodeURIComponent(parts[1] || ""), decodeURIComponent(parts[3] || ""));',
    ):
        assert address in page
    assert "const openKept = new Set();" in page  # where it stands is closed until its viewer opens it


def test_the_master_page_shows_to_the_masters_alone_and_asks_why():
    header = SITE.with_name("header.html").read_text()
    front = FRONT.read_text()
    nav, menu = (
        header[header.index('<nav id="nav">') : header.index("</nav>")],
        header[header.index('id="user-menu"') :],
    )
    assert "#/master" not in nav and '<button class="pill" id="who" type="button" aria-haspopup="menu"' in header
    assert '<a href="#/pledge" role="menuitem">Your pledge</a>' in menu  # under your name, for everyone
    assert '<a href="#/master" role="menuitem" id="master-link" hidden>Master</a>' in menu  # for the masters
    assert 'document.getElementById("master-link").hidden = !answer.master;' in SITE.read_text()  # a subforum's too
    assert 'document.querySelectorAll("#nav a, #user-menu a, #brand")' in SITE.read_text()  # to the front page
    assert 'document.getElementById("master-link").hidden = !front.master;' in front
    assert "if (!front.master) return" in front
    assert (
        'if (parts[0] === "master") return parts[1] === "crew" ? viewMasterCrew(decodeURIComponent(parts[2] || "")) : viewMaster();'
        in front
    )
    assert "prompt(`${link.textContent}: why?" in front and "if (!reason || !reason.trim()) return;" in front
    assert "prompt(extra.ask || `Type ${extra.confirm} to delete" in front  # a delete asks for the subforum's name
    assert 'data-master="costs/reset"' in front and '{confirm: "reset", ask: RESET_ASK}' in front  # a reset, "reset"
    costs = front[front.index("async function viewCosts() {") : front.index("// The Master page, for F9 AI's")]
    assert '${front.master ? `<div class="acts" style="margin-top:8px">${resetCostsLink()}' in costs  # masters'
    assert '<div class="card"><h3>Costs</h3><div class="acts">${resetCostsLink()}</div>' in front  # and the Master page
    assert 'open ? `<a href="#/master/crew/${name}">Crew</a>` : ""' in front  # the crew editor of the subforum
    crew = front[
        front.index("async function viewMasterCrew(forum) {") : front.index("// A master's action on the Master page")
    ]
    assert "api(`/f/${encodeURIComponent(forum)}/api/crew/settings`)" in crew and "editable: true" in crew
    assert "api(`/api/master/forums/${encodeURIComponent(forum)}/crew`, {crew: settings, reason})" in crew
    assert 'location.hash.startsWith("#/master/crew/")' in front  # held still while the master edits it
    assert '"master", "code", "reviews"];  // views of what changes' in front  # it follows the processes as they change
    assert "const paused = state.paused_by ? `paused by F9 AI's master" in SITE.read_text()  # its page says why


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_the_admin_runs_on_any_model_at_claude_codes_efforts_and_no_crew_is_saved_without_one(tmp_path):
    script = tmp_path / "crew.js"
    script.write_text(
        (SITE.parent / "crew.js").read_text()
        + """
const handlers = {};
const root = {innerHTML: "", isConnected: true, addEventListener: (type, handler) => { handlers[type] = handler; }};
const claude = ["low", "medium", "high", "xhigh", "max"];
const models = [{name: "fable", backend: "claude", efforts: claude, effort: "high", price: [10, 50]},
  {name: "opus", backend: "claude", efforts: claude, effort: "medium", price: [4, 20]},
  {name: "glm", backend: "cern", efforts: ["none", "low", "high"], effort: "high"},
  {name: "qwen", backend: "local", efforts: ["low", "medium", "high"], effort: "medium"}];
const saved = [];
const editor = CrewEditor.mount(root, {models, suggested: {admin: {model: "", effort: null}, models: ["local"]}},
  {settings: null, editable: true, onSave: async (crew) => { saved.push(crew); }});
const list = (root.innerHTML.match(/<select data-field="admin-model"[^]*?<\\/select>/) || [""])[0];
const save = () => handlers.click({target: {closest: () => ({dataset: {save: ""}})}});
(async () => {
  await save();
  const refused = [root.innerHTML.includes("Pick the Admin&#39;s model: every crew has an Admin."), saved.length];
  handlers.change({target: {dataset: {field: "admin-model"}, value: "glm"}});
  const efforts = (root.innerHTML.match(/<select data-field="admin-effort"[^]*?<\\/select>/) || [""])[0];
  handlers.change({target: {dataset: {field: "admin-model"}, value: "opus"}});
  await save();
  const bare = {innerHTML: "", addEventListener() {}};
  CrewEditor.mount(bare, {models: [], suggested: {models: []}}, {settings: null, editable: true});
  process.stdout.write(JSON.stringify({list, refused, efforts, saved, note: root.innerHTML.includes("Saved."),
    none: bare.innerHTML.includes("F9 AI has no model for the Admin.")}));
})();
"""
    )
    done = subprocess.run(["node", str(script)], capture_output=True, text=True, check=True, timeout=60)
    found = json.loads(done.stdout)
    assert '<option value="" selected>Pick its model</option>' in found["list"]
    groups = ['<optgroup label="GPU pcs">', '<optgroup label="Claude">', '<optgroup label="CERN AI Gateway">']
    assert [found["list"].index(group) for group in groups] == sorted(found["list"].index(group) for group in groups)
    assert found["list"].index("qwen") < found["list"].index("opus") < found["list"].index("glm")  # by their kind
    assert found["list"].index("opus ($4 in, $20 out)") < found["list"].index("fable")  # the least expensive first
    assert (
        "<option>none</option>" not in found["efforts"]
        and "<option>low</option><option>high</option>" in found["efforts"]
    )
    assert found["refused"] == [True, 0]  # the daemon refuses a crew without an Admin too
    assert found["saved"] == [{"admin": {"model": "opus", "effort": None}, "models": ["local"]}] and found["note"]
    assert found["none"]  # no model at all, no Admin


def test_the_allocations_show_to_everyone_and_the_masters_change_them_with_a_reason():
    front = FRONT.read_text()
    assert "<h3>What F9 AI's masters allocate</h3>${allocationLines(front.allocations)" in front  # on Pledges
    master = front[front.index("async function viewMaster()") : front.index("// A master's action on the Master page")]
    assert "allocationLines(rules)" in master and '<form class="form alloc-form" id="alloc-form">' in master
    assert 'undo("Remove", "cap", {who: key.split("|")[0], model: key.split("|")[1], agents: null})' in master
    form = front[front.index("function mountAllocations(data) {") : front.index("async function viewMasterCrew(")]
    assert 'label.hidden = !label.dataset.for.split(" ").includes(field("kind").value)' in form  # its fields
    assert "if (!reason) {" in form and "await api(`/api/master/allocations/${kind}`, {...payload, reason});" in form
    assert 'kind === "reserve" ? local' in form  # a reserve, on the models of the GPU pcs alone
    # The hours a pc takes agents: its form asks from when to when, and its line says whether it takes them now.
    assert '<label data-for="hours">From <input name="start" type="time" value="23:00">' in master
    assert 'hours: {pc: field("pc").value, start: field("start").value, end: field("end").value}' in form
    assert 'undo("Any hour", "hours", {pc, start: "", end: ""})' in master
    assert "(rules.closed || []).includes(pc)" in front


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_the_menu_under_your_name_opens_on_a_click_and_closes_on_another_a_choice_or_escape(tmp_path):
    header = SITE.with_name("header.html").read_text()
    code = header[header.index("<script>") + len("<script>") : header.index("</script>")]
    fake = """const handlers = {};
const element = (id) => ({id, hidden: id === "user-menu", attrs: {}, handlers: {},
  setAttribute(name, value) { this.attrs[name] = value; },
  addEventListener(kind, handler) { this.handlers[kind] = handler; }});
const elements = {who: element("who"), "user-menu": element("user-menu")};
const document = {getElementById: (id) => elements[id], addEventListener: (kind, handler) => { handlers[kind] = handler; }};
"""
    steps = """
const menu = elements["user-menu"], who = elements.who, seen = [];
const open = () => who.handlers.click({stopPropagation() {}});
open(); seen.push(menu.hidden, who.attrs["aria-expanded"]);
handlers.click({target: {closest: () => null}}); seen.push(menu.hidden);
open(); handlers.keydown({key: "Escape"}); seen.push(menu.hidden);
open(); menu.handlers.click({}); seen.push(menu.hidden);
open(); handlers.click({target: {closest: () => ({})}}); seen.push(menu.hidden);
open(); seen.push(menu.hidden);
process.stdout.write(JSON.stringify(seen));
"""
    script = tmp_path / "menu.js"
    script.write_text(fake + code + steps)
    done = subprocess.run(["node", str(script)], capture_output=True, text=True, check=True, timeout=60)
    assert json.loads(done.stdout) == [False, "true", True, True, True, False, True]  # a click inside keeps it open;
    # another on your name closes it
    assert ".menu[hidden], .menu a[hidden] { display: none; }" in SITE.with_name("site.css").read_text()


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_the_admins_effort_is_one_of_its_models_own_levels(tmp_path):
    script = tmp_path / "crew.js"
    script.write_text(
        (SITE.parent / "crew.js").read_text()
        + """
const handlers = {};
const root = {innerHTML: "", isConnected: true, addEventListener: (type, handler) => { handlers[type] = handler; }};
const claude = ["low", "medium", "high", "xhigh", "max"];
const options = {models: [{name: "opus", backend: "claude", efforts: claude, effort: "medium", price: [4, 20]},
  {name: "fable", backend: "claude", efforts: claude, effort: "high", price: [10, 50]},
  {name: "gemma", backend: "local", efforts: [], effort: null}],
  suggested: {admin: {model: "opus", effort: "max"}, models: [{model: "local"}]}};
const editor = CrewEditor.mount(root, options, {settings: null, editable: true});
const efforts = () => (root.innerHTML.match(/<select data-field="admin-effort"[^]*?<\\/select>/) || [""])[0];
const pick = (field, value) => handlers.change({target: {dataset: {field}, value}});
const steps = [editor.value().admin];
const first = efforts();
pick("admin-effort", "low"); steps.push(editor.value().admin);
pick("admin-effort", ""); steps.push(editor.value().admin);
pick("admin-model", "fable"); steps.push(editor.value().admin);
process.stdout.write(JSON.stringify({steps, first, fable: efforts()}));
"""
    )
    done = subprocess.run(["node", str(script)], capture_output=True, text=True, check=True, timeout=60)
    found = json.loads(done.stdout)
    assert found["steps"] == [
        {"model": "opus", "effort": "max"},
        {"model": "opus", "effort": "low"},
        {"model": "opus", "effort": None},  # its own default
        {"model": "fable", "effort": None},  # another model: its own levels, at its own default
    ]
    assert (
        '<option value="">its default: medium</option>' in found["first"]
        and "<option selected>max</option>" in found["first"]
    )
    assert '<option value="">its default: high</option>' in found["fable"]


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_the_crew_page_says_what_is_free_and_max_crew_gives_the_admin_all_the_swarm_has(tmp_path):
    script = tmp_path / "crew.js"
    script.write_text(
        (SITE.parent / "crew.js").read_text()
        + """
const options = {models: [{name: "qwen", backend: "local"}, {name: "haiku", backend: "claude"}, {name: "glm", backend: "cern"},
    {name: "nobody", backend: "claude"}],
  supply: {qwen: {backend: "local", agents: 12, hosts: ["a", "b"], users: ["F9"], online: true, running: 7, free: 5},
    haiku: {backend: "claude", agents: 10, users: ["jang"], online: 10, running: 10, free: 0},
    glm: {backend: "cern", agents: 5, users: ["jang"], online: 5, running: 2, free: 3},
    nobody: {backend: "claude", agents: 0, users: [], online: 0, running: 0, free: 0}}};
const spare = {...options.supply, opus: {backend: "claude", agents: 0, users: ["jang"], online: 0, running: 0, free: 0}};
process.stdout.write(JSON.stringify({max: CrewEditor.maxPool(options), line: CrewEditor.freeLine(options),
  qwen: CrewEditor.supply(options, "qwen"), glm: CrewEditor.supply(options, "glm"),
  nobody: CrewEditor.supply(options, "nobody"), opus: CrewEditor.supply({...options, supply: spare}, "opus"),
  own: CrewEditor.maxPool({models: options.models, supply: null}), none: CrewEditor.freeLine({supply: null})}));
"""
    )
    done = subprocess.run(["node", str(script)], capture_output=True, text=True, check=True, timeout=60)
    found = json.loads(done.stdout)
    assert found["max"] == [
        {"model": "qwen", "agents": 12},
        {"model": "haiku", "agents": 10},
        {"model": "glm", "agents": 5},
    ]
    assert found["line"] == '<div class="hint">Free now: qwen 5 of 12 &middot; glm 3 of 5.</div>'
    assert found["qwen"] == "12 at once on 2 pcs, pledged by F9; 7 running now, 5 free"
    assert found["glm"] == "5 at once in the masters' budget, pledged by jang; 2 running now, 3 free"
    assert found["nobody"] == "nobody pledges it yet: agents on it wait for a pledge"
    assert found["opus"] == "the masters' budget gives it no agent yet: agents on it wait for one; pledged by jang"
    assert found["own"] == [{"model": "all"}] and found["none"] == ""  # a swarm of your own: every model
    editor = (SITE.parent / "crew.js").read_text()
    assert "${h(item.name)}${h(freeOf(options, item.name))}</option>" in editor  # in every list of models
    assert '<button type="button" data-max title=' in editor and "${freeLine(options)}" in editor
    handler = editor[editor.index("} else if (target.dataset.max !== undefined) {") :]
    assert handler.index("state.models = maxPool(options);") < handler.index("render();")


def test_its_owner_and_the_masters_wake_the_admin_now_from_the_pages():
    site, front = SITE.read_text(), FRONT.read_text()
    assert 'id="wake-button" type="button" hidden' in site and "wake.hidden = !owner ||" in site
    assert 'await send("/api/wake", {});' in site and 'button.textContent = "Wake the Admin now";' in site
    for gone in ("/api/admin/seat", "state.seat", "Give the Admin back"):  # no Claude Code plays the Admin
        assert gone not in site
    assert 'name="seat"' not in front and 'field("seat")' not in front
    assert 'open ? act("Wake Admin", `forums/${name}/wake`) : ""' in front


def test_the_crew_page_shows_the_hire_history():
    page = SITE.read_text()
    crew = page[page.index("async function viewCrew()") : page.index("function renderPost(")]
    assert (
        'Promise.all([api("/api/crew/settings"), api("/api/crew/history")])' in crew
        and "${hireHistory(history)}" in crew
    )
    history = crew[crew.index("function hireHistory(events) {") :]
    assert '(name === "admin" ? "the Admin" : name === "hub" ? "the hub" : who(name))' in history  # who did it
    assert "<h3>Its history</h3>" in history and "<td>${inline(event.reason)}</td>" in history  # and why


def run_page(tmp_path: Path, code: str, prelude: str = ""):
    """Return what `code` prints as JSON, run in node after `prelude`, the math and the helpers of the page's script."""
    page = SITE.read_text()
    helpers = 'const token = "a-_k_-z";\n' + page[page.index("const esc = ") : page.index("async function api(")]
    math = (SITE.parent / "math.js").read_text()
    script = tmp_path / "page.js"
    script.write_text(f"{prelude}\n{math}\n{helpers}\nprocess.stdout.write(JSON.stringify({code}));\n")
    done = subprocess.run(["node", str(script)], capture_output=True, text=True, check=True, timeout=60)
    return json.loads(done.stdout)


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_a_link_to_a_task_opens_it_among_the_tasks_however_old(tmp_path):
    page = SITE.read_text()
    helpers = 'const token = "a-_k_-z";\n' + page[page.index("const esc = ") : page.index("async function api(")]
    views = page[page.index("const openTasks = new Set();") : page.index("async function viewLog(")]
    helpers += "\n" + next(line for line in page.splitlines() if line.startswith("const plain = "))
    fields = {"assignee": None, "started": None, "result": None, "detail": "", "run": None, "model": None, "turns": 0}
    tasks = [
        {**fields, "id": n, "title": f"Task {n}", "status": "done", "created": n, "updated": n} for n in range(1, 81)
    ]
    stubs = f'const api = async () => ({json.dumps(tasks)});\nconst who = (name) => name;\nconst ago = () => "now";\n'
    script = tmp_path / "tasks.js"
    math = (SITE.parent / "math.js").read_text()
    code = "(async () => [await viewTasks(), await viewTasks(3)])()"
    script.write_text(
        f"{math}\n{helpers}\n{stubs}{views}\n{code}.then((found) => process.stdout.write(JSON.stringify(found)));\n"
    )
    before, named = json.loads(
        subprocess.run(["node", str(script)], capture_output=True, text=True, check=True, timeout=60).stdout
    )
    assert 'data-task="3"' not in before and 'data-keep="closed">' in before  # the latest 60 closed, closed away
    assert 'data-task="3" open' in named and 'data-keep="closed" open' in named  # t3, older than those: open, in view
    assert 'if (parts[0] === "tasks") return viewTasks(Number(parts[1]) || 0);' in page
    assert 'if (named && force) named.scrollIntoView({block: "center"});' in page  # once, as the link is followed


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_the_costs_tab_shows_the_spend_by_agent_and_task_and_per_accepted_conclusion(tmp_path):
    page = SITE.read_text()
    helpers = 'const token = "a-_k_-z";\n' + page[page.index("const esc = ") : page.index("async function api(")]
    costs = page[page.index("async function viewCosts() {") : page.index("async function viewSearch(")]
    measures = {
        "accepted": 2, "rejected": 1, "waste": {"usd": 0.1, "tokens": 50}, "usd_per_accepted": 0.25,
        "gpu_hours_per_accepted": 0.1, "by_agent": [{"actor": "loader-fix", "tier": "local", "usd": 0, "tokens": 1200,
        "tasks": 2}], "by_task": [{"task": 3, "status": "done", "title": "Fix <b>it</b>", "usd": 0.5, "tokens": 100}],
    }  # fmt: skip
    stubs = (
        'const BASE = "";\nconst state = {spend: {by_tier: [], by_model: [], by_host: []}};\nconst budgets = () => "";\n'
        f"const api = async () => ({json.dumps(measures)});\nconst who = (name) => `@${{name}}`;\n"
    )
    script = tmp_path / "costs.js"
    math = (SITE.parent / "math.js").read_text()
    script.write_text(f"{math}\n{helpers}\n{stubs}{costs}\nviewCosts().then((html) => process.stdout.write(html));\n")
    html = subprocess.run(["node", str(script)], capture_output=True, text=True, check=True, timeout=60).stdout
    assert "2 conclusion(s) accepted, 1 rejected: $0.25 and 0.1 GPU-hours per accepted conclusion." in html
    assert "<tr><td>@loader-fix</td><td>local</td><td>$0.000</td><td>1200</td><td>2</td></tr>" in html
    assert '<td><a href="#/tasks/3">t3</a></td><td>done</td><td>Fix &lt;b&gt;it&lt;/b&gt;</td><td>$0.500</td>' in html
    assert "Planning" not in html and "By role" not in html  # no planners and no roles


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_the_board_typesets_the_math_of_posts_in_a_line_and_on_lines_of_its_own(tmp_path):
    katex = SITE.parent / "katex" / "katex.min.js"
    code = r"""(() => {
      const math = (html) => (html.match(/class="katex"/g) || []).length;
      const shown = (html) => (html.match(/class="katex-display"/g) || []).length;
      const post = markdown([
        "The rate is $\\sigma = 1.2 \\pm 0.3$ pb, for $m_a$ and $m_b$: no *emphasis* in them.",
        "$$",
        "\\mathcal{L} = \\bar{\\psi}(i\\gamma^\\mu \\partial_\\mu - m)\\psi",
        "$$",
        "$$E = mc^2$$ within a line, and `$HOME` in code, at $5 and $10.",
        "\\[ a^2 + b^2 = c^2 \\]",
        "$$ not closed",
        "",
        "$$",
      ].join("\n"));
      return {math: math(post), shown: shown(post), blocks: (post.match(/<div class="math">/g) || []).length,
        emphasis: post.includes("<em>emphasis</em>") && !post.includes("<em>a"), code: post.includes("<code>$HOME</code>"),
        prices: post.includes("at $5 and $10."), open: post.includes("$$ not closed"), line: post.includes("within a line"), title: math(inline("Four tops, $t\\bar{t}t\\bar{t}$"))};
    })()"""
    found = run_page(tmp_path, code, f"globalThis.katex = require({str(katex)!r});")
    assert found["blocks"] == 2  # the equation of three lines and the one of \[ \], each a block of its own
    assert found["shown"] == 3 and found["math"] == 6  # and $$E = mc^2$$ displayed within its line; three in a line
    assert found["emphasis"] and found["code"] and found["prices"]  # m_a is no emphasis; code and prices stay
    assert found["open"] and found["line"]  # $$ closed only past a blank line, or with text after it, is no block
    assert found["title"] == 1  # titles too


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_a_conversation_shows_as_a_chat(tmp_path):
    message = {"recipient": "worker-2", "kind": "message", "reply_to": None, "answer": None, "created": 1}
    messages = [
        {**message, "id": 1, "sender": "worker-1", "body": "Which <loss>?", "answer": 2},
        {**message, "id": 2, "sender": "worker-2", "recipient": "worker-1", "body": "The focal one.", "reply_to": 1},
        {**message, "id": 3, "sender": "worker-2", "recipient": "worker-1", "body": "Did it help?"},
        {**message, "id": 4, "sender": "worker-1", "body": "Merge it first.", "kind": "instruction"},
        {**message, "id": 5, "sender": "worker-1", "body": "I hid #9.", "kind": "notice"},
        {**message, "id": 6, "sender": "worker-1", "body": "And the epoch?"},  # to worker-2, which retired
    ]
    retired = 'const agents = {"worker-1": {"status": "active"}, "worker-2": {"status": "retired"}};'
    html = run_page(tmp_path, f"renderChat({json.dumps(messages)}, ['worker-1', 'worker-2'])", retired)
    parts = html.split('<div class="msg ')[1:]
    sides = [part.split('"')[0] for part in parts]
    assert sides == ["left message", "right message", "right message", "left instruction", "notice", "left message"]
    assert "<p>Which &lt;loss&gt;?</p>" in parts[0] and "&#10003; answered in #2" in parts[0]
    assert (
        "&#8618; answers #1</a>: Which &lt;loss&gt;?" in parts[1] and "waits" not in parts[1]
    )  # an answer waits for none
    assert "waits for the answer of worker-1" in parts[2]
    assert '<span class="chip">instruction</span>' in parts[3] and "waits" not in parts[3]
    assert "worker-2 retired before it answered" in parts[5] and "waits" not in parts[5]  # it never answers
    found = run_page(
        tmp_path, "[initials('worker-12'), initials('deep-inspector-2'), initials('admin'), hue('a') === hue('a')]"
    )
    assert found == ["W12", "D2", "A", True]


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_a_message_to_a_retired_agent_waits_for_nothing_in_the_chat_head(tmp_path):
    page = SITE.read_text()
    helpers = 'const token = "a-_k_-z";\n' + page[page.index("const esc = ") : page.index("async function api(")]
    view = page[page.index("async function viewMessages(") : page.index("async function viewCompute(")]
    message = {"kind": "message", "reply_to": None, "answer": None, "created": 1}
    thread = [  # newest first, as the hub gives them
        {**message, "id": 2, "sender": "worker-1", "recipient": "worker-2", "body": "And the epoch?"},
        {**message, "id": 1, "sender": "worker-2", "recipient": "worker-1", "body": "Which loss?"},
    ]
    conversations = [{"people": ["worker-1", "worker-2"], "count": 2, "waiting": 1, "latest": thread[0]}]
    stubs = (
        'let agents = {"worker-1": {"status": "active"}, "worker-2": {"status": "retired"}};\n'
        f"const answers = [{json.dumps(conversations)}, {json.dumps(thread)}];\n"
        'const api = async () => answers.shift();\nconst who = (name) => name;\nconst ago = () => "now";\n'
    )
    run = "(async () => process.stdout.write(JSON.stringify(await viewMessages('worker-1', 'worker-2'))))();"
    script = tmp_path / "messages.js"
    script.write_text(f"{(SITE.parent / 'math.js').read_text()}\n{helpers}\n{stubs}\n{view}\n{run}\n")
    done = subprocess.run(["node", str(script)], capture_output=True, text=True, check=True, timeout=60)
    html = json.loads(done.stdout)
    assert '2 message(s) &middot; <b style="color:var(--orange)">1 waits for an answer</b>' in html  # of worker-1
    assert "worker-2 retired before it answered" in html


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_scrolled_boxes_keep_their_place_when_the_page_redraws(tmp_path):
    code = """(() => {
      const box = (name, left, top, height, follow) => ({dataset: follow ? {scroll: name, follow: ""} : {scroll: name},
        scrollLeft: left, scrollTop: top, scrollHeight: height, clientHeight: 100});
      const kept = scrolled([box("graph", 120, 0, 100), box("chat", 0, 400, 500, true), box("read", 0, 50, 500, true)]);
      const fresh = [box("graph", 0, 0, 100), box("chat", 0, 0, 600, true), box("read", 0, 0, 600, true),
        box("new", 0, 0, 300, true), box("other", 0, 0, 300)];
      rescroll(fresh, kept);
      return fresh.map((b) => [b.dataset.scroll, b.scrollLeft, b.scrollTop]);
    })()"""
    assert run_page(tmp_path, code) == [
        ["graph", 120, 0],  # where it was scrolled sideways
        ["chat", 0, 600],  # at its end, it follows the new end
        ["read", 0, 50],  # scrolled back to read, it stays
        ["new", 0, 300],  # a chat starts at its end
        ["other", 0, 0],
    ]


def test_the_top_bar_shows_the_work_and_the_side_the_logs():
    page = SITE.read_text()
    start = page.index('<nav id="tabs">')  # the subforum's own bar, under the swarm's
    bar = page[start : page.index("</nav>", start)]
    assert '<a href="#/timeline">Timeline</a>' in bar and '<a href="#/tasks">Tasks</a>' in bar
    assert "#/graph" not in page and "Areas" not in bar  # no plan graph and no areas: the Admin plans freehand
    assert "#/log" not in bar and "#/inbox" not in bar and "#/messages" not in bar
    side = page[page.index("function renderSide()") : page.index("async function route()")]
    assert all(f'<a href="#/{view}">' in side for view in ("inbox", "messages", "log"))


def test_the_form_of_a_new_subforum_asks_its_name_and_suggests_one_from_its_title():
    front = FRONT.read_text()
    assert 'name="name" maxlength="64" required pattern="[a-z][a-z0-9\\\\-]{1,62}[a-z0-9]"' in front
    assert "name.value = suggestName(event.target.value)" in front and 'name: field("name").value.trim()' in front


def test_a_quota_offers_every_model_of_the_swarm_at_the_top_of_its_models():
    editor = (SITE.parent / "crew.js").read_text()
    assert '<option value="all"${selected === "all" ? " selected" : ""}>all: every model of F9 AI</option>' in editor
    assert "${all}${groups}</select>" in editor and 'const GROUPS = ["local", "all"];' in editor


def test_its_owner_retires_agents_on_the_crew_page():
    page = SITE.read_text()
    crew = page[page.index("async function viewCrew()") : page.index("function renderPost(")]
    assert 'data-retire="${esc(agent.name)}"' in crew and 'send("/api/crew/retire"' in page
    assert "role" not in (SITE.parent / "crew.js").read_text()  # an agent has a name, a model and its task


def test_the_costs_of_a_subforum_of_the_swarm_show_its_gpu_time_by_model():
    page = SITE.read_text()
    assert '${BASE ? "Model" : "Host"}' in page  # a task's share of its model's server, not a pc's time
    assert "GPU time of its tasks, by model" in page
    assert "<th>GPU-hours</th><th>kWh</th>" in page  # and its share of what the GPUs drew
    front = FRONT.read_text()
    assert "<th>GPU-hours</th><th>kWh</th>" in front and "${Number(row.kwh || 0).toFixed(2)}" in front


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
@pytest.mark.parametrize("path", [FRONT, SITE])
def test_a_page_refreshes_one_at_a_time_and_a_click_meanwhile_takes_over(tmp_path, path):
    page = path.read_text()
    block = page[page.index("let refreshing = null;") : page.index("async function redraw(")]
    script = tmp_path / "refresh.js"
    script.write_text(
        """
const log = [];
const answers = [];  // each redraw waits for its answer, as from a slow daemon
async function redraw(force) {
  log.push(`asks ${force}`);
  await new Promise((resolve) => answers.push(resolve));
  log.push(queued ? "draws nothing: a newer one waits" : `draws ${force}`);
}
"""
        + block
        + """
const settle = () => new Promise((resolve) => setTimeout(resolve, 0));
(async () => {
  refresh(false);
  refresh(false);  // the page's ticks while the first waits: no more requests
  refresh(false);
  const clicked = refresh(true);  // a click: runs once the first ends
  refresh(true);  // and a second click joins it
  await settle();
  answers.shift()();
  await settle();
  answers.shift()();
  await clicked;
  refresh(false);
  await settle();
  answers.shift()();
  await settle();
  process.stdout.write(JSON.stringify({log, waiting: answers.length}));
})();
"""
    )
    done = subprocess.run(["node", str(script)], capture_output=True, text=True, check=True, timeout=60)
    assert json.loads(done.stdout) == {
        "log": [
            "asks false",
            "draws nothing: a newer one waits",
            "asks true",
            "draws true",
            "asks false",
            "draws false",
        ],
        "waiting": 0,
    }
    redraw = page[page.index("async function redraw(") :]
    lines = [line.strip() for line in redraw[: redraw.index("\n}\n")].splitlines()]
    for at, line in enumerate(lines):  # the page's own redraw draws nothing once a newer refresh waits
        if "await " in line:
            assert lines[at + 1] == "if (queued) return;" or "await " in lines[at + 1], line
    assert lines[lines.index("} catch (error) {") + 1] == "if (queued) return;"  # nor its old error


def run_front(tmp_path: Path, code: str, prelude: str = ""):
    """Return what `code` gives as JSON, once it settles, run in node after `prelude` and the knowledge base's part of
    the front page's script.
    """
    page = FRONT.read_text()
    helpers = page[page.index("const esc = ") : page.index("const BACKENDS")]
    knowledge = page[page.index("const KB_KINDS = ") : page.index("function kbLoop() {")]
    script = tmp_path / "front.js"
    math = (FRONT.parent / "math.js").read_text()
    settled = f"Promise.resolve({code}).then((found) => process.stdout.write(JSON.stringify(found)));"
    script.write_text(f"{prelude}\n{math}\n{helpers}\n{knowledge}\n{settled}\n")
    done = subprocess.run(["node", str(script)], capture_output=True, text=True, check=True, timeout=60)
    return json.loads(done.stdout)


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_the_titles_of_the_knowledge_graph_show_where_they_fit_and_more_closer(tmp_path):
    code = """(() => {
      const drawn = [];
      const ctx = {setTransform() {}, strokeText() {}, measureText: (text) => ({width: text.length * 6}),
        fillText: (text) => drawn.push(text)};
      const place = (count, k, focus) => {
        drawn.length = 0;
        KB.size = {w: 600, h: 400, ratio: 1};
        KB.view = {x: -100, y: -150, k};
        KB.nodes = Array.from({length: count}, (_, i) => ({id: `d${i}`, kind: "arxiv", title: `Paper ${i}`,
          degree: count - i, x: (i % 9) * 4, y: Math.floor(i / 9) * 4}));
        KB.byId = Object.fromEntries(KB.nodes.map((node) => [node.id, node]));
        KB.order = KB.nodes.slice();
        const chosen = focus === undefined ? null : KB.nodes[focus];
        kbLabels(ctx, {card: "#fff", text: "#000", muted: "#888"}, chosen, new Set(), () => false);
        return drawn.slice();
      };
      const found = {small: place(9, 1).length, crowded: place(90, 1).length, closer: place(90, 6).length,
        focus: place(90, 1, 89).includes("Paper 89")};
      KB.labels = false;  // the titles turned off
      return {...found, off: place(9, 6), hovered: place(90, 6, 89)};
    })()"""
    found = run_front(tmp_path, code)
    assert found["small"] == 9  # a small graph shows every title
    assert 0 < found["crowded"] < 90 and found["crowded"] < found["closer"]  # zoomed in, more fit
    assert found["focus"]  # the node in focus always has its title
    assert found["off"] == [] and found["hovered"] == ["Paper 89"]  # titles off: the dots alone, but the one in focus
    page = FRONT.read_text()
    assert 'id="kb-labels" type="button" aria-pressed="${KB.labels}"' in page  # its button, by the zoom
    toggle = page[page.index('on("kb-labels", "click", (event) => {') :]
    assert "KB.labels = !KB.labels;" in toggle[: toggle.index("});")] and "kbRequestDraw();" in toggle


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_a_topics_page_drops_the_topics_marked_on_it_and_adds_others_as_this_browser_chose(tmp_path):
    code = """(() => {
      // Topics t0 to t16 on 18 to 2 of topic r's 18 documents, the most used first, and c on one of them.
      const tags = Array.from({length: 17}, (_, i) => `t${i}`);
      const docs = Array.from({length: 18}, (_, j) => ({id: `d${j}`, kind: "arxiv", title: `d${j}`,
        topics: ["r", ...tags.filter((_, i) => j < 18 - i), ...(j === 0 ? ["c"] : [])]}));
      const nodes = [...docs, ...[...tags, "c", "r"].map((tag) => ({id: `topic:${tag}`, kind: "topic", title: tag}))];
      KB.graph = {nodes, edges: []};
      KB.index = new Map(nodes.map((node, index) => [node.id, index]));
      const look = () => {
        const part = kbScopeGraph({kind: "topic", topic: "r"});
        return {slots: part.slots, marks: part.nodes.filter((node) => node.kind === "topic").map((node) => node.title)};
      };
      const first = look();
      kbMarkTopic("t3", false);  // its x in the legend
      const dropped = look();
      kbMarkTopic("c", true);  // + Add a topic, which one document has
      return {first, dropped, added: look(), kept: KB.marked};
    })()"""
    prelude = 'globalThis.location = {hash: "#/knowledge/topic:r"}; globalThis.refresh = () => {};'
    found = run_front(tmp_path, code, prelude)
    tags = [f"t{i}" for i in range(17)]
    assert found["first"] == {"slots": tags[:15], "marks": tags[:15]}  # fifteen marked, each colored, the most used
    assert found["dropped"]["slots"] == [*tags[:3], None, *tags[4:15]]  # its place empty: no other moves up into it
    assert found["dropped"]["marks"] == [*tags[:3], *tags[4:15]]  # nor into the marks: t15 stays out
    assert found["added"]["slots"] == [*tags[:3], "c", *tags[4:15]]  # c, which one has, in the empty place
    assert found["kept"] == {"dropped": ["t3"], "added": ["c"]}  # as this browser keeps it
    page = FRONT.read_text()
    assert 'data-kb-drop="${esc(topic)}" title="Drop it from the graph">&times;</button>' in page  # in the legend
    assert "else if (drop) kbMarkTopic(drop.dataset.kbDrop, false);" in page
    # each colored topic in the color of its place, whatever was dropped before it
    assert (
        "KB.part.slots.flatMap((topic, index) => (marked.has(topic) ? [[topic, KB_TOPIC_COLORS[index]]] : []))" in page
    )
    assert "localStorage.removeItem(KB_MARKED);" in page[page.index("function kbReset() {") :]  # Reset forgets it


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_each_view_of_the_knowledge_base_has_its_legend_the_map_of_topics_without_drops(tmp_path):
    code = """(() => {
      KB.topics = [{topic: "a", documents: 3}];
      KB.colors = new Map([["a", "#4e79a7"]]);
      KB.colored = ["a"];
      KB.part = {nodes: [], edges: []};  // the map of the topics: no places of colors
      const map = kbLegend({kind: "topics"});
      const all = kbLegend({kind: "all"});
      KB.part = {nodes: [], edges: [], tags: ["a"], slots: ["a", null]};
      const topic = kbLegend({kind: "topic", topic: "r"});
      KB.part.slots = Array.from({length: KB_TOPIC_COLORS.length}, (_, i) => `t${i}`);
      return {map, all, topic, full: kbLegend({kind: "topic", topic: "r"})};
    })()"""
    prelude = "globalThis.document = {}; globalThis.getComputedStyle = () => ({getPropertyValue: () => ''});"
    found = run_front(tmp_path, code, prelude)
    assert ">a</a>" in found["map"] and "data-kb-drop" not in found["map"] and "kb-mark-pick" not in found["map"]
    assert 'data-kb-uncolor="a"' in found["all"] and "kb-color-pick" in found["all"]  # every document: x and + Color
    assert 'data-kb-drop="a"' in found["topic"] and "kb-mark-pick" in found["topic"]  # a topic: x and + Add a topic
    assert "kb-mark-pick" not in found["full"]  # no color free: nothing to add
    page = FRONT.read_text()
    assert "const legend = kbLegend(scope);" in page  # what the page shows


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_the_knowledge_graph_shows_sources_and_the_list_says_who_added_each(tmp_path):
    code = (
        """(() => ({kinds: Object.keys(KB_KINDS), pulls: Object.keys(KB_PULL), columns: Object.keys(KB_COLUMNS)}))()"""
    )
    found = run_front(tmp_path, code)
    assert found["kinds"] == ["arxiv", "web", "pdf", "doi", "file", "topic"]  # sources: no notes, no reports
    assert found["pulls"] == ["similar", "links"]  # what is close in meaning, and what a summary names
    assert found["columns"] == ["title", "kind", "date", "added", "user"]  # the list says who added each


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_the_edit_of_a_document_sends_its_date_when_it_changed(tmp_path):
    page = FRONT.read_text()
    edit = page[page.index("async function kbEdit(") : page.index("// Copy the id of a document")]
    code = """(() => {
      const sent = [];
      kbApi = (path, params, body) => { sent.push(body); return new Promise(() => {}); };  // saved: never answers
      const form = (values) => ({querySelector: (selector) => selector === "#kb-edit-said" ? {} : {value: values[selector.slice(7, -2)]}});
      const doc = {title: "Slides", authors: [], year: "2026"};
      const shown = {title: "Slides", authors: "", date: "2026", reason: "Its meeting."};  // its year, without a date
      kbEdit("pdf-1", form(shown), doc);  // nothing changed
      kbEdit("pdf-1", form({...shown, date: "2026-11-19"}), doc);
      kbEdit("pdf-1", form({...shown, date: ""}), {...doc, date: "2026-11-19"});
      return sent;
    })()"""
    assert run_front(tmp_path, code, prelude=edit) == [
        {"reason": "Its meeting.", "date": "2026-11-19"},
        {"reason": "Its meeting.", "date": ""},
    ]


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_a_document_downloads_from_the_daemon_and_an_arxiv_paper_from_arxiv(tmp_path):
    page = FRONT.read_text()
    button = page[page.index("function kbDownload(") : page.index("async function kbOpen(")]
    code = """[
      kbDownload("pdf-1 x", {download: "Slides <1>.pdf", url: "https://indico.cern.ch/x.pdf"}),
      kbDownload("arxiv-2401.00001", {download: "", url: "https://arxiv.org/abs/2401.00001"}),
      kbDownload("doi-1", {download: "", url: "https://doi.org/10.1/x"}),
    ]"""
    saved, arxiv, none = run_front(tmp_path, code, prelude=f'const token = "t0";\n{button}')
    assert saved.startswith('<a class="kb-button" href="/api/knowledge/documents/pdf-1%20x/download?token=t0"')
    assert 'download="Slides &lt;1&gt;.pdf"' in saved
    assert 'href="https://arxiv.org/pdf/2401.00001" target="_blank" rel="noopener noreferrer"' in arxiv
    assert none == ""  # a record alone: its source link is there already


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_the_removal_of_a_document_sends_why_and_leaves_it(tmp_path):
    page = FRONT.read_text()
    remove = page[page.index("async function kbRemove(") : page.index("// Copy the id of a document")]
    code = """(async () => {
      const sent = [], went = [];
      kbApi = async (path, params, body) => { sent.push([path, body]); return "arxiv-1 went to .trash/arxiv-1-x"; };
      kbGo = (hash) => { went.push(hash); };
      Object.assign(KB, {scope: {trail: ["topic:jets", "near:arxiv-1"]}, selected: "arxiv-1", fetched: 1});
      await kbRemove("arxiv-1", {querySelector: (selector) => selector === "#kb-remove-said" ? {} : {value: " A duplicate. "}});
      return {sent, went, selected: KB.selected, fetched: KB.fetched};
    })()"""
    assert run_front(tmp_path, code, prelude=remove) == {
        "sent": [["/api/knowledge/documents/arxiv-1/remove", {"reason": "A duplicate."}]],
        "went": ["#/knowledge/topic:jets"],  # its neighbourhood goes with it
        "selected": None,
        "fetched": 0,  # the graph anew, without it
    }
    assert "const removable = doc.user === front.user || front.master;" in page  # the button: as the daemon checks


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_the_knowledge_page_goes_from_the_map_of_the_topics_to_a_topic_a_search_and_a_document(tmp_path):
    code = """(() => {
      // Documents a, b and c of topic jets, c and d of graphs, d alone of calo; a and b close in meaning, a cites c,
      // and d names c.
      KB.graph = {nodes: [
        {id: "a", kind: "arxiv", title: "A", topics: ["jets"], cited: 0}, {id: "b", kind: "arxiv", title: "B", topics: ["jets"], cited: 2},
        {id: "c", kind: "arxiv", title: "C", topics: ["jets", "graphs"], cited: 1}, {id: "d", kind: "arxiv", title: "D", topics: ["graphs", "calo"], cited: 0},
        {id: "topic:jets", kind: "topic", title: "jets", count: 3}, {id: "topic:graphs", kind: "topic", title: "graphs", count: 2},
        {id: "topic:calo", kind: "topic", title: "calo", count: 1}],
        edges: [[0, 1, "similar", 0.8], [0, 2, "cites", 1], [3, 2, "links", 1], [0, 4, "topic", 1], [1, 4, "topic", 1],
          [2, 4, "topic", 1], [2, 5, "topic", 1], [3, 5, "topic", 1], [3, 6, "topic", 1]]};
      KB.index = new Map(KB.graph.nodes.map((node, index) => [node.id, index]));
      KB.topics = [{topic: "jets", documents: 3}, {topic: "graphs", documents: 2}, {topic: "calo", documents: 1}];
      KB.colors = new Map([["jets", "#111"]]);
      const pages = ["", "all", "topic:jets", "topic:jets/search:cut%20flow", "near:a", "a", "topic:jets/doc:b"];
      const scopes = pages.map((page) => kbScopeOf(page.split("/")));
      const ids = (part) => part.nodes.map((node) => node.id);
      const topic = kbScopeGraph(scopes[2]);
      KB.scope = scopes[4];
      const near = kbScopeGraph(scopes[4]);
      KB.hits = {hits: [{id: "d"}, {id: "gone"}]};
      const search = kbScopeGraph(kbScopeOf(["search:d"]));
      const map = kbTopicMap();
      return {
        scopes: scopes.map((scope) => [scope.kind, scope.topic, scope.query, scope.id, scope.open, scope.trail]),
        hashes: scopes.map((scope) => kbHashOf(scope.trail, scope.open)),
        topic: ids(topic), lines: topic.edges.map(([a, b, kind]) => [topic.nodes[a].id, topic.nodes[b].id, kind]),
        near: ids(near), search: ids(search),
        map: map.nodes.map((node) => [node.title, node.count, node.tint || ""]), shares: map.edges,
        picks: ["", "ra", "j s"].map((text) => kbPickMatches(text).map((item) => item.topic)),
        crumbs: [kbCrumbs(scopes[0]), kbCrumbs(scopes[3]), kbCrumbs(scopes[4])], link: kbDocLink("c", "C <i>"),
      };
    })()"""
    found = run_front(tmp_path, code)
    assert found["scopes"] == [
        ["topics", "", "", "", "", []],  # the map of the topics
        ["all", "", "", "", "", ["all"]],
        ["topic", "jets", "", "", "", ["topic:jets"]],
        ["search", "jets", "cut flow", "", "", ["topic:jets", "search:cut flow"]],  # a search of a topic
        ["near", "", "", "a", "a", ["near:a"]],  # a document's neighbourhood shows the document
        ["near", "", "", "a", "a", ["near:a"]],  # as a link of before to it
        ["topic", "jets", "", "", "b", ["topic:jets"]],  # a document open beside the documents of a topic
    ]
    assert found["hashes"] == [
        "#/knowledge", "#/knowledge/all", "#/knowledge/topic:jets", "#/knowledge/topic:jets/search:cut%20flow",
        "#/knowledge/near:a/doc:a", "#/knowledge/near:a/doc:a", "#/knowledge/topic:jets/doc:b",
    ]  # fmt: skip
    assert found["topic"] == ["a", "b", "c"]  # graphs, on one of them alone, marks nothing
    assert found["lines"] == [["a", "b", "similar"], ["a", "c", "cites"]]  # between them alone: d is not shown
    assert found["near"] == ["a", "b", "c", "topic:jets"]  # it, close in meaning first, then what it cites; its topic
    assert found["search"] == ["d"]  # what the search found that the graph has
    assert found["map"] == [["jets", 3, ""], ["graphs", 2, "#111"]]  # calo has one document; graphs takes jets' color
    assert found["shares"] == [[0, 1, "shares", 1]]  # c is of both
    assert found["picks"] == [["jets", "graphs", "calo"], ["graphs"], ["jets"]]  # by every word, the most used first
    assert found["crumbs"] == [
        "<b>Topics</b>",
        '<a href="#/knowledge">Topics</a><span class="sep">&rsaquo;</span><a href="#/knowledge/topic:jets">jets</a>'
        '<span class="sep">&rsaquo;</span><b>“cut flow”</b>',
        '<a href="#/knowledge">Topics</a><span class="sep">&rsaquo;</span><b>A</b>',  # a document by its title
    ]
    assert found["link"] == '<a href="#/knowledge/near:a/near:c/doc:c" data-doc="c">C &lt;i&gt;</a>'


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_the_math_of_titles_abstracts_and_summaries_is_typeset_and_prices_stay_prices(tmp_path):
    katex = FRONT.parent / "katex" / "katex.min.js"
    code = r"""(() => {
      const parts = (text) => mathParts(text).map(([math, part]) => (math ? `[${part}]` : part)).join("");
      const typeset = (html) => (html.match(/class="katex"/g) || []).length;
      return {
        parts: ["Four tops, $t\\bar{t}t\\bar{t}$, at $\\sqrt{s}$ = 13 TeV", "CPU O($1-10)/day, GPU O($1000)/month",
          "$2000 each, then $500", "$5 and $10", "\\(x^2\\) and $$E = mc^2$$", "a \\$5 bill and `$HOME`",
          "from $a to $ b", "costs $ 5 and $x$"].map(parts),
        typeset: [typeset(mathHtml("Four tops, $t\\bar{t}t\\bar{t}$, at $\\sqrt{s}$")), typeset(mathHtml("$2000 each, then $500"))],
        broken: mathHtml("Its cost, $\\frac{a$, and <b>"),
        prices: mathHtml("a \\$5 bill"),
        summary: kbMarkdown("## Main points\n- The mass $m_a$ and the coupling $g_{a\\gamma}$, see [[arxiv-1]], **bold**"),
        plain: ["$t\\bar{t}H$ at $\\sqrt{s}$ = 13 TeV", "$e^+e^-$ and $W^+W^-$",
          "$\\gamma\\gamma\\to W^+W^-$, $\\alpha_{S}$, $B^0_s$", "$\\mathrm{TeV}^{-1}$", "$2000 each"].map(mathPlain),
      };
    })()"""
    found = run_front(tmp_path, code, f"globalThis.katex = require({str(katex)!r});")
    assert found["parts"] == [
        "Four tops, [t\\bar{t}t\\bar{t}], at [\\sqrt{s}] = 13 TeV",
        "CPU O($1-10)/day, GPU O($1000)/month",  # a $ before a digit closes nothing
        "$2000 each, then $500",  # nor one after a space
        "$5 and $10",
        "[x^2] and [E = mc^2]",
        "a \\$5 bill and `$HOME`",  # an escaped $, and code
        "from $a to $ b",  # a $ after a space closes nothing
        "costs $ 5 and [x]",  # nor does one before a space open
    ]
    assert found["typeset"] == [2, 0]
    assert found["broken"] == "Its cost, $\\frac{a$, and &lt;b&gt;"  # math KaTeX cannot read stays as written
    assert found["prices"] == "a $5 bill"
    summary = found["summary"]
    assert summary.count('class="katex"') == 2 and "<em>" not in summary  # m_a and g_{a gamma} are no emphasis
    assert 'data-doc="arxiv-1"' in summary and "<strong>bold</strong>" in summary
    gamma, alpha, macron = chr(0x3B3), chr(0x3B1), chr(0x304)
    assert found["plain"] == [
        f"tt{macron}H at √s = 13 TeV", "e⁺e⁻ and W⁺W⁻",
        f"{gamma}{gamma}→W⁺W⁻, {alpha}_S, B⁰{chr(0x209B)}", "TeV⁻¹", "$2000 each",
    ]  # fmt: skip


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_every_document_names_the_topics_you_color_alone_the_five_biggest_at_first(tmp_path):
    code = """(() => {
      const store = {};
      globalThis.localStorage = {getItem: (key) => store[key] ?? null, setItem: (key, value) => { store[key] = String(value); }};
      KB.topics = ["a", "b", "c", "d", "e", "f", "g"].map((topic, index) => ({topic, documents: 10 - index}));
      const first = kbColored();
      store[KB_COLORED] = JSON.stringify(["g", "gone", "b"]);
      const chosen = kbColored();
      store[KB_COLORED] = "{";
      const broken = kbColored();
      const many = Array.from({length: 15}, (_, i) => `t${i}`);
      const changes = [kbRecolored(["a", "b"], "c", true), kbRecolored(["a", "b", "c"], "b", false),
        kbRecolored(["a", null, "c"], "d", true), kbRecolored(["a", "b"], "a", true), kbRecolored(["a", null], "a", false),
        kbRecolored(many, "x", true)];
      KB.graph = {nodes: [{id: "d1", kind: "arxiv", title: "Paper one", topics: ["g"]}, {id: "topic:g", kind: "topic", title: "g", count: 4},
        {id: "topic:a", kind: "topic", title: "a", count: 10}], edges: [[0, 1, "topic", 1], [0, 2, "topic", 1]]};
      KB.colors = new Map([["g", "#111"]]);
      const every = kbEveryDocument();
      const drawn = [];
      const ctx = {setTransform() {}, strokeText() {}, measureText: (text) => ({width: text.length * 6}), fillText: (text) => drawn.push(text)};
      Object.assign(KB, {size: {w: 600, h: 400, ratio: 1}, view: {x: 0, y: 0, k: 1}, lit: null, selected: "", titles: false});
      KB.nodes = every.nodes.map((node, index) => ({...node, x: index * 80, y: 0, rank: 0}));
      KB.byId = Object.fromEntries(KB.nodes.map((node) => [node.id, node]));
      KB.order = KB.nodes.slice();
      kbLabels(ctx, {card: "#fff", text: "#000", muted: "#888"}, KB.nodes[0], new Set(), () => false);
      return {first, chosen, broken, changes, nodes: every.nodes.map((node) => node.id), edges: every.edges, drawn};
    })()"""
    found = run_front(tmp_path, code)
    assert found["first"] == ["a", "b", "c", "d", "e"]  # the five biggest, until this browser chooses
    assert found["chosen"] == ["g", None, "b"]  # as it chose, a topic that is gone leaving its color free
    assert found["broken"] == ["a", "b", "c", "d", "e"]  # a broken record of the choice is none
    assert found["changes"] == [
        ["a", "b", "c"],
        ["a", None, "c"],
        ["a", "d", "c"],
        ["a", "b"],
        [],
        [f"t{i}" for i in range(15)],
    ]  # each keeps its color: one taken out leaves its color free, the next takes it; fifteen at most
    assert found["nodes"] == ["d1", "topic:g"] and found["edges"] == [[0, 1, "topic", 1]]  # the colored topic alone
    assert found["drawn"] == ["g"]  # its name, and no title, even of the document in focus


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_the_map_of_the_topics_keeps_its_circles_apart_and_compact_and_groups_what_shares_documents(tmp_path):
    code = """(() => {
  // Four groups of six topics: two topics of a group share from 5 to 24 documents, two of different groups none.
  const nodes = [], topics = [];
  for (let t = 0; t < 24; t++) topics.push({topic: `t${t}`, documents: 0});
  let n = 0;
  for (let g = 0; g < 4; g++) for (let i = 0; i < 6; i++) for (let j = i + 1; j < 6; j++) {
    const a = g * 6 + i, b = g * 6 + j;
    for (let c = 0; c < 5 + ((i * 7 + j * 3 + g) % 20); c++) {
      nodes.push({id: `d${n++}`, kind: "arxiv", title: "x", topics: [`t${a}`, `t${b}`]});
      topics[a].documents++; topics[b].documents++;
    }
  }
  topics.sort((x, y) => y.documents - x.documents);
  Object.assign(KB, {graph: {nodes, edges: []}, topics, colors: new Map(), map: true, pull: KB_PULL_MAP});
  const part = kbTopicMap();
  KB.nodes = part.nodes.map((node, index) => ({...node, x: Math.cos(index * 2.4) * 60 * Math.sqrt(index + 1),
    y: Math.sin(index * 2.4) * 60 * Math.sqrt(index + 1), vx: 0, vy: 0, degree: 0}));
  Object.assign(KB, {docs: KB.nodes, members: new Map(), alpha: 1});
  KB.edges = part.edges.map(([a, b, kind, weight]) => ({a: KB.nodes[a], b: KB.nodes[b], kind, weight}));
  for (const edge of KB.edges) { edge.a.degree++; edge.b.degree++; }
  kbSimEdges();
  while (KB.alpha > KB_SIM.alphaMin) kbTick();
  const group = (node) => Math.floor(Number(node.title.slice(1)) / 6);
  let overlaps = 0;
  const same = [], other = [];
  for (let i = 0; i < KB.nodes.length; i++) for (let j = i + 1; j < KB.nodes.length; j++) {
    const a = KB.nodes[i], b = KB.nodes[j], d = Math.hypot(a.x - b.x, a.y - b.y);
    if (d < kbBaseRadius(a) + kbBaseRadius(b)) overlaps++;
    (group(a) === group(b) ? same : other).push(d);
  }
  const mean = (list) => list.reduce((s, x) => s + x, 0) / list.length;
  const xs = KB.nodes.map((node) => node.x), ys = KB.nodes.map((node) => node.y);
  const area = KB.nodes.reduce((s, node) => s + Math.PI * kbBaseRadius(node) ** 2, 0);
  const box = (Math.max(...xs) - Math.min(...xs)) * (Math.max(...ys) - Math.min(...ys));
  return {topics: KB.nodes.length, lines: KB.edges.length, overlaps, closer: mean(same) / mean(other), filled: area / box};
})()"""
    found = run_front(tmp_path, code)
    assert (found["topics"], found["lines"]) == (24, 29)  # each joined to the two it shares the most with, at least
    assert found["overlaps"] == 0  # no circle covers another
    assert found["closer"] < 0.7  # topics that share documents lie closer than those that share none
    assert found["filled"] > 0.4  # and none drifts away: the circles fill much of the box around them


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_a_big_knowledge_graph_lies_by_meaning_settles_quickly_and_its_hubs_hold_still(tmp_path):
    code = """(() => {
      // A paper close in meaning to a thousand others, two thousand papers in thirty topics, each close to the next,
      // and citations, which are drawn and do not pull.
      const nodes = [{id: "review", kind: "arxiv"}];
      for (let i = 0; i < 2000; i++) nodes.push({id: `p${i}`, kind: "arxiv"});
      for (let t = 0; t < 30; t++) nodes.push({id: `topic:t${t}`, kind: "topic"});
      KB.view = {x: 0, y: 0, k: 1};
      KB.nodes = nodes.map((node, index) => ({...node, x: Math.cos(index * 2.4) * 30 * Math.sqrt(index + 1),
        y: Math.sin(index * 2.4) * 30 * Math.sqrt(index + 1), vx: 0, vy: 0}));
      const at = Object.fromEntries(KB.nodes.map((node) => [node.id, node]));
      KB.edges = [];
      for (let i = 0; i < 1000; i++) KB.edges.push({a: at.review, b: at[`p${i}`], kind: "similar", weight: 0.7});
      for (let i = 0; i < 2000; i++) KB.edges.push({a: at[`p${i}`], b: at[`topic:t${i % 30}`], kind: "topic", weight: 1});
      for (let i = 1; i < 2000; i++) KB.edges.push({a: at[`p${i - 1}`], b: at[`p${i}`], kind: "similar", weight: 0.7});
      for (let i = 0; i < 500; i++) KB.edges.push({a: at[`p${i}`], b: at[`p${1999 - i}`], kind: "cites", weight: 1});
      KB.docs = KB.nodes.filter((node) => node.kind !== "topic");
      KB.members = new Map(KB.nodes.filter((node) => node.kind === "topic").map((node) => [node, []]));
      for (const edge of KB.edges) if (edge.kind === "topic") KB.members.get(edge.b).push(edge.a);
      KB.shown = {similar: false, links: false, cites: false, topic: false, closest: false};
      kbSimEdges();
      const hidden = KB.pulling.length;
      KB.shown = {similar: true, links: true, cites: true, topic: true, closest: true};
      kbSimEdges();
      KB.alpha = 1;
      let ticks = 0, path = 0;
      const start = Date.now();
      while (KB.alpha > KB_SIM.alphaMin) {
        const [x, y] = [at.review.x, at.review.y];
        kbTick();
        ticks++;
        if (ticks > 50) path += Math.hypot(at.review.x - x, at.review.y - y);  // how much the hub moves once under way
      }
      const ms = (Date.now() - start) / ticks;
      const finite = KB.nodes.every((node) => Number.isFinite(node.x) && Number.isFinite(node.y));
      const near = KB.nodes.slice(1, 1001);
      const cx = near.reduce((s, n) => s + n.x, 0) / 1000, cy = near.reduce((s, n) => s + n.y, 0) / 1000;
      const spread = Math.sqrt(near.reduce((s, n) => s + (n.x - cx) ** 2 + (n.y - cy) ** 2, 0) / 1000);
      const topic = at["topic:t0"], members = KB.members.get(topic);
      const tx = members.reduce((s, n) => s + n.x, 0) / members.length, ty = members.reduce((s, n) => s + n.y, 0) / members.length;
      // Barnes-Hut against the exact pushes, on fifty nodes.
      const root = kbQuad(KB.docs);
      let error = 0, total = 0;
      for (const node of KB.docs.slice(0, 50)) {
        let ex = 0, ey = 0;
        for (const other of KB.docs) {
          if (other === node) continue;
          const dx = other.x - node.x, dy = other.y - node.y;
          let d2 = dx * dx + dy * dy;
          if (d2 < KB_SIM.near2) d2 = Math.sqrt(KB_SIM.near2 * d2);
          ex -= dx / d2; ey -= dy / d2;
        }
        node.vx = 0; node.vy = 0;
        kbCharge(root, node, -1);
        error += Math.hypot(node.vx - ex, node.vy - ey); total += Math.hypot(ex, ey);
      }
      return {ticks, ms, finite, count: root.n, pulling: KB.pulling.length, hidden, topic: Math.hypot(topic.x - tx, topic.y - ty),
        hub: Math.hypot(at.review.x - cx, at.review.y - cy) / spread, spread, path: path / spread, error: error / total,
        small: kbRadius({kind: "arxiv", cited: 0}) * 0.1 < kbRadius({kind: "arxiv", cited: 400}) * 0.1,
        far: (() => { KB.view = {x: 0, y: 0, k: 0.05}; const r = kbRadius({kind: "arxiv", cited: 0}) * 0.05; KB.view.k = 1; return r; })(),
        whole: (() => {
          const was = KB.fade;
          KB.fade = true;  // the graph of every document
          const sizes = [0.05, 0.15, 0.3].map((k) => { KB.view = {x: 0, y: 0, k}; return kbRadius({kind: "arxiv", cited: 0}) * k; });
          KB.view = {x: 0, y: 0, k: 1};
          const widest = 2 * kbRadius({kind: "arxiv", cited: 1e6});
          KB.fade = was;
          return {sizes, widest, gap: KB_GAP};
        })()};
    })()"""
    found = run_front(tmp_path, code)
    assert found["ticks"] <= 300 and found["finite"] and found["count"] == 2001  # every document in the quadtree
    assert (
        found["pulling"] == found["hidden"] == 2999
    )  # what is close in meaning pulls, whatever is shown; not the rest
    assert found["topic"] < 1e-6  # a topic at the middle of its documents
    assert found["error"] < 0.05  # Barnes-Hut pushes within a twentieth of the exact ones
    assert found["hub"] < 0.1  # the hub sits among the papers close to it
    assert found["path"] < 0.2  # and holds them rather than chases them: it moves little once under way
    assert 100 < found["spread"] < 5000  # spread out, neither in a heap nor blown apart
    assert found["ms"] < 100  # a step is quick, so that thousands of documents settle in a second or two
    assert found["small"]  # the more cited, the bigger
    assert found["far"] >= 2.5  # and zoomed far out, a dot of a few pixels still
    far, near, close = found["whole"]["sizes"]  # of every document, smaller while they lie closer than that
    assert far == pytest.approx(1.2) and near == pytest.approx(0.15 * layout.GAP / 2) and close == pytest.approx(2.5)
    assert found["whole"]["widest"] < found["whole"]["gap"] == layout.GAP  # the widest dot covers no other


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_hidden_connections_show_around_the_focus_and_the_layout_is_kept_for_the_next_look(tmp_path):
    code = """(() => {
      const store = {};
      globalThis.localStorage = {getItem: (key) => store[key] ?? null, setItem: (key, value) => { store[key] = String(value); }};
      KB.shown = {cites: false, links: true, similar: true, topic: true, closest: false};
      const [a, b, c] = [{id: "a"}, {id: "b"}, {id: "c"}];
      const cites = {a, b, kind: "cites"}, similar = {a: b, b: c, kind: "similar"};
      const shows = [kbShows(cites, null), kbShows(cites, a), kbShows(cites, c), kbShows(similar, null)];
      KB.nodes = [{id: "a", x: 10.4, y: -3.6}, {id: "b", x: 100, y: 0}];
      kbKeepPlaces();
      const kept = kbPlaces();
      KB.nodes = [{id: "a", x: 0, y: 0, placed: true}, {id: "b", x: 100, y: 0, placed: true}, {id: "n", x: 900, y: 900}];
      KB.edges = [{a: KB.nodes[2], b: KB.nodes[0], kind: "cites"}, {a: KB.nodes[1], b: KB.nodes[2], kind: "topic"}];
      kbPlaceNew();
      store[KB_PLACES] = "{";
      return {shows, kept, fresh: [KB.nodes[2].x, KB.nodes[2].y], broken: kbPlaces()};
    })()"""
    found = run_front(tmp_path, code)
    assert found["shows"] == [False, True, False, True]  # a hidden kind shows around the node in focus alone
    assert found["kept"] == {"a": [10, -4], "b": [100, 0]}  # where each settled, for the next look
    assert abs(found["fresh"][0] - 50) <= 10 and abs(found["fresh"][1]) <= 10  # a new one between those it connects to
    assert found["broken"] == {}  # a broken record of places is no places


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_a_part_moves_from_the_whole_map_to_a_map_of_its_own(tmp_path):
    code = """(() => {
      KB.graph = {version: 7};
      const part = {nodes: [{id: "b", kind: "arxiv", place: [0, 0]}, {id: "a", kind: "arxiv", place: [9, 9]},
        {id: "n", kind: "arxiv"}, {id: "topic:x", kind: "topic"}]};
      const key = kbOwnKey(part);
      const [a, b, n, held] = [{id: "a", x: 0, y: 0}, {id: "b", x: 100, y: 0}, {id: "n", x: 900, y: 900}, {id: "h", x: 5, y: 5, fixed: true}];
      const topic = {id: "topic:x", kind: "topic", x: 0, y: 0};
      KB.docs = [a, b, n, held];
      KB.edges = [{a: n, b: a, kind: "similar"}, {a: n, b, kind: "similar"}];
      KB.members = new Map([[topic, [a, b]]]);
      KB.morph = {begin: 0, places: {a: [40, 0], b: [60, 40], h: [99, 99]},
        moves: [{node: a, x0: 0, y0: 0, x1: 40, y1: 0}, {node: b, x0: 100, y0: 0, x1: 60, y1: 40},
                {node: held, x0: 5, y0: 5, x1: 99, y1: 99}]};
      kbMorphStep(KB_MORPH / 4);
      const quarter = [a.x, a.y, b.x, b.y];
      const halfway = kbMorphStep(KB_MORPH / 2), middle = [a.x, a.y, b.x, b.y];
      const goes = kbMorphStep(KB_MORPH);
      return {key, quarter, halfway, middle, goes, a: [a.x, a.y], b: [b.x, b.y], held: [held.x, held.y], n: [n.x, n.y],
        topic: [topic.x, topic.y], morph: KB.morph, none: kbOwnKey({nodes: [{id: "a", kind: "arxiv", place: [0, 0]}]})};
    })()"""
    found = run_front(tmp_path, code)
    assert found["key"] == "7\na\nb"  # the documents with a place on the whole map, by the version of the graph
    assert found["none"] == ""  # one alone is no part to lay out
    assert found["quarter"] == [5, 0, 95, 5]  # eased: slow at first, an eighth of the way at a quarter of the time
    assert found["halfway"] and found["middle"] == [20, 0, 80, 20]  # halfway at half the time
    assert not found["goes"] and found["morph"] is None  # done
    assert found["a"] == [40, 0] and found["b"] == [60, 40] and found["held"] == [5, 5]  # but the one you hold
    assert abs(found["n"][0] - 50) <= 10 and abs(found["n"][1] - 20) <= 10  # without a place: amid those it joins
    assert found["topic"] == [50, 20]  # a topic at the middle of its documents
    page = FRONT.read_text()
    mount = page[page.index("function kbMount(") : page.index("\n}\n", page.index("function kbMount("))]
    assert "if (KB.served && !whole && !own) kbOwnPlaces(part);" in page and "KB.own.get(kbOwnKey(part))" in mount
    assert 'kbApi("/api/knowledge/places", {}, {docs})' in page  # the documents in the body: too many for an address


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_the_map_names_the_biggest_topics_and_the_documents_cited_most_and_colors_by_topic(tmp_path):
    code = """(() => {
      const drawn = [];
      const ctx = {setTransform() {}, strokeText() {}, measureText: (text) => ({width: text.length * 2}),
        fillText: (text) => drawn.push(text)};
      KB.size = {w: 3000, h: 3000, ratio: 1};
      KB.nodes = Array.from({length: 90}, (_, i) => ({id: `d${i}`, kind: "arxiv", title: `P${i}`, rank: i,
        x: (i % 9) * 400 - 1800, y: Math.floor(i / 9) * 400 - 1800}));
      KB.byId = Object.fromEntries(KB.nodes.map((node) => [node.id, node]));
      KB.order = KB.nodes.slice();
      KB.lit = null; KB.selected = "";
      const titles = (k) => { drawn.length = 0; KB.view = {x: 0, y: 0, k}; kbLabels(ctx, {card: "#fff", text: "#000", muted: "#888"}, null, new Set(), () => false); return drawn.slice(); };
      const far = titles(0.2), near = titles(1);
      KB.colors = new Map([["graphs", "#4e79a7"], ["gans", "#f28e2b"]]);
      return {far: far.length, top: far.includes("P0"), near: near.length,
        colors: [kbNodeColor({kind: "arxiv", topics: ["tests", "gans", "graphs"]}), kbNodeColor({kind: "arxiv", topics: ["tests"]}),
          kbNodeColor({kind: "topic", title: "graphs"})]};
    })()"""
    found = run_front(tmp_path, code)
    assert found["far"] <= 12 and found["top"]  # zoomed out, the documents cited most alone
    assert found["near"] > found["far"]  # closer, more
    assert found["colors"] == ["#f28e2b", None, "#4e79a7"]  # the first of its topics with a color; grey without


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_the_home_page_cuts_a_range_into_steps_on_the_clock(tmp_path):
    front = FRONT.read_text()

    def part(start: str, end: str = "\n}\n") -> str:
        at = front.index(start)
        return front[at : front.index(end, at) + len(end)]

    code = "".join(
        [part("const DAY = ", "\n"), part("const STEP_NAMES = ", "\n"), part("const COLUMNS = ", "\n"),
         part("const MOST_STEPS = ", "\n"), part("function stepsFor("), part("function stepOf("), part("function boundsOf(")]
    )  # fmt: skip
    steps = """
const utc = (...parts) => Date.UTC(...parts) / 1000;
Date.now = () => utc(2026, 10, 11, 13, 47) * 1000;  // 14:47 in Ljubljana
const at = (range) => { const found = boundsOf({end: null, step: null, ...range}); return [found.from, found.to, found.step]; };
process.stdout.write(JSON.stringify({
  days: at({span: 30 * DAY}), hours: at({span: DAY}), minutes: at({span: 3600}), week: at({span: 7 * DAY}),
  picked: at({span: DAY, step: 900}), refused: at({span: DAY, step: 60}), steps: stepsFor(30 * DAY).map(([step]) => step),
  autumn: at({span: 2 * DAY, end: utc(2026, 9, 26, 12), step: 6 * 3600}),
}));
"""
    script = tmp_path / "ranges.js"
    script.write_text(code + steps)
    env = {**os.environ, "TZ": "Europe/Ljubljana"}
    done = subprocess.run(["node", str(script)], capture_output=True, text=True, check=True, timeout=60, env=env)
    found = json.loads(done.stdout)
    zone = ZoneInfo("Europe/Ljubljana")

    def local(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> float:
        return dt.datetime(year, month, day, hour, minute, tzinfo=zone).timestamp()

    assert found["days"] == [local(2026, 10, 13), local(2026, 11, 12), 86400]  # 30 local days, today last, over the
    # change of the clocks on October 25
    assert found["hours"] == [local(2026, 11, 10, 15), local(2026, 11, 11, 15), 3600]  # by the hour, this one last
    assert found["minutes"] == [local(2026, 11, 11, 13, 47), local(2026, 11, 11, 14, 47), 60]
    assert found["week"] == [local(2026, 11, 4, 15), local(2026, 11, 11, 15), 3 * 3600]  # at most 60 steps
    assert found["picked"] == [local(2026, 11, 10, 15), local(2026, 11, 11, 15), 900]  # the step its viewer picked
    assert found["refused"][2] == 3600  # one of 1,440 steps is more than the daemon draws: its own step then
    assert found["steps"] == [3 * 3600, 6 * 3600, 86400]
    assert found["autumn"] == [local(2026, 10, 26, 18) - 48 * 3600, local(2026, 10, 26, 18), 6 * 3600]  # on the clock


def test_the_dots_of_home_and_the_rows_of_a_subforums_side_panel_have_classes_of_their_own():
    css = SITE.with_name("site.css").read_text()
    assert css.count(".agent {") == 1 and ".crew-dot {" in css  # a row of agents is not squeezed into a dot
    assert 'class="crew-dot tier-' in FRONT.read_text() and 'class="agent"' not in FRONT.read_text()


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_a_long_list_comes_a_page_at_a_time_of_the_size_its_viewer_picks(tmp_path):
    fake = """const handlers = {};
const stored = {};
const localStorage = {getItem: (key) => stored[key] ?? null, setItem: (key, value) => { stored[key] = String(value); }};
const document = {addEventListener: (kind, handler) => { handlers[kind] = handler; }};
const window = {scrollTo() {}};
"""
    steps = """
const items = Array.from({length: 57}, (_, index) => index + 1);
let draws = 0;
Pager.onChange(() => { draws += 1; });
const seen = [];
const look = () => {
  const {shown, controls} = Pager.slice("forums", items);
  seen.push([shown[0], shown[shown.length - 1], shown.length, (controls.match(/(\\d+)&ndash;(\\d+) of (\\d+)/) || []).slice(1).join(" ")]);
  return controls;
};
const pager = () => ({dataset: {pager: "forums"}});
const press = (turn) => handlers.click({target: {closest: () => ({disabled: false, dataset: {turn: String(turn)}, closest: pager})}});
const pick = (value) => handlers.change({target: {closest: () => ({value: String(value), closest: pager})}});
seen.push(look().includes('data-turn="-1" disabled'));
press(1); look();
for (let i = 0; i < 5; i++) press(1);
look();  // past the last page: the last
pick(25); look();  // 25 at once: the page that has the first one shown before
press(-1); press(-1); press(-1); look();
seen.push(Pager.slice("short", [1, 2, 3]).controls, draws, stored["f9-ai-page-size"]);
process.stdout.write(JSON.stringify(seen));
"""
    script = tmp_path / "pages.js"
    script.write_text(fake + SITE.with_name("pages.js").read_text() + steps)
    done = subprocess.run(["node", str(script)], capture_output=True, text=True, check=True, timeout=60)
    assert json.loads(done.stdout) == [
        [1, 10, 10, "1 10 57"], True, [11, 20, 10, "11 20 57"], [51, 57, 7, "51 57 57"], [51, 57, 7, "51 57 57"],
        [1, 25, 25, "1 25 57"], "", 10, "25",
    ]  # fmt: skip  # ten at first; a short list has no pages
    assert '"pages.js"' in SITE.with_name("__init__.py").read_text()  # on every page
    assert 'Pager.slice("forums"' in FRONT.read_text() and "Pager.slice(`board:" in SORTS.read_text()  # the board's
    for page in (FRONT.read_text(), SITE.read_text()):
        assert "Pager.onChange(() => refresh(true));" in page


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_a_subforums_side_panel_lists_its_first_agents_and_areas_and_the_rest_on_a_click(tmp_path):
    site = SITE.read_text()
    start = site.index("function sideList(")
    code = (
        'const openKept = new Set(["side-areas"]);\n'
        + site[site.index("const SIDE_ROWS = ") : site.index("\n", site.index("const SIDE_ROWS = ")) + 1]
        + site[start : site.index("\n}\n", start) + 3]
    )
    steps = """
const rows = Array.from({length: 11}, (_, index) => `<div class="agent">a${index}</div>`);
process.stdout.write(JSON.stringify({few: sideList("side-agents", rows.slice(0, 8)), many: sideList("side-agents", rows),
  open: sideList("side-areas", rows)}));
"""
    script = tmp_path / "side.js"
    script.write_text(code + steps)
    done = subprocess.run(["node", str(script)], capture_output=True, text=True, check=True, timeout=60)
    found = json.loads(done.stdout)
    assert "<details" not in found["few"] and found["few"].count('class="agent"') == 8
    head, rest = found["many"].split("<details", 1)
    assert head.count('class="agent"') == 8 and "3 more" in rest and rest.count('class="agent"') == 3
    assert 'data-keep="side-agents" >' in found["many"] and 'data-keep="side-areas" open>' in found["open"]  # as left


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_the_charts_of_home_have_round_ticks_whole_ones_for_a_count(tmp_path):
    front = FRONT.read_text()
    start = front.index("function ticks(")
    script = tmp_path / "ticks.js"
    script.write_text(
        front[start : front.index("\n}\n", start) + 3]
        + "process.stdout.write(JSON.stringify([ticks(3, true), ticks(0.3), ticks(1, true), ticks(17, true), ticks(0)]));"
    )
    done = subprocess.run(["node", str(script)], capture_output=True, text=True, check=True, timeout=60)
    assert json.loads(done.stdout) == [[0, 1, 2, 3], [0, 0.1, 0.2, 0.3], [0, 1], [0, 5, 10, 15, 20], [0, 1]]
    assert "Show as a table" not in front and "sparkline" not in front  # every measure a chart of its own


def test_home_draws_each_measure_on_a_card_of_its_own_and_the_work_outside_the_boards_last():
    page = FRONT.read_text()
    assert "return homeNow(now, hosts) + homeModels(now) + homeGpus(hosts) + homeHistory(history);" in page  # no lists
    for gone in ("function homeResults(", "function homeLatestFailures(", "function latestOutside(", "Latest subagents",
                 "Latest MCP sessions", "The latest failures", "Who worked outside the boards", "Apps that asked the models",
                 "ramp-ink"):  # fmt: skip
        assert gone not in page
    assert "--viz-ink" not in (FRONT.parent / "site.css").read_text()  # no black ink for the activity
    section = page[page.index("function chartSection(") : page.index("\n}\n", page.index("function chartSection("))]
    assert '<section class="card chart-card">' in section  # each measure on a card of its own
    history = page[page.index("function homeHistory(") : page.index("function chartSection(")]
    assert '<div class="card home part-head" id="history">' in history and "${homeOutsideHistory(history)}" in history
    breakdown = page[page.index("function breakdownSection(") : page.index("// Totals split into their parts")]
    assert "laneChart(rows, history, sources," in breakdown and "heatChart(" not in breakdown  # lanes, not heat
    outside = page[page.index("function homeOutsideHistory(") : page.index("function ticks(")]
    for part in (
        "Tokens outside the boards, by where they ran",
        "Subagents started",
        "Tool calls outside the boards, by who called them",
    ):
        assert part in outside
    assert '<div class="card home part-head"><div class="label">Outside the boards</div>' in outside
    assert "${homeOutsideHistory(history)}${homeMcp(history)}" in history  # how people use MCP, last


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_a_breakdown_draws_a_lane_each_in_the_colors_of_where_the_work_came_from(tmp_path):
    page = FRONT.read_text()
    charts = page[page.index("const esc = ") : page.index("\n}\n", page.index("function heatTip(")) + 3]
    script = tmp_path / "lanes.js"
    script.write_text(
        charts
        + """
      const history = {start: 0, end: 300, step: 100, buckets: [0, 1, 2].map((i) => ({start: i * 100, end: i * 100 + 100}))};
      const rows = [{name: "jang", cells: [[1000, 10, 0], null, [0, 0, 5]]}, {name: "miham", cells: [null, [0, 0, 1], null]}];
      const svg = laneChart(rows, history, SOURCE_SERIES, "Who used the swarm", "tokens", "b-users");
      const columns = [...svg.matchAll(/<g class="lane-step" data-bucket="(\\d+)" data-heat="b-users (\\d+) \\d+">(.*?)<\\/g>/g)].map((m) => ({
        row: Number(m[2]), step: Number(m[1]), parts: [...m[3].matchAll(/class="(src-[a-z]+)"/g)].map((c) => c[1]),
        top: Math.min(...[...m[3].matchAll(/Q[\\d.]+,([\\d.]+)/g)].map((q) => Number(q[1]))),
        floor: Number(/<rect class="hit" x="[\\d.]+" y="([\\d.]+)"/.exec(m[3])[1]) + LANE.height}));
      process.stdout.write(JSON.stringify({columns, lane: LANE, tip: heatTip("b-users 0 0")[1], miham: heatTip("b-users 1 1")[1],
        none: laneChart([{name: "x", cells: [null, null, null]}], history, SOURCE_SERIES, "x", "tokens", "b-x")}));
    """
    )
    found = json.loads(
        subprocess.run(["node", str(script)], capture_output=True, text=True, check=True, timeout=60).stdout
    )
    columns = {(column["row"], column["step"]): column for column in found["columns"]}
    assert set(columns) == {(0, 0), (0, 2), (1, 1)}  # a column for each step that did something, in its row's lane
    assert columns[0, 0]["parts"] == ["src-board", "src-subagent"]  # split by where it came from, from the floor up
    assert columns[0, 2]["parts"] == columns[1, 1]["parts"] == ["src-session"]
    height = found["lane"]["height"]
    assert columns[0, 0]["top"] == pytest.approx(columns[0, 0]["floor"] - height, abs=0.01)  # the most, the lane full
    tall = math.log1p(1) / math.log1p(1010) * height  # 1 token of 1,010 at most: on a scale of logarithms
    assert columns[1, 1]["top"] == pytest.approx(columns[1, 1]["floor"] - tall, abs=0.01)
    assert columns[1, 1]["floor"] - columns[0, 0]["floor"] == found["lane"]["pitch"]  # the next lane, below
    assert found["tip"] == [["", "tokens", "1,010"], ["src-board", "by agents of subforums", "1,000"],
                            ["src-subagent", "by subagents", "10"]]  # fmt: skip
    assert found["miham"] == [["", "tokens", "1"], ["src-session", "by chats, VS Code, Claude Code and runs", "1"]]
    assert found["none"] is None  # no lanes when no row did anything


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_how_people_use_mcp_shows_each_user_with_their_tools_and_each_tool_with_its_users(tmp_path):
    page = FRONT.read_text()
    charts = page[page.index("const esc = ") : page.index("// Nice round ticks from 0")]
    script = tmp_path / "mcp.js"
    script.write_text(
        charts
        + """
      const history = {start: 0, end: 300, step: 100, buckets: [0, 1, 2].map((i) => ({start: i * 100, end: i * 100 + 100})),
        breakdowns: {mcp_users: [{name: "andrazt", total: 45, all_time: 60, board: 0, subagent: 0, session: 0, mcp: 45,
          cells: [[0, 0, 0, 40], null, [0, 0, 0, 5]], top: [["indico_search", 27], ["indico_read", 18]]}],
          mcp_tools: [{name: "indico_search", total: 27, all_time: 30, board: 0, subagent: 0, session: 0, mcp: 27,
          cells: [[0, 0, 0, 27], null, null], top: [["andrazt", 27]]}]}};
      process.stdout.write(JSON.stringify({part: homeMcp(history), lane: heatTip("b-mcp_users 0 0")[1],
        none: homeMcp({...history, breakdowns: {}})}));
    """
    )
    found = json.loads(
        subprocess.run(["node", str(script)], capture_output=True, text=True, check=True, timeout=60).stdout
    )
    part = found["part"]
    assert '<div class="label">MCP</div><h2 class="home-title">How people use MCP</h2>' in part
    users, tools = part.split('<h3 class="home-sub">')[1:3]
    assert users.startswith("Who called F9 AI&#39;s tools by MCP") and tools.startswith("Which tools they called")
    assert 'class="src-mcp"' in users and "src-board" not in users  # only the MCP clients' color, in its legend too
    assert "by MCP clients, such as Claude Code" in users and "45 · all time 60" in users
    assert "called indico_search" in users and "by andrazt" in tools  # on hover: a user's tools, a tool's users
    assert found["lane"] == [["", "calls", "40"], ["src-mcp", "by MCP clients, such as Claude Code", "40"]]
    assert found["none"].count("None in this range.") == 2


def test_each_subforum_has_a_tab_of_its_final_report():
    page = SITE.read_text()
    assert '<a href="#/report">Final report</a>' in page and "report: viewReport" in page
    view = page[page.index("async function viewReport(") : page.index("// The crew: its owner picks it here")]
    assert 'api("/api/report")' in view and "markdown(found.text)" in view and "found.path" in view


def test_how_full_each_model_was_draws_every_model_or_those_its_viewer_picks_to_compare():
    page = FRONT.read_text()
    chart = page[page.index("function modelsChart(") : page.index("// A heat map of time")]
    assert 'button("", "All models", !picked.length)' in chart and "data-load-model=" in chart  # a button of each model
    assert (
        "heatChart(" in chart and "picked.map((row) =>" in chart
    )  # every model as a heat map, or each picked on its own
    assert 'overlay: {name: "all it had"' in chart  # against all it had
    assert (
        "pickedModels.includes(model) ? pickedModels.filter(" in page
    )  # a click picks a model, or leaves it out again
    assert (
        "sessionStorage.setItem(MODELS_KEY, JSON.stringify(pickedModels))" in page and "modelsChart(history)," in page
    )


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to read the page's script")
def test_the_scripts_of_every_page_are_javascript_that_parses(tmp_path):
    from f9_ai.web import page

    for name in ("front.html", "site.html"):
        scripts = re.findall(r"<script(?: [^>]*)?>(.*?)</script>", page(name, refresh="5", base=""), re.S)
        path = tmp_path / f"{name}.js"
        path.write_text(
            "\n;\n".join(script for script in scripts if script.strip())
        )  # as the browser runs them, in one scope
        done = subprocess.run(["node", "--check", str(path)], capture_output=True, text=True, timeout=60)
        assert done.returncode == 0, f"{name}: {done.stderr}"


def test_a_result_shows_its_evidence():
    page = SITE.read_text()
    evidence = page[page.index("function evidenceOf(") : page.index("async function viewThread(")]
    for part in ("Test, before and after", "Not verified", "Files changed", "Commands it ran", "kept(`evidence:"):
        assert part in evidence
    assert "${evidenceOf(post)}" in page  # under every post that has it
    front = FRONT.read_text()
    assert "#/library" not in front and "libraryRoles" not in front  # no library of roles: the Admin writes tasks


def test_the_final_report_shows_the_report_alone_and_the_masters_have_the_agent_budget():
    page = SITE.read_text()
    view = page[page.index("async function viewReport(") : page.index("// The crew: its owner picks it here")]
    assert 'api("/api/report")' in view and "merge" not in view  # what its owner merged is not asked
    front = FRONT.read_text()
    assert '"pledge", "new", "knowledge", "budget", "recurring"];  // views with a form' in front
    header = (SITE.parent / "header.html").read_text()
    for text in (front, header, page):
        assert "optimiz" not in text.lower()  # no prompt optimization: a freehand swarm has no presets to tune
    assert "audit" not in front.lower()  # the board is the source of truth: no audits
    assert 'href="#/budget" role="menuitem" id="budget-link" hidden>Agent budget</a>' in header  # and the budget
    assert 'getElementById("budget-link").hidden = !front.master' in front
    assert 'getElementById("budget-link").hidden = !answer.master' in page
    budget = front[front.index("async function viewBudget(") : front.index("// The crew of a subforum, for a master")]
    assert 'api("/api/master/budget", {budget, reason})' in budget and 'max="${data.max_budget}"' in budget
    assert 'data-local placeholder="all slots"' in budget and 'local ? input.value !== ""' in budget  # empty: all slots
    master = front[front.index("async function viewMaster(") : front.index("// The allocations' form of the Master")]
    assert '<details id="masters-log"${logOpen ? " open" : ""}>' in master  # folded, and open as it was on a redraw
    assert 'details.addEventListener("toggle", () => { logOpen = details.open; });' in master
    assert 'if (parts[0] === "budget") return viewBudget();' in front


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_the_compute_page_reserves_a_pc_from_a_day_and_hour_until_another_and_its_user_or_a_master_ends_it(tmp_path):
    page = FRONT.read_text()
    helpers = page[page.index("function dateText(") : page.index("// When a step of `step` seconds starts")]
    card = page[
        page.index("const RESERVE_AHEAD_DAYS") : page.index(
            "document.addEventListener", page.index("function reserveCard(")
        )
    ]
    script = tmp_path / "reserve.js"
    script.write_text(
        page[page.index("const esc = ") : page.index("\n", page.index("const esc = "))]
        + "\nlet mounts = [];\nlet editing = false;\nlet front = {user: 'bob', master: false};\n"
        + helpers
        + card
        + """
      const now = Date.now() / 1000;
      const night = new Date(); night.setHours(23, 0, 0, 0);
      const since = night.getTime() / 1000 + 86400, until = since + 9 * 3600;  // tomorrow 23:00 to the day after 08:00
      const hosts = [{name: "pc12", reserved: [{id: "r1", user: "bob", since: now - 60, until: now + 1800},
                                               {id: "r2", user: "carol", since: now - 60, until: now + 1860}],
                      upcoming: [{id: "r3", user: "carol", since, until}]},
                     {name: "pc13", reserved: [], upcoming: [{id: "r4", user: "bob", since: since - 3600, until: since}]}];
      const mine = reserveCard(hosts);
      front = {user: "dave", master: true};
      process.stdout.write(JSON.stringify({mine, master: reserveCard(hosts), none: reserveCard([{name: "pc13", reserved: [], upcoming: []}]),
        now: spanText({since: now + 60, until: now + 1800}, true), night: spanText(hosts[0].upcoming[0], false),
        today: untilText(now + 1800),
        input: inputTime(since), start: new Date(inputTime(since)).getTime() / 1000 === since}));
    """
    )
    found = json.loads(
        subprocess.run(["node", str(script)], capture_output=True, text=True, check=True, timeout=60).stdout
    )
    mine = found["mine"]
    assert '<option value="pc12">pc12</option><option value="pc13">pc13</option>' in mine  # every pc
    assert re.search(r'<label>From <input type="datetime-local" name="start" value="[\d-]+T\d\d:\d\d" min=', mine)
    assert re.search(r'<label>To <input type="datetime-local" name="end" value="[\d-]+T\d\d:\d\d" min=', mine)
    assert found["now"] == f"until {found['today']}" and re.fullmatch(r"\d\d:\d\d", found["today"])
    assert re.fullmatch(
        r"[A-Z][a-z]{2}, [A-Z][a-z]{2} \d+ 23:00 to [A-Z][a-z]{2}, [A-Z][a-z]{2} \d+ 08:00", found["night"]
    )
    assert found["start"] and re.fullmatch(r"\d{4}-\d\d-\d\dT23:00", found["input"])  # the calendar's input, both ways
    now, later = mine.split("<h3>To come</h3>")
    assert "<h3>Reserved now</h3>" in now and f"<b>pc12</b> reserved by bob, {found['now']}" in now
    assert f"<b>pc12</b> reserved by carol, {found['night']}" in later  # the earliest start first
    assert later.index("<b>pc13</b>") < later.index("<b>pc12</b>")
    ends = re.findall(r'data-release="([^"]+)">(\w+)</a>', mine)
    assert ends == [
        ("{&quot;id&quot;:&quot;r1&quot;}", "Release"),
        ("{&quot;id&quot;:&quot;r4&quot;}", "Cancel"),
    ]  # bob's
    assert [label for _, label in re.findall(r'data-release="([^"]+)">(\w+)</a>', found["master"])] == [
        "Release",
        "Release",
        "Cancel",
        "Cancel",
    ]  # a master ends any
    assert (
        "Reserved now" not in found["none"] and "To come" not in found["none"] and 'id="reserve-form"' in found["none"]
    )
    view = page[
        page.index("async function viewCompute(") : page.index("// How far ahead the Compute page reserves a pc")
    ]
    assert "${reserveCard(hosts)}" in view and 'held.length ? "reserved"' in view  # a reserved pc says so, and who
    handlers = page[page.index('closest("#reserve-form")') - 200 : page.index('"/api/reservations/release"') + 80]
    assert 'api("/api/reservations", {pc: fields.pc, start: time(fields.start), end: time(fields.end)})' in handlers


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_the_code_base_page_adds_updates_and_switches_repositories_and_launches_their_lens(tmp_path):
    page = FRONT.read_text()
    ago = page[page.index("function ago(") : page.index("\n}\n", page.index("function ago(")) + 3]
    view = page[
        page.index("async function viewCode(") : page.index(
            'document.addEventListener("submit", async (event) => {\n  const form = event.target.closest("#code-add");'
        )
    ]
    script = tmp_path / "code.js"
    script.write_text(
        page[page.index("const esc = ") : page.index("\n", page.index("const esc = "))]
        + "\nlet mounts = [];\nlet editing = false;\nlet front = {user: 'bob', master: false};\nconst token = 't0k';\n"
        + "const location = {protocol: 'http:', port: '8765'};\nconst codeTabs = () => '';\n"
        + ago
        + view
        + """
      const now = Date.now() / 1000;
      const repos = [
        {name: "ijs-f9-ljubljana/SeeSawML", url: "https://gitlab.cern.ch/ijs-f9-ljubljana/SeeSawML", branch: "main", added_by: "bob", added: now - 60,
         state: "ready", error: "", updated: now - 30, updated_by: "carol", commit: "a".repeat(40), subject: "First", committed: now - 3600,
         branches: ["dev", "main"], folder: "/ceph/code/ijs-f9-ljubljana/SeeSawML", graph: {state: "ready", nodes: 5661, edges: 33842, commit: "a".repeat(40)},
         project: "ijs-f9-ljubljana-SeeSawML",
         submodules: [{path: "athena", url: "ssh://git@gitlab.cern.ch:7999/atlas/athena.git", name: "atlas/athena", added: true},
                      {path: "ext/tool", url: "git@github.com:org/tool.git", name: "org/tool", added: false},
                      {path: "odd", url: "file:///odd", name: "", added: false}]},
        {name: "tool", url: "git@github.com:org/tool.git", branch: "", added_by: "carol", added: now - 10, state: "cloning", error: "",
         updated: 0, updated_by: "", commit: "", subject: "", committed: 0, branches: [], folder: "/ceph/code/tool", graph: {}, project: "tool"},
        {name: "broken", url: "https://x/broken", branch: "main", added_by: "carol", added: now - 5, state: "ready", error: "",
         updated: 0, updated_by: "", commit: "b".repeat(40), subject: "B", committed: now, branches: ["main"], folder: "/ceph/code/broken",
         graph: {state: "failed", error: "it broke"}, project: "broken"},
        {name: "ijs-f9-ljubljana/SeeSawML@dev", url: "https://gitlab.cern.ch/ijs-f9-ljubljana/SeeSawML", branch: "dev", added_by: "bob", added: now - 2,
         state: "ready", error: "", updated: 0, updated_by: "", commit: "c".repeat(40), subject: "On dev", committed: now, branches: ["dev", "main"],
         folder: "/ceph/code/ijs-f9-ljubljana/SeeSawML@dev", graph: {state: "ready", nodes: 5700, edges: 33900}, project: "ijs-f9-ljubljana-SeeSawML-dev"}];
      let api = async () => ({repos});
      (async () => {
        const list = await viewCode("");
        const one = await viewCode("ijs-f9-ljubljana/SeeSawML");
        front = {user: "dave", master: true};
        const master = await viewCode("");
        const missing = await viewCode("nope");
        api = async () => { throw new Error("F9 AI has no code base: set swarm.code_dir in its config."); };
        const none = await viewCode("");
        process.stdout.write(JSON.stringify({list, one, master, missing, none, mounts: mounts.length}));
      })();
    """
    )
    found = json.loads(
        subprocess.run(["node", str(script)], capture_output=True, text=True, check=True, timeout=60).stdout
    )
    listing = found["list"]
    assert 'id="code-add"' in listing and 'placeholder="https://gitlab.cern.ch/ijs-f9-ljubljana/SeeSawML"' in listing
    assert listing.count('class="event code-repo"') == 4 and "<iframe" not in listing
    assert "index of 5,661 nodes and 33,842 edges" in listing and "updated by carol" in listing
    lens = "http://lens.localhost:8765/?project=ijs-f9-ljubljana-SeeSawML&amp;workspace=architecture&amp;token=t0k"
    assert listing.count('target="_blank" rel="noopener"') == 2  # the two indexed: their Lens, at this page's port
    assert f'<a href="{lens}" target="_blank" rel="noopener" title="Lens of ijs-f9-ljubljana/SeeSawML' in listing
    assert '<option value="dev">dev</option><option value="main" selected>main</option>' in listing

    def actions(html: str) -> list[tuple[str, str]]:
        return re.findall(
            r'data-code="\{&quot;name&quot;:&quot;([\w/.@-]+)&quot;,&quot;action&quot;:&quot;(\w+)&quot;\}"', html
        )

    seesaw = "ijs-f9-ljubljana/SeeSawML"  # a repository by its path on its host, so that forks stay apart
    assert actions(listing) == [
        (seesaw, "update"), (seesaw, "switch"), (seesaw, "beside"), (seesaw, "remove"),  # bob's, which bob removes
        ("broken", "update"), ("broken", "switch"), ("broken", "beside"), ("broken", "index"),  # carol's: no Remove
        (f"{seesaw}@dev", "update"), (f"{seesaw}@dev", "remove"),  # a branch of its own keeps its branch: no switch
    ]  # fmt: skip
    assert (
        f'data-code-url="https://gitlab.cern.ch/ijs-f9-ljubljana/SeeSawML" aria-label="Branch of {seesaw}"' in listing
    )
    assert f'aria-label="Branch of {seesaw}@dev"' not in listing
    assert f'<a href="#/code/ijs-f9-ljubljana%2FSeeSawML"><b>{seesaw}</b></a>' in listing
    assert "its runner is at it" in listing and "codebase-memory-mcp: it broke" in listing  # tool is being cloned
    assert ("broken", "remove") in actions(found["master"]) and (seesaw, "remove") in actions(found["master"])
    assert (  # its submodules are left out, each a repository of its own to add unless it is in already
        "Its submodules are repositories of their own, left out of it: "
        'athena <span class="meta">(in the code base as atlas/athena)</span> &middot; '
        'ext/tool <a href="#" data-code-add="git@github.com:org/tool.git" title="git@github.com:org/tool.git">Add org/tool</a>'
        ' &middot; odd <span class="meta">(file:///odd)</span>'
    ) in listing
    assert listing.count("Its submodules") == 1  # the others have none
    one = found["one"]
    assert one.count('class="event code-repo"') == 1 and f'<a href="#/code">Repositories</a> &rsaquo; {seesaw}' in one
    assert f'<a href="{lens}"' in one and "<iframe" not in one
    assert 'await api("/api/code", {url: link.dataset.codeAdd});' in page  # a submodule's Add adds it by its url
    assert 'const data = action === "switch" ? {repo: name, branch: select ? select.value : ""} : {repo: name};' in page
    assert 'await api(`/api/code/${action === "switch" ? "update" : action}`, data);' in page
    beside = 'if (action === "beside") await api("/api/code", {url: select.dataset.codeUrl, branch: select.value});'
    assert beside in page  # the branch chosen, as an entry of its own beside the repository
    assert "No repository nope in the code base" in found["missing"]
    assert "F9 AI has no code base" in found["none"] and found["mounts"] == 4
    assert 'if (parts[0] === "code") return viewCode(' in page and '"code",' in page[page.index("const LIVE") :][:80]
    held = 'const form = FORMS.includes(view) || location.hash.startsWith("#/master/crew/") ||'
    assert held in page[page.index("async function redraw(") :]  # a repository's page follows it live, as the list
    assert 'const wide = location.hash.startsWith("#/knowledge");  // its graph wide' in page
    header = FRONT.with_name("header.html").read_text()
    assert '<a href="#/code" data-view="code">Code base</a>' in header


def test_the_swarms_tab_sits_between_code_base_and_compute_and_opens_a_new_subforum():
    header = FRONT.with_name("header.html").read_text()
    nav = header[header.index('<nav id="nav">') : header.index("</nav>")]
    tabs = [part.rsplit(">", 1)[1] for part in nav.split("</a>")[:-1]]
    assert tabs == ["Home", "Knowledge base", "Code base", "Swarms", "Compute", "Costs", "Pledges"]
    assert '<a href="#/forums" data-view="forums">Swarms</a>' in nav  # the subforums, at their old address
    assert 'id="new"' not in header and "New subforum" not in header  # no button in the top bar
    front = FRONT.read_text()
    view = front[front.index("function viewForums() {") : front.index("function viewTopics() {")]
    assert '<a class="button" href="#/new">+ New swarm</a>' in view  # at the top of the Swarms tab
    assert '<a href="#/topics">All topics</a>' in view and "List all roles and skills" not in front
    assert '<a href="#/skills">Skills</a>' in view and 'if (parts[0] === "skills") return viewSkills();' in front
    assert '["new", "topics", "topic", "recurring", "skills"].includes(parts[0]) ? "forums"' in front  # under Swarms
    side = front[front.index("function renderSide(") : front.index("async function route(")]
    assert "<h3>Running swarms</h3>" in side and "None running." in side and '<a href="#/new">+ New swarm</a>' in side
    assert "All topics" not in side  # on the Swarms tab now
    assert 'tile("Running swarms", compact(forums.length))' in front and "Open subforums" not in front  # Home's tile
    assert 'for (const id of ["nav", "user"]) document.getElementById(id).remove();' in SITE.read_text()


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_the_pledges_page_shows_only_what_the_runners_that_run_give(tmp_path):
    page = FRONT.read_text()
    helpers = page[page.index("const esc = ") : page.index("// A call of the daemon's API")]
    views = page[page.index("function untilText(when) {") : page.index("// Your pledge: a share")]
    rules = {"weights": {}, "caps": {}, "reserves": {}, "no_gpu": [], "out": {}, "hours": {}}
    claude = {"backend": "claude", "agents": 4, "users": ["andrazt", "jang"], "online": 4, "running": 1, "why": None}
    runner = {"user": "jang", "host": "pc18", "running": 1, "since": 0, "quota": None, "ready": {}, "cern_ends": None}
    front = {
        "supply": {"claude": {**claude, "givers": ["jang"]}}, "runners": [runner], "allocations": rules,
        "pledges": {"andrazt": {"quota_pct": 50, "cern": False}, "jang": {"quota_pct": 75, "cern": False}},
    }  # fmt: skip
    gone = {**front, "supply": {"claude": {**claude, "givers": [], "online": 0}}, "runners": []}
    code = f"[{json.dumps(front)}, {json.dumps(gone)}].map((found) => {{ front = found; return viewPledges(); }})"
    script = tmp_path / "pledges.js"
    script.write_text(f"let front;\n{helpers}\n{views}\nprocess.stdout.write(JSON.stringify({code}));\n")
    done = subprocess.run(["node", str(script)], capture_output=True, text=True, check=True, timeout=60)
    given, nobody = json.loads(done.stdout)
    assert "andrazt" not in given  # pledged, but his runner does not run: he gives nothing
    assert "<td>jang</td>" in given and "<b>75%</b> of the week" in given and "pc18, 1 running" in given
    assert "andrazt" not in nobody and "jang" not in nobody
    assert "nobody now" in nobody and "No runner runs now." in nobody


def test_a_signed_out_user_shows_so_to_the_masters_until_they_sign_in():
    front = FRONT.read_text()
    master = front[front.index("async function viewMaster()") : front.index("// A master's action on the Master page")]
    assert '(user.signed_out ? "" : act("Sign out", `users/${name}/signout`))' in master  # once is enough
    assert 'user.signed_out ? `signed out ${ago(user.signed_out)}` : ""' in master
    assert "<th>State</th>" in master and "Sign out gives a user a new token and stops their runner" in master


def test_the_empty_bar_of_a_pc_no_runner_reaches_is_as_thin_as_the_others_and_its_error_shows_whole():
    css = (FRONT.parent / "site.css").read_text()
    assert ".empty { color: var(--muted); padding: 16px 4px; }" in css  # the note of an empty list, also a class
    rule = css[css.index(".thin-bar.empty {") :]
    assert "padding: 0;" in rule[: rule.index("}")]  # which would make the bar of 8 px about 32 px high
    gpus = FRONT.read_text()[FRONT.read_text().index("function homeGpus(hosts) {") :]
    gpus = gpus[: gpus.index("function homeHistory(")]
    assert ".slice(" not in gpus  # cut by the row's width, with an ellipsis, not after 60 characters, mid-escape
    assert (
        '<span class="gpu-models clip-name"${host.error ? ` title="${esc(host.error)}"` : ""}>' in gpus
    )  # whole, on hover


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_the_mcp_card_unfolds_the_tools_each_user_called_and_keeps_them_unfolded(tmp_path):
    page = FRONT.read_text()
    card = page[page.index("function mcpCard(users) {") : page.index("function renderSide() {")]
    prelude = (
        card
        + """
      const plural = (count, noun) => `${count} ${noun}${count === 1 ? "" : "s"}`;
      const openMcp = new Set(["ann"]);
    """
    )
    code = """({
      none: mcpCard([]),
      card: mcpCard([
        {user: "ann", clients: ["Claude Code"], sessions: 2, calls: 5, open: 1, tools: [["indico_search", 4], ["models", 1]]},
        {user: "bob", clients: ["VS Code"], sessions: 1, calls: 3, open: 0, tools: [["knowledge_search", 3]]},
        {user: "carol", clients: [""], sessions: 1, calls: 0, open: 1, tools: []},
      ]),
    })"""
    found = run_front(tmp_path, code, prelude=prelude)
    assert '<div class="meta">Nobody.</div>' in found["none"]
    ann, bob = found["card"].split('<details class="mcp-user"')[1:3]
    assert ann.startswith(' data-mcp="ann" open>') and bob.startswith(' data-mcp="bob">')  # as its reader left it
    assert '<span class="meta">5 calls &middot; open</span></summary>' in ann
    assert '<div class="side-link"><span>indico_search</span><span class="meta">4</span></div>' in ann
    assert ann.index("indico_search") < ann.index("models")  # the most called first
    assert '<div class="side-link" title="1 session, 1 open now"><span>carol <span class="meta">a client</span>' in bob
    assert "0 calls &middot; open</span></div>" in bob  # no calls: nothing to unfold
    assert "event.target.dataset.mcp" in page and "openMcp.add(user)" in page  # the page keeps what a reader unfolds


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_the_skills_tab_lists_the_library_and_gives_a_skills_author_and_a_master_its_actions(tmp_path):
    page = FRONT.read_text()
    start = page.index("let skillsShown = [];")
    view = page[start : page.index('document.addEventListener("submit"', start)]
    at = page.index("function ago(epoch) {")
    ago = page[at : page.index("\n}\n", at) + 2]
    skills = [
        {"name": "kahan", "description": "Sum floats exactly.", "instructions": "Use math.fsum, never `sum`.",
         "author": "ana", "created": 1.0, "updated": 1.0},
        {"name": "latex", "description": "Write <LaTeX>.", "instructions": "Build it with latexmk.", "author": "bob",
         "created": 1.0, "updated": 1.0},
    ]  # fmt: skip
    prelude = f"""let front = {{user: "ana", master: false}};
let mounts = [];
let editing = false;
let library = {json.dumps(skills)};
const api = async (path) => {{ if (path !== "/api/skills") throw new Error(path); return {{skills: library}}; }};
{ago}
{view}"""
    code = """(async () => {
      const ana = await viewSkills();
      front = {user: "carol", master: true};
      const master = await viewSkills();
      const shown = skillsShown.length;
      library = [];
      return {ana, master, shown, empty: await viewSkills(), mounts: mounts.length};
    })()"""
    found = run_front(tmp_path, code, prelude)
    ana = found["ana"]
    assert '<form class="form skill-form" id="skill-form">' in ana and 'maxlength="32"' in ana
    assert "<b>kahan</b>" in ana and "Write &lt;LaTeX&gt;." in ana and "by bob" in ana
    assert ana.count("data-skill=") == 2 and "&quot;kahan&quot;" in ana.split("data-skill=")[1]  # her own alone
    assert "<code>sum</code>" in ana  # its instructions, as Markdown
    assert found["master"].count("data-skill=") == 4 and found["shown"] == 2  # a master's, on every skill
    assert "No skill yet: add the first above." in found["empty"] and found["mounts"] == 3


def test_a_name_that_does_not_fit_by_a_fraction_of_a_pixel_scrolls_and_so_do_the_servers_of_a_pc_on_compute():
    page = FRONT.read_text()
    scroll = page[page.index("function scrollNames(root) {") : page.index("let resizing = 0;")]
    assert "box.scrollWidth" not in scroll and "range.getBoundingClientRect().width" in scroll  # it rounds to a pixel
    assert "if (over <= 0.01) continue;" in scroll  # any overflow would end in an ellipsis
    compute = page[page.index("async function viewCompute(") : page.index("// How far ahead the Compute page reserves")]
    assert '<span class="what clip-name">${what}</span>' in compute
    css = (FRONT.parent / "site.css").read_text()
    assert ".clip-name.scrolling, details.task .what.scrolling { text-overflow: clip; }" in css  # which outranks it
