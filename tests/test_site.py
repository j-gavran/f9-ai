import json
import shutil
import subprocess
from pathlib import Path

import pytest

SITE = Path(__file__).resolve().parents[1] / "f9_swarm" / "web" / "site.html"
FRONT = SITE.with_name("front.html")

# What the board makes of texts in Markdown: every text is escaped, and links go only to the web or the board.
CASES = [
    ('<script>alert(1)</script> & "q"', "<p>&lt;script&gt;alert(1)&lt;/script&gt; &amp; &quot;q&quot;</p>"),
    (
        "## Plan\nFirst line\nsecond line\n\nWith #12 and snake_case_name.",
        '<h4>Plan</h4><p>First line<br>second line</p><p>With <a href="#/p/12">#12</a> and snake_case_name.</p>',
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
        'a [x](https://e.org/"onmouseover=alert(1)) b',
        '<p>a <a href="https://e.org/&quot;onmouseover=alert(1" target="_blank" rel="noopener">x</a>) b</p>',
    ),
]


def render(texts: list[str], tmp_path: Path) -> list[str]:
    """Return what the board's `markdown` makes of `texts`, run in node: the helpers of the page's script, from
    `esc` to the first function that calls the hub.
    """
    page = SITE.read_text()
    helpers = page[page.index("const esc = ") : page.index("async function api(")]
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


def test_the_board_has_a_page_of_its_areas():
    page = SITE.read_text()
    assert '<a href="#/forums">Areas</a>' in page and "forums: viewForums" in page
    assert "No areas yet." in page  # and says how the Admin opens one


def run_page(tmp_path: Path, code: str):
    """Return what `code` prints as JSON, run in node after the helpers of the page's script."""
    page = SITE.read_text()
    helpers = page[page.index("const esc = ") : page.index("async function api(")]
    script = tmp_path / "page.js"
    script.write_text(f"{helpers}\nprocess.stdout.write(JSON.stringify({code}));\n")
    done = subprocess.run(["node", str(script)], capture_output=True, text=True, check=True, timeout=60)
    return json.loads(done.stdout)


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_the_graph_shows_the_agents_and_their_work(tmp_path):
    agents = [
        {"name": "worker-1", "rank": "member", "role": "worker", "status": "active"},
        {"name": "worker-2", "rank": "member", "role": "worker", "status": "retired"},
        {"name": "admin", "rank": "admin"},
    ]
    task = {"after": [], "parent": None, "result": None, "post": None, "priority": 2, "kind": "work"}
    tasks = [
        {**task, "id": 1, "title": "Fix <b>x</b>", "status": "working", "assignee": "worker-1", "result": 9},
        {**task, "id": 2, "title": "Check x", "status": "open", "assignee": None, "after": [1]},
        {**task, "id": 3, "title": "A round", "status": "working", "assignee": "worker-1", "kind": "discuss"},
    ]
    found = run_page(
        tmp_path,
        f"(() => {{ const layout = graphLayout({json.dumps(agents)}, {json.dumps(tasks)}); "
        "return {columns: layout.columns.map((c) => c.title), nodes: layout.nodes.map((n) => [n.key, n.href]), "
        "edges: layout.edges, svg: renderGraph(layout)}; })()",
    )
    assert found["columns"] == ["Agents", "Working", "Open"]  # no empty columns
    assert found["nodes"] == [["a:worker-1", "#/u/worker-1"], ["t:1", "#/p/9"], ["t:2", "#/tasks/all"]]  # no rounds
    assert found["edges"] == [
        {"from": "a:worker-1", "to": "t:1", "kind": "live"},
        {"from": "t:1", "to": "t:2", "kind": "dep"},
    ]
    assert "&lt;b&gt;x&lt;/b&gt;" in found["svg"] and "<b>x" not in found["svg"]


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_a_conversation_shows_as_a_chat(tmp_path):
    message = {"recipient": "worker-2", "kind": "message", "reply_to": None, "answer": None, "created": 1}
    messages = [
        {**message, "id": 1, "sender": "worker-1", "body": "Which <loss>?", "answer": 2},
        {**message, "id": 2, "sender": "worker-2", "recipient": "worker-1", "body": "The focal one.", "reply_to": 1},
        {**message, "id": 3, "sender": "worker-2", "recipient": "worker-1", "body": "Did it help?"},
        {**message, "id": 4, "sender": "worker-1", "body": "Merge it first.", "kind": "instruction"},
        {**message, "id": 5, "sender": "worker-1", "body": "I hid #9.", "kind": "notice"},
    ]
    html = run_page(tmp_path, f"renderChat({json.dumps(messages)}, ['worker-1', 'worker-2'])")
    parts = html.split('<div class="msg ')[1:]
    sides = [part.split('"')[0] for part in parts]
    assert sides == ["left message", "right message", "right message", "left instruction", "notice"]
    assert "<p>Which &lt;loss&gt;?</p>" in parts[0] and "&#10003; answered in #2" in parts[0]
    assert (
        "&#8618; answers #1</a>: Which &lt;loss&gt;?" in parts[1] and "waits" not in parts[1]
    )  # an answer waits for none
    assert "waits for the answer of worker-1" in parts[2]
    assert '<span class="chip">instruction</span>' in parts[3] and "waits" not in parts[3]
    found = run_page(
        tmp_path, "[initials('worker-12'), initials('deep-inspector-2'), initials('admin'), hue('a') === hue('a')]"
    )
    assert found == ["W12", "D2", "A", True]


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
    assert '<a href="#/graph">Graph</a>' in bar and '<a href="#/tasks">Tasks</a>' in bar
    assert "#/log" not in bar and "#/inbox" not in bar and "#/messages" not in bar
    side = page[page.index("function renderSide()") : page.index("async function route()")]
    assert all(f'<a href="#/{view}">' in side for view in ("inbox", "messages", "log"))


def test_the_form_of_a_new_subforum_asks_its_name_and_suggests_one_from_its_title():
    front = FRONT.read_text()
    assert 'name="name" maxlength="64" required pattern="[a-z][a-z0-9\\\\-]{1,62}[a-z0-9]"' in front
    assert "name.value = suggestName(event.target.value)" in front and 'name: field("name").value.trim()' in front


def test_a_quota_offers_every_model_of_the_swarm_at_the_top_of_its_models():
    editor = (SITE.parent / "crew.js").read_text()
    assert (
        '<option value="all"${selected === "all" ? " selected" : ""}>all: every model of the swarm</option>' in editor
    )
    assert "${all}${groups}</select>" in editor and 'const GROUPS = ["local", "all"];' in editor


def test_a_crew_picked_one_by_one_starts_from_the_agents_a_live_subforum_has():
    editor = (SITE.parent / "crew.js").read_text()
    switch = editor[editor.index('if (target.name === "crew-mode")') : editor.index("} else if (target.dataset.admin)")]
    assert switch.index("state.agents = current();") < switch.index("state.agents.push(")  # its agents, else one row
    current = editor[editor.index("function current()") : editor.index("function value()")]
    assert "options.agents" in current and "found.count += 1" in current and "picks(agent.role)" in current


def test_the_scribes_summary_is_markdown_closed_until_opened_on_the_board_and_its_thread():
    page = SITE.read_text()
    summary = page[page.index("function scribeSummary(thread)") :]
    summary = summary[: summary.index("\n}\n")]
    assert "markdown(thread.summary)" in summary and "kept(`summary:${thread.id}`)" in summary  # closed by default
    assert '<summary class="label">Summary by the scribe</summary>' in summary
    assert page.count("scribeSummary(") == 3 and "linkify(thread.summary)" not in page  # the board, the thread
    assert "linkify(root.summary)" not in page


def test_its_owner_retires_agents_on_the_crew_page_and_an_info_holds_a_whole_description():
    page = SITE.read_text()
    crew = page[page.index("async function viewCrew()") : page.index("function renderPost(")]
    assert 'data-retire="${esc(agent.name)}"' in crew and 'send("/api/crew/retire"' in page
    editor = (SITE.parent / "crew.js").read_text()
    assert '<div class="info-body"><b>${h(agent.role)}</b>: ${h(role.description)}</div></details>' in editor
    assert '<div class="info-body">${esc(agent.about)}</div></details>' in page  # and so on the Agents page


def test_the_costs_of_a_subforum_of_the_swarm_show_its_gpu_time_by_model():
    page = SITE.read_text()
    assert '${BASE ? "Model" : "Host"}' in page  # a task's share of its model's server, not a pc's time
    assert "GPU time of its tasks, by model" in page
    assert "<th>GPU-hours</th><th>kWh</th>" in page  # and its share of what the GPUs drew
    front = FRONT.read_text()
    assert "<th>GPU-hours</th><th>kWh</th>" in front and "${Number(row.kwh || 0).toFixed(2)}" in front


def run_front(tmp_path: Path, code: str):
    """Return what `code` prints as JSON, run in node after the knowledge base's part of the front page's script."""
    page = FRONT.read_text()
    helpers = page[page.index("const esc = ") : page.index("const BACKENDS")]
    knowledge = page[page.index("const KB_KINDS = ") : page.index("function kbLoop() {")]
    script = tmp_path / "front.js"
    script.write_text(f"{helpers}\n{knowledge}\nprocess.stdout.write(JSON.stringify({code}));\n")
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
      return {small: place(9, 1).length, crowded: place(90, 1).length, closer: place(90, 6).length,
        focus: place(90, 1, 89).includes("Paper 89")};
    })()"""
    found = run_front(tmp_path, code)
    assert found["small"] == 9  # a small graph shows every title
    assert 0 < found["crowded"] < 90 and found["crowded"] < found["closer"]  # zoomed in, more fit
    assert found["focus"]  # the node in focus always has its title


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_the_toggle_of_the_reports_lights_each_report_and_the_documents_closest_to_it(tmp_path):
    code = """(() => {
      KB.nodes = ["r", "a", "b", "c", "d"].map((id) => ({id, kind: id === "r" ? "report" : "arxiv", degree: 2}));
      const by = Object.fromEntries(KB.nodes.map((node) => [node.id, node]));
      KB.edges = [["r", "a", "closest"], ["r", "b", "closest"], ["a", "c", "similar"], ["c", "d", "cites"]]
        .map(([a, b, kind]) => ({a: by[a], b: by[b], kind}));
      return {lit: [...kbClosestIds()].sort(), report: kbRadius(by.r) > kbRadius(by.a), kinds: KB_KINDS.report,
        columns: Object.keys(KB_COLUMNS)};
    })()"""
    found = run_front(tmp_path, code)
    assert found["lit"] == ["a", "b", "r"]  # the report and its closest, not what they cite or resemble
    assert found["report"] and found["kinds"] == "subforum report"  # a report stands out
    assert found["columns"] == ["title", "kind", "year", "added", "user"]  # the list says who added each
