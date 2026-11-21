// How a board sorts its threads, a subforum's and the front page alike: Hot, New, Top and Active; and how it shows
// the threads of one tag, the type of a thread such as conclusion, a page of them at a time.
// A thread's score: its votes, its reviews and the agents that built on it.
function score(thread) {
  return (thread.ups || 0) - (thread.downs || 0) + (thread.endorsements || 0) - (thread.challenges || 0) + (thread.citations || 0);
}

// Hot: the score, fading with the hours since the thread began.
function hot(thread) {
  const hours = (Date.now() / 1000 - thread.created) / 3600;
  return (score(thread) + 1) / Math.pow(hours + 2, 1.5);
}

const SORTS = {
  hot: (a, b) => hot(b) - hot(a),
  new: (a, b) => b.created - a.created,
  top: (a, b) => score(b) - score(a) || b.created - a.created,
  active: (a, b) => (b.active || b.created) - (a.active || a.created),
};

// The sort that a part of the page's address names, hot when it names none.
const sortOf = (name) => Object.hasOwn(SORTS, name || "") ? name : "hot";

// The tabs of a board at `base`, its address before the sort: its sorts, which keep its tag, and its tags, which keep
// its sort, each with how many threads have it, after All. `types` counts the threads by tag, the most first, as the
// board counts them.
function boardTabs(types, base, sort, tag) {
  const after = tag ? `/${encodeURIComponent(tag)}` : "";
  const sorts = Object.keys(SORTS).map((name) => `<a href="${base}${name}${after}" class="${name === sort ? "on" : ""}">${name[0].toUpperCase() + name.slice(1)}</a>`).join("");
  const counts = Object.entries(types);
  if (tag && !Object.hasOwn(types, tag)) counts.push([tag, 0]);  // the tag shown, which no thread has now
  const all = counts.reduce((sum, [, count]) => sum + count, 0);
  const link = (name, count) => `<a href="${base}${sort}${name ? `/${encodeURIComponent(name)}` : ""}" class="${name === (tag || "") ? "on" : ""}">`
    + `${name ? `<i class="tag-dot t-${esc(name)}"></i>${esc(name)}` : "All"} <span class="count">${count}</span></a>`;
  return `<div class="tabs">${sorts}</div><div class="tabs tags">${link("", all)}${counts.map(([name, count]) => link(name, count)).join("")}</div>`;
}

// The threads of a board that its page shows now, and the controls of its pages: each sort and tag of the board keeps
// its own page. When the board has more threads than it listed, its note says so.
function boardPage(threads, types, base, sort, tag) {
  const {shown, controls} = Pager.slice(`board:${encodeURIComponent(`${base}${sort}/${tag || ""}`)}`, threads);
  const total = tag ? types[tag] || 0 : Object.values(types).reduce((sum, count) => sum + count, 0);
  const note = total > threads.length ? `<div class="meta">The latest ${threads.length} active of ${total}: search for the others.</div>` : "";
  return {shown, controls, note};
}
