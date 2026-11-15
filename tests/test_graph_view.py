import json
import shutil
import subprocess
from pathlib import Path

import pytest

from f9_swarm.web import page

ROOT = Path(__file__).resolve().parents[1] / "f9_swarm"
GRAPH = ROOT / "board_graph" / "graph.js"
SITE = ROOT / "web" / "site.html"
NODE = pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")


def run_graph(tmp_path: Path, code: str):
    """Return what `code` makes, as JSON, run in node with the Graph tab's script and the page's helpers it uses."""
    site = SITE.read_text()
    esc = next(line for line in site.splitlines() if line.startswith("const esc = "))
    initials = site[site.index("function initials(name)") : site.index("function hue(name)")]
    script = tmp_path / "graph.js"
    script.write_text(f"{esc}\n{initials}\n{GRAPH.read_text()}\nprocess.stdout.write(JSON.stringify({code}));\n")
    done = subprocess.run(["node", str(script)], capture_output=True, text=True, check=True, timeout=60)
    return json.loads(done.stdout)


def piece(number: int, area: str = "loss", **fields):
    return {"id": number, "title": f"Piece {number}", "kind": "work", "role": "worker", "area": area, "assignee": None,
            "phase": "ready", "state": "ready", "post": None, "ended": None, "stages": [], "waits": [], "split": None,
            **fields}  # fmt: skip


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
        finished(4, 90.0, state="failed"),
        piece(
            5,
            phase="under way",
            state="in review",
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
        finished(40, 50.0, "data", state="cancelled"),
        finished(45, 70.0, "old"),
        finished(46, 75.0, "old"),
    ]
    agents = [
        {"name": "worker-1", "role": "worker", "status": "active", "task": 1, "kind": "work", "piece": 1},
        {"name": "worker-2", "role": "worker", "status": "active", "task": 51, "kind": "revise", "piece": 5},
        {"name": "inspector-1", "role": "inspector", "status": "active", "task": None, "kind": None, "piece": None},
        {"name": "planner-1", "role": "planner", "status": "active", "task": 60, "kind": "dispatch", "piece": None},
    ]
    return {"areas": AREAS, "pieces": pieces, "agents": agents}


PLACES = "(data) => Object.fromEntries(graphLayout(data).nodes.map((node) => [node.key, [node.x, node.y]]))"


@NODE
def test_the_graph_view_lays_out_the_work_in_bands_with_no_two_nodes_on_each_other(tmp_path):
    data = work()
    code = f"""(() => {{
      const data = {json.dumps(data)};
      const layout = graphLayout(data);
      let closest = Infinity;
      for (const a of layout.nodes) for (const b of layout.nodes) if (a !== b) closest = Math.min(closest, Math.hypot(a.x - b.x, a.y - b.y));
      const places = {PLACES};
      const shuffled = {{...data, pieces: [...data.pieces].reverse()}};
      return {{closest, keys: layout.nodes.map((node) => node.key), places: places(data), again: places(shuffled),
        sides: Object.fromEntries(layout.nodes.map((node) => [node.key, Math.sign(node.x)])),
        bands: layout.bands.map((band) => [band.area.name, band.finished, band.counts, band.top]),
        brackets: layout.brackets.map((bracket) => bracket.from.key), fanned: layout.links.filter((link) => link.fanned).length,
        between: layout.links.filter((link) => link.from.key === "8" && link.to.key === "9").map((link) => link.kind),
        dock: layout.dock.map((row) => [row.label, row.agents.map((agent) => agent.name)])}};
    }})()"""
    found = run_graph(tmp_path, code)
    assert found["closest"] >= 17  # rings never meet
    assert found["places"] == found["again"]  # the same work drawn the same way, whatever the order it came in
    sides = found["sides"]
    assert sides["60"] == sides["61"] == sides["40"] == sides["45"] == -1  # finished work left of the line
    assert sides["5"] == sides["6"] == sides["8"] == sides["11"] == 1  # the rest right of it
    assert sides["2"] == sides["3"] == sides["4"] == 1  # finished, but what #5, #6 and #7 build on: with them
    assert "g1:2" in found["keys"]  # #8 of data waits for #1, of across areas: a ghost of #1 in the band of data
    assert found["brackets"] == ["10"] and found["fanned"] == 20  # 20 pieces after #10: one arrow, to a bracket
    assert found["between"] == ["wait"]  # split off #8 and waiting for it: one edge
    assert abs(found["places"]["45"][0] - found["places"]["46"][0]) == 36  # two lone pieces, closer than two parts
    bands = found["bands"]
    assert [band[0] for band in bands] == ["", "loss", "data", "old"] and bands[0][3] < bands[1][3] < bands[2][3]
    assert bands[1][1] == 5 and bands[1][2] == [["in review", 1], ["waiting", 1], ["blocked", 1]]
    assert bands[2][2] == [["working", 2], ["waiting", 21]]  # starting and working count as working
    assert found["dock"] == [["planning", ["planner-1"]], ["idle", ["inspector-1"]]]


@NODE
def test_new_work_moves_little_of_the_graph(tmp_path):
    data = work()
    code = f"""(() => {{
      const data = {json.dumps(data)};
      const places = {PLACES};
      const before = places(data);
      const live = places({{...data, pieces: [...data.pieces, {json.dumps(piece(41, "data"))}]}});
      const done = places({{...data, pieces: [...data.pieces, {json.dumps(finished(42, 120.0, "loss"))}]}});
      return {{before, live, done}};
    }})()"""
    found = run_graph(tmp_path, code)
    before = found["before"]
    assert all(found["live"][key] == place for key, place in before.items())  # a new piece going on moves nothing
    assert found["live"]["41"][0] > 0
    moved = [key for key, place in before.items() if found["done"][key] != place]
    assert found["done"]["42"][0] < 0 and all(before[key][0] < 0 for key in moved)  # new finished work: only those left


@NODE
def test_the_graph_view_lays_out_two_thousand_pieces_quickly(tmp_path):
    code = """(() => {
      const pieces = [];
      for (let n = 1; n <= 2000; n += 1) {
        const done = n < 1600;
        pieces.push({id: n, title: `Piece ${n}`, kind: "work", role: "worker", area: `area-${n % 6}`, assignee: null,
          phase: done ? "finished" : "ready", state: done ? "done" : "ready", post: null, ended: done ? n : null,
          stages: [], waits: n > 6 && n % 3 ? [{on: n - 6, state: "met"}] : [], split: null});
      }
      const data = {areas: [0, 1, 2, 3, 4, 5].map((n) => ({name: `area-${n}`, lead: null, state: "open", plans: 0})), pieces, agents: []};
      graphLayout(data);
      const started = performance.now();
      const layout = graphLayout(data);
      const ms = performance.now() - started;
      return {ms, nodes: layout.nodes.length};
    })()"""
    found = run_graph(tmp_path, code)
    assert found["nodes"] == 2000 and found["ms"] < 150


@NODE
def test_the_graph_view_draws_states_rings_agents_and_escapes_the_titles(tmp_path):
    data = work()
    code = f"""(() => {{
      const data = {json.dumps(data)};
      return renderGraph(data, graphLayout(data));
    }})()"""
    svg = run_graph(tmp_path, code)
    for state in ("working", "in-review", "waiting", "blocked", "done", "failed", "cancelled", "starting", "ghost"):
        assert f'class="g-node g-{state}' in svg
    assert svg.count('class="g-arc') == 2  # #5's review and fix, round its dot
    ring = run_graph(tmp_path, "graphArc(10, 20, 0, 1)")  # one stage: the whole ring, never an arc whose ends meet
    assert ring == "M10.0,11.5 A8.5,8.5 0 1,1 10.0,28.5 A8.5,8.5 0 1,1 10.0,11.5"
    assert svg.count('class="g-badge"') == 4  # two on their work, two in the dock
    assert "Fix &lt;b&gt;x&lt;/b&gt;" in svg and "<b>x" not in svg
    assert ">#1 ↗</text>" in svg and "across areas: work here waits for it</title>" in svg  # the ghost of #1
    assert "loss<tspan" in svg and "5 finished" in svg and 'old<tspan class="g-counts"> · nothing going on' in svg
    assert 'marker-end="url(#g-arrow)"' in svg and 'class="g-now"' in svg and 'class="g-bracket"' in svg
    assert 'data-fit="' in svg and 'data-live="' in svg and 'href="#/u/planner-1"' in svg
    live = svg.split('data-live="')[1].split('"')[0].split()
    assert f'style="aspect-ratio:{live[2]}/{live[3]}"' in svg  # as tall as the view it opens on needs, no empty band


def test_every_page_has_the_graph_tab_script_and_styles():
    html = page("site.html", refresh="5", base="")
    assert "async function viewGraph()" in html and ".g-now {" in html
    assert 'if (parts[0] === "graph") return viewGraph();' in html  # #/graph/all of before too


@NODE
def test_a_small_graph_is_not_blown_up_and_its_view_keeps_the_counts_of_the_finished_work(tmp_path):
    data = {"areas": AREAS[:2], "pieces": [finished(1, 10.0), piece(2)], "agents": []}
    code = f"""(() => {{
      const layout = graphLayout({json.dumps(data)});
      return {{live: layout.live, box: layout.box, named: layout.named}};
    }})()"""
    found = run_graph(tmp_path, code)
    assert found["live"][2] >= 720 and found["box"][2] >= 720  # a view as wide as a card, at least
    label = len("1 finished") * found["named"] * 0.56  # right-aligned just left of the now line
    assert found["live"][0] <= -18 - label
