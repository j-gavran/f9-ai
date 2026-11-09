// The crew editor, on a subforum's Crew page and in the form of a new subforum. Its owner picks the agents one by one,
// which the hub hires and keeps so, or gives a quota of models for the Admin to hire within; and the Admin's Claude
// models, with their effort. `options` says what may be picked: the roles, the specialists, the models with their
// efforts and prices, what the swarm has of each, as its users pledged them, and the crew it suggests.
const CrewEditor = (() => {
  const h = (value) => String(value ?? "").replace(/[&<>"']/g, (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
  const BACKENDS = [["local", "GPU pcs"], ["claude", "Claude"], ["cern", "CERN AI Gateway"]];
  const GROUPS = ["local", "all"];  // in a quota: every model of the GPU pcs, or every model of the swarm
  const ROOM = {local: "their slots", all: "their room"};  // what bounds the agents on them: slots and pledges

  const opened = new Set();  // the agents' rows whose info is open: still open as the page draws the editor again
  const modelOf = (options, name) => options.models.find((item) => item.name === name);
  const price = (item) => (item && item.price ? item.price[0] : 0);

  // What the swarm has of model `name`: of a model of the GPU pcs, the agents its pcs run at once, pledged by F9; of
  // a Claude or CERN model, what its users pledge. Nothing on a swarm of your own, whose accounts are yours.
  function supply(options, name) {
    if (!options.supply) return "";
    const local = Object.values(options.supply).filter((found) => found.backend === "local");
    if (name === "local") {
      const pcs = new Set(local.flatMap((found) => found.hosts));
      return local.length ? `every model of the ${pcs.size} GPU pcs, pledged by ${local[0].users.join(", ")}` : "";
    }
    if (name === "all") return "every model of the swarm: those of the GPU pcs, and every Claude and CERN model, as far as the users pledge them";
    const found = options.supply[name];
    if (!found) return "";
    if (found.backend === "local") {
      const where = `${found.agents} at once on ${found.hosts.length} pc${found.hosts.length === 1 ? "" : "s"}, pledged by ${found.users.join(", ")}`;
      return found.online ? where : `${where}; no runner reaches them now`;
    }
    if (!found.agents) return "nobody pledges it yet: agents on it wait for a pledge";
    return `${found.agents} at once pledged by ${found.users.join(", ")}; ${found.online} online now`;
  }

  function modelSelect(options, selected, allowed, local, disabled) {
    const groups = BACKENDS.map(([backend, title]) => {
      let items = options.models.filter((item) => item.backend === backend && (!allowed || allowed.includes(item.name)))
        .map((item) => `<option value="${h(item.name)}"${item.name === selected ? " selected" : ""}>${h(item.name)}</option>`).join("");
      if (local && backend === "local") items = `<option value="local"${selected === "local" ? " selected" : ""}>local: every model of the GPU pcs</option>${items}`;
      return items ? `<optgroup label="${title}">${items}</optgroup>` : "";
    }).join("");
    const all = local ? `<option value="all"${selected === "all" ? " selected" : ""}>all: every model of the swarm</option>` : "";
    return `<select data-field="model" aria-label="Model"${disabled}>${all}${groups}</select>`;
  }

  function effortSelect(options, name, selected, blank, disabled) {
    const found = modelOf(options, name);
    if (!found || !found.efforts.length) return `<select data-field="effort" aria-label="Effort" disabled><option value="">no effort levels</option></select>`;
    const first = `<option value="">${h(blank)}${found.effort ? `: ${h(found.effort)}` : ""}</option>`;
    const others = found.efforts.map((effort) => `<option${effort === selected ? " selected" : ""}>${h(effort)}</option>`).join("");
    return `<select data-field="effort" aria-label="Effort"${disabled}>${first}${others}</select>`;
  }

  function roleSelect(options, selected, disabled) {
    const option = (item) => `<option value="${h(item.name)}"${item.name === selected ? " selected" : ""}>${h(item.name)}</option>`;
    const specialists = options.specialists.map(option).join("");
    return `<select data-field="role" aria-label="Role"${disabled}><optgroup label="Roles">${options.roles.map(option).join("")}</optgroup>
      ${specialists ? `<optgroup label="Specialists">${specialists}</optgroup>` : ""}</select>`;
  }

  function drop(index, disabled) {
    return disabled ? "<span></span>" : `<button type="button" class="drop" data-drop="${index}" title="Remove" aria-label="Remove">&times;</button>`;
  }

  // A row of agents picked one by one, with what the swarm has of its model under it, and an "info" that opens to what
  // its role does.
  function agentRow(options, agent, index, disabled) {
    const role = options.roles.find((item) => item.name === agent.role) || options.specialists.find((item) => item.name === agent.role);
    const specialist = options.specialists.find((item) => item.name === agent.role);
    const where = supply(options, agent.model);
    const line = h(where ? `${agent.model}: ${where}` : "");
    const about = role && role.description
      ? `<details class="info" data-info="${index}"${opened.has(index) ? " open" : ""}><summary><span class="info-tab">info</span> ${line}</summary>
        <div class="info-body"><b>${h(agent.role)}</b>: ${h(role.description)}</div></details>`
      : `<div class="hint">${line}</div>`;
    return `<div class="crew-row" data-kind="agents" data-index="${index}">
      ${roleSelect(options, agent.role, disabled)}
      ${modelSelect(options, agent.model, specialist ? specialist.models : null, false, disabled)}
      ${effortSelect(options, agent.model, agent.effort, "its default", disabled)}
      <input data-field="count" type="number" min="1" max="${options.max_picked}" value="${h(agent.count)}" aria-label="How many"${disabled}>
      ${drop(index, disabled)}
      ${about}
    </div>`;
  }

  function quotaRow(options, entry, index, disabled) {
    const local = GROUPS.includes(entry.model);  // every model of the GPU pcs, or of the swarm: no cap of their own
    const effort = local ? `<select disabled aria-label="Effort"><option>each model's own</option></select>`
      : effortSelect(options, entry.model, entry.effort, "the Admin picks", disabled);
    return `<div class="crew-row quota" data-kind="models" data-index="${index}">
      ${modelSelect(options, entry.model, null, true, disabled)}
      <input data-field="agents" type="number" min="1" max="100" placeholder="${ROOM[entry.model] || "no cap"}" value="${local ? "" : h(entry.agents ?? "")}" aria-label="At most"${local ? " disabled" : disabled}>
      ${effort}
      ${drop(index, disabled)}
      <div class="hint">${h(supply(options, entry.model))}</div>
    </div>`;
  }

  // The Admin, on any model agents run on: Claude, CERN or local. Every crew has one.
  function adminPart(options, admin, disabled, quota) {
    const order = Object.fromEntries(BACKENDS.map(([backend], index) => [backend, index]));
    const models = [...options.models].sort((a, b) => (order[a.backend] ?? 9) - (order[b.backend] ?? 9) || price(a) - price(b));
    if (!models.length) return "";
    const boxes = models.map((item) => `<label class="choice" title="${item.price ? `$${item.price[0]} in, $${item.price[1]} out, per million tokens` : "free of Claude costs"}">
      <input type="checkbox" data-admin="${h(item.name)}"${admin.models.includes(item.name) ? " checked" : ""}${disabled}> ${h(item.name)}</label>`).join("");
    // The efforts every model of the Admin takes, so that one effort suits them all.
    const chosen = models.filter((item) => admin.models.includes(item.name));
    const efforts = (chosen.length ? chosen : models.slice(0, 1)).map((item) => item.efforts || [])
      .reduce((common, list) => common.filter((effort) => list.includes(effort)));
    if (admin.effort && !efforts.includes(admin.effort)) admin.effort = null;  // one its models no longer all take
    const options_ = efforts.map((effort) => `<option${admin.effort === effort ? " selected" : ""}>${h(effort)}</option>`).join("");
    return `<div class="section"><h3>Admin</h3>
      <div class="hint">Every crew has an Admin: it decides what its inbox needs${quota ? ", and hires the crew within the quota" : ""}.
        Its first model takes the routine wakes, its last the high-stakes ones. On Claude it is a fresh Claude session at each wake, on your Claude account,
        or on another's pledge when your runner has no Claude; on a CERN or local model, the agents' own loop.</div>
      <div class="choices">${boxes}</div>
      <label class="inline">Effort <select data-field="admin-effort"${disabled}><option value="">each model's own</option>${options_}</select></label></div>`;
  }

  // Show the editor in `root`; `config` has the crew to show (`settings`), whether it may be changed (`editable`),
  // `onChange`, called at the first change, and `onSave`, which gets the crew and returns a promise, for a button of
  // its own. Return {value}, which returns the crew as it is in the editor.
  function mount(root, options, config) {
    const disabled = config.editable ? "" : " disabled";
    const start = config.settings || options.suggested;
    const state = {
      mode: start.mode || "quota",
      admin: {models: start.admin ? [...start.admin.models] : [], effort: start.admin ? start.admin.effort || null : null},
      agents: (start.agents || []).map((agent) => ({...agent})),
      models: (start.models || []).map((entry) => (typeof entry === "string" ? {model: entry} : {...entry})),
    };
    let note = "";
    const firstRole = () => ((options.roles.find((role) => (role.kinds || []).includes("work")) || options.roles[0] || {}).name || "");
    const firstModel = () => ((options.models[0] || {}).name || "");
    const changed = () => { if (config.onChange) config.onChange(); };
    // The agents the subforum has now, such as those its Admin hired within a quota, by role, model and effort: a crew
    // picked one by one starts from them, so that what you pick adds to the crew instead of replacing it. A role the
    // Admin made is no role to pick.
    const picks = (role) => options.roles.some((found) => found.name === role) || options.specialists.some((found) => found.name === role);
    function current() {
      const rows = [];
      for (const agent of options.agents || []) {
        if (!picks(agent.role)) continue;
        const effort = agent.effort || null;
        const found = rows.find((row) => row.role === agent.role && row.model === agent.model && row.effort === effort);
        if (found) found.count += 1;
        else rows.push({role: agent.role, model: agent.model, effort, count: 1});
      }
      return rows;
    }

    function value() {
      const admin = state.admin.models.length
        ? {models: [...state.admin.models].sort((a, b) => price(modelOf(options, a)) - price(modelOf(options, b))), effort: state.admin.effort}
        : null;
      if (state.mode === "explicit") {
        const agents = state.agents.map((agent) => ({role: agent.role, model: agent.model, effort: agent.effort || null, count: Number(agent.count) || 1}));
        return {mode: "explicit", admin, agents, models: []};
      }
      const models = state.models.map((entry) => (GROUPS.includes(entry.model) ? entry.model
        : {model: entry.model, ...(entry.agents ? {agents: Number(entry.agents)} : {}), ...(entry.effort ? {effort: entry.effort} : {})}));
      return {mode: "quota", admin, agents: [], models};
    }

    function render() {
      const explicit = state.mode === "explicit";
      const rows = explicit ? state.agents.map((agent, index) => agentRow(options, agent, index, disabled)).join("")
        : state.models.map((entry, index) => quotaRow(options, entry, index, disabled)).join("");
      const head = explicit ? `<div class="crew-row crew-head"><span>Role</span><span>Model</span><span>Effort</span><span>Agents</span><span></span></div>`
        : `<div class="crew-row quota crew-head"><span>Model</span><span>At most</span><span>Effort</span><span></span></div>`;
      root.innerHTML = `<div class="form crew-editor">
        <div class="choices">
          <label class="choice"><input type="radio" name="crew-mode" value="explicit"${explicit ? " checked" : ""}${disabled}> Pick the agents one by one</label>
          <label class="choice"><input type="radio" name="crew-mode" value="quota"${explicit ? "" : " checked"}${disabled}> Give a quota for the Admin to hire within</label>
        </div>
        <div class="hint">${explicit ? "The hub hires these agents, and keeps the crew so until you change it."
          : "The Admin hires the agents the goal needs on these models, at most as many as you allow, and retires them as the work changes."}</div>
        <div class="rows">${head}${rows || '<div class="hint">None yet.</div>'}</div>
        ${config.editable ? `<div><button type="button" data-add>${explicit ? "+ Add agents" : "+ Add a model"}</button></div>` : ""}
        ${adminPart(options, state.admin, disabled, !explicit)}
        ${config.editable && config.onSave ? `<div><button type="button" class="primary" data-save>${h(config.saveLabel || "Save the crew")}</button>
          <span class="hint note">${h(note)}</span></div>` : ""}
      </div>`;
    }

    function update(target, live) {
      const row = target.closest(".crew-row");
      if (!row || !row.dataset.kind) return;
      const item = state[row.dataset.kind][Number(row.dataset.index)];
      const field = target.dataset.field;
      if (field === "count" || field === "agents") {
        item[field] = target.value === "" ? null : Number(target.value);
        changed();
        return;
      }
      if (live) return;
      item[field] = target.value || null;
      if (field === "role") {
        const specialist = options.specialists.find((found) => found.name === item.role);
        if (specialist && !specialist.models.includes(item.model)) item.model = specialist.models[0];
      }
      if (field === "model" || field === "role") {
        item.effort = null;  // another model takes other efforts
        if (field === "model" && GROUPS.includes(item.model)) delete item.agents;
        render();
      }
      changed();
    }

    root.addEventListener("input", (event) => { if (event.target.type === "number") update(event.target, true); });
    root.addEventListener("toggle", (event) => {
      const index = event.target.dataset && event.target.dataset.info;
      if (index !== undefined) event.target.open ? opened.add(Number(index)) : opened.delete(Number(index));
    }, true);
    root.addEventListener("change", (event) => {
      const target = event.target;
      if (target.name === "crew-mode") {
        state.mode = target.value;
        if (state.mode === "explicit" && !state.agents.length) state.agents = current();
        if (state.mode === "explicit" && !state.agents.length) state.agents.push({role: firstRole(), model: firstModel(), effort: null, count: 1});
        if (state.mode === "quota" && !state.models.length) state.models.push({model: "local"});
        changed();
        render();
      } else if (target.dataset.admin) {
        const name = target.dataset.admin;
        state.admin.models = target.checked ? [...state.admin.models, name] : state.admin.models.filter((found) => found !== name);
        changed();
        render();  // the efforts its models take together
      } else if (target.dataset.field === "admin-effort") {
        state.admin.effort = target.value || null;
        changed();
      } else if (target.type !== "number") {
        update(target, false);
      }
    });
    root.addEventListener("click", async (event) => {
      const target = event.target.closest("button");
      if (!target) return;
      if (target.dataset.drop !== undefined) {
        const dropped = Number(target.dataset.drop);
        if (state.mode === "explicit") {  // the open infos of the rows after it move up one
          const kept = [...opened].filter((index) => index !== dropped).map((index) => (index > dropped ? index - 1 : index));
          opened.clear();
          kept.forEach((index) => opened.add(index));
        }
        state[state.mode === "explicit" ? "agents" : "models"].splice(dropped, 1);
        changed();
        render();
      } else if (target.dataset.add !== undefined) {
        if (state.mode === "explicit") state.agents.push({role: firstRole(), model: firstModel(), effort: null, count: 1});
        else state.models.push({model: firstModel()});
        changed();
        render();
      } else if (target.dataset.save !== undefined) {
        if (!state.admin.models.length) {  // the daemon refuses it too
          note = "Pick the Admin's model: every crew has an Admin.";
          render();
          return;
        }
        target.disabled = true;
        try {
          await config.onSave(value());
          note = "Saved.";
        } catch (error) {
          note = error.message;
        }
        if (root.isConnected) render();
      }
    });
    render();
    return {value};
  }

  return {mount, supply};
})();
