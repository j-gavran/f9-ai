// The reviews of merge requests, under Code base: the merge requests of its repositories on GitLab, the form of a
// review, a review as it runs and as it ended, and the repositories whose new merge requests are reviewed by
// themselves. They use the front page's own helpers, such as esc, ago and api.
const REVIEW_STATES = {opened: "Open", merged: "Merged", closed: "Closed"};
const REVIEW_OPEN = ["waiting", "preparing", "reviewing", "merging", "posting"];  // a review that is not over
const REVIEW_BACKENDS = [["local", "GPU pcs"], ["cern", "CERN AI Gateway"], ["claude", "Claude"]];
const REVIEW_PAGE = 50;  // merge requests of a page, as the daemon gives them
const REVIEW_LATEST = 5;  // reviews above the list: every other is with its merge request
const reviewFilter = {project: "", state: "opened", text: "", page: 1};  // what the list shows, while the tab is open

const codeTabs = (on) => `<div class="tabs"><a href="#/code"${on === "code" ? ' class="on"' : ""}>Repositories</a><a href="#/reviews"${on === "reviews" ? ' class="on"' : ""}>Reviews</a></div>`;
const reviewDate = (epoch) => new Date(epoch * 1000).toLocaleString([], {dateStyle: "medium", timeStyle: "short"});
const requestLink = (item) => `#/reviews/new/${encodeURIComponent(item.project)}/${item.iid}`;

const reviewApi = (path, params = {}) => kbApi(`/api/reviews${path}`, params);
const reviewCost = (dollars) => `$${dollars.toFixed(2)}`;

// What an agent used, as the comment on GitLab has it: its tokens, its speeds, its handoff notes and its time.
function reviewUse(stats) {
  const speeds = [stats.read_s ? `read ${compact(stats.prompt / stats.read_s)}` : "", stats.write_s ? `wrote ${compact(stats.completion / stats.write_s)}` : ""].filter(Boolean);
  const cached = stats.cache_told === false ? "cache not reported" : `${compact(stats.cached)} from the cache`;
  return [
    `${compact(stats.prompt)} tokens read, ${cached}, ${compact(stats.completion)} written`,
    speeds.length ? `${speeds.join(", ")} tokens/s` : "",
    stats.compactions ? plural(stats.compactions, "compaction") : "",
    stats.seconds ? (stats.seconds < 60 ? `${stats.seconds} s` : `${Math.round(stats.seconds / 60)} min`) : "",
  ].filter(Boolean).join(" &middot; ");
}

function reviewPill(status) {
  const kind = status === "done" ? "ok" : ["failed", "killed"].includes(status) ? "bad" : REVIEW_OPEN.includes(status) || status === "running" ? "warn" : "";
  return `<span class="pill small ${kind}">${esc(status)}</span>`;
}

// A review as a model wrote it: code blocks and folded parts here, the rest as the summaries of the knowledge base.
function reviewHtml(text) {
  const out = [];
  let plain = [];
  let fence = "";
  const flush = () => {
    if (plain.length) out.push(fence ? `<pre class="mono code">${esc(plain.join("\n"))}</pre>` : kbMarkdown(plain.join("\n")));
    plain = [];
  };
  for (const line of String(text || "").split("\n")) {
    const mark = /^\s*(`{3,}|~{3,})/.exec(line);
    if (fence) {
      if (mark && mark[1].startsWith(fence) && !line.replace(/[\s`~]/g, "")) { flush(); fence = ""; }
      else plain.push(line);
      continue;
    }
    const summary = /^\s*<details>\s*<summary>(.*?)<\/summary>\s*$/.exec(line);
    if (mark) { flush(); fence = mark[1]; }
    else if (summary) { flush(); out.push(`<details><summary>${esc(summary[1])}</summary>`); }
    else if (/^\s*<\/details>\s*$/.test(line)) { flush(); out.push("</details>"); }
    else if (/^\s*-{3,}\s*$/.test(line)) { flush(); out.push("<hr>"); }
    else plain.push(line);
  }
  flush();
  return `<div class="md">${out.join("")}</div>`;
}

// The list: the merge requests of the code base's repositories, by repository, state and words, each with its latest
// review; and the latest reviews of all.
async function viewReviews() {
  let all;
  let found;
  try {
    [all, found] = await Promise.all([reviewApi(""), reviewApi("/requests", reviewFilter)]);
  } catch (error) {
    if (reviewFilter.project) { reviewFilter.project = ""; return viewReviews(); }  // its repository was removed
    return `${codeTabs("reviews")}<div class="card empty">${esc(error.message)}</div>`;
  }
  const projects = all.projects;
  const busy = projects.some((item) => item.refreshing);
  const option = (value, label, selected) => `<option value="${esc(value)}"${value === selected ? " selected" : ""}>${esc(label)}</option>`;
  const chosen = projects.filter((item) => !reviewFilter.project || item.project === reviewFilter.project);
  const oldest = Math.min(...chosen.map((item) => item.checked));
  const checked = !chosen.length ? "" : oldest ? `Brought up to date ${ago(oldest)}` : "Not read from GitLab yet";
  const failed = chosen.filter((item) => item.error).map((item) => `<div class="meta error">${esc(item.project)}: ${esc(item.error)}</div>`).join("");
  const pages = Math.max(1, Math.ceil(found.count / REVIEW_PAGE));
  const rows = found.requests.map((item) => {
    const last = item.review;
    return `<div class="event"><div><a href="${esc(item.url)}" target="_blank" rel="noopener">!${item.iid}</a> <b>${esc(item.title)}</b>
        <span class="pill small">${esc((REVIEW_STATES[item.state] || item.state).toLowerCase())}</span>${item.draft ? ' <span class="pill small">draft</span>' : ""}</div>
      <div class="meta">${esc(item.project)} &middot; ${esc(item.author_name || item.author)} &middot; ${esc(item.source)} into ${esc(item.target)} &middot; opened ${ago(item.created)}, changed ${ago(item.updated)}</div>
      <div class="acts"><a href="${requestLink(item)}">${last ? "Review again" : "Review"}</a>${last ? `<a href="#/reviews/${esc(last.id)}">Last review</a> ${reviewPill(last.status)} <span class="meta">by ${esc(last.user)} ${ago(last.created)}</span>` : ""}</div></div>`;
  }).join("");
  const on = projects.filter((item) => item.rule).length;
  const latest = all.latest.slice(0, REVIEW_LATEST).map((item) => `<div class="event"><a href="#/reviews/${esc(item.id)}"><b>!${item.iid}</b> ${esc(item.title)}</a> ${reviewPill(item.status)}${item.note ? ' <span class="pill small ok">on GitLab</span>' : ""}
      <div class="meta">${esc(item.project)} &middot; ${item.auto ? "by itself, for" : "by"} ${esc(item.user)} ${ago(item.created)} &middot; ${plural(item.agents, "agent")}${item.usd ? ` &middot; ${reviewCost(item.usd)}` : ""}</div></div>`).join("");
  mounts.push(() => {
    const form = document.getElementById("review-filter");
    form.elements.namedItem("text").addEventListener("input", () => { editing = true; });  // the page holds still meanwhile
  });
  return `${codeTabs("reviews")}<div class="card goal"><div class="label">Code base</div><h2>Reviews of merge requests</h2>
      <div class="meta">Every merge request of the code base's repositories on CERN's GitLab. Pick one, and agents review it: they work on a copy of the repository of their own, run its code,
        and read the other repositories and the knowledge base. ${all.account ? `The review goes on the merge request as a comment of ${esc(all.account)}, when you ask for that.` : "F9 AI has no service account on GitLab yet, which a master adds: until then a review stays here."}</div>
      <form class="form code-form" id="review-filter">
        <label>Repository <select name="project">${option("", "all of them", reviewFilter.project)}${projects.map((item) => option(item.project, item.project, reviewFilter.project)).join("")}</select></label>
        <label>State <select name="state">${option("", "any", reviewFilter.state)}${Object.entries(REVIEW_STATES).map(([state, label]) => option(state, label.toLowerCase(), reviewFilter.state)).join("")}</select></label>
        <label class="wide">Words <input name="text" value="${esc(reviewFilter.text)}" placeholder="of its title, author, branch or !number"></label>
        <button type="submit" class="primary">Find</button>
      </form>
      <div class="acts" style="margin-top:8px">${busy ? '<span class="meta">Reading GitLab now</span>' : `<a href="#" data-review-refresh="${esc(reviewFilter.project)}">Refresh from GitLab</a>`} <span class="meta">${checked}</span>
        <a href="#/reviews/auto" style="margin-left:10px">Automatic reviews${on ? `: on for ${on} of ${projects.length}` : ""}</a></div>${failed}</div>
    ${latest ? `<div class="card"><h3>Latest reviews</h3>${latest}</div>` : ""}
    <div class="card"><h3>${plural(found.count, "merge request")}</h3>${rows || '<div class="meta">None.</div>'}
      ${pages > 1 ? `<div class="pager" style="margin-top:10px"><button type="button" data-review-turn="-1"${found.page > 1 ? "" : " disabled"}>&larr; Previous</button><span class="meta">page ${found.page} of ${pages}</span><button type="button" data-review-turn="1"${found.page < pages ? "" : " disabled"}>Next &rarr;</button></div>` : ""}</div>`;
}

// The repositories on GitLab, each with its automatic reviews, if any, and the page that sets them up.
async function viewReviewRules() {
  const {projects} = await reviewApi("");
  const listed = projects.map((item) => {
    const counts = Object.entries(REVIEW_STATES).map(([state, label]) => `${(item.counts[state] || 0).toLocaleString()} ${label.toLowerCase()}`).join(", ");
    const rule = item.rule;
    return `<div class="event"><div><b>${esc(item.project)}</b> <span class="meta">${counts}</span>${rule ? ` <span class="pill small ${rule.error ? "bad" : "ok"}">reviewed by itself</span>` : ""}</div>
      ${rule ? `<div class="meta">Each new merge request, for ${esc(rule.user)}, on ${esc([...new Set(rule.plan.agents.map((agent) => agent.model))].join(", "))}${rule.polled ? `; last looked ${ago(rule.polled)}` : ""}</div>` : ""}
      ${rule && rule.error ? `<div class="meta error">${esc(rule.error)}</div>` : ""}${item.error ? `<div class="meta error">${esc(item.error)}</div>` : ""}
      <div class="acts"><a href="#/reviews/auto/${encodeURIComponent(item.project)}">Automatic reviews and instructions</a></div></div>`;
  }).join("");
  return `${codeTabs("reviews")}<div class="card goal"><div class="label"><a href="#/reviews">Reviews</a></div><h2>Automatic reviews</h2>
      <div class="meta">A repository can have each new merge request reviewed by itself, with settings of your own, and instructions that every review of it is told.</div></div>
    <div class="card">${listed || '<div class="meta">The code base has no repository on GitLab yet.</div>'}</div>`;
}

document.addEventListener("submit", (event) => {
  const form = event.target.closest("#review-filter");
  if (!form) return;
  event.preventDefault();
  Object.assign(reviewFilter, Object.fromEntries(new FormData(form)), {page: 1});
  editing = false;
  refresh(true);
});
document.addEventListener("change", (event) => {
  const form = event.target.closest?.("#review-filter");
  if (form && event.target.tagName === "SELECT") form.requestSubmit();
});
document.addEventListener("click", async (event) => {
  const turn = event.target.closest?.("[data-review-turn]");
  if (turn && !turn.disabled) {
    reviewFilter.page += Number(turn.dataset.reviewTurn);
    await refresh(true);
    window.scrollTo({top: 0});
    return;
  }
  const link = event.target.closest?.("[data-review-refresh]");
  if (!link) return;
  event.preventDefault();
  try {
    await api("/api/reviews/refresh", {project: link.dataset.reviewRefresh});
  } catch (error) {
    alert(error.message);
  }
  refresh(true);
});

// The settings of a review, in `root`: its agents, each row with a model, an effort and how many of them, the lead of
// several, those for hire when they talk, and under Settings its limits and what it may do. `plan` is where it starts
// from; return {value}, the settings now.
const ReviewForm = (() => {
  const LIMITS = [
    ["max_turns", "Model turns of an agent", "1", "1"], ["time_minutes", "Minutes in all, 0 for no end", "0", "1"],
    ["command_minutes", "Minutes an agent waits for a command", "1", "1"], ["compact_at", "Compact at this part of the context", "0.1", "0.05"],
    ["max_compactions", "Handoff notes of an agent", "0", "1"], ["max_tokens", "Tokens of a reply", "1024", "1024"],
    ["lead_compact_tokens", "Compact the lead at this many tokens of context", "100000", "1000"],
    ["remind_every", "Turns between reminders to use the forum when they talk, 0 for none", "0", "1"],
    ["checks", "Findings of others an agent checks before it reports when they talk, 0 for none", "0", "1"],
  ];
  const CHOICES = [
    ["run_code", "Run code: build it, make environments and run its tests"],
    ["submodules", "Check out its submodules"],
    ["post", "Post the review on GitLab when it is done"],
    ["on_lines", "Full review: comment on the lines of the change, each finding on its line, then the verdict in one comment"],
    ["gpu", "Let the agents use the GPU of my own runner's pc, all of it"],
  ];

  // How many agents F9 AI runs at once on model `name`: by the masters' budget, and on a local one by its pcs.
  const most = (options, name) => ((options.supply || {})[name] || {agents: Infinity}).agents;

  function modelSelect(options, selected) {
    const groups = REVIEW_BACKENDS.map(([backend, title]) => {
      const barred = backend === "claude" && !options.claude;
      const items = options.models.filter((item) => item.backend === backend)
        .map((item) => {
          const agents = most(options, item.name);
          return `<option value="${esc(item.name)}"${item.name === selected ? " selected" : ""}${barred || !agents ? " disabled" : ""}>${esc(item.name)}${agents < Infinity ? ` (${agents || "none"} at once)` : ""}</option>`;
        }).join("");
      return items ? `<optgroup label="${title}${barred ? ": you pledge 0% of Claude" : ""}">${items}</optgroup>` : "";
    }).join("");
    return `<select data-field="model" aria-label="Model">${groups}</select>`;
  }

  function effortSelect(options, name, selected) {
    const model = options.models.find((item) => item.name === name);
    const efforts = model ? model.efforts : [];
    if (!efforts.length) return '<select data-field="effort" aria-label="Effort" disabled><option value="">no efforts</option></select>';
    return `<select data-field="effort" aria-label="Effort"><option value="">its own${model.effort ? `: ${esc(model.effort)}` : ""}</option>${efforts.map((effort) => `<option${effort === selected ? " selected" : ""}>${esc(effort)}</option>`).join("")}</select>`;
  }

  // The agents of a plan as rows: those that are the same in one, with how many there are.
  function grouped(agents) {
    const rows = [];
    for (const agent of agents) {
      const same = rows.find((row) => ["model", "effort", "focus"].every((key) => (row[key] || "") === (agent[key] || "")));
      if (same) same.count += 1;
      else rows.push({...agent, count: 1});
    }
    return rows;
  }

  const total = (rows) => rows.reduce((sum, row) => sum + row.count, 0);

  // A row of the form: of the agents, or, with an `index` such as x0, of those for hire, whose task the lead gives.
  function agentRow(options, agent, index, several, room) {
    const extra = String(index).startsWith("x");
    return `<div class="review-row" data-index="${index}"><b>${extra ? "For hire" : agent.count > 1 ? "Agents" : "Agent"}</b>
      ${modelSelect(options, agent.model)}${effortSelect(options, agent.model, agent.effort)}
      <label class="count" title="How many of this agent">&times;<input type="number" data-field="count" min="1"${room < Infinity ? ` max="${room}"` : ""} step="1" value="${agent.count}" aria-label="How many"></label>
      ${several ? `<button type="button" class="drop" data-drop="${index}" title="Remove" aria-label="Remove">&times;</button>` : "<span></span>"}
      ${extra ? "" : `<input data-field="focus" value="${esc(agent.focus)}" placeholder="Look at this above all (optional)" aria-label="Its focus">`}</div>`;
  }

  function mount(root, options, plan) {
    const now = JSON.parse(JSON.stringify({...options.defaults, ...plan}));
    // A model that is gone from F9 AI, or that this user may not take, such as of another's review: the first they may.
    const usable = REVIEW_BACKENDS.flatMap(([backend]) => options.models.filter((item) => item.backend === backend && (backend !== "claude" || options.claude) && most(options, item.name)));
    for (const agent of [...now.agents, ...now.extra, ...(now.lead ? [now.lead] : [])]) {
      if (!usable.some((item) => item.name === agent.model)) Object.assign(agent, {model: usable.length ? usable[0].name : "", effort: ""});
    }
    now.agents = grouped(now.agents);
    now.extra = grouped(now.extra);
    const talk = () => now.discuss && total(now.agents) > 1;
    const rows = () => [...(talk() ? now.extra : []), ...now.agents];  // those for hire give way first
    // How many may run at once on model `name`, but those of row `but`: the lead too when they talk, else it comes last.
    const taken = (name, but) => total(rows().filter((agent) => agent !== but && agent.model === name))
      + (talk() && now.lead && now.lead.model === name ? 1 : 0);
    const room = (agent) => Math.max(1, most(options, agent.model) - taken(agent.model, agent));
    const draw = () => {
      for (const agent of rows()) agent.count = Math.min(agent.count, room(agent));
      const several = total(now.agents) > 1;
      if (several && !now.lead) now.lead = {model: now.agents[0].model, effort: now.agents[0].effort};
      root.querySelector("[data-part=agents]").innerHTML = now.agents.map((agent, index) => agentRow(options, agent, index, now.agents.length > 1, room(agent))).join("")
        + (several ? `<div class="review-row" data-index="lead"><b>Lead</b>${modelSelect(options, now.lead.model)}${effortSelect(options, now.lead.model, now.lead.effort)}<span></span><span></span>
          <div class="hint">Checks what the others find, and writes the one review. When they talk, it is their Admin: it reads the change, gives each of them its role, and stops them.</div></div>
          <label class="choice"><input type="checkbox" data-key="discuss"${now.discuss ? " checked" : ""}> Let the agents talk: they share a subforum as they work, the lead gives each a role, and they check each other's findings. Else each reviews the whole change alone</label>` : "")
        + (talk() ? `${now.extra.map((agent, index) => agentRow(options, agent, `x${index}`, true, room(agent))).join("")}
          <div><button type="button" data-hire>Add an agent for hire</button> <span class="hint">These do not start with the review. The lead or an agent starts one only when the work needs it, each once, and can start no others.</span></div>` : "");
      root.querySelector("[data-part=total]").textContent = plural(total(now.agents), "agent");
      const over = [...new Set([...rows(), ...(now.lead ? [now.lead] : [])].map((agent) => agent.model))].filter((name) => taken(name) > most(options, name));
      root.querySelector("[data-part=over]").textContent = over.map((name) => `${name}: ${most(options, name)} at once, and you picked ${taken(name)}${now.discuss && now.lead.model === name ? ", the lead too" : ""}. Pick another model for the others.`).join(" ");
    };
    root.innerHTML = `<div class="section"><h3>Agents</h3><div class="rows" data-part="agents"></div>
        <div style="margin-top:8px"><button type="button" data-add>Add another agent</button> <span class="hint" data-part="total"></span></div>
        <div class="hint" style="color:var(--bad)" data-part="over"></div>
        ${options.claude ? "" : '<div class="hint">Claude models are for those who pledge some of their Claude subscription: <a href="#/pledge">your pledge</a> is 0%.</div>'}</div>
      <label class="field">Instructions for the agents <textarea data-key="guidance" rows="3" placeholder="What the agents should know or look at (optional)">${esc(now.guidance)}</textarea></label>
      <div class="rows">${CHOICES.map(([key, label]) => `<label class="choice"><input type="checkbox" data-key="${key}"${now[key] ? " checked" : ""}> ${label}</label>`).join("")}
        <div class="hint">All the agents of reviews on a pc, however many, have at most ${Math.round(options.pc_share * 100)}% of its memory and cores together.</div>
        ${options.account ? "" : '<div class="hint">F9 AI has no service account on GitLab yet: the review stays here until a master adds one.</div>'}</div>
      <details><summary>Limits</summary><div class="review-limits">${LIMITS.map(([key, label, least, step]) => `<label>${label} <input type="number" data-key="${key}" min="${least}" step="${step}" value="${esc(now[key])}"></label>`).join("")}</div></details>`;
    draw();
    // The list that has the row `index` of the form, and its place there.
    const place = (index) => index.startsWith("x") ? [now.extra, Number(index.slice(1))] : [now.agents, Number(index)];
    root.addEventListener("input", (event) => {
      const row = event.target.closest(".review-row");
      const {field, key} = event.target.dataset;
      if (row && field) {
        const [list, at] = place(row.dataset.index);
        const agent = row.dataset.index === "lead" ? now.lead : list[at];
        agent[field] = field === "count" ? Math.min(room(agent), Math.max(1, Math.floor(Number(event.target.value)) || 1)) : event.target.value;
        if (field === "model") agent.effort = "";  // of the model before
        if (field === "model") draw();
      } else if (key) {
        now[key] = event.target.type === "checkbox" ? event.target.checked : event.target.value;
        if (key === "discuss") draw();  // the lead then works beside them, and counts
      }
    });
    root.addEventListener("change", (event) => {
      if (event.target.dataset.field === "count") draw();  // once typed: a second agent brings the lead
    });
    root.addEventListener("click", (event) => {
      const drop = event.target.closest("[data-drop]"), hire = event.target.closest("[data-hire]");
      if (drop) {
        const [list, at] = place(drop.dataset.drop);
        list.splice(at, 1);
      } else if (hire || event.target.closest("[data-add]")) {
        const list = hire ? now.extra : now.agents;
        const last = list[list.length - 1] || now.agents[now.agents.length - 1];
        const free = [{name: last.model}, ...usable].find((item) => taken(item.name) < most(options, item.name)) || {name: last.model};
        list.push({model: free.name, effort: free.name === last.model ? last.effort : "", ...(hire ? {} : {focus: ""}), count: 1});
      } else return;
      draw();
    });
    const each = (list) => list.flatMap(({count, ...agent}) => Array.from({length: count}, () => ({...agent})));
    return {value: () => ({...now, agents: each(now.agents), extra: talk() ? each(now.extra) : [], lead: total(now.agents) > 1 ? now.lead : null})};
  }

  return {mount};
})();

// The form of a review of merge request `iid` of `project`, from the settings of review `like` when given.
async function viewNewReview(project, iid, like) {
  const [options, found, before] = await Promise.all([
    reviewApi("/options"), reviewApi("/request", {project, iid}), like ? reviewApi(`/${encodeURIComponent(like)}`) : null,
  ]);
  const item = found.request;
  mounts.push(() => {
    const form = document.getElementById("review-form");
    const settings = ReviewForm.mount(form.querySelector("[data-part=settings]"), options, before ? before.plan : {});
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const button = form.querySelector("button[type=submit]");
      button.disabled = true;
      try {
        const review = await api("/api/reviews", {project, iid: item.iid, plan: settings.value()});
        location.hash = `#/reviews/${review.id}`;
      } catch (error) {
        form.querySelector(".note").textContent = error.message;
        button.disabled = false;
      }
    });
  });
  const earlier = found.reviews.map((review) => `<div class="event"><a href="#/reviews/${esc(review.id)}">Review of ${reviewDate(review.created)}</a> ${reviewPill(review.status)} <span class="meta">by ${esc(review.user)}</span></div>`).join("");
  return `${codeTabs("reviews")}<div class="card goal"><div class="label"><a href="#/reviews">Reviews</a> &rsaquo; ${esc(project)}</div>
      <h2><a href="${esc(item.url)}" target="_blank" rel="noopener">!${item.iid}</a> ${esc(item.title)}</h2>
      <div class="meta">${esc((REVIEW_STATES[item.state] || item.state).toLowerCase())}${item.draft ? ", draft" : ""} &middot; ${esc(item.author_name || item.author)} &middot; ${esc(item.source)} into ${esc(item.target)}</div></div>
    <form class="card form" id="review-form"><div class="form" data-part="settings"></div>
      <div><button type="submit" class="primary">Start the review</button> <span class="hint note error"></span></div></form>
    ${earlier ? `<div class="card"><h3>Its reviews so far</h3>${earlier}</div>` : ""}`;
}

// The automatic reviews of `project`, with the settings of each, and what every review of it is told.
async function viewAutoReviews(project) {
  const [options, all] = await Promise.all([reviewApi("/options"), reviewApi("")]);
  const item = all.projects.find((found) => found.project === project);
  if (!item) return `${codeTabs("reviews")}<div class="card empty">No repository ${esc(project)} on GitLab in the code base. <a href="#/reviews">All reviews</a></div>`;
  const rule = item.rule;
  const mine = !rule || rule.user === front.user || front.master;
  mounts.push(() => {
    const guidance = document.getElementById("review-guidance");
    guidance.addEventListener("submit", async (event) => {
      event.preventDefault();
      const note = guidance.querySelector(".note");
      try {
        await api("/api/reviews/guidance", {project, text: guidance.elements.namedItem("text").value});
        note.textContent = "Kept: every review from now on is told it.";
      } catch (error) {
        note.textContent = error.message;
      }
    });
    const form = document.getElementById("review-rule");
    if (!form) return;
    const settings = ReviewForm.mount(form.querySelector("[data-part=settings]"), options, rule ? rule.plan : {});
    const send = async (on) => {
      try {
        await api("/api/reviews/rule", {project, on, drafts: form.elements.namedItem("drafts").checked, plan: settings.value()});
        location.hash = "#/reviews/auto";
      } catch (error) {
        form.querySelector(".note").textContent = error.message;
      }
    };
    form.addEventListener("submit", (event) => { event.preventDefault(); send(true); });
    const off = form.querySelector("[data-off]");
    if (off) off.addEventListener("click", () => send(false));
  });
  const every = options.poll_minutes ? `F9 AI looks for new ones every ${plural(options.poll_minutes, "minute")}.` : "F9 AI's config has them off for now: review.poll_minutes is 0.";
  return `${codeTabs("reviews")}<div class="card goal"><div class="label"><a href="#/reviews">Reviews</a> &rsaquo; <a href="#/reviews/auto">Automatic</a> &rsaquo; ${esc(project)}</div><h2>Automatic reviews</h2>
      <div class="meta">Each merge request opened from now on is reviewed once, by itself, with the settings below, on the runner and the pledge of who turns this on. ${every}</div>
      ${rule ? `<div style="margin-top:6px">On since ${reviewDate(rule.since)}, for ${esc(rule.user)}.</div>${rule.error ? `<div class="meta error">${esc(rule.error)}</div>` : ""}` : ""}</div>
    ${mine ? `<form class="card form" id="review-rule"><div class="form" data-part="settings"></div>
      <label class="choice"><input type="checkbox" name="drafts"${rule && rule.drafts ? " checked" : ""}> Review drafts too: else one is reviewed once it is ready</label>
      <div><button type="submit" class="primary">${rule ? "Keep these settings" : "Turn on"}</button>${rule ? ' <button type="button" data-off>Turn off</button>' : ""} <span class="hint note error"></span></div></form>`
      : `<div class="card empty">${esc(rule.user)} set them up: they change them, or a master does.</div>`}
    <form class="card form" id="review-guidance"><label class="field">What every review of ${esc(project)} is told, automatic or not
        <textarea name="text" rows="6" placeholder="Such as how to build and test it, its conventions, and what to look at">${esc(item.guidance)}</textarea></label>
      <div><button type="submit" class="primary">Keep</button> <span class="hint note"></span></div></form>`;
}

// What the agents of the reviews do: the steps of their transcripts, as the daemon hears them while they work.
const reviewLogs = new Map();  // of each agent whose log was opened, its events: the page asks for what is new alone
const reviewOpened = new Set();  // the parts of the logs that their viewer opened, still open as the page draws them again
const reviewClock = (epoch) => new Date(epoch * 1000).toLocaleTimeString([], {hour12: false});
const logLink = (review, position) => `#/reviews/${esc(review)}/log/${position}`;

document.addEventListener("toggle", (event) => {
  const key = event.target.dataset?.reviewPart;
  if (key) event.target.open ? reviewOpened.add(key) : reviewOpened.delete(key);
}, true);

// A part of a log that opens at a click: its first line, and the whole of it.
function reviewPart(key, first, whole, code = true) {
  return `<details class="step-part" data-review-part="${esc(key)}"${reviewOpened.has(key) ? " open" : ""}><summary>${first}</summary>
    ${code ? `<pre class="mono step-text">${esc(whole)}</pre>` : whole}</details>`;
}

const clipLine = (line, most) => esc(line.length > most ? `${line.slice(0, most)}\u2026` : line);
const linesOf = (text) => String(text || "").split("\n").map((found) => found.trim()).filter(Boolean);
const firstLine = (text, most = 160) => clipLine(linesOf(text)[0] || "", most);

// What a tool gave back, in a line: of a command its last, which says how it went, after its exit code if it failed.
function outputLine(output) {
  const [code] = String(output || "").match(/^\[exit code \d+\]/) || [];
  if (!code) return firstLine(output);
  const last = linesOf(output.slice(code.length)).pop() || "";
  return clipLine(code === "[exit code 0]" ? last : `${code} ${last}`, 160);
}

const lastStep = (events) => events.findLastIndex((event) => event.kind !== "harness");  // of the agent itself

// One step of agent `agent`: a turn of its model with its thinking and its tool calls, what a tool gave back, what it
// was told, or what F9 AI did with it, such as having it write handoff notes. In `brief`, on the page of the review,
// the steps say no more than their first lines.
function reviewStep(agent, event, brief) {
  const key = `${agent}:${event.position}`;
  const open = (part, first, whole, code) => (brief ? `<div class="step-line">${first}</div>` : reviewPart(`${key}:${part}`, first, whole, code));
  if (event.kind === "harness") return `<div class="step"><b>F9 AI</b> <span class="meta">${reviewClock(event.at)} ${esc(event.text)}</span></div>`;
  if (event.kind === "user") {
    const label = event.position ? "Told" : "Its task";
    return `<div class="step">${open("text", `<b>${label}</b> <span class="meta">${reviewClock(event.at)} ${firstLine(event.text)}</span>`, event.text)}</div>`;
  }
  if (event.kind === "tool") {
    const failed = /^(Error|\[timed out|\[exit code (?!0\]))/.test(event.output || "");
    return `<div class="step step-output">${open("output", `<span class="meta${failed ? " error" : ""}">${esc(event.name)} gave ${plural(event.length, "character")}: ${outputLine(event.output)}</span>`, event.output)}</div>`;
  }
  const thought = event.reasoning ? open("reasoning", `<span class="meta">Thought: ${firstLine(event.reasoning)}</span>`, event.reasoning) : "";
  const said = event.text ? (brief ? `<div class="step-line">${firstLine(event.text, 300)}</div>` : reviewHtml(event.text)) : "";
  const calls = event.calls.map((call, index) => open(`call${index}`, `<span class="mono">&rarr; ${esc(call.name)}(${esc(call.preview)})</span>`, call.arguments)).join("");
  return `<div class="step"><b>Turn ${event.turn}</b> <span class="meta">${reviewClock(event.at)}</span>${thought}${said}${calls}</div>`;
}

// What a running agent does right now: `last` is its latest step.
function reviewNow(agent, last) {
  const now = agent.now || {};
  const since = now.since ? ` <span class="meta">since ${reviewClock(now.since)}</span>` : "";
  const line = String(now.line || "").replace(/^->\s*/, "");
  const waits = last?.kind === "assistant" && last.calls.length === 1 && /(^|__)wait$/.test(last.calls[0].name);  // in the forum
  let doing;
  if (agent.status === "waiting") doing = "Waits for a free place on its model";
  else if (now.draft) doing = `Thinks and writes${since}<pre class="mono step-text step-draft">${esc(now.draft)}</pre>`;
  else if (waits) {
    const [, most] = String(last.calls[0].preview || "").match(/seconds=([\d.]+)/) || [];
    doing = `Waits for news from the other agents${most ? `, ${Number(most)} s at most` : ""}${since}`;
  } else if (last?.kind === "assistant" && last.calls.length) doing = `Runs ${plural(last.calls.length, "tool call")}${since}<div class="mono step-line">${esc(line)}</div>`;
  else if (agent.stats.turns || last?.turn) doing = `Waits for its model's next turn${since}`;
  else doing = `Starts${since}<div class="mono step-line">${esc(line)}</div>`;  // such as the model that loads
  return `<div class="step step-now"><b>Now</b> ${doing}</div>`;
}

// The whole log of the agent at `position` of review `id`, the oldest step first, as it grows.
async function viewReviewLog(id, position) {
  const key = `${id}/${position}`;
  let found;
  try {
    const known = reviewLogs.get(key) || [];
    const start = Math.max(lastStep(known), 0);  // the last may have grown
    found = await reviewApi(`/${encodeURIComponent(id)}/log/${encodeURIComponent(position)}`, {start});
    const same = !known.length || (found.events.length && known[0].agent === found.agent.agent);
    if (!same) {  // another agent took its place, after a restart of F9 AI
      reviewLogs.delete(key);
      return viewReviewLog(id, position);
    }
    reviewLogs.set(key, [...known.slice(0, start), ...found.events.map((event) => ({...event, agent: found.agent.agent}))]);
  } catch (error) {
    return `${codeTabs("reviews")}<div class="card empty">${esc(error.message)} <a href="#/reviews">All reviews</a></div>`;
  }
  const {agent, review} = found;
  const events = reviewLogs.get(key);
  const running = ["waiting", "running"].includes(agent.status);
  const steps = events.map((event) => reviewStep(agent.agent, event, false)).join("");
  return `${codeTabs("reviews")}<div class="card goal"><div class="label"><a href="#/reviews">Reviews</a> &rsaquo; <a href="#/reviews/${esc(review.id)}">!${review.iid} ${esc(review.title)}</a></div>
      <h2>${esc(agent.title)} ${reviewPill(agent.status)}</h2>
      <div class="meta">${esc(agent.model)}${agent.effort ? ` ${esc(agent.effort)}` : ""}${agent.stats.turns ? ` &middot; ${plural(agent.stats.turns, "turn")}, ${plural(agent.stats.tools, "tool call")} &middot; ${reviewUse(agent.stats)}` : ""}</div>
      ${agent.why ? `<div class="meta">${esc(agent.why)}</div>` : ""}</div>
    <div class="card"><h3>What it did</h3>${steps || (running ? "" : '<div class="empty">Nothing is kept: a log goes after 30 days.</div>')}${running ? reviewNow(agent, events[lastStep(events)]) : ""}</div>`;
}

// One review: its agents as they work, and what they found.
async function viewReview(id) {
  let item;
  try {
    item = await reviewApi(`/${encodeURIComponent(id)}`);
  } catch (error) {
    return `${codeTabs("reviews")}<div class="card empty">${esc(error.message)} <a href="#/reviews">All reviews</a></div>`;
  }
  const running = REVIEW_OPEN.includes(item.status);
  const mine = item.user === front.user || front.master;
  const act = (label, action, danger = false) => `<a href="#"${danger ? ' class="danger"' : ""} data-review-act="${esc(JSON.stringify([item.id, action]))}">${label}</a>`;
  const acts = [
    running && item.status !== "posting" && mine ? act("Stop", "stop", true) : "",
    item.status === "done" && !item.note && mine ? act("Post on GitLab", "post") : "",
    running ? "" : `<a href="${requestLink(item)}/${esc(item.id)}">Run it again</a>`,
  ].join("");
  const kill = (agent) => {
    if (!mine || !["reviewing", "merging"].includes(item.status) || !["waiting", "running"].includes(agent.status)) return "";
    const ask = `Kill ${agent.title}? It stops at once, without a report.${agent.role === "lead" ? " No other lead takes its place: the review will be the reports of the others, one after another." : ""}`;
    return ` <button type="button" class="pill small bad" data-review-act="${esc(JSON.stringify([item.id, "kill", agent.position]))}" data-ask="${esc(ask)}">Kill</button>`;
  };
  const agents = item.agents.map((agent) => {
    const did = agent.stats.turns ? `${plural(agent.stats.turns, "turn")}, ${plural(agent.stats.tools, "tool call")}${agent.runner ? ` on ${esc(agent.runner)}` : ""}
      <div class="meta">${reviewUse(agent.stats)}</div>` : "";
    const log = agent.events ? `<div><a href="${logLink(item.id, agent.position)}">Its log</a></div>` : "";
    return `<tr><td>${esc(agent.title)}${agent.focus ? `<div class="meta">${esc(agent.focus)}</div>` : ""}</td><td>${esc(agent.model)}${agent.effort ? ` <span class="meta">${esc(agent.effort)}</span>` : ""}</td>
      <td>${reviewPill(agent.status)}${kill(agent)}</td><td>${did}${agent.why ? `<div class="meta">${esc(agent.why)}</div>` : ""}${log}</td><td>${agent.usd ? reviewCost(agent.usd) : ""}</td></tr>`;
  }).join("");
  const live = item.agents.filter((agent) => agent.steps).map((agent) => `<div class="card"><h3>What ${item.agents.length > 1 ? `${esc(agent.title)} does` : "it does"} now</h3>
      ${agent.steps.map((event) => reviewStep(agent.agent, event, true)).join("")}${reviewNow(agent, agent.steps[lastStep(agent.steps)])}
      ${agent.events ? `<div class="acts"><a href="${logLink(item.id, agent.position)}">The whole log, with its thinking and outputs</a></div>` : ""}</div>`).join("");
  const reports = item.agents.length > 1 ? item.agents.filter((agent) => agent.report && agent.role !== "lead")
    .map((agent) => `<details class="skill"><summary><b>${esc(agent.title)}</b> <span class="meta">${esc(agent.model)}</span></summary>${reviewHtml(agent.report)}</details>`).join("") : "";
  return `${codeTabs("reviews")}<div class="card goal"><div class="label"><a href="#/reviews">Reviews</a> &rsaquo; ${esc(item.project)}</div>
      <h2><a href="${esc(item.url)}" target="_blank" rel="noopener">!${item.iid}</a> ${esc(item.title)} ${reviewPill(item.status)}${item.note ? ` <a class="pill small ok" href="${esc(`${item.url}#note_${item.note}`)}" target="_blank" rel="noopener">on GitLab</a>` : ""}</h2>
      <div class="meta">${item.auto ? "By itself, for" : "Asked by"} ${esc(item.user)}, ${reviewDate(item.created)}${item.ended ? `, done ${reviewDate(item.ended)}` : ""}${item.request.head ? ` &middot; at <span class="mono">${esc(item.request.head.slice(0, 8))}</span>` : ""}${item.usd ? ` &middot; ${reviewCost(item.usd)}` : ""}</div>
      ${item.why ? `<div class="meta${item.status === "failed" ? " error" : ""}">${esc(item.why)}</div>` : ""}
      ${item.forum ? `<div class="meta">Its agents ${running ? "talk" : "talked"} in <a href="${forumLink(item.forum)}">f/${esc(item.forum)}</a></div>` : ""}
      <div class="acts" style="margin-top:6px">${acts}</div></div>
    ${item.final ? `<div class="card"><h3>The review</h3>${reviewHtml(item.final)}</div>` : ""}
    <div class="card"><h3>Its agents</h3><table><tr><th>Role</th><th>Model</th><th>State</th><th>Work</th><th>Cost</th></tr>${agents}</table>
      ${item.hire ? `<div class="meta">For hire, if the work needs it: ${esc(item.hire)}</div>` : ""}</div>
    ${live}
    ${reports ? `<div class="card"><h3>What each reported</h3>${reports}</div>` : ""}`;
}

document.addEventListener("click", async (event) => {
  const link = event.target.closest?.("[data-review-act]");
  if (!link) return;
  event.preventDefault();
  const [id, action, agent] = JSON.parse(link.dataset.reviewAct);
  const ask = action === "post" ? "Post this review on the merge request, for everyone who sees it?" : link.dataset.ask;
  if (ask && !confirm(ask)) return;
  try {
    await api(`/api/reviews/${id}/${action}`, {agent});
  } catch (error) {
    alert(error.message);
  }
  refresh(true);
});

// The view of address `parts`, after #/reviews.
function viewReviewPages(parts) {
  const [first, project, iid, like] = parts.map(decodeURIComponent);
  if (first === "new" && iid) return viewNewReview(project, iid, like);
  if (project === "log" && iid) return viewReviewLog(first, iid);
  if (first === "auto") return project ? viewAutoReviews(project) : viewReviewRules();
  return first ? viewReview(first) : viewReviews();
}

// The service account on the Master page, which posts the reviews: who it is, and its token to add, which the page
// never shows again.
function serviceAccountCard(account, act) {
  const token = `<form class="form code-form" id="service-account"><label class="wide">${account ? "A new token" : "Its access token"}, of the scope api <input name="token" type="password" autocomplete="off" required></label>
      <label class="wide">Why <input name="reason" placeholder="The masters' log keeps it" required></label>
      <button type="submit" class="primary">${account ? "Replace" : "Add"}</button><span class="hint note error"></span></form>`;
  return `<div class="card"><h3>Service account on GitLab</h3>
      <div>${account ? `${esc(account.username)}${account.expires ? `, its token until ${esc(account.expires)}` : ""}, added by ${esc(account.added_by)} ${ago(account.added)}` : "None: reviews of merge requests stay on the website."}</div>
      ${account ? `<div class="acts">${act("Remove", "service-account/remove", {}, true)}</div>` : ""}${token}
      <div class="meta" style="margin-top:6px">It posts the <a href="#/reviews">reviews</a> as comments, and reads the merge requests. Give it the Reporter role on each project whose merge requests are reviewed. The token stays in the daemon's own folder.</div></div>`;
}
document.addEventListener("input", (event) => { if (event.target.closest?.("#service-account")) editing = true; });
document.addEventListener("submit", async (event) => {
  const form = event.target.closest("#service-account");
  if (!form) return;
  event.preventDefault();
  try {
    await api("/api/master/service-account/add", Object.fromEntries(new FormData(form)));
    editing = false;
    refresh(true);
  } catch (error) {
    form.querySelector(".note").textContent = error.message;
  }
});
