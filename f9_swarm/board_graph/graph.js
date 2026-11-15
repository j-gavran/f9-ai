// The Graph tab: the work of the subforum as a graph, from the hub's work graph (/api/graph). A piece of work, a task
// of work with its reviews, decision, fixes and answers, is a dot, ringed by what followed it; an arrow joins it to
// each piece that waits for it, a dotted line to each piece split off it. Each area is a band. A dashed line, now,
// splits the bands: on its left the finished work, the latest nearest the line; on its right the work going on.
// In a band, the pieces that waits and splits join form a part, which hangs down from the pieces it starts from: a
// piece sits a step below the input it waited for longest, and the pieces that follow one piece side by side, so
// that no two nodes meet. The parts fill shelves outward from the line. The layout is a function of the work alone:
// the same work is drawn the same way.
const GRAPH_STEP = 40;  // px down from a piece to those that follow it
const GRAPH_ACROSS = 24;  // px between two pieces side by side
const GRAPH_TILE = 20;  // px between two lines of a fan
const GRAPH_FAN = 12;  // a piece followed by more pieces than this has them on lines of this many, behind a bracket
const GRAPH_GAP = 36;  // px between two parts, and from the now line
const GRAPH_SHELF = 22;  // px between two shelves of parts
const GRAPH_ASPECT = 1.8;  // how much wider than tall the graph is laid out
const GRAPH_VIEW = 720;  // px a view is wide at least, so that a small graph is not blown up to fill the card
const GRAPH_DOT = 5.5;
const GRAPH_RING = 8.5;  // the ring of a piece's reviews, opinions, decision, fixes and answers
const GRAPH_BADGE = 4.5;  // an agent on the piece it works on
const GRAPH_STAGES = {review: "review", opinion: "second opinion", decide: "decision", revise: "fix", answer: "answer"};
const GRAPH_COUNTS = [["working", ["starting", "working"]], ["in review", ["in review"]], ["ready", ["ready"]],
  ["waiting", ["waiting"]], ["blocked", ["blocked"]]];  // what a band's header counts of its work going on
const GRAPH_DOCK = [["planning", ["lead", "dispatch"]], ["on the board", ["discuss", "reply", "check", "brief", "summary"]],
  ["idle", [null]]];  // the agents on no piece of work, by what they do
let graphBox = null;  // the part of the graph in view, as panned and zoomed: null for the work going on
let graphChains = {up: new Map(), down: new Map(), same: new Map()};  // of the graph drawn last: a pointer lights a chain

// The parts of the band of area number `band`, from its pieces `own`: the pieces joined by waits and splits, with a
// ghost for each piece of another area that one of them waits for or was split off.
function graphParts(own, byId, band) {
  const nodes = new Map();
  for (const piece of own) nodes.set(String(piece.id), {key: String(piece.id), id: piece.id, piece, ghost: false});
  const links = [];
  const seen = new Set();
  for (const piece of own) {
    const inputs = piece.waits.map((wait) => ({on: wait.on, kind: "wait", state: wait.state}));
    if (piece.split !== null) inputs.push({on: piece.split, kind: "split", state: "met"});
    for (const input of inputs) {
      const other = byId.get(input.on);
      if (!other || other.id === piece.id) continue;
      const from = other.area === piece.area ? String(other.id) : `g${other.id}:${band}`;
      if (seen.has(`${from}>${piece.id}`)) continue;  // split off the piece it waits for: the wait says it
      seen.add(`${from}>${piece.id}`);
      if (!nodes.has(from)) nodes.set(from, {key: from, id: other.id, piece: other, ghost: true});
      links.push({a: from, b: String(piece.id), kind: input.kind, state: input.state});
    }
  }
  const top = new Map([...nodes.keys()].map((key) => [key, key]));
  const find = (key) => {
    while (top.get(key) !== key) {
      top.set(key, top.get(top.get(key)));
      key = top.get(key);
    }
    return key;
  };
  for (const link of links) top.set(find(link.a), find(link.b));
  const parts = new Map();
  for (const node of nodes.values()) {
    const key = find(node.key);
    if (!parts.has(key)) parts.set(key, {nodes: [], links: []});
    parts.get(key).nodes.push(node);
  }
  for (const link of links) parts.get(find(link.a)).links.push(link);
  return [...parts.values()].map(graphPlace);
}

// Places for the nodes of `part`, from 0, 0: the rank of a node is the longest path to it, so that it sits a step
// below its parent, the input of highest rank; the pieces that follow a parent sit side by side under it, each with
// the width of its own subtree, so that no two nodes meet. More than GRAPH_FAN of them fill lines behind a bracket,
// which one arrow joins the parent to.
function graphPlace(part) {
  const nodes = [...part.nodes].sort((a, b) => a.id - b.id || Number(b.ghost) - Number(a.ghost));
  const byKey = new Map(nodes.map((node) => [node.key, node]));
  const inputs = new Map(nodes.map((node) => [node.key, []]));
  for (const link of part.links) inputs.get(link.b).push(byKey.get(link.a));
  const children = new Map(nodes.map((node) => [node.key, []]));
  const ranked = new Set();
  const roots = [];
  for (const node of nodes) {
    let parent = null;
    for (const input of inputs.get(node.key)) {
      if (!ranked.has(input.key)) continue;  // a later piece: rewired, it gives no rank
      if (!parent || input.rank > parent.rank || (input.rank === parent.rank && input.id < parent.id)) parent = input;
    }
    node.rank = parent ? parent.rank + 1 : 0;
    if (parent) children.get(parent.key).push(node);
    else roots.push(node);
    ranked.add(node.key);
  }
  // The block of the subtree of `node`: the places of its nodes and brackets, across (in pieces) and down (in px)
  // from the node, how many pieces wide it is and how far down it reaches.
  const block = (node) => {
    const kids = children.get(node.key);
    const found = {places: [[node, 0, 0]], brackets: [], wide: 1, deep: 0};
    if (!kids.length) return found;
    const blocks = kids.map(block);
    const put = (inner, across, down) => {
      for (const [other, x, y] of inner.places) found.places.push([other, x + across, y + down]);
      for (const bracket of inner.brackets) {
        found.brackets.push({...bracket, left: bracket.left + across, right: bracket.right + across, y: bracket.y + down});
      }
    };
    if (kids.length <= GRAPH_FAN) {
      let across = 0;
      for (const inner of blocks) {
        put(inner, across, GRAPH_STEP);
        across += inner.wide;
        found.deep = Math.max(found.deep, inner.deep + GRAPH_STEP);
      }
      found.wide = across;
      return found;
    }
    const most = Math.max(GRAPH_FAN, ...blocks.map((inner) => inner.wide));
    let down = GRAPH_STEP, used = 0, deep = 0;
    for (const inner of blocks) {
      if (used && used + inner.wide > most) {
        down += deep + GRAPH_TILE;
        used = deep = 0;
      }
      put(inner, used, down);
      inner.places[0][0].fan = node.key;
      for (const [other] of inner.places) if (!children.get(other.key).length) other.tight = true;  // no room for its id
      used += inner.wide;
      deep = Math.max(deep, inner.deep);
      found.wide = Math.max(found.wide, used);
    }
    found.deep = down + deep;
    found.brackets.push({from: node.key, left: 0, right: found.wide - 1, y: GRAPH_STEP - 13});
    return found;
  };
  part.brackets = [];
  let across = 0, deep = 0;
  for (const root of roots) {
    const found = block(root);
    const down = root.rank * GRAPH_STEP;
    for (const [node, x, y] of found.places) {
      node.x = (across + x + 0.5) * GRAPH_ACROSS;
      node.y = down + y + GRAPH_RING + GRAPH_BADGE;  // with room above for its agents
    }
    for (const bracket of found.brackets) {
      part.brackets.push({...bracket, left: (across + bracket.left + 0.5) * GRAPH_ACROSS,
        right: (across + bracket.right + 0.5) * GRAPH_ACROSS, y: down + bracket.y + GRAPH_RING + GRAPH_BADGE});
    }
    across += found.wide;
    deep = Math.max(deep, down + found.deep);
  }
  const own = nodes.filter((node) => !node.ghost);
  part.nodes = nodes;
  part.width = across * GRAPH_ACROSS;
  part.height = deep + 2 * (GRAPH_RING + GRAPH_BADGE) + 8;  // and room below for its ids
  part.finished = own.every((node) => node.piece.phase === "finished");
  part.ended = Math.max(...own.map((node) => node.piece.ended || 0));
  part.first = Math.min(...own.map((node) => node.id));
  return part;
}

// The parts of one side of a band on shelves up to `wide` px wide, from the now line outward: to the right with
// `side` 1, to the left with -1; two lone pieces side by side closer than two parts. Each part gets its place;
// return how wide and tall the side is.
function graphShelves(parts, wide, side) {
  const shelves = [];
  let shelf = null;
  for (const part of parts) {
    const last = shelf && shelf.parts[shelf.parts.length - 1];
    const gap = last && last.nodes.length === 1 && part.nodes.length === 1 ? GRAPH_ACROSS / 2 : GRAPH_GAP;
    if (!shelf || (shelf.used && shelf.used + gap + part.width > wide)) {
      shelf = {parts: [], used: 0, height: 0};
      shelves.push(shelf);
    }
    const out = shelf.used ? shelf.used + gap : 0;
    part.left = side > 0 ? GRAPH_GAP + out : -GRAPH_GAP - out - part.width;
    shelf.used = out + part.width;
    shelf.height = Math.max(shelf.height, part.height);
    shelf.parts.push(part);
  }
  let y = 0;
  for (const found of shelves) {
    for (const part of found.parts) part.top = y;
    y += found.height + GRAPH_SHELF;
  }
  return {width: shelves.length ? GRAPH_GAP + Math.max(...shelves.map((found) => found.used)) : 0, height: Math.max(0, y - GRAPH_SHELF)};
}

// The layout of the work graph `data` of /api/graph: the bands of its areas, the places of its pieces of work, their
// edges, and the agents on no piece in a dock above the bands; the box of it all, that of the work going on, and the
// size of the headers, which grows with the graph, so that they stay legible when it all fits. The graph is about
// GRAPH_ASPECT times as wide as tall, each side of the line as wide as its share of the work, in steps that change
// only now and then, so that the parts keep their places as the work goes on.
function graphLayout(data) {
  const byId = new Map(data.pieces.map((piece) => [piece.id, piece]));
  const bands = data.areas.map((area, index) => {
    const own = data.pieces.filter((piece) => piece.area === area.name);
    const parts = graphParts(own, byId, index);
    const counts = {};
    for (const piece of own) counts[piece.state] = (counts[piece.state] || 0) + 1;
    return {area, parts, done: parts.filter((part) => part.finished).sort((a, b) => b.ended - a.ended || a.first - b.first),
      going: parts.filter((part) => !part.finished).sort((a, b) => a.first - b.first),
      finished: own.filter((piece) => piece.phase === "finished").length,
      counts: GRAPH_COUNTS.map(([name, states]) => [name, states.reduce((sum, state) => sum + (counts[state] || 0), 0)]).filter(([, count]) => count)};
  });
  const area = (parts) => parts.reduce((sum, part) => sum + (part.width + GRAPH_GAP) * (part.height + GRAPH_SHELF), 0);
  const left = bands.reduce((sum, band) => sum + area(band.done), 0), right = bands.reduce((sum, band) => sum + area(band.going), 0);
  const wide = Math.max(720, 240 * Math.ceil(Math.sqrt((left + right) * GRAPH_ASPECT) / 240));
  const share = right ? Math.min(7, Math.max(1, Math.round((8 * right) / (left + right)))) / 8 : 0;  // the right side's
  for (const band of bands) {
    const done = graphShelves(band.done, Math.max(wide * (1 - share), ...band.done.map((part) => part.width)), -1);
    const going = graphShelves(band.going, Math.max(wide * share, ...band.going.map((part) => part.width)), 1);
    band.left = done.width;
    band.right = going.width;
    band.height = Math.max(GRAPH_SHELF, done.height, going.height);
  }
  const tall = bands.reduce((sum, band) => sum + band.height + 3 * GRAPH_SHELF, 0);
  const named = Math.max(12, Math.min(48, Math.round(Math.max(wide, tall) / 70)));
  const docked = data.agents.filter((agent) => agent.piece === null);
  const dock = [];
  let y = 0;
  for (const [label, kinds] of GRAPH_DOCK) {
    const agents = docked.filter((agent) => kinds.includes(agent.kind) || (kinds.includes(null) && !GRAPH_DOCK.some(([, others]) => others.includes(agent.kind))));
    if (!agents.length) continue;
    dock.push({label, agents, y: y + named / 2});
    y += named * 1.4;
  }
  if (dock.length) y += named / 2;
  const nodes = [], links = [], brackets = [];
  for (const band of bands) {
    band.top = y;
    const body = y + named * 1.6;
    for (const part of [...band.done, ...band.going]) {
      for (const node of part.nodes) {
        node.x += part.left;
        node.y += body + part.top;
        nodes.push(node);
      }
      const byKey = new Map(part.nodes.map((node) => [node.key, node]));
      for (const link of part.links) {
        const b = byKey.get(link.b);
        links.push({...link, from: byKey.get(link.a), to: b, fanned: b.fan === link.a});
      }
      for (const bracket of part.brackets) {
        brackets.push({...bracket, from: byKey.get(bracket.from), left: bracket.left + part.left, right: bracket.right + part.left, y: bracket.y + body + part.top});
      }
    }
    y = body + band.height + named;
  }
  const said = (band) => (band.area.name || "across areas").length + band.counts.reduce((sum, [name, count]) => sum + name.length + String(count).length + 4, 0);
  const leftmost = Math.max(...bands.map((band) => Math.max(band.left, band.finished ? (String(band.finished).length + 11) * named * 0.56 : 0)), named * 4);
  const rightmost = Math.max(...bands.map((band) => Math.max(band.right, said(band) * named * 0.56 + GRAPH_GAP)), named * 18,
    ...dock.map((row) => (row.label.length + 2 + row.agents.length * 1.2) * named));
  const height = Math.max(y, 120) + 12;
  const span = leftmost + rightmost + 24;  // all of it, around its middle when it is narrower than a view
  const box = [-leftmost - 12 - Math.max(0, GRAPH_VIEW - span) / 2, -12, Math.max(span, GRAPH_VIEW), height];
  const finished = Math.max(0, ...bands.map((band) => (band.finished ? (String(band.finished).length + 9) * named * 0.56 : 0)));
  const from = -finished - GRAPH_GAP / 2 - 6;  // the work going on, with the counts of the finished work left of the line
  const live = bands.some((band) => band.going.length) ? [from, -12, Math.max(rightmost + GRAPH_GAP + 12 - from, GRAPH_VIEW), height] : box;
  return {bands, nodes, links, brackets, dock, named, box, live, bottom: y};
}

// An arc of the ring round a dot at `x`, `y`: part `index` of `count`, with a gap between two parts; the whole ring,
// as two halves, for one part alone: an arc whose ends meet draws nothing, or a dot.
function graphArc(x, y, index, count) {
  const point = (angle) => `${(x + GRAPH_RING * Math.cos(angle)).toFixed(1)},${(y + GRAPH_RING * Math.sin(angle)).toFixed(1)}`;
  if (count === 1) return `M${point(-Math.PI / 2)} A${GRAPH_RING},${GRAPH_RING} 0 1,1 ${point(Math.PI / 2)} A${GRAPH_RING},${GRAPH_RING} 0 1,1 ${point(-Math.PI / 2)}`;
  const start = -Math.PI / 2 + (index * 2 * Math.PI) / count + 0.25;
  const end = -Math.PI / 2 + ((index + 1) * 2 * Math.PI) / count - 0.25;
  return `M${point(start)} A${GRAPH_RING},${GRAPH_RING} 0 ${end - start > Math.PI ? 1 : 0},1 ${point(end)}`;
}

// What a pointer at piece `piece` reads: its title, what it is and how far, what it waits for, and what followed it.
function graphTitle(piece) {
  const said = [`#${piece.id} ${piece.title}`, `${piece.kind}${piece.role ? ` for the ${piece.role}` : ""}, ${piece.state}${piece.assignee ? `, ${piece.assignee}` : ""}`];
  if (piece.waits.length) said.push(`waits for ${piece.waits.map((wait) => `#${wait.on} (${wait.state})`).join(", ")}`);
  if (piece.split !== null) said.push(`split off #${piece.split}`);
  for (const stage of piece.stages) said.push(`${GRAPH_STAGES[stage.kind] || stage.kind} #${stage.id}${stage.assignee ? ` by ${stage.assignee}` : ""}: ${stage.status}`);
  return esc(said.join("\n"));
}

// An agent's badge: its initials in a small disc, at `x`, `y`.
function graphBadge(agent, x, y, r) {
  return `<g class="g-badge"><title>${esc(agent.name)} (${esc(agent.role || "agent")})</title><circle cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="${r}"/>`
    + `<text x="${x.toFixed(1)}" y="${(y + r * 0.42).toFixed(1)}" style="font-size:${(r * 1.15).toFixed(1)}px">${esc(initials(agent.name))}</text></g>`;
}

function renderGraph(data, layout) {
  const named = layout.named;
  const areaName = (name) => name || "across areas";
  const working = new Map();  // a piece to the agents that work on it
  for (const agent of data.agents) {
    if (agent.piece === null) continue;
    if (!working.has(agent.piece)) working.set(agent.piece, []);
    working.get(agent.piece).push(agent);
  }
  const bands = layout.bands.map((band, index) => {
    const lead = band.area.lead ? `, led by ${band.area.lead}` : "";
    const plans = band.area.plans ? `, planned ${band.area.plans} times` : "";
    const counts = band.counts.map(([name, count]) => `${count} ${name}`).join(" · ") || "nothing going on";
    const y = band.top + named;
    return `${index ? `<line class="g-rule" x1="${layout.box[0]}" x2="${layout.box[0] + layout.box[2]}" y1="${band.top - named / 2}" y2="${band.top - named / 2}"/>` : ""}
      <text class="g-area" x="${GRAPH_GAP / 2}" y="${y}" style="font-size:${named}px"><title>${esc(areaName(band.area.name))}${esc(lead)}${esc(plans)}</title>${esc(areaName(band.area.name))}<tspan class="g-counts"> · ${esc(counts)}</tspan></text>
      ${band.finished ? `<text class="g-counts" x="${-GRAPH_GAP / 2}" y="${y}" text-anchor="end" style="font-size:${named}px">${band.finished} finished</text>` : ""}`;
  }).join("");
  const top = layout.dock.length ? layout.dock[layout.dock.length - 1].y + named / 2 : -6;
  const now = `<line class="g-now" x1="0" x2="0" y1="${top}" y2="${layout.bottom}"/>`;
  const curve = (x1, y1, x2, y2) => {
    const bend = Math.max(8, (y2 - y1) / 2);
    return `M${x1.toFixed(1)},${y1.toFixed(1)} C${x1.toFixed(1)},${(y1 + bend).toFixed(1)} ${x2.toFixed(1)},${(y2 - bend).toFixed(1)} ${x2.toFixed(1)},${y2.toFixed(1)}`;
  };
  const edges = layout.links.filter((link) => !link.fanned).map((link) => {
    const a = link.from, b = link.to;
    const holds = link.kind === "wait" && link.state !== "met";
    return `<path class="g-edge g-${link.kind}${holds ? " g-holds" : ""}${link.state === "blocked" ? " g-lost" : ""}" data-a="${esc(a.key)}" data-b="${esc(b.key)}"`
      + ` d="${curve(a.x, a.y + GRAPH_DOT, b.x, b.y - GRAPH_DOT - 2)}"${link.kind === "wait" ? ' marker-end="url(#g-arrow)"' : ""}/>`;
  }).join("");
  const brackets = layout.brackets.map((bracket) => {
    const a = bracket.from, y = bracket.y, middle = (bracket.left + bracket.right) / 2;
    return `<path class="g-bracket" data-a="${esc(a.key)}" d="M${bracket.left - 9},${y + 5} V${y} H${bracket.right + 9} V${y + 5}"/>`
      + `<path class="g-edge g-wait g-fan" data-a="${esc(a.key)}" data-b="${esc(a.key)}" d="${curve(a.x, a.y + GRAPH_DOT, middle, y - 2)}" marker-end="url(#g-arrow)"/>`;
  }).join("");
  const corners = [[1, -1], [-1, -1], [1, 1], [-1, 1]];  // above first: below are the ids
  const far = (GRAPH_RING + GRAPH_BADGE - 1) / Math.SQRT2;
  const nodes = layout.nodes.map((node) => {
    const piece = node.piece, x = node.x, y = node.y;
    const href = piece.post ? `#/p/${piece.post}` : "#/tasks/all";
    const at = `cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="${GRAPH_DOT}"`;
    const label = (text) => `<text class="g-label" x="${x.toFixed(1)}" y="${(y + GRAPH_RING + 8).toFixed(1)}" text-anchor="middle">${text}</text>`;
    if (node.ghost) {
      return `<a class="g-node g-ghost" href="${href}" data-key="${esc(node.key)}"><title>${graphTitle(piece)}\n${piece.area ? `in ${esc(piece.area)}` : "across areas"}: work here waits for it</title>`
        + `<circle class="g-dot" ${at}/>${label(`#${piece.id} ↗`)}</a>`;
    }
    const d = GRAPH_DOT * 0.55;
    const mark = piece.state === "failed" ? `<path class="g-mark" d="M${(x - d).toFixed(1)},${(y - d).toFixed(1)} L${(x + d).toFixed(1)},${(y + d).toFixed(1)} M${(x - d).toFixed(1)},${(y + d).toFixed(1)} L${(x + d).toFixed(1)},${(y - d).toFixed(1)}"/>`
      : piece.state === "cancelled" ? `<path class="g-mark" d="M${(x - d).toFixed(1)},${(y + d).toFixed(1)} L${(x + d).toFixed(1)},${(y - d).toFixed(1)}"/>` : "";
    const ring = piece.stages.map((stage, index) => `<path class="g-arc g-a-${esc(stage.status)}" d="${graphArc(x, y, index, piece.stages.length)}"/>`).join("");
    const agents = working.get(piece.id) || [];
    const shown = agents.slice(0, agents.length > 4 ? 3 : 4);
    const badges = shown.map((agent, index) => graphBadge(agent, x + corners[index][0] * far, y + corners[index][1] * far, GRAPH_BADGE)).join("")
      + (agents.length > 4 ? `<text class="g-more" x="${(x - far).toFixed(1)}" y="${(y + far + 2).toFixed(1)}" text-anchor="middle">+${agents.length - 3}</text>` : "");
    const state = piece.state.replace(" ", "-");
    return `<a class="g-node g-${esc(state)}${piece.phase === "finished" ? " g-finished" : ""}" href="${href}" data-key="${esc(node.key)}"><title>${graphTitle(piece)}</title>`
      + `${ring}<circle class="g-dot" ${at}/>${mark}${node.tight ? "" : label(`#${piece.id}`)}${badges}</a>`;
  }).join("");
  const r = Math.round(named * 0.45);
  const dock = layout.dock.map((row) => {
    const label = `<text class="g-counts" x="${GRAPH_GAP / 2}" y="${(row.y + named * 0.35).toFixed(1)}" style="font-size:${named}px">${esc(row.label)}</text>`;
    const start = GRAPH_GAP / 2 + named * (row.label.length * 0.56 + 1);
    return label + row.agents.map((agent, index) => `<a href="#/u/${encodeURIComponent(agent.name)}">${graphBadge(agent, start + index * named * 1.15, row.y, r)}</a>`).join("");
  }).join("");
  graphChains = graphChainsOf(layout);
  const box = graphBox || layout.live;
  const [, , wide, tall] = layout.live;  // the shape of the view it opens on, which the svg takes, within its limits
  const defs = '<defs><marker id="g-arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M0,1 L9,5 L0,9 z"/></marker></defs>';
  return `<svg class="task-graph" id="task-graph" style="aspect-ratio:${Math.round(wide)}/${Math.round(tall)}" viewBox="${box.map((value) => Math.round(value)).join(" ")}" data-fit="${layout.box.map((value) => Math.round(value)).join(" ")}" data-live="${layout.live.map((value) => Math.round(value)).join(" ")}" role="img" aria-label="The work of the subforum">${defs}${bands}${now}${edges}${brackets}${nodes}<g class="g-dock">${dock}</g></svg>`;
}

// The links up and down from each node of `layout`, and the nodes that stand for the same piece, a ghost and the piece.
function graphChainsOf(layout) {
  const chains = {up: new Map(), down: new Map(), same: new Map()};
  const add = (map, key, value) => {
    if (!map.has(key)) map.set(key, []);
    map.get(key).push(value);
  };
  for (const link of layout.links) {
    add(chains.down, link.from.key, link.to.key);
    add(chains.up, link.to.key, link.from.key);
  }
  for (const node of layout.nodes) {
    if (!node.ghost) continue;
    add(chains.same, node.key, String(node.id));
    add(chains.same, String(node.id), node.key);
  }
  return chains;
}

// The keys of the chain through node `key`: what it builds on, up, and what builds on it, down.
function graphChain(key) {
  const found = new Set([key]);
  for (const way of [graphChains.up, graphChains.down]) {
    const todo = [key];
    const seen = new Set([key]);
    while (todo.length) {
      const at = todo.pop();
      for (const next of [...(way.get(at) || []), ...(graphChains.same.get(at) || [])]) {
        if (seen.has(next)) continue;
        seen.add(next);
        found.add(next);
        todo.push(next);
      }
    }
  }
  return found;
}

// Zooming with the wheel around the pointer, moving by dragging, All for it all and Going on for the work going on:
// the part in view stays through refreshes. A pointer at a piece lights its chain up and down; zoomed in, the ids show.
function mountGraph() {
  const svg = document.getElementById("task-graph");
  if (!svg) return;
  const box = () => svg.getAttribute("viewBox").split(" ").map(Number);
  const near = () => {  // the scale it is drawn at: the box fits the svg, its shape kept
    const rect = svg.getBoundingClientRect(), [, , w, h] = box();
    svg.classList.toggle("g-near", Math.min(rect.width / w, rect.height / h) >= 1.1);
  };
  const set = (value) => {
    graphBox = value;
    svg.setAttribute("viewBox", value.map((part) => Math.round(part * 10) / 10).join(" "));
    near();
  };
  svg.addEventListener("wheel", (event) => {
    event.preventDefault();
    const [x, y, w, h] = box(), rect = svg.getBoundingClientRect();
    const scale = event.deltaY > 0 ? 1.15 : 1 / 1.15;
    const px = x + ((event.clientX - rect.left) / rect.width) * w, py = y + ((event.clientY - rect.top) / rect.height) * h;
    set([px - (px - x) * scale, py - (py - y) * scale, w * scale, h * scale]);
  }, {passive: false});
  let drag = null;
  svg.addEventListener("pointerdown", (event) => {
    if (event.target.closest(".g-node, .g-dock a")) return;
    drag = {x: event.clientX, y: event.clientY, box: box()};
    svg.setPointerCapture(event.pointerId);
  });
  svg.addEventListener("pointermove", (event) => {
    if (!drag) return;
    const rect = svg.getBoundingClientRect(), [x, y, w, h] = drag.box;
    set([x - ((event.clientX - drag.x) / rect.width) * w, y - ((event.clientY - drag.y) / rect.height) * h, w, h]);
  });
  svg.addEventListener("pointerup", () => { drag = null; });
  for (const name of ["fit", "live"]) {
    document.querySelector(`[data-graph-${name}]`)?.addEventListener("click", () => set(svg.dataset[name].split(" ").map(Number)));
  }
  svg.addEventListener("mouseover", (event) => {
    for (const element of svg.querySelectorAll(".g-hl")) element.classList.remove("g-hl");
    const node = event.target.closest(".g-node");
    svg.classList.toggle("g-focus", Boolean(node));
    if (!node) return;
    const chain = graphChain(node.dataset.key);
    for (const key of chain) svg.querySelector(`.g-node[data-key="${CSS.escape(key)}"]`)?.classList.add("g-hl");
    for (const edge of svg.querySelectorAll(".g-edge, .g-bracket")) {
      if (chain.has(edge.dataset.a) && chain.has(edge.dataset.b || edge.dataset.a)) edge.classList.add("g-hl");
    }
  });
  svg.addEventListener("mouseleave", () => svg.classList.remove("g-focus"));
  near();
}

// A swatch of the legend: a small drawing of `inner`, 24 by 16 px.
function graphSwatch(inner) {
  return `<svg class="g-swatch" width="24" height="16" viewBox="-12 -8 24 16" aria-hidden="true">${inner}</svg>`;
}

async function viewGraph() {
  const data = await api("/api/graph");
  const layout = graphLayout(data);
  mounts.push(mountGraph);
  const dot = (state, extra = "") => graphSwatch(`<g class="g-node g-${state}"><circle class="g-dot" r="${GRAPH_DOT}"/>${extra}</g>`);
  const chips = [
    [dot("working"), "working"], [dot("in-review"), "in review"], [dot("done"), "done"],
    [dot("failed", '<path class="g-mark" d="M-3,-3 L3,3 M-3,3 L3,-3"/>'), "failed"], [dot("cancelled", '<path class="g-mark" d="M-3,3 L3,-3"/>'), "cancelled"],
    [dot("ready"), "ready to start"], [dot("waiting"), "waiting for its inputs"], [dot("blocked"), "blocked: an input failed"],
    [graphSwatch(`<g class="g-node g-working"><path class="g-arc g-a-done" d="${graphArc(0, 0, 0, 2)}"/><path class="g-arc g-a-working" d="${graphArc(0, 0, 1, 2)}"/><circle class="g-dot" r="${GRAPH_DOT}"/></g>`), "its reviews, decision and fixes"],
    [graphSwatch(graphBadge({name: "worker-1", role: ""}, 0, 0, 6)), "an agent on it"],
    [graphSwatch('<g class="g-node g-ghost"><circle class="g-dot" r="5.5"/></g>'), "from another area"],
    [graphSwatch('<path class="g-edge g-wait g-holds" d="M-11,0 H8" marker-end="url(#g-arrow)"/>'), "waits for: bold until it reported"],
    [graphSwatch('<path class="g-edge g-split" d="M-11,0 H10"/>'), "split off"],
  ];
  const legend = chips.map(([swatch, label]) => `<span>${swatch}${esc(label)}</span>`).join("");
  const empty = data.pieces.length ? "" : '<p class="empty">No work yet: the Admin plans it as the subforum starts.</p>';
  return `<div class="card"><h3>The work</h3><div class="legend g-legend">${legend}</div>
    <div class="g-tools"><button type="button" class="quiet" data-graph-live>Going on</button><button type="button" class="quiet" data-graph-fit>All</button>
    <span class="meta">finished work left of the dashed line, the latest nearest it; scroll to zoom, drag to move; point at a piece for its chain, click it for its thread</span></div>
    ${empty}${renderGraph(data, layout)}</div>`;
}
