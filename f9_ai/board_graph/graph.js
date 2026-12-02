// The Graph tab: the work of the subforum from the top down, from the hub's work graph (/api/graph). A piece of work,
// a task of work with its reviews, decision, fixes and answers, is a box with its number, how far it is, its title
// and the agents on it, and a bar of its reviews, decision and fixes. A piece sits below the pieces it waits for,
// with an arrow from each, and below the piece it was split off, with a dotted line. Each area is a band of its own.
// Going on shows the work not finished, with the pieces it waits for or was split off; All work shows all of it.
// In a band, the pieces that arrows join make a part, laid out in rows: the rows are ordered to cross few arrows, a
// long arrow bends round the rows it passes, and more than GRAPH_FAN pieces that follow one piece and lead nowhere
// are tiles under it. The parts with work going on come first. The layout is a function of the work alone: the same
// work is drawn the same way.
const GRAPH_W = 164;  // px a piece's box is wide
const GRAPH_H = 56;  // and tall: its number and state, two lines of its title, the bar of its reviews
const GRAPH_CHARS = 25;  // characters a line of a box holds
const GRAPH_GHOST_H = 26;  // the box of the pieces of another area that work of the band waits for
const GRAPH_GAP = 18;  // px between two boxes side by side
const GRAPH_ROW = 44;  // px between two rows, where the arrows run
const GRAPH_TILE = 10;  // px between two lines of tiles
const GRAPH_FAN = 6;  // more pieces than this that follow one piece and lead nowhere are tiles under it
const GRAPH_TILES = 5;  // tiles on a line
const GRAPH_BEND = 6;  // px a long arrow takes in a row it passes
const GRAPH_PORT = 12;  // px between two arrows that meet a box
const GRAPH_PART = 40;  // px between two parts
const GRAPH_PAD = 14;  // px round a band's drawing
const GRAPH_SWEEPS = 12;  // passes that order the rows to cross fewer arrows
const GRAPH_SPREADS = 10;  // passes that set the boxes over and under what they join
const GRAPH_WIDE = 1400;  // px the parts of a band fill side by side, at least, before the next shelf
const GRAPH_STAGES = {review: "review", opinion: "second opinion", decide: "decision", revise: "fix", answer: "answer"};
const GRAPH_COUNTS = [["working", ["starting", "working"]], ["in review", ["in review"]], ["ready", ["ready"]],
  ["waiting", ["waiting"]], ["blocked", ["blocked"]]];  // what a band's header counts of its work going on
const GRAPH_DOCK = [["planning", ["lead", "dispatch", "tend"]], ["on the board", ["discuss", "reply", "check", "brief", "summary"]],
  ["idle", [null]]];  // the agents on no piece of work, by what they do
const GRAPH_WORSE = ["met", "waiting", "blocked"];  // how an input stands, from best to worst
let graphScale = 1;  // the zoom of the drawing, which stays through refreshes
const graphScrolled = new Map();  // where the drawing of each band was scrolled across, by mode and area
let graphChains = {up: new Map(), down: new Map(), same: new Map()};  // of the graph drawn last: a pointer lights a chain

// A heap of numbers, the least on top.
function graphHeap() {
  const items = [];
  return {
    get size() { return items.length; },
    push(value) {
      let at = items.push(value) - 1;
      while (at > 0 && items[(at - 1) >> 1] > value) {
        items[at] = items[(at - 1) >> 1];
        at = (at - 1) >> 1;
      }
      items[at] = value;
    },
    pop() {
      const top = items[0], last = items.pop();
      if (items.length) {
        let at = 0;
        for (;;) {
          let child = 2 * at + 1;
          if (child >= items.length) break;
          if (child + 1 < items.length && items[child + 1] < items[child]) child += 1;
          if (items[child] >= last) break;
          items[at] = items[child];
          at = child;
        }
        items[at] = last;
      }
      return top;
    },
  };
}

// The lines of `text` in a box: at most `count` of `size` characters, broken between words, the last cut with an
// ellipsis when the text goes on.
function graphLines(text, size, count) {
  const words = String(text ?? "").replace(/\s+/g, " ").trim().split(" ").filter(Boolean)
    .map((word) => (word.length > size ? `${word.slice(0, size - 1)}…` : word));
  const lines = [];
  let line = "";
  for (const word of words) {
    const next = line ? `${line} ${word}` : word;
    if (next.length <= size) {
      line = next;
      continue;
    }
    lines.push(line);
    line = word;
    if (lines.length === count) {
      const last = lines[count - 1];
      lines[count - 1] = `${last.length >= size ? last.slice(0, size - 1) : last}…`;
      return lines;
    }
  }
  if (line) lines.push(line);
  return lines;
}

// The band of area `area`, number `index`: its pieces of work shown, all of them or, going on, those not finished
// with the pieces they wait for; a ghost for each other area that one of them waits for, with those pieces of it;
// the arrows between them, going on those into the work not finished alone; and its counts.
function graphBand(area, index, pieces, byId, mode) {
  const own = pieces.filter((piece) => piece.area === area.name);
  const going = own.filter((piece) => piece.phase !== "finished");
  let shown = own;
  if (mode !== "all") {
    const kept = new Set(going.map((piece) => piece.id));
    for (const piece of going) for (const wait of piece.waits) kept.add(wait.on);
    shown = own.filter((piece) => kept.has(piece.id));
  }
  const nodes = new Map(), ghosts = new Map(), links = new Map();
  for (const piece of shown) nodes.set(String(piece.id), {key: String(piece.id), piece, w: GRAPH_W, h: GRAPH_H, index: piece.id});
  for (const piece of mode === "all" ? shown : going) {  // going on, the arrows into the work going on alone
    const inputs = piece.waits.map((wait) => ({on: wait.on, kind: "wait", state: wait.state}));
    if (piece.split !== null) inputs.push({on: piece.split, kind: "split", state: "met"});
    for (const input of inputs) {
      const other = byId.get(input.on);
      if (!other || other.id === piece.id) continue;
      let from = String(other.id);
      if (other.area !== piece.area) {
        from = `g${index}:${other.area}`;
        if (!ghosts.has(from)) ghosts.set(from, {key: from, ghost: true, area: other.area, members: [], w: 0, h: GRAPH_GHOST_H});
        const ghost = ghosts.get(from);
        if (!ghost.members.includes(other)) ghost.members.push(other);
      } else if (!nodes.has(from)) {
        continue;
      }
      const key = `${from}>${piece.id}`;
      const found = links.get(key);
      if (found) {  // split off a piece it waits for, or more pieces of one other area: one arrow, the worst
        found.state = GRAPH_WORSE[Math.max(GRAPH_WORSE.indexOf(found.state), GRAPH_WORSE.indexOf(input.state))];
        continue;
      }
      links.set(key, {a: from, b: String(piece.id), kind: input.kind, state: input.state});
    }
  }
  for (const ghost of ghosts.values()) {
    ghost.members.sort((a, b) => a.id - b.id);
    ghost.text = graphGhostText(ghost);
    ghost.w = Math.min(2 * GRAPH_W + GRAPH_GAP, Math.max(96, ghost.text.length * 6.1 + 20));
  }
  const counts = {};
  for (const piece of own) counts[piece.state] = (counts[piece.state] || 0) + 1;
  const order = [...ghosts.values()].sort((a, b) => a.key.localeCompare(b.key));
  return {
    area, nodes: [...order, ...nodes.values()], links: [...links.values()],
    counts: GRAPH_COUNTS.map(([name, states]) => [name, states.reduce((sum, state) => sum + (counts[state] || 0), 0)]).filter(([, count]) => count),
    finished: own.length - going.length, hidden: own.length - shown.length, total: own.length,
  };
}

// What the box of a ghost says: the area and the pieces of it that work here waits for, as many as fit.
function graphGhostText(ghost) {
  const head = `↗ ${ghost.area || "across areas"}:`;
  const ids = ghost.members.map((piece) => `t${piece.id}`);
  let text = `${head} ${ids.join(" ")}`;
  for (let shown = ids.length - 1; text.length > 52 && shown > 0; shown -= 1) {
    text = `${head} ${ids.slice(0, shown).join(" ")} +${ids.length - shown}`;
  }
  return text;
}

// The parts of a band, from its nodes and links: the nodes joined by links, each laid out in rows, and its nodes
// alone, as tiles.
function graphParts(nodes, links) {
  const top = new Map(nodes.map((node) => [node.key, node.key]));
  const find = (key) => {
    while (top.get(key) !== key) {
      top.set(key, top.get(top.get(key)));
      key = top.get(key);
    }
    return key;
  };
  for (const link of links) top.set(find(link.a), find(link.b));
  const groups = new Map();
  for (const node of nodes) {
    const key = find(node.key);
    if (!groups.has(key)) groups.set(key, {nodes: [], links: []});
    groups.get(key).nodes.push(node);
  }
  for (const link of links) groups.get(find(link.a)).links.push(link);
  const parts = [], alone = [];
  for (const group of groups.values()) {
    if (group.links.length) parts.push(graphRows(group.nodes, group.links));
    else alone.push(group.nodes[0]);
  }
  const done = (node) => Number(Boolean(node.piece && node.piece.phase === "finished"));
  alone.sort((a, b) => Number(Boolean(b.ghost)) - Number(Boolean(a.ghost)) || done(a) - done(b) || a.index - b.index);
  if (alone.length) parts.push(graphTiles(alone));
  return parts;
}

// A part of nodes that no link joins: tiles, GRAPH_TILES to a line.
function graphTiles(nodes) {
  const count = Math.min(nodes.length, GRAPH_TILES);
  const places = nodes.map((node, at) => {
    node.x = (at % count) * (GRAPH_W + GRAPH_GAP) + node.w / 2;
    node.y = Math.floor(at / count) * (GRAPH_H + GRAPH_TILE);
    return node;
  });
  const lines = Math.ceil(nodes.length / count);
  return {nodes: places, edges: [], fans: [], width: count * (GRAPH_W + GRAPH_GAP) - GRAPH_GAP,
    height: lines * (GRAPH_H + GRAPH_TILE) - GRAPH_TILE, tiles: true};
}

// A part laid out in rows, from the top down. The rank of a node is the longest path to it, and a node nothing
// links to sinks to just above the first it links to; more than GRAPH_FAN nodes that follow one node and lead
// nowhere make a fan of tiles under it; a link that passes rows bends in each. The rows are ordered by the mean place
// of what each node joins, down and up by turns, keeping the order that crosses the fewest links; then each node
// goes as near the middle of what it joins as the room in its row allows.
function graphRows(list, links) {
  const nodes = list.map((node, index) => Object.assign(node, {index, ups: [], downs: []}));
  const byKey = new Map(nodes.map((node) => [node.key, node]));
  const into = new Map(nodes.map((node) => [node.key, []])), out = new Map(nodes.map((node) => [node.key, []]));
  for (const link of links) {
    out.get(link.a).push(link);
    into.get(link.b).push(link);
  }
  // The fans: the nodes that follow one node alone and lead nowhere, more than GRAPH_FAN of them, as one node.
  const fans = [];
  for (const node of nodes) {
    const leaves = out.get(node.key).map((link) => byKey.get(link.b))
      .filter((other) => !other.ghost && into.get(other.key).length === 1 && !out.get(other.key).length);
    if (leaves.length <= GRAPH_FAN) continue;
    const count = Math.min(leaves.length, GRAPH_TILES), lines = Math.ceil(leaves.length / count);
    const fan = {key: `f:${node.key}`, fan: true, members: leaves, w: count * (GRAPH_W + GRAPH_GAP) - GRAPH_GAP + 2 * GRAPH_TILE,
      h: lines * (GRAPH_H + GRAPH_TILE) + GRAPH_TILE, ups: [], downs: []};
    const ways = out.get(node.key).filter((link) => leaves.includes(byKey.get(link.b)));
    const state = GRAPH_WORSE[Math.max(...ways.map((link) => GRAPH_WORSE.indexOf(link.state)))];
    fans.push({fan, from: node, link: {a: node.key, b: fan.key, kind: ways.some((link) => link.kind === "wait") ? "wait" : "split", state, fan}});
  }
  const fanned = new Set(fans.flatMap((found) => found.fan.members.map((leaf) => leaf.key)));
  const kept = nodes.filter((node) => !fanned.has(node.key));
  const keptLinks = links.filter((link) => !fanned.has(link.b));
  for (const found of fans) {
    found.fan.index = found.from.index + 0.5;
    kept.push(found.fan);
    keptLinks.push(found.link);
  }
  kept.sort((a, b) => a.index - b.index);
  kept.forEach((node, index) => { node.index = index; });
  const keyed = new Map(kept.map((node) => [node.key, node]));
  const intoKept = new Map(kept.map((node) => [node.key, []])), outKept = new Map(kept.map((node) => [node.key, []]));
  for (const link of keptLinks) {
    outKept.get(link.a).push(link);
    intoKept.get(link.b).push(link);
  }
  // A topological order, the earliest node first of those whose inputs are placed; in a loop, which the hub never
  // makes, the earliest node left goes next, and the links into it from nodes not placed give no rank.
  const left = new Map(kept.map((node) => [node.key, intoKept.get(node.key).length]));
  const heap = graphHeap();
  for (const node of kept) if (!left.get(node.key)) heap.push(node.index);
  const placed = new Map(), order = [];
  let next = 0;
  while (order.length < kept.length) {
    let index;
    if (heap.size) {
      index = heap.pop();
    } else {
      while (placed.has(kept[next].key)) next += 1;
      index = next;
    }
    const node = kept[index];
    if (placed.has(node.key)) continue;
    placed.set(node.key, order.length);
    order.push(node);
    for (const link of outKept.get(node.key)) {
      left.set(link.b, left.get(link.b) - 1);
      if (!left.get(link.b)) heap.push(keyed.get(link.b).index);
    }
  }
  const before = (link) => placed.get(link.a) < placed.get(link.b);
  for (const node of order) {
    node.rank = 0;
    for (const link of intoKept.get(node.key)) if (before(link)) node.rank = Math.max(node.rank, keyed.get(link.a).rank + 1);
  }
  for (let at = order.length - 1; at >= 0; at -= 1) {  // what nothing links to sinks to just above what it links to
    const node = order[at];
    const below = outKept.get(node.key).filter(before).map((link) => keyed.get(link.b).rank);
    if (below.length && !intoKept.get(node.key).some(before)) node.rank = Math.min(...below) - 1;
  }
  const ranks = [...new Set(order.map((node) => node.rank))].sort((a, b) => a - b);
  const renumber = new Map(ranks.map((rank, at) => [rank, at]));
  for (const node of kept) node.rank = renumber.get(node.rank);
  const rows = ranks.map(() => []);
  for (const node of kept) rows[node.rank].push(node);
  const edges = [];
  for (const link of keptLinks) {
    const a = keyed.get(link.a), b = keyed.get(link.b);
    const path = [a];
    if (b.rank > a.rank) {
      for (let rank = a.rank + 1; rank < b.rank; rank += 1) {
        const bend = {key: `${link.a}>${link.b}:${rank}`, bend: true, rank, w: GRAPH_BEND, h: 0, ups: [], downs: [], index: a.index + 0.5};
        rows[rank].push(bend);
        path.push(bend);
      }
    }
    path.push(b);
    if (b.rank > a.rank) {
      for (let at = 1; at < path.length; at += 1) {
        path[at - 1].downs.push(path[at]);
        path[at].ups.push(path[at - 1]);
      }
    }
    edges.push({link, path});
  }
  for (const row of rows) row.sort((p, q) => p.index - q.index);  // a long link's bends first by the node it leaves
  graphOrder(rows);
  graphSpreadRows(rows);
  // From the top: each row as tall as its tallest node, the rows GRAPH_ROW apart; the part from 0 across.
  let y = 0;
  for (const row of rows) {
    const tall = Math.max(0, ...row.map((node) => node.h));
    for (const node of row) {
      node.y = y;
      node.top = y;
      node.bottom = y + tall;
    }
    y += tall + GRAPH_ROW;
  }
  const lowest = Math.min(...kept.map((node) => node.x - node.w / 2), ...edges.flatMap((edge) => edge.path.map((node) => node.x)));
  const highest = Math.max(...kept.map((node) => node.x + node.w / 2), ...edges.flatMap((edge) => edge.path.map((node) => node.x)));
  for (const row of rows) for (const node of row) node.x -= lowest;
  const shown = [];
  const fanBoxes = [];
  for (const node of kept) {
    if (!node.fan) {
      shown.push(node);
      continue;
    }
    const count = Math.min(node.members.length, GRAPH_TILES);
    node.members.forEach((leaf, at) => {
      leaf.x = node.x - node.w / 2 + GRAPH_TILE + (at % count) * (GRAPH_W + GRAPH_GAP) + GRAPH_W / 2;
      leaf.y = node.y + GRAPH_TILE + Math.floor(at / count) * (GRAPH_H + GRAPH_TILE);
      leaf.tile = true;
      shown.push(leaf);
    });
    fanBoxes.push(node);
  }
  return {nodes: shown, edges, fans: fanBoxes, width: highest - lowest, height: y - GRAPH_ROW, rows: rows.length};
}

// The crossings of the links between each row and the next, counted with a Fenwick tree.
function graphCrossings(rows) {
  let total = 0;
  for (let rank = 0; rank + 1 < rows.length; rank += 1) {
    const pairs = [];
    for (const node of rows[rank]) for (const other of node.downs) pairs.push([node.pos, other.pos]);
    pairs.sort((a, b) => a[0] - b[0] || a[1] - b[1]);
    const size = rows[rank + 1].length, tree = new Array(size + 1).fill(0);
    pairs.forEach(([, at], seen) => {
      let below = 0;
      for (let i = at + 1; i > 0; i -= i & -i) below += tree[i];
      total += seen - below;
      for (let i = at + 1; i <= size; i += i & -i) tree[i] += 1;
    });
  }
  return total;
}

// The crossings of the links of `a` and `b`, side by side in a row with `a` on the left, with the rows over and under.
function graphPairCrossings(a, b) {
  let count = 0;
  for (const way of ["ups", "downs"]) for (const p of a[way]) for (const q of b[way]) if (p.pos > q.pos) count += 1;
  return count;
}

// Swap two nodes side by side while that crosses fewer links.
function graphTranspose(rows) {
  for (let round = 0, better = true; better && round < 8; round += 1) {
    better = false;
    for (const row of rows) {
      for (let at = 0; at + 1 < row.length; at += 1) {
        const a = row[at], b = row[at + 1];
        if (graphPairCrossings(b, a) >= graphPairCrossings(a, b)) continue;
        row[at] = b;
        row[at + 1] = a;
        b.pos = at;
        a.pos = at + 1;
        better = true;
      }
    }
  }
}

// Order the rows to cross few links: each row by the mean place of what its nodes join in the row before, down and
// up by turns, a node that joins nothing there keeping its place, then two side by side swapped while that crosses
// fewer; the order that crosses the fewest is kept.
function graphOrder(rows) {
  const number = () => rows.forEach((row) => row.forEach((node, at) => { node.pos = at; }));
  number();
  let best = rows.map((row) => [...row]), fewest = graphCrossings(rows);
  for (let sweep = 0; sweep < GRAPH_SWEEPS && fewest; sweep += 1) {
    const down = sweep % 2 === 0;
    const ranks = rows.map((_, rank) => rank);
    if (!down) ranks.reverse();
    for (const rank of ranks.slice(1)) {
      const row = rows[rank];
      const joined = (node) => (down ? node.ups : node.downs);
      const moving = row.filter((node) => joined(node).length);
      for (const node of moving) node.mean = joined(node).reduce((sum, other) => sum + other.pos, 0) / joined(node).length;
      moving.sort((a, b) => a.mean - b.mean || a.pos - b.pos);
      let at = 0;
      rows[rank] = row.map((node) => (joined(node).length ? moving[at++] : node));
      rows[rank].forEach((node, place) => { node.pos = place; });
    }
    graphTranspose(rows);
    const crossings = graphCrossings(rows);
    if (crossings < fewest) {
      fewest = crossings;
      best = rows.map((row) => [...row]);
    }
  }
  best.forEach((row, rank) => { rows[rank] = row; });
  number();
}

// Set where across each node of the rows goes: as near the weighted middle of what it joins, up and down, as the
// room it and its neighbours in its row need allows; a long link's bends weigh most, so that it runs straight.
function graphSpreadRows(rows) {
  const gap = (a, b) => (a.bend && b.bend ? 4 : a.bend || b.bend ? GRAPH_GAP / 2 : GRAPH_GAP);
  const weight = (a, b) => (a.bend && b.bend ? 8 : a.bend || b.bend ? 2 : 1);
  for (const row of rows) {
    let x = 0;
    row.forEach((node, at) => {
      if (at) x += (row[at - 1].w + node.w) / 2 + gap(row[at - 1], node);
      node.x = x;
    });
  }
  const widest = Math.max(...rows.map((row) => row[row.length - 1].x));
  for (const row of rows) {
    const shift = (widest - row[row.length - 1].x) / 2;
    for (const node of row) node.x += shift;
  }
  for (let pass = 0; pass < GRAPH_SPREADS; pass += 1) {
    const ranks = rows.map((_, rank) => rank);
    if (pass % 2) ranks.reverse();
    for (const rank of ranks) {
      const row = rows[rank];
      const wishes = row.map((node) => {
        let sum = 0, total = 0;
        for (const other of [...node.ups, ...node.downs]) {
          const weighs = weight(node, other);
          sum += weighs * other.x;
          total += weighs;
        }
        return total ? sum / total : node.x;
      });
      graphSpread(row, wishes, gap);
    }
  }
}

// Places across for the nodes of `row`, in its order, each as near its wish as the room it and its neighbours need
// allows: the least squares with the order kept, by pooling the neighbours that would cross.
function graphSpread(row, wishes, gap) {
  const offsets = [0];
  for (let at = 1; at < row.length; at += 1) offsets.push(offsets[at - 1] + (row[at - 1].w + row[at].w) / 2 + gap(row[at - 1], row[at]));
  const blocks = [];
  row.forEach((node, at) => {
    let block = {sum: wishes[at] - offsets[at], count: 1, start: at};
    while (blocks.length && blocks[blocks.length - 1].sum / blocks[blocks.length - 1].count > block.sum / block.count) {
      const last = blocks.pop();
      block = {sum: last.sum + block.sum, count: last.count + block.count, start: last.start};
    }
    blocks.push(block);
  });
  for (const block of blocks) {
    for (let at = block.start; at < block.start + block.count; at += 1) row[at].x = block.sum / block.count + offsets[at];
  }
}

// The parts of a band on shelves `wide` px wide at most, the parts with work going on first, then by size; each part
// gets its place, and the band its size.
function graphShelves(parts, wide) {
  const going = (part) => part.nodes.some((node) => node.piece && node.piece.phase !== "finished");
  const first = (part) => Math.min(...part.nodes.map((node) => (node.piece ? node.piece.id : Infinity)));
  parts.sort((a, b) => Number(going(b)) - Number(going(a)) || Number(Boolean(a.tiles)) - Number(Boolean(b.tiles))
    || b.nodes.length - a.nodes.length || first(a) - first(b));
  let x = 0, y = 0, tall = 0, width = 0;
  for (const part of parts) {
    if (x && x + part.width > wide) {
      y += tall + GRAPH_PART;
      x = tall = 0;
    }
    part.left = x;
    part.top = y;
    x += part.width + GRAPH_PART;
    tall = Math.max(tall, part.height);
    width = Math.max(width, part.left + part.width);
  }
  return {width, height: parts.length ? y + tall : 0};
}

// The layout of the work graph `data` of /api/graph: a band for each area, or area `only`, with its pieces of work
// shown by `mode` (going on, or all), in parts on shelves `wide` px wide; and the agents on no piece, by what they
// do.
function graphLayout(data, mode = "on", only = "", wide = GRAPH_WIDE) {
  const pieces = [...data.pieces].sort((a, b) => a.id - b.id);
  const byId = new Map(pieces.map((piece) => [piece.id, piece]));
  const bands = [];
  data.areas.forEach((area, index) => {
    if (only && area.name !== only) return;
    const band = graphBand(area, index, pieces, byId, mode);
    const parts = graphParts(band.nodes, band.links);
    const size = graphShelves(parts, Math.max(wide, ...parts.map((part) => part.width)));
    band.nodes = [];
    band.edges = [];
    band.fans = [];
    for (const part of parts) {
      for (const node of part.nodes) {
        node.x += part.left;
        node.y += part.top;
        if (node.top !== undefined) {
          node.top += part.top;
          node.bottom += part.top;
        }
        band.nodes.push(node);
      }
      for (const edge of part.edges) {
        for (const node of edge.path) {
          if (node.bend) {
            node.x += part.left;
            node.y += part.top;
            node.top += part.top;
            node.bottom += part.top;
          }
        }
        band.edges.push(edge);
      }
      for (const fan of part.fans) {
        fan.x += part.left;
        fan.y += part.top;
        band.fans.push(fan);
      }
    }
    band.width = size.width;
    band.height = size.height;
    bands.push(band);
  });
  const docked = data.agents.filter((agent) => agent.piece === null);
  const dock = [];
  for (const [label, kinds] of GRAPH_DOCK) {
    const agents = docked.filter((agent) => kinds.includes(agent.kind) || (kinds.includes(null) && !GRAPH_DOCK.some(([, others]) => others.includes(agent.kind))));
    if (agents.length) dock.push({label, agents});
  }
  return {bands, dock, mode, only};
}

// The points an edge runs through: from a port on the bottom of the node it leaves, through each bend, to a port on
// the top of the node it reaches, the ports of a node spread in the order of where their edges come from or go.
function graphPorts(edges) {
  const ins = new Map(), outs = new Map();
  for (const edge of edges) {
    const path = edge.path, a = path[0], b = path[path.length - 1];
    if (!outs.has(a)) outs.set(a, []);
    if (!ins.has(b)) ins.set(b, []);
    outs.get(a).push(edge);
    ins.get(b).push(edge);
  }
  const spread = (node, list, toward, places) => {
    list.sort((p, q) => toward(p) - toward(q));
    const step = list.length > 1 ? Math.min(GRAPH_PORT, (node.w - 24) / (list.length - 1)) : 0;
    list.forEach((edge, at) => places.set(edge, node.x + (at - (list.length - 1) / 2) * step));
  };
  const start = new Map(), end = new Map();
  for (const [node, list] of outs) spread(node, list, (edge) => edge.path[1].x, start);
  for (const [node, list] of ins) spread(node, list, (edge) => edge.path[edge.path.length - 2].x, end);
  for (const edge of edges) {
    const path = edge.path, a = path[0], b = path[path.length - 1];
    const points = [[start.get(edge), a.y + a.h]];
    for (const bend of path.slice(1, -1)) points.push([bend.x, bend.top], [bend.x, bend.bottom]);
    points.push([end.get(edge), b.y - 2]);
    edge.points = points;
  }
}

// An edge through `points`: down from a node, through the bends of the rows it passes, into a node, each step between
// two rows a curve that leaves and arrives upright.
function graphCurve(points) {
  const fixed = (value) => value.toFixed(1);
  let d = `M${fixed(points[0][0])},${fixed(points[0][1])}`;
  for (let at = 1; at < points.length; at += 1) {
    const [x1, y1] = points[at - 1], [x2, y2] = points[at];
    if (Math.abs(x1 - x2) < 0.5) {
      d += ` L${fixed(x2)},${fixed(y2)}`;
      continue;
    }
    const bend = Math.max(8, Math.abs(y2 - y1) / 2) * Math.sign(y2 - y1 || 1);
    d += ` C${fixed(x1)},${fixed(y1 + bend)} ${fixed(x2)},${fixed(y2 - bend)} ${fixed(x2)},${fixed(y2)}`;
  }
  return d;
}

// What a pointer at piece `piece` reads: its title, what it is and how far, what it waits for, and what followed it.
function graphTitle(piece) {
  const said = [`t${piece.id} ${piece.title}`, `${piece.kind}${piece.role ? ` for the ${piece.role}` : ""}, ${piece.state}${piece.assignee ? `, ${piece.assignee}` : ""}`];
  if (piece.job) said.push(`the job: ${piece.job}`);
  if (piece.waits.length) said.push(`waits for ${piece.waits.map((wait) => `t${wait.on} (${wait.state})`).join(", ")}`);
  if (piece.split !== null) said.push(`${piece.state === "proposed" ? "proposed from" : "split off"} t${piece.split}`);
  if (piece.held) said.push(`work waits for it while ${piece.held} agent${piece.held === 1 ? "" : "s"} that could take it ${piece.held === 1 ? "has" : "have"} nothing to do`);
  for (const stage of piece.stages) said.push(`${GRAPH_STAGES[stage.kind] || stage.kind} t${stage.id}${stage.assignee ? ` by ${stage.assignee}` : ""}: ${stage.status}`);
  return esc(said.join("\n"));
}

// An agent's badge: its initials in a small disc, at `x`, `y`.
function graphBadge(agent, x, y, r) {
  return `<g class="g-badge"><title>${esc(agent.name)} (${esc(agent.role || "agent")})</title><circle cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="${r}"/>`
    + `<text x="${x.toFixed(1)}" y="${(y + r * 0.38).toFixed(1)}" style="font-size:${(r * 1.05).toFixed(1)}px">${esc(initials(agent.name))}</text></g>`;
}

// The box of piece `node` at its place, with the agents in `working` on it.
function graphBox(node, working) {
  const piece = node.piece, left = node.x - node.w / 2, top = node.y;
  const href = piece.post ? `#/p/${piece.post}` : `#/tasks/all/${piece.id}`;  // its thread, or its task until it has one
  const state = piece.state.replace(" ", "-");
  const word = piece.kind === "job" ? `job ${piece.state === "working" ? "running" : piece.state}` : piece.state;
  const agents = working.get(piece.id) || [];
  const shown = agents.slice(0, agents.length > 3 ? 2 : 3);
  const badges = shown.map((agent, at) => graphBadge(agent, left + node.w - 11 - at * 17, top + 11, 7.5)).join("")
    + (agents.length > 3 ? `<text class="g-more" x="${(left + node.w - 11 - 2 * 17).toFixed(1)}" y="${(top + 14).toFixed(1)}" text-anchor="middle">+${agents.length - 2}</text>` : "");
  const room = GRAPH_CHARS - Math.min(GRAPH_CHARS - 8, Math.max(0, shown.length + (agents.length > 3 ? 1 : 0)) * 3);
  const head = graphLines(`t${piece.id} ${word}`, room, 1)[0] || "";
  const name = head.slice(0, String(piece.id).length + 1);
  const lines = graphLines(piece.title, GRAPH_CHARS, 2).map((line, at) =>
    `<text class="g-title" x="${(left + 8).toFixed(1)}" y="${(top + 31 + at * 13).toFixed(1)}">${esc(line)}</text>`).join("");
  const bar = piece.stages.map((stage, at) => {
    const wide = Math.min(16, (node.w - 16 - 3 * (piece.stages.length - 1)) / piece.stages.length);
    return `<rect class="g-stage g-a-${esc(stage.status)}" x="${(left + 8 + at * (wide + 3)).toFixed(1)}" y="${(top + node.h - 7).toFixed(1)}" width="${wide.toFixed(1)}" height="3" rx="1.5"/>`;
  }).join("");
  const halo = piece.held  // work waits for it while agents have nothing to do: the wider, the more agents
    ? `<rect class="g-halo" x="${(left - 4).toFixed(1)}" y="${(top - 4).toFixed(1)}" width="${node.w + 8}" height="${node.h + 8}" rx="10" style="stroke-width:${Math.min(8, 2 + piece.held)}px"/>`
    : "";
  return `<a class="g-node g-${esc(state)}${piece.phase === "finished" ? " g-finished" : ""}" href="${href}" data-key="${esc(node.key)}"><title>${graphTitle(piece)}</title>`
    + `${halo}<rect class="g-box" x="${left.toFixed(1)}" y="${top.toFixed(1)}" width="${node.w}" height="${node.h}" rx="7"/>`
    + `<text class="g-head" x="${(left + 8).toFixed(1)}" y="${(top + 15).toFixed(1)}"><tspan class="g-id">${esc(name)}</tspan><tspan class="g-state">${esc(head.slice(name.length))}</tspan></text>`
    + `${lines}${bar}${badges}</a>`;
}

// The drawing of band `band`, at zoom `scale`.
function graphDrawing(band, working, scale) {
  graphPorts(band.edges);
  const byKey = new Map(band.nodes.map((node) => [node.key, node]));
  const open = (key) => {
    const node = byKey.get(key);
    return Boolean(node && node.piece && node.piece.phase !== "finished");
  };
  const fans = band.fans.map((fan) => `<rect class="g-fan" x="${(fan.x - fan.w / 2).toFixed(1)}" y="${fan.y.toFixed(1)}" width="${fan.w.toFixed(1)}" height="${fan.h.toFixed(1)}" rx="10"/>`).join("");
  const edges = band.edges.map((edge) => {
    const link = edge.link;
    const ends = link.fan ? link.fan.members.map((leaf) => leaf.key) : [link.b];
    const going = ends.some(open);  // into work not finished: bold while its input runs, red when that failed
    const holds = going && link.kind === "wait" && link.state === "waiting";
    const lost = going && link.state === "blocked";
    return `<path class="g-edge g-${link.kind}${holds ? " g-holds" : ""}${lost ? " g-lost" : ""}" data-a="${esc(link.a)}" data-b="${esc(ends.join(" "))}"`
      + ` d="${graphCurve(edge.points)}"${link.kind === "wait" ? ` marker-end="url(#${lost ? "g-arrow-lost" : "g-arrow"})"` : ""}/>`;
  }).join("");
  const boxes = band.nodes.map((node) => {
    if (!node.ghost) return graphBox(node, working);
    const left = node.x - node.w / 2;
    const said = node.members.map((piece) => `t${piece.id} ${piece.title} (${piece.state})`).join("\n");
    return `<a class="g-node g-ghost" href="#/graph/on/${encodeURIComponent(node.area)}" data-key="${esc(node.key)}"><title>${esc(node.area || "across areas")}: work here waits for\n${esc(said)}</title>`
      + `<rect class="g-box" x="${left.toFixed(1)}" y="${node.y.toFixed(1)}" width="${node.w.toFixed(1)}" height="${node.h}" rx="13"/>`
      + `<text class="g-ghost-text" x="${(left + 10).toFixed(1)}" y="${(node.y + 17).toFixed(1)}">${esc(node.text)}</text></a>`;
  }).join("");
  const width = Math.ceil(band.width + 2 * GRAPH_PAD), height = Math.ceil(band.height + 2 * GRAPH_PAD);
  return `<svg class="g-svg" width="${Math.round(width * scale)}" height="${Math.round(height * scale)}" viewBox="${-GRAPH_PAD} ${-GRAPH_PAD} ${width} ${height}"`
    + ` data-width="${width}" data-height="${height}" role="img" aria-label="The work of ${esc(band.area.name || "across areas")}">${fans}${edges}${boxes}</svg>`;
}

// The links up and down from each node of `layout`, and the nodes that stand for the same piece: a ghost and the
// pieces it stands for.
function graphChainsOf(layout) {
  const chains = {up: new Map(), down: new Map(), same: new Map()};
  const add = (map, key, value) => {
    if (!map.has(key)) map.set(key, []);
    map.get(key).push(value);
  };
  for (const band of layout.bands) {
    for (const link of band.links) {
      add(chains.down, link.a, link.b);
      add(chains.up, link.b, link.a);
    }
    for (const node of band.nodes) {
      if (!node.ghost) continue;
      for (const piece of node.members) {
        add(chains.same, node.key, String(piece.id));
        add(chains.same, String(piece.id), node.key);
      }
    }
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

// The bands of `layout`, each with its header, its drawing and a link to the rest of its work.
function renderGraph(data, layout) {
  const working = new Map();  // a piece to the agents that work on it
  for (const agent of data.agents) {
    if (agent.piece === null) continue;
    if (!working.has(agent.piece)) working.set(agent.piece, []);
    working.get(agent.piece).push(agent);
  }
  graphChains = graphChainsOf(layout);
  const bands = layout.bands.map((band) => {
    const name = band.area.name;
    const lead = band.area.lead ? ` · led by ${esc(band.area.lead)}` : "";
    const counts = band.counts.map(([said, count]) => `${count} ${said}`);
    if (band.finished) counts.push(`${band.finished} finished`);
    if (!band.total) counts.push("no work yet");
    else if (!band.nodes.length) counts.push("nothing going on");
    const more = layout.mode !== "all" && band.hidden ? ` · <a href="#/graph/all/${encodeURIComponent(name)}">show all its work</a>` : "";
    const title = name ? `<a href="#/graph/${layout.mode}/${encodeURIComponent(name)}">${esc(name)}</a>` : "across areas";
    const head = `<div class="g-band-head"><b>${title}</b><span class="meta">${lead} · ${esc(counts.join(" · "))}${more}</span></div>`;
    const drawing = band.nodes.length ? `<div class="g-scroll" data-band="${esc(`${layout.mode}:${name}`)}">${graphDrawing(band, working, graphScale)}</div>` : "";
    return `<section class="g-band">${head}${drawing}</section>`;
  }).join("");
  const dock = layout.dock.map((row) => `<span class="g-dock-row">${esc(row.label)}: ${row.agents.map((agent) =>
    `<a class="g-chip" href="#/u/${encodeURIComponent(agent.name)}" title="${esc(agent.name)} (${esc(agent.role || "agent")})">${esc(initials(agent.name))}</a>`).join("")}</span>`).join("");
  const defs = '<svg class="g-defs" aria-hidden="true"><defs>'
    + '<marker id="g-arrow" viewBox="0 0 10 10" refX="9" refY="5" markerUnits="userSpaceOnUse" markerWidth="8" markerHeight="8" orient="auto-start-reverse"><path d="M0,1 L9,5 L0,9 z"/></marker>'
    + '<marker id="g-arrow-lost" viewBox="0 0 10 10" refX="9" refY="5" markerUnits="userSpaceOnUse" markerWidth="8" markerHeight="8" orient="auto-start-reverse"><path d="M0,1 L9,5 L0,9 z"/></marker></defs></svg>';
  return `<div class="g-graph" id="task-graph">${defs}${dock ? `<div class="g-dock meta">${dock}</div>` : ""}${bands}</div>`;
}

// Pointing at a piece lights its chain up and down; dragging moves a band's drawing across, which stays where it was
// moved through refreshes and first shows the work going on; the zoom buttons scale every drawing, and the zoom
// stays through refreshes too.
function mountGraph() {
  const graph = document.getElementById("task-graph");
  if (!graph) return;
  graph.addEventListener("mouseover", (event) => {
    for (const element of graph.querySelectorAll(".g-hl")) element.classList.remove("g-hl");
    const node = event.target.closest(".g-node");
    graph.classList.toggle("g-focus", Boolean(node));
    if (!node) return;
    const chain = graphChain(node.dataset.key);
    for (const key of chain) for (const found of graph.querySelectorAll(`.g-node[data-key="${CSS.escape(key)}"]`)) found.classList.add("g-hl");
    for (const edge of graph.querySelectorAll(".g-edge")) {
      if (chain.has(edge.dataset.a) && edge.dataset.b.split(" ").some((key) => chain.has(key))) edge.classList.add("g-hl");
    }
  });
  graph.addEventListener("mouseleave", () => graph.classList.remove("g-focus"));
  for (const box of graph.querySelectorAll(".g-scroll")) {
    const kept = graphScrolled.get(box.dataset.band);
    if (kept !== undefined) {
      box.scrollLeft = kept;
    } else {  // first, the work going on in view, when it is not
      const outer = box.getBoundingClientRect();
      const going = [...box.querySelectorAll(".g-node:not(.g-finished):not(.g-ghost) .g-box")].map((found) => found.getBoundingClientRect());
      if (going.length && Math.max(...going.map((rect) => rect.right)) > outer.right) {
        box.scrollLeft = Math.max(0, Math.min(...going.map((rect) => rect.left)) - outer.left - 40);
      }
    }
    box.addEventListener("scroll", () => graphScrolled.set(box.dataset.band, box.scrollLeft));
    let drag = null;
    box.addEventListener("pointerdown", (event) => {
      if (event.button !== 0 || event.target.closest(".g-node, a")) return;
      drag = {x: event.clientX, left: box.scrollLeft};
      box.setPointerCapture(event.pointerId);
    });
    box.addEventListener("pointermove", (event) => {
      if (drag) box.scrollLeft = drag.left - (event.clientX - drag.x);
    });
    box.addEventListener("pointerup", () => { drag = null; });
  }
  for (const button of document.querySelectorAll("[data-graph-zoom]")) {
    button.addEventListener("click", () => {
      const drawings = [...graph.querySelectorAll(".g-svg")];
      const how = button.dataset.graphZoom;
      if (how === "fit") {
        const room = Math.min(...[...graph.querySelectorAll(".g-scroll")].map((box) => box.clientWidth));
        const widest = Math.max(...drawings.map((svg) => Number(svg.dataset.width)));
        graphScale = Math.min(1, room / widest);
      } else {
        graphScale = Math.min(2, Math.max(0.2, graphScale * (how === "in" ? 1.25 : 0.8)));
      }
      for (const svg of drawings) {
        svg.setAttribute("width", Math.round(Number(svg.dataset.width) * graphScale));
        svg.setAttribute("height", Math.round(Number(svg.dataset.height) * graphScale));
      }
    });
  }
}

// A swatch of the legend: a small drawing of `inner`, 26 by 16 px.
function graphSwatch(inner) {
  return `<svg class="g-swatch" width="26" height="16" viewBox="-13 -8 26 16" aria-hidden="true">${inner}</svg>`;
}

// The Graph tab, going on (`how` "on", the default) or all of the work ("all"), of every area or area `area` alone.
async function viewGraph(how = "", area = "") {
  const data = await api("/api/graph");
  if (how && how !== "on" && how !== "all" && !area) [how, area] = ["on", how];  // #/graph/AREA, going on
  const mode = how === "all" ? "all" : "on";
  const room = (typeof document === "undefined" ? 0 : document.getElementById("view")?.clientWidth) || GRAPH_WIDE;
  const layout = graphLayout(data, mode, area, Math.max(GRAPH_WIDE, room - 60));
  mounts.push(mountGraph);
  const box = (state) => graphSwatch(`<g class="g-node g-${state}"><rect class="g-box" x="-11" y="-6" width="22" height="12" rx="3"/></g>`);
  const chips = [
    [box("working"), "working"], [box("in-review"), "in review"], [box("ready"), "ready to start"],
    [box("waiting"), "waiting for its inputs"], [box("blocked"), "blocked: an input failed"],
    [box("proposed"), "proposed by an agent, not started"], [box("done"), "done"],
    [box("failed"), "failed"], [box("cancelled"), "cancelled"],
    [graphSwatch('<g class="g-node g-ghost"><rect class="g-box" x="-11" y="-6" width="22" height="12" rx="6"/></g>'), "in another area"],
    [graphSwatch('<g class="g-node g-working"><rect class="g-halo" x="-13" y="-8" width="26" height="16" rx="5" style="stroke-width:3px"/><rect class="g-box" x="-11" y="-6" width="22" height="12" rx="3"/></g>'), "work waits for it while agents idle"],
    [graphSwatch('<path class="g-edge g-wait g-holds" d="M-12,0 H9" marker-end="url(#g-arrow)"/>'), "waits for: bold while it runs"],
    [graphSwatch('<path class="g-edge g-wait g-lost" d="M-12,0 H9" marker-end="url(#g-arrow-lost)"/>'), "it failed"],
    [graphSwatch('<path class="g-edge g-split" d="M-12,0 H10"/>'), "split off"],
    [graphSwatch('<rect class="g-stage g-a-done" x="-11" y="-1.5" width="9" height="3" rx="1.5"/><rect class="g-stage g-a-review" x="1" y="-1.5" width="9" height="3" rx="1.5"/>'), "its reviews, decision and fixes"],
    [graphSwatch(graphBadge({name: "worker-1", role: ""}, 0, 0, 7)), "an agent on it"],
  ];
  const legend = chips.map(([swatch, label]) => `<span>${swatch}${esc(label)}</span>`).join("");
  const at = (name) => (name ? `/${encodeURIComponent(name)}` : "");
  const modes = [["on", "Going on", "The work not finished, with the finished work it waits for"], ["all", "All work", "All the work, the parts going on first"]]
    .map(([key, label, said]) => `<a class="button quiet${key === mode ? " on" : ""}" href="#/graph/${key}${at(area)}" title="${said}">${label}</a>`).join("");
  const going = (name) => data.pieces.filter((piece) => piece.area === name && piece.phase !== "finished").length;
  const areas = data.areas.filter((found) => found.name).map((found) =>
    `<a class="g-area${found.name === area ? " on" : ""}" href="#/graph/${mode}${at(found.name)}">${esc(found.name)}<span class="meta"> ${going(found.name) || ""}</span></a>`).join("");
  const empty = !data.pieces.length ? '<p class="empty">No work yet: the Admin plans it as the subforum starts.</p>'
    : area && !layout.bands.length ? `<p class="empty">This subforum has no area ${esc(area)}.</p>` : "";
  return `<div class="card g-card"><h3>The work</h3><div class="legend g-legend">${legend}</div>
    <div class="g-tools"><span class="g-modes">${modes}</span>
      <span class="g-areas"><a class="g-area${area ? "" : " on"}" href="#/graph/${mode}">all areas</a>${areas}</span>
      <span class="g-zoom"><button type="button" class="quiet" data-graph-zoom="out" title="Zoom out">−</button><button type="button" class="quiet" data-graph-zoom="in" title="Zoom in">+</button><button type="button" class="quiet" data-graph-zoom="fit" title="Fit the widest drawing">Fit</button></span></div>
    ${empty}${renderGraph(data, layout)}</div>`;
}
