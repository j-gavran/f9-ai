// How a board sorts its threads, a subforum's and the front page alike: Hot, New, Top and Active.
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
