import json
import shutil
import subprocess
from pathlib import Path

import pytest

from f9_ai.web import page

ROOT = Path(__file__).resolve().parents[1] / "f9_ai"
GRAPH = ROOT / "board_graph" / "graph.js"
SITE = ROOT / "web" / "site.html"
NODE = pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")


def run_graph(tmp_path: Path, code: str):
    """Return what `code` makes, as JSON, run in node with the Graph tab's script and the page's helpers it uses."""
    site = SITE.read_text()
    esc = next(line for line in site.splitlines() if line.startswith("const esc = "))
    initials = site[site.index("function initials(name)") : site.index("function hue(name)")]
    script = tmp_path / "graph.js"
    script.write_text(
        f"{esc}\n{initials}\nlet mounts = [];\n{GRAPH.read_text()}\n"
        f"Promise.resolve({code}).then((found) => process.stdout.write(JSON.stringify(found)));\n"
    )
    done = subprocess.run(["node", str(script)], capture_output=True, text=True, check=True, timeout=60)
    return json.loads(done.stdout)


def piece(number: int, area: str = "loss", **fields):
    return {"id": number, "title": f"Piece {number}", "kind": "work", "role": "worker", "area": area, "assignee": None,
            "phase": "ready", "state": "ready", "post": None, "ended": None, "stages": [], "waits": [], "split": None,
            "job": None, **fields}  # fmt: skip


def finished(number: int, ended: float, area: str = "loss", **fields):
    return piece(number, area, **{"phase": "finished", "state": "done", "ended": ended, **fields})


def wait(on: int, state: str = "met"):
    return {"on": on, "state": state}


AREAS = [{"name": "", "lead": None, "state": None, "plans": 0}, {"name": "loss", "lead": "planner-1", "state": "open", "plans": 3},
         {"name": "data", "lead": "planner-2", "state": "open", "plans": 1}, {"name": "old", "lead": None, "state": "closed",
         "plans": 0}]  # fmt: skip


def work() -> dict:
    """Return a work graph of four areas: chains, a fan of 20, a piece across areas, finished work and agents."""
    pieces = [
        piece(1, "", phase="under way", state="working", assignee="worker-1"),
        finished(2, 100.0),
        finished(3, 110.0, waits=[wait(2)]),
        finished(4, 90.0, state="failed", waits=[wait(3)]),
        piece(
            5,
            phase="under way",
            state="in review",
            post=500,
            waits=[wait(3)],
            stages=[
                {"id": 50, "kind": "review", "status": "done", "assignee": "inspector-1"},
                {"id": 51, "kind": "revise", "status": "working", "assignee": "worker-2"},
            ],
        ),
        piece(6, waits=[wait(5, "waiting")], phase="waiting", state="waiting"),
        piece(7, waits=[wait(4, "blocked")], phase="blocked", state="blocked"),
        piece(8, "data", waits=[wait(1, "waiting")], phase="waiting", state="waiting", title="Fix <b>x</b>"),
        piece(9, "data", split=8, waits=[wait(8, "waiting")], phase="under way", state="starting", assignee="worker-3"),
        piece(10, "data", phase="under way", state="working"),
        *[piece(11 + n, "data", waits=[wait(10, "waiting")], phase="waiting", state="waiting") for n in range(20)],
        finished(60, 80.0),
        finished(61, 85.0, waits=[wait(60)]),
        finished(62, 95.0, state="cancelled", waits=[wait(4, "blocked")]),  # after a failure, but over: no red
        finished(40, 50.0, "data", state="cancelled"),
        finished(45, 70.0, "old"),
        finished(46, 75.0, "old"),
        piece(70, "loss", kind="job", phase="under way", state="working", job="process 7 on f9pc12, running 2 h"),
    ]
    agents = [
        {"name": "worker-1", "role": "worker", "status": "active", "task": 1, "kind": "work", "piece": 1},
        {"name": "worker-2", "role": "worker", "status": "active", "task": 51, "kind": "revise", "piece": 5},
        {"name": "inspector-1", "role": "inspector", "status": "active", "task": None, "kind": None, "piece": None},
        {"name": "planner-1", "role": "planner", "status": "active", "task": 60, "kind": "dispatch", "piece": None},
    ]
    return {"areas": AREAS, "pieces": pieces, "agents": agents}


BOXES = """(layout) => layout.bands.flatMap((band) => band.nodes.map((node) => ({band: band.area.name, key: node.key,
  left: node.x - node.w / 2, right: node.x + node.w / 2, top: node.y, bottom: node.y + node.h})))"""


@NODE
def test_the_graph_view_puts_each_piece_below_what_it_waits_for_and_no_two_boxes_meet(tmp_path):
    data = work()
    code = f"""(() => {{
      const data = {json.dumps(data)};
      const boxes = {BOXES};
      const layout = graphLayout(data, "all");
      const found = boxes(layout);
      let meet = 0;
      for (const a of found) for (const b of found) {{
        if (a !== b && a.band === b.band && a.left < b.right && b.left < a.right && a.top < b.bottom && b.top < a.bottom) meet += 1;
      }}
      const at = (band, key) => found.find((box) => box.band === band && box.key === key);
      const below = layout.bands.flatMap((band) => band.links.map((link) => at(band.area.name, link.b).top > at(band.area.name, link.a).bottom));
      const shuffled = graphLayout({{...data, pieces: [...data.pieces].reverse()}}, "all");
      return {{meet, below, same: JSON.stringify(boxes(shuffled)) === JSON.stringify(found),
        keys: Object.fromEntries(layout.bands.map((band) => [band.area.name, band.nodes.map((node) => node.key).sort()])),
        fans: layout.bands.map((band) => band.fans.map((fan) => [fan.key, fan.members.length])),
        tiles: [...new Set(found.filter((box) => box.band === "data" && Number(box.key) > 10 && Number(box.key) <= 30).map((box) => box.top))].length}};
    }})()"""
    found = run_graph(tmp_path, code)
    assert found["meet"] == 0 and found["below"] and all(found["below"])
    assert found["same"]  # the same work drawn the same way, whatever the order it came in
    keys = found["keys"]
    assert keys["loss"] == sorted(["2", "3", "4", "5", "6", "7", "60", "61", "62", "70"])  # all of the work
    assert "g2:" in keys["data"] and "40" in keys["data"]  # #8 waits for #1, across areas: a ghost of it in data
    assert found["fans"][2] == [["f:10", 20]] and found["tiles"] == 4  # 20 pieces after #10 lead nowhere: 4 lines of 5


@NODE
def test_going_on_shows_the_work_not_finished_with_what_it_waits_for_and_counts_the_rest(tmp_path):
    data = work()
    code = f"""(() => {{
      const layout = graphLayout({json.dumps(data)});
      return layout.bands.map((band) => [band.area.name, band.nodes.map((node) => node.key).sort(),
        band.links.map((link) => `${{link.a}}>${{link.b}}`).sort(), band.counts, band.finished, band.hidden,
        band.nodes.filter((node) => node.ghost).map((node) => node.text)]);
    }})()"""
    bands = {band[0]: band[1:] for band in run_graph(tmp_path, code)}
    keys, links, counts, done, hidden, ghosts = bands["loss"]
    assert keys == sorted(["3", "4", "5", "6", "7", "70"])  # #3 and #4: what work going on waits for; #2, #60, #61 not
    assert links == sorted(["3>5", "4>7", "5>6"])  # none into finished work: #2>#3 and #3>#4 are not drawn
    assert counts == [["working", 1], ["in review", 1], ["waiting", 1], ["blocked", 1]] and (done, hidden) == (6, 4)
    keys, links, counts, done, hidden, ghosts = bands["data"]
    assert "40" not in keys and ghosts == ["↗ across areas: t1"] and "g2:>8" in links and "8>9" in links
    assert counts == [["working", 2], ["waiting", 21]]  # starting and working count as working
    assert bands["old"][0] == [] and bands["old"][3:5] == [2, 2]  # nothing going on: a line of its own


@NODE
def test_the_rows_cross_few_arrows_and_a_long_arrow_bends_round_the_rows_it_passes(tmp_path):
    pieces = [
        piece(1, phase="under way", state="working"),
        piece(2, phase="under way", state="working"),
        piece(3, waits=[wait(2, "waiting")], phase="waiting", state="waiting"),
        piece(4, waits=[wait(1, "waiting")], phase="waiting", state="waiting"),
        piece(5, waits=[wait(1, "waiting"), wait(3, "waiting"), wait(6)], phase="waiting", state="waiting"),
        finished(6, 10.0),  # waits for nothing: just above #5, which waits for it
    ]
    data = {"areas": AREAS[1:2], "pieces": pieces, "agents": []}
    code = f"""(() => {{
      const band = graphLayout({json.dumps(data)}).bands[0];
      const x = Object.fromEntries(band.nodes.map((node) => [node.key, node.x]));
      const long = band.edges.find((edge) => edge.link.a === "1" && edge.link.b === "5");
      const bend = long.path[1];
      const row = band.nodes.filter((node) => node.y === bend.top);
      const y = Object.fromEntries(band.nodes.map((node) => [node.key, node.y]));
      return {{x, y, path: long.path.length, clear: row.every((node) => Math.abs(node.x - bend.x) >= node.w / 2 + 2)}};
    }})()"""
    found = run_graph(tmp_path, code)
    x = found["x"]
    assert (x["1"] < x["2"]) == (x["4"] < x["3"])  # #1 to #4 and #2 to #3 do not cross
    assert found["path"] == 3 and found["clear"]  # #1 to #5 passes the row of #3 and #4 by a bend, clear of both
    y = found["y"]
    assert y["1"] == y["2"] < y["3"] == y["4"] == y["6"] < y["5"]  # #6 sinks to the row above #5


@NODE
def test_the_graph_view_draws_boxes_of_their_state_with_titles_agents_ghosts_and_escapes(tmp_path):
    data = work()
    code = f"""(() => {{
      const data = {json.dumps(data)};
      return renderGraph(data, graphLayout(data, "all"));
    }})()"""
    html = run_graph(tmp_path, code)
    for state in ("working", "in-review", "waiting", "blocked", "done", "failed", "cancelled", "starting", "ghost"):
        assert f'class="g-node g-{state}' in html
    assert html.count('class="g-stage') == 2  # #5's review and fix, a bar at its foot
    assert html.count('class="g-badge"') == 2 and html.count('class="g-chip"') == 2  # on their work, and in the dock
    assert "Piece 5" in html and "Fix &lt;b&gt;x&lt;/b&gt;" in html and "<b>x" not in html
    assert 'href="#/p/500"' in html and 'href="#/tasks/all/6"' in html  # its thread, or its task until it has one
    assert "↗ across areas: t1</text>" in html and "across areas: work here waits for" in html
    assert "> job running</tspan>" in html and "the job: process 7 on f9pc12, running 2 h" in html
    assert 'marker-end="url(#g-arrow)"' in html and 'class="g-fan"' in html and 'data-band="all:data"' in html
    assert '<b><a href="#/graph/all/loss">loss</a></b>' in html and "nothing going on" not in html
    going = run_graph(tmp_path, f"renderGraph({json.dumps(data)}, graphLayout({json.dumps(data)}))")
    assert 'href="#/graph/all/loss">show all its work</a>' in going and "2 finished · nothing going on" in going
    assert "g-lost" in going and 'marker-end="url(#g-arrow-lost)"' in going  # #7 waits for #4, which failed
    assert html.count("g-lost") == 1  # the arrow into #7 alone: #62, cancelled after #4 failed, is over


@NODE
def test_the_view_has_the_modes_the_areas_the_zoom_and_the_legend(tmp_path):
    data = work()
    code = f"""(async () => {{
      globalThis.api = async () => ({json.dumps(data)});
      return [await viewGraph(), await viewGraph("all", "data"), await viewGraph("loss"), await viewGraph("on", "nowhere")];
    }})()"""
    going, data_all, loss, nowhere = run_graph(tmp_path, code)
    assert (
        'class="button quiet on" href="#/graph/on" title="The work not finished' in going
        and 'href="#/graph/all" title="All the work' in going
    )
    assert "point at a piece" not in going  # no line of hints: the buttons say what they show
    assert 'class="g-area on" href="#/graph/on">all areas' in going and 'href="#/graph/on/data">data' in going
    assert (
        'class="button quiet on" href="#/graph/all/data" title=' in data_all and data_all.count('class="g-band"') == 1
    )
    assert 'class="g-area on" href="#/graph/on/loss">loss' in loss  # #/graph/AREA: its work going on
    assert "This subforum has no area nowhere." in nowhere
    assert 'data-graph-zoom="fit"' in going and "waiting for its inputs" in going and "an agent on it" in going


@NODE
def test_a_line_of_a_box_breaks_between_words_and_ends_with_an_ellipsis(tmp_path):
    found = run_graph(
        tmp_path,
        '[graphLines("Evaluate all ten 1L folds on their test split and tabulate", 25, 2), graphLines("short", 25, 2), graphLines("a ".repeat(40) + "verylongword".repeat(4), 12, 1)]',
    )
    assert found[0] == ["Evaluate all ten 1L folds", "on their test split and…"]
    assert found[1] == ["short"] and found[2] == ["a a a a a a…"]


@NODE
def test_the_graph_view_lays_out_two_thousand_pieces_quickly(tmp_path):
    code = """(() => {
      const pieces = [];
      for (let n = 1; n <= 2000; n += 1) {
        const done = n < 1600;
        pieces.push({id: n, title: `Piece ${n}`, kind: "work", role: "worker", area: `area-${n % 6}`, assignee: null,
          phase: done ? "finished" : "ready", state: done ? "done" : "ready", post: null, ended: done ? n : null,
          stages: [], waits: n > 12 && n % 3 ? [{on: n - 6 * (1 + (n % 2)), state: "met"}] : [], split: null, job: null});
      }
      const data = {areas: [0, 1, 2, 3, 4, 5].map((n) => ({name: `area-${n}`, lead: null, state: "open", plans: 0})), pieces, agents: []};
      graphLayout(data, "all");
      const started = performance.now();
      const layout = graphLayout(data, "all");
      const ms = performance.now() - started;
      return {ms, nodes: layout.bands.reduce((sum, band) => sum + band.nodes.length, 0)};
    })()"""
    found = run_graph(tmp_path, code)
    assert found["nodes"] == 2000 and found["ms"] < 500


def test_every_page_has_the_graph_tab_script_and_styles_and_the_graph_takes_the_page_s_width():
    html = page("site.html", refresh="5", base="")
    assert "async function viewGraph(how" in html and ".g-box {" in html and "main.wide {" in html
    assert 'return viewGraph(parts[1] || "", decodeURIComponent(parts[2] || ""));' in html
    assert 'classList.toggle("wide", parts[0] === "graph")' in html


@NODE
def test_a_piece_that_holds_work_up_while_agents_idle_has_a_halo_as_wide_as_they_are_many(tmp_path):
    held = piece(1, "", phase="under way", state="working", assignee="census-1", held=3)
    data = {"areas": AREAS[:1], "pieces": [held, piece(2, "", phase="waiting", state="waiting", waits=[wait(1, "waiting")])],
            "agents": []}  # fmt: skip
    drawn = run_graph(tmp_path, f"renderGraph({json.dumps(data)}, graphLayout({json.dumps(data)}))")
    assert drawn.count('class="g-halo"') == 1 and "stroke-width:5px" in drawn
    assert "work waits for it while 3 agents that could take it have nothing to do" in drawn


@NODE
def test_a_follow_up_an_agent_proposed_hangs_off_its_task_as_a_faint_box_until_taken_up(tmp_path):
    pieces = [piece(1, "", phase="under way", state="working", assignee="worker-1"),
              piece(2, "", phase="proposed", state="proposed", split=1)]  # fmt: skip
    data = {"areas": AREAS[:1], "pieces": pieces, "agents": []}
    drawn = run_graph(tmp_path, f"renderGraph({json.dumps(data)}, graphLayout({json.dumps(data)}))")
    assert 'class="g-node g-proposed"' in drawn and "proposed from t1" in drawn
