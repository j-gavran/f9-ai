// The Timeline tab of a subforum: the Admin's sessions on top, and under them a lane for each agent's task,
// from the start the Admin gave it to its report: its runs, its posts and how it ended, the links from a post to the
// posts and tasks that build on it, and the messages between them. Under it, on the same time axis, the agents at work
// by where their models run, and the dollars spent. The subforum of a review has no Admin and no tasks: there a lane is
// an agent, the review's lead one too, and what they spend is on the page of the review.

const TL = {width: 960, left: 200, right: 28, pitch: 24, bar: 10, top: 30, meter: 120};  // in the viewBox's units
TL.plot = TL.width - TL.left - TL.right;
const TL_TIERS = [["local", "GPU pcs"], ["cern", "CERN"], ["claude", "Claude"], ["other", "Other"]];  // in this order
const TL_ENDS = {done: ["✓", "done"], blocked: ["!", "blocked"], failed: ["✕", "failed"], stopped: ["–", "stopped by the Admin"]};
const TL_REVIEW_ENDS = {failed: ["✕", "ended without a report"], stopped: ["–", "stopped with the review"]};
const TL_STEPS = [60, 300, 600, 900, 1800, 3600, 7200, 10800, 21600, 43200, 86400, 172800, 604800];  // between ticks
const TL_NAME = 28;  // characters of a lane's name
const timelineShow = {links: true, messages: true};  // what its reader shows, kept while the page draws it again
// The time its reader picked: a window of so many seconds, 0 for the whole run, ending where it moved it back to, or
// null to follow the run's end.
const timelineWindow = {span: 0, until: null};
const TL_WINDOWS = [[900, "15 min"], [1800, "30 min"], [3600, "1 h"], [10800, "3 h"], [0, "All"]];

function tlClock(time, withDay) {
  const when = new Date(time * 1000);
  const clock = when.toLocaleTimeString([], {hour: "2-digit", minute: "2-digit"});
  return withDay ? `${when.toLocaleDateString([], {month: "short", day: "numeric"})} ${clock}` : clock;
}

function tlLasted(seconds) {
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return `${minutes} min`;
  return `${Math.floor(minutes / 60)} h ${String(minutes % 60).padStart(2, "0")} min`;
}

// A mark's tooltip: its title and rows of [swatch class, label, value].
const tlTip = (title, rows = []) => ` data-tl="${esc(JSON.stringify([title, rows]))}"`;

let tlTipBox = null;
function tlShowTip(target, clientX, clientY) {
  let title, rows;
  try {
    [title, rows] = JSON.parse(target.dataset.tl);
  } catch (error) {
    return;
  }
  if (!tlTipBox) {
    tlTipBox = document.createElement("div");
    tlTipBox.className = "viz-tip";
    document.body.append(tlTipBox);
  }
  tlTipBox.replaceChildren();
  const head = document.createElement("div");
  head.className = "viz-tip-title";
  head.textContent = title;
  tlTipBox.append(head);
  for (const [key, label, value] of rows) {
    const row = document.createElement("div");
    row.className = "viz-tip-row";
    if (key) {
      const swatch = document.createElement("i");
      swatch.className = `line ${key}`;
      row.append(swatch);
    }
    if (value !== "") {  // values lead, labels follow
      const strong = document.createElement("b");
      strong.textContent = value;
      row.append(strong);
    }
    const name = document.createElement("span");
    name.textContent = label;
    row.append(name);
    tlTipBox.append(row);
  }
  tlTipBox.hidden = false;
  const box = tlTipBox.getBoundingClientRect();
  const left = Math.min(Math.max(8, clientX + 14), window.innerWidth - box.width - 8);
  const top = clientY + 14 + box.height > window.innerHeight ? clientY - box.height - 10 : clientY + 14;
  tlTipBox.style.left = `${left}px`;
  tlTipBox.style.top = `${Math.max(8, top)}px`;
}

function tlHideTip() {
  if (tlTipBox) tlTipBox.hidden = true;
}

// The links and messages of the lane under the pointer stand out, the others step back.
function tlFocus(lane) {
  const chart = document.querySelector("svg.timeline");
  if (!chart) return;
  chart.classList.toggle("tl-focused", lane !== null);
  for (const mark of chart.querySelectorAll(".tl-link, .tl-message")) {
    mark.classList.toggle("on", lane !== null && (mark.dataset.a === lane || mark.dataset.b === lane));
  }
}

// A meter under the lanes: its values at the time under the pointer, with a crosshair.
function tlMeterAt(target, clientX) {
  const chart = target.closest("svg");
  const box = chart.getBoundingClientRect();
  const [start, span] = JSON.parse(chart.dataset.span);
  const values = JSON.parse(chart.dataset.values);
  const x = (clientX - box.left) * TL.width / box.width;
  const time = start + span * Math.min(Math.max((x - TL.left) / TL.plot, 0), 1);
  let found = values[0];
  for (const value of values) {
    if (value[0] > time) break;
    found = value;
  }
  const cross = chart.querySelector(".tl-cross");
  const at = (TL.left + TL.plot * (time - start) / span).toFixed(1);
  cross.setAttribute("x1", at);
  cross.setAttribute("x2", at);
  cross.style.display = "";
  const when = tlClock(time, span > 86400);
  if (chart.dataset.meter === "work") {
    const rows = [];
    TL_TIERS.forEach(([key, name], tier) => { if (found[1][tier]) rows.push([`tier-${key}`, name, String(found[1][tier])]); });
    target.dataset.tl = JSON.stringify([`Agents at work at ${when}`, rows.length ? rows : [["", "none", ""]]]);
  } else {
    target.dataset.tl = JSON.stringify([`Spent by ${when}`, [["tl-spend-key", "dollars", `$${found[1].toFixed(2)}`]]]);
  }
}

let tlListening = false;
function tlListen() {
  if (tlListening) return;
  tlListening = true;
  document.addEventListener("pointermove", (event) => {
    const meter = event.target.closest?.(".tl-meter-hit");
    for (const cross of document.querySelectorAll(".tl-cross")) {
      if (!meter || !meter.closest("svg").contains(cross)) cross.style.display = "none";
    }
    if (meter) tlMeterAt(meter, event.clientX);
    const target = event.target.closest?.("[data-tl]");
    if (target) tlShowTip(target, event.clientX, event.clientY);
    else tlHideTip();
    const lane = event.target.closest?.("[data-lane]");
    tlFocus(lane ? lane.dataset.lane : null);
  });
  document.addEventListener("focusin", (event) => {
    const target = event.target.closest?.("[data-tl]") || event.target.querySelector?.("[data-tl]");
    if (!target) return;
    const box = target.getBoundingClientRect();
    tlShowTip(target, box.left + box.width / 2, box.top + box.height / 2);
    const lane = target.closest("[data-lane]");
    tlFocus(lane ? lane.dataset.lane : null);
  });
  document.addEventListener("focusout", () => { tlHideTip(); tlFocus(null); });
  document.addEventListener("scroll", tlHideTip, true);
  document.addEventListener("click", (event) => {  // a window of time, or a move of it, drawn at once
    const button = event.target.closest?.("[data-tl-window], [data-tl-pan]");
    if (!button || button.disabled) return;
    if (button.dataset.tlWindow !== undefined) {
      timelineWindow.span = Number(button.dataset.tlWindow);
      timelineWindow.until = null;
    } else {
      timelineWindow.until = button.dataset.tlPan === "end" ? null : Number(button.dataset.tlPan);
    }
    refresh(true);
  });
  document.addEventListener("change", (event) => {
    const which = event.target.dataset?.tlShow;
    if (!which) return;
    timelineShow[which] = event.target.checked;
    event.target.closest(".tl-view").classList.toggle(`tl-hide-${which}`, !event.target.checked);
  });
}

// The grid and the clock times of a time axis from `start` over `span` seconds, at most 8 of them, on round times of
// the reader's clock, with their labels at `labelY`.
function tlAxis(start, span, x, top, bottom, withDay, labelY) {
  const step = TL_STEPS.find((seconds) => span / seconds <= 8) || TL_STEPS[TL_STEPS.length - 1];
  const offset = new Date(start * 1000).getTimezoneOffset() * 60;
  let html = "";
  for (let time = Math.ceil((start - offset) / step) * step + offset; time <= start + span; time += step) {
    html += `<line class="grid" x1="${x(time)}" x2="${x(time)}" y1="${top}" y2="${bottom}"></line>
      <text class="tick" x="${x(time)}" y="${labelY}" text-anchor="middle">${esc(tlClock(time, withDay))}</text>`;
  }
  return html;
}

async function viewTimeline() {
  tlListen();
  const data = await api("/api/timeline");
  if (data.review && !data.lanes.length) return '<div class="card empty">Nothing on the timeline yet: each agent of the review gets a lane here.</div>';
  if (!data.lanes.length && !data.sessions.length) {
    return '<div class="card empty">Nothing on the timeline yet: the Admin\'s session starts soon, and each agent it starts gets a lane here.</div>';
  }
  const end = data.closed || data.now;
  const whole = Math.max(end - data.start, 60);
  // The window drawn: the one its reader picked, unless the run is no longer, following the run's end or where they
  // moved it back to; and of the agents, those that waited or worked in it.
  const wanted = timelineWindow.span && timelineWindow.span < whole ? timelineWindow.span : 0;
  const until = wanted && timelineWindow.until !== null ? Math.min(Math.max(timelineWindow.until, data.start + wanted), end) : end;
  const from = wanted ? until - wanted : data.start;
  const span = wanted || whole;
  const seen = (first, last) => last >= from && first <= from + span;  // what lasts from `first` to `last` shows
  const visible = data.lanes.filter((lane) => seen(lane.created, lane.end ?? data.now));
  const withDay = span > 86400;
  const x = (time) => +(TL.left + TL.plot * Math.min(Math.max((time - from) / span, 0), 1)).toFixed(1);
  const y = (row) => TL.top + row * TL.pitch + TL.pitch / 2;
  const first = data.review ? 0 : 1;  // the row of the first agent, under the Admin's
  const height = TL.top + (visible.length + first) * TL.pitch + 8;
  const laneOf = data.review ? {} : {admin: 0};  // of each agent, and the Admin
  const laneOfTask = {};
  visible.forEach((lane, index) => {
    if (lane.agent) laneOf[lane.agent] = index + first;
    if (lane.task) laneOfTask[lane.task] = index + first;
  });
  const nameOf = (lane) => (lane.task ? `t${lane.task} ${lane.title}` : lane.title);
  const pageOf = (lane) => (lane.task ? `#/tasks/${lane.task}` : `#/u/${encodeURIComponent(lane.agent)}`);
  const posts = {};
  for (const post of data.posts) posts[post.id] = post;
  const bar = (from, to, tier, row, tip, link) => {
    const left = x(from);
    const shape = `<rect class="tier-${tier}" x="${left}" y="${y(row) - TL.bar / 2}" width="${Math.max(x(to) - left, 3).toFixed(1)}" height="${TL.bar}" rx="4"${tip}></rect>`;
    return link ? `<a href="${link}">${shape}</a>` : shape;
  };
  const dot = (post, row) => `<a href="#/p/${post.id}"><circle class="tl-post" cx="${x(post.created)}" cy="${y(row)}" r="4"${tlTip(`#${post.id} ${post.type} at ${tlClock(post.created, withDay)}`, [["", post.title, ""]])}></circle></a>`;
  const parts = [];
  // The Admin: its sessions, a tick where it started each agent, and its posts, such as its decisions.
  if (!data.review) {
    parts.push(`<g data-lane="0"><text class="lane-name" x="${TL.left - 10}" y="${y(0) + 4}" text-anchor="end">Admin</text>`);
    for (const session of data.sessions) {
      const to = session.end ?? data.now;
      if (!seen(session.start, to)) continue;
      const rows = [["", session.end === null ? "runs now" : `ended: ${session.status || "unknown"}`, ""], ["", "lasted", tlLasted(to - session.start)]];
      parts.push(bar(session.start, to, "claude", 0, tlTip(`The Admin's session from ${tlClock(session.start, withDay)}`, rows), ""));
    }
    for (const lane of data.lanes) {
      if (!seen(lane.created, lane.created)) continue;
      const at = x(lane.created);
      parts.push(`<line class="tl-start" x1="${at}" x2="${at}" y1="${y(0) - TL.bar / 2 - 6}" y2="${y(0) - TL.bar / 2 - 1}"${tlTip(`Started ${lane.agent || "an agent"} at ${tlClock(lane.created, withDay)}`, [["", `t${lane.task} ${lane.title}`, ""]])}></line>`);
    }
    for (const post of data.posts) {
      if (post.author === "admin" && seen(post.created, post.created)) parts.push(dot(post, 0));
    }
    parts.push("</g>");
  }
  // An agent per lane: its wait for its model, its runs, when its context was full, its posts and how it ended.
  visible.forEach((lane, index) => {
    const row = index + first;
    const to = lane.end ?? data.now;
    const name = nameOf(lane);
    const who = lane.agent ? `${lane.agent} on ${lane.model}${lane.effort ? `, ${lane.effort}` : ""}` : lane.model;
    parts.push(`<g data-lane="${row}"><a href="${pageOf(lane)}"><text class="lane-name" x="${TL.left - 10}" y="${y(row) + 4}" text-anchor="end"><title>${esc(name)}</title>${esc(name.length > TL_NAME ? `${name.slice(0, TL_NAME - 1)}…` : name)}</text></a>`);
    parts.push(`<line class="tl-wait" x1="${x(lane.created)}" x2="${x(to)}" y1="${y(row)}" y2="${y(row)}"${tlTip(`${lane.task ? `t${lane.task}` : name} waits for its model`, [["", who, ""], ["", data.review ? "came at" : "started by the Admin at", tlClock(lane.created, withDay)]])}></line>`);
    lane.runs.forEach((run, number) => {
      const stop = run.end ?? data.now;
      if (!seen(run.start, stop)) return;
      const rows = [["", who, ""], ["", `run ${number + 1} of ${lane.runs.length}`, ""], ["", "lasted", tlLasted(stop - run.start)]];
      parts.push(bar(run.start, stop, lane.tier, row, tlTip(name, rows), pageOf(lane)));
    });
    for (const time of lane.compactions) {
      if (!seen(time, time)) continue;
      const tip = tlTip(`${name} compacted its context at ${tlClock(time, withDay)}`, [["", "it was full: it went on from its notes", ""]]);
      parts.push(`<path class="tl-compact" d="M${x(time)} ${y(row) - 6}l6 6l-6 6l-6 -6z"${tip}></path>`);
    }
    for (const post of data.posts) {
      if (laneOf[post.author] === row && post.id !== lane.report && seen(post.created, post.created)) parts.push(dot(post, row));
    }
    if (lane.outcome && seen(to, to)) {
      const report = lane.report !== null ? posts[lane.report] : undefined;
      const [mark, word] = (data.review && TL_REVIEW_ENDS[lane.outcome]) || TL_ENDS[lane.outcome];
      const rows = report ? [["", report.title, ""], ...(report.verdict ? [["", "the Admin's verdict", report.verdict]] : [])] : [];
      const glyph = `<text class="tl-end" x="${(x(to) + 6).toFixed(1)}" y="${y(row) + 4}"${tlTip(`${lane.task ? `t${lane.task}` : name} ${word} at ${tlClock(to, withDay)}`, rows)}>${mark}</text>`;
      parts.push(report ? `<a href="#/p/${report.id}">${glyph}</a>` : glyph);
    }
    parts.push("</g>");
  });
  // The links: from a post to the post or task that builds on it.
  const links = [];
  for (const link of data.links) {
    const from = posts[link.from];
    const target = link.post !== undefined ? posts[link.post] : undefined;
    const a = from ? laneOf[from.author] : undefined;
    const b = target ? laneOf[target.author] : laneOfTask[link.task];
    if (a === undefined || b === undefined) continue;
    const begun = target ? target.created : visible[b - first].created;
    if (!seen(from.created, from.created) || !seen(begun, begun)) continue;  // both its ends in the window
    const x1 = x(from.created);
    const x2 = x(begun);
    const middle = ((x1 + x2) / 2).toFixed(1);
    const by = target ? `#${target.id} ${target.title}` : `t${link.task} ${visible[b - first].title}`;
    const curve = a === b  // on its own lane, an arc above the bars
      ? `M${x1} ${y(a)} C${x1} ${y(a) - 16} ${x2} ${y(a) - 16} ${x2} ${y(a)}`
      : `M${x1} ${y(a)} C${middle} ${y(a)} ${middle} ${y(b)} ${x2} ${y(b)}`;
    links.push(`<path class="tl-link" data-a="${a}" data-b="${b}" d="${curve}"${tlTip(`#${from.id} ${from.title}`, [["", `${data.review ? "answered" : "built on"} by ${by}`, ""]])}></path>`);
  }
  // The messages: from the sender's lane to its recipient's, a dot where it arrives; one to all, a dot above.
  const messages = [];
  for (const message of data.messages) {
    const a = laneOf[message.from];
    const b = message.to === "all" ? a : laneOf[message.to];
    if (a === undefined || b === undefined || !seen(message.created, message.created)) continue;
    const at = x(message.created);
    const tip = tlTip(`${message.from} to ${message.to} at ${tlClock(message.created, withDay)}`, [["", message.text, ""]]);
    messages.push(a === b
      ? `<circle class="tl-message" data-a="${a}" data-b="${b}" cx="${at}" cy="${y(a) - TL.bar / 2 - 4}" r="2.5"${tip}></circle>`
      : `<g class="tl-message" data-a="${a}" data-b="${b}"${tip}><line x1="${at}" x2="${at}" y1="${y(a)}" y2="${y(b)}"></line><circle cx="${at}" cy="${y(b)}" r="2.5"></circle></g>`);
  }
  const now = data.closed || !seen(data.now, data.now) ? "" : `<line class="tl-now" x1="${x(data.now)}" x2="${x(data.now)}" y1="${TL.top - 4}" y2="${height - 6}"></line>`;
  const lanes = `<svg class="chart timeline" viewBox="0 0 ${TL.width} ${height}" role="img" aria-label="${data.review ? "A lane for each agent of the review" : "The Admin's sessions and a lane for each agent it started"}">
    ${tlAxis(from, span, x, TL.top - 4, height - 6, withDay, TL.top - 12)}${now}${links.join("")}${parts.join("")}${messages.join("")}</svg>`;
  // The agents at work, by where their models run: a step at every start and end of a run.
  const changes = [];
  for (const lane of data.lanes) {
    const tier = TL_TIERS.findIndex(([key]) => key === lane.tier);
    for (const run of lane.runs) changes.push([run.start, tier, 1], [run.end ?? data.now, tier, -1]);
  }
  changes.sort((first, second) => first[0] - second[0] || first[2] - second[2]);  // an end before a start
  const counts = TL_TIERS.map(() => 0);
  const steps = [[data.start, [...counts]]];
  for (const [time, tier, change] of changes) {
    counts[tier] += change;
    const last = steps[steps.length - 1];
    if (last[0] === time) last[1] = [...counts];
    else steps.push([time, [...counts]]);
  }
  let most = 1;  // of the window
  steps.forEach(([time, found], index) => {
    if (seen(time, index + 1 < steps.length ? steps[index + 1][0] : end)) most = Math.max(most, found.reduce((total, count) => total + count, 0));
  });
  const meterY = (value, top) => +(10 + TL.meter - TL.meter * value / top).toFixed(1);
  let areas = "";
  TL_TIERS.forEach(([key], tier) => {  // each where it runs, stacked on those before it
    const lower = steps.map(([, found]) => found.slice(0, tier).reduce((total, count) => total + count, 0));
    const upper = steps.map(([, found], index) => lower[index] + found[tier]);
    if (upper.every((value, index) => value === lower[index])) return;
    let path = `M${x(steps[0][0])} ${meterY(upper[0], most)}`;
    steps.forEach((step, index) => {
      path += `H${x(index + 1 < steps.length ? steps[index + 1][0] : end)}`;
      if (index + 1 < steps.length) path += `V${meterY(upper[index + 1], most)}`;
    });
    for (let index = steps.length - 1; index >= 0; index--) path += `V${meterY(lower[index], most)}H${x(steps[index][0])}`;
    areas += `<path class="tier-${key} tl-area" d="${path}Z"></path>`;
  });
  const meter = (kind, title, inside, ticks, values) => `<div class="tl-meter-name">${esc(title)}</div>
    <svg class="chart tl-meter" viewBox="0 0 ${TL.width} ${TL.meter + 34}" role="img" aria-label="${esc(title)}" data-meter="${kind}" data-values="${esc(JSON.stringify(values))}" data-span="${esc(JSON.stringify([from, span]))}">
    ${tlAxis(from, span, x, 10, TL.meter + 10, withDay, TL.meter + 28)}${ticks}${inside}
    <line class="axis" x1="${TL.left}" x2="${TL.width - TL.right}" y1="${TL.meter + 10}" y2="${TL.meter + 10}"></line>
    <line class="tl-cross" x1="0" x2="0" y1="10" y2="${TL.meter + 10}" style="display:none"></line>
    <rect class="hit tl-meter-hit" x="${TL.left}" y="10" width="${TL.plot}" height="${TL.meter}"></rect></svg>`;
  const workTicks = [0, most].map((value) => `<text class="tick" x="${TL.left - 8}" y="${meterY(value, most) + 4}" text-anchor="end">${value}</text>`).join("");
  const working = meter("work", "Agents at work", areas, workTicks, steps);
  // The dollars spent, against the cap.
  const spent = data.spend.length ? data.spend[data.spend.length - 1][1] : 0;
  const top = Math.max(spent, data.usd_cap, 0.01);
  const money = (value) => `$${value < 10 ? value.toFixed(2) : Math.round(value)}`;
  let line = "";
  data.spend.forEach(([time, total], index) => {
    line += index ? `H${x(time)}V${meterY(total, top)}` : `M${x(time)} ${meterY(total, top)}`;
  });
  line += `H${x(end)}`;
  const capY = meterY(data.usd_cap, top);
  const cap = data.usd_cap > 0 ? `<line class="tl-cap" x1="${TL.left}" x2="${TL.width - TL.right}" y1="${capY}" y2="${capY}"></line>
    <text class="tick" x="${TL.left - 8}" y="${capY + 4}" text-anchor="end">cap ${money(data.usd_cap)}</text>` : "";
  const shown = data.usd_cap > 0 && top === data.usd_cap ? [0] : [0, top];  // the cap's label stands for the top
  const dollarTicks = shown.map((value) => `<text class="tick" x="${TL.left - 8}" y="${meterY(value, top) + 4}" text-anchor="end">${money(value)}</text>`).join("");
  const capNote = data.usd_cap > 0 ? ` of ${money(data.usd_cap)}` : "";
  const dollars = meter("spend", `Dollars spent: $${spent.toFixed(2)}${capNote}`, `${cap}<path class="tl-spend" d="${line}"></path>`, dollarTicks, data.spend);
  const present = new Set([...(data.review ? [] : ["claude"]), ...visible.map((lane) => lane.tier)]);
  const tiers = TL_TIERS.filter(([key]) => present.has(key)).map(([key, name]) => `<span><i class="tier-${key}"></i>${name}</span>`).join("");
  const show = (which, name) => `<label class="tl-show"><input type="checkbox" data-tl-show="${which}"${timelineShow[which] ? " checked" : ""}> ${name}</label>`;
  const hidden = Object.keys(timelineShow).filter((which) => !timelineShow[which]).map((which) => ` tl-hide-${which}`).join("");
  const pick = ([seconds, name]) => {  // a window no shorter than the run is all of it
    const on = seconds === wanted;
    const longer = seconds >= whole ? ' disabled title="The run is not as long: All shows it"' : "";
    return `<button type="button" data-tl-window="${seconds}" class="${on ? "on" : ""}" aria-pressed="${on}"${seconds ? longer : ""}>${name}</button>`;
  };
  const later = until + wanted;
  const moves = wanted ? `<button type="button" data-tl-pan="${Math.max(until - wanted, data.start + wanted)}" title="Earlier"${from <= data.start ? " disabled" : ""}>◀</button>
    <button type="button" data-tl-pan="${later >= end ? "end" : later}" title="Later"${until >= end ? " disabled" : ""}>▶</button>` : "";
  const range = `<div class="range-row" role="group" aria-label="The time drawn">${TL_WINDOWS.map(pick).join("")}${moves}
    <span class="meta">${esc(tlClock(from, withDay))} – ${esc(tlClock(from + span, withDay))}</span></div>`;
  const about = data.review
    ? "A lane for each agent of the review and for its lead, from when it came to its report. Click a bar for the agent, a dot for the post; a curve joins a post to its answer."
    : "The Admin's sessions on top, and a lane for each agent it started, from its start to its report. Click a bar for the task, a dot for the post; a curve joins a post to the post or task that builds on it.";
  return `<div class="card chart-card tl-view${hidden}"><h3 class="home-sub">Timeline</h3>
    <div class="sub-note meta">${about}</div>
    ${range}<div class="legend">${tiers}<span><i class="tl-key-wait"></i>waiting for its model</span><span><i class="dot tl-key-post"></i>a post</span>${data.review ? '<span><i class="tl-key-compact"></i>compacted its context</span>' : ""}
      <span>✓ done · ! blocked · ✕ failed · – stopped</span>${show("links", "links")}${show("messages", "messages")}</div>
    ${lanes}${working}${data.review ? "" : dollars}</div>`;
}
