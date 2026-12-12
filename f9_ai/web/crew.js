// The crew editor, on a subforum's Crew page and in the form of a new subforum. Its owner picks the agents one by one,
// which the hub hires and keeps so, or gives a quota of models for the Admin to hire within; and the Admin's models,
// with their effort. `options` says what may be picked: the roles, the specialists, the models with their
// efforts and prices, what F9 AI has of each, as its users pledged them, and the crew it suggests.
const CrewEditor = (() => {
  const h = (value) => String(value ?? "").replace(/[&<>"']/g, (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
  const BACKENDS = [["local", "GPU pcs"], ["claude", "Claude"], ["cern", "CERN AI Gateway"]];
  const GROUPS = ["local", "all"];  // in a quota: every model of the GPU pcs, or every model of F9 AI
  const ROOM = {local: "their slots", all: "their room"};  // what bounds the agents on them: slots and pledges

  const opened = new Set();  // the agents' rows whose info is open: still open as the page draws the editor again
  const modelOf = (options, name) => options.models.find((item) => item.name === name);
  const price = (item) => (item && item.price ? item.price[0] : 0);

  // What F9 AI has of model `name`: of a model of the GPU pcs, the agents its pcs run at once, pledged by F9; of
  // a Claude or CERN model, the agents at once the masters' budget gives it, on what its users pledge. Nothing on a
  // swarm of your own, whose accounts are yours.
  function supply(options, name) {
    if (!options.supply) return "";
    const local = Object.values(options.supply).filter((found) => found.backend === "local");
    if (name === "local") {
      const pcs = new Set(local.flatMap((found) => found.hosts));
      return local.length ? `every model of the ${pcs.size} GPU pcs, pledged by ${local[0].users.join(", ")}` : "";
    }
    if (name === "all") return "every model of F9 AI: those of the GPU pcs, and every Claude and CERN model, as far as the users pledge them";
    const found = options.supply[name];
    if (!found) return "";
    const free = found.free === undefined ? "" : `, ${found.free} free`;  // of every subforum's agents on it
    if (found.backend === "local") {
      if (found.why) return `${found.why}: agents on it wait for one`;  // the masters' budget, at 0
      const where = `${found.agents} at once on ${found.hosts.length} pc${found.hosts.length === 1 ? "" : "s"}, pledged by ${found.users.join(", ")}`;
      return found.online ? `${where}; ${found.running ?? 0} running now${free}` : `${where}; no runner reaches them now`;
    }
    if (!found.users.length) return "nobody pledges it yet: agents on it wait for a pledge";
    if (!found.agents) return `the masters' budget gives it no agent yet: agents on it wait for one; pledged by ${found.users.join(", ")}`;
    const where = `${found.agents} at once in the masters' budget, pledged by ${found.users.join(", ")}`;
    return found.online ? `${where}; ${found.running ?? 0} running now${free}` : `${where}; none now: ${found.why || "no runner gives it"}`;
  }

  // What is free now of model `name`, for its option in a list: " (3 free)", or nothing on a swarm of your own.
  function freeOf(options, name) {
    const found = (options.supply || {})[name];
    return found && found.free !== undefined ? ` (${found.free} free)` : "";
  }

  // What is free now of each model, of every subforum's agents on it, so that a crew is picked where there is room;
  // nothing on a swarm of your own.
  function freeLine(options) {
    const models = Object.entries(options.supply || {}).filter(([, found]) => found.free !== undefined);
    if (!models.length) return "";
    const free = models.filter(([, found]) => found.free > 0)
      .map(([name, found]) => `${h(name)} ${found.free} of ${found.backend === "local" ? found.agents : found.online}`);
    return `<div class="hint">${free.length ? `Free now: ${free.join(" &middot; ")}.` : "Nothing is free now: new agents wait for room."}</div>`;
  }

  // The largest crew: a quota of every model F9 AI has, as many agents as it has of each, for the Admin to hire
  // within; F9 AI shares them fairly with the subforums of other users that want them too. On a swarm of your
  // own, every model.
  function maxQuota(options) {
    const entries = [];
    for (const item of options.models) {
      const found = (options.supply || {})[item.name];
      if (found && found.agents > 0) entries.push({model: item.name, agents: found.agents});
    }
    return entries.length ? entries : [{model: "all"}];
  }

  function modelSelect(options, selected, allowed, local, disabled) {
    const groups = BACKENDS.map(([backend, title]) => {
      let items = options.models.filter((item) => item.backend === backend && (!allowed || allowed.includes(item.name)))
        .map((item) => `<option value="${h(item.name)}"${item.name === selected ? " selected" : ""}>${h(item.name)}${h(freeOf(options, item.name))}</option>`).join("");
      if (local && backend === "local") items = `<option value="local"${selected === "local" ? " selected" : ""}>local: every model of the GPU pcs</option>${items}`;
      return items ? `<optgroup label="${title}">${items}</optgroup>` : "";
    }).join("");
    const all = local ? `<option value="all"${selected === "all" ? " selected" : ""}>all: every model of F9 AI</option>` : "";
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

  // A row of agents picked one by one, with what F9 AI has of its model under it, and an "info" that opens to what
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
    const local = GROUPS.includes(entry.model);  // every model of the GPU pcs, or of F9 AI: no cap of their own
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
  function adminPart(options, admin, disabled, quota, freehand) {
    const order = Object.fromEntries(BACKENDS.map(([backend], index) => [backend, index]));
    const models = [...options.models].filter((item) => !freehand || item.backend === "claude")  // a Claude Code session
      .sort((a, b) => (order[a.backend] ?? 9) - (order[b.backend] ?? 9) || price(a) - price(b));
    if (!models.length) return "";
    // A list of the models, by where they run: its first for the routine wakes, and another for the high-stakes ones.
    const routine = admin.models[0] || "";
    const high = admin.models.length > 1 ? admin.models[admin.models.length - 1] : "";
    const choices = (selected, blank) => (blank ? `<option value=""${selected ? "" : " selected"}>${h(blank)}</option>` : "")
      + BACKENDS.map(([backend, label]) => {
        const group = models.filter((item) => item.backend === backend);
        return group.length ? `<optgroup label="${h(label)}">${group.map((item) => `<option value="${h(item.name)}"${item.name === selected ? " selected" : ""}>${h(item.name)}${item.price ? ` ($${item.price[0]} in, $${item.price[1]} out)` : ""}</option>`).join("")}</optgroup>` : "";
      }).join("");
    const chosen = models.filter((item) => admin.models.includes(item.name));
    // The effort of each of its models, beside it: those the model takes, its own at first.
    const effortOf = (name, field) => {
      const found = models.find((item) => item.name === name);
      if (!found || !(found.efforts || []).length) return `<select data-field="${field}" aria-label="Effort" disabled><option>no effort levels</option></select>`;
      const picked = (admin.efforts || {})[name] || "";
      return `<select data-field="${field}" aria-label="Effort"${disabled}><option value="">its default${found.effort ? `: ${h(found.effort)}` : ""}</option>`
        + found.efforts.map((effort) => `<option${effort === picked ? " selected" : ""}>${h(effort)}</option>`).join("") + "</select>";
    };
    if (freehand) {
      return `<div class="section"><h3>Admin</h3>
      <div class="hint">One Claude Code session for the whole run, on your Claude account, or on another's pledge when your runner has
        no Claude: it is told only that it is the Admin and guides the agents to the goal. Prices are dollars per million tokens.</div>
      <div class="choices">
        <label class="inline">Model <select data-field="admin-model"${disabled}>${choices(routine, routine ? "" : "Pick its model")}</select></label>
        ${routine ? `<label class="inline">at effort ${effortOf(routine, "admin-effort")}</label>` : ""}
      </div></div>`;
    }
    return `<div class="section"><h3>Admin</h3>
      <div class="hint">Every crew has an Admin: it decides what its inbox needs${quota ? ", and hires the crew within the quota" : ""}.
        On Claude it is a fresh Claude session at each wake, on your Claude account, or on another's pledge when your runner has no Claude;
        on a CERN or local model, the agents' own loop. Prices are dollars per million tokens.</div>
      <div class="choices">
        <label class="inline">Model <select data-field="admin-model"${disabled}>${choices(routine, routine ? "" : "Pick its model")}</select></label>
        ${routine ? `<label class="inline">at effort ${effortOf(routine, "admin-effort")}</label>` : ""}
      </div>
      <div class="choices">
        <label class="inline">For the high-stakes wakes <select data-field="admin-high"${disabled}>${choices(high, "the same model")}</select></label>
        ${high ? `<label class="inline">at effort ${effortOf(high, "admin-high-effort")}</label>` : ""}
      </div>${chosen.some((item) => item.backend !== "claude") ? '<div class="hint error">A Claude model is recommended for the Admin role.</div>' : ""}</div>`;
  }

  // The quota that the agents picked one by one make: each of their models, at most as many agents as were picked on
  // it, and their effort when they all had the same; every local model when none was picked.
  function quotaOf(agents) {
    const models = new Map();
    for (const agent of agents) {
      const entry = models.get(agent.model) || {model: agent.model, agents: 0, efforts: new Set()};
      entry.agents += Number(agent.count) || 1;
      entry.efforts.add(agent.effort || null);
      models.set(agent.model, entry);
    }
    if (!models.size) return [{model: "local"}];
    return [...models.values()].map((entry) => ({model: entry.model, agents: entry.agents, effort: entry.efforts.size === 1 ? [...entry.efforts][0] : null}));
  }

  // The agents one by one that a quota makes: on each of its models, the agents `known` had on it, in their roles, as
  // many as the quota allows when one role had it; else as many as it allows, or one, in role `role`. Every model of
  // the GPU pcs, or of F9 AI, names no one model to pick.
  function agentsOf(models, known, role) {
    const rows = [];
    for (const entry of models) {
      if (GROUPS.includes(entry.model)) continue;
      const same = known.filter((agent) => agent.model === entry.model).map((agent) => ({...agent}));
      if (same.length === 1 && entry.agents) same[0].count = Number(entry.agents);
      rows.push(...(same.length ? same : [{role, model: entry.model, effort: entry.effort || null, count: Number(entry.agents) || 1}]));
    }
    return rows;
  }

  // Show the editor in `root`; `config` has the crew to show (`settings`), whether it may be changed (`editable`),
  // `onChange`, called at the first change, and `onSave`, which gets the crew and returns a promise, for a button of
  // its own. Return {value}, which returns the crew as it is in the editor.
  function mount(root, options, config) {
    const disabled = config.editable ? "" : " disabled";
    const start = config.settings || options.suggested;
    const state = {
      freehand: Boolean(config.freehand ?? options.freehand),  // its Admin starts agents on every model, see setFreehand
      mode: start.mode || "quota",
      admin: {models: start.admin ? [...start.admin.models] : [], effort: start.admin ? start.admin.effort || null : null,
        efforts: start.admin ? {...(start.admin.efforts || {})} : {}},
      agents: (start.agents || []).map((agent) => ({...agent})),
      models: (start.models || []).map((entry) => (typeof entry === "string" ? {model: entry} : {...entry})),
    };
    // Each model of the Admin at its effort: the one picked for it, else the one of all of them when the model takes it,
    // else its own. So a model picked anew starts at its own, and the efforts are kept for each model alone.
    const settle = () => {
      const efforts = {};
      for (const name of state.admin.models) {
        const found = options.models.find((item) => item.name === name);
        const effort = state.admin.efforts[name] || state.admin.effort;
        if (effort && found && (found.efforts || []).includes(effort)) efforts[name] = effort;
      }
      state.admin.efforts = efforts;
      state.admin.effort = null;
    };
    settle();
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
      if (state.freehand) {  // one model for the Admin, and a quota of every model of F9 AI for its agents
        const model = state.admin.models[0];
        const efforts = model && state.admin.efforts[model] ? {[model]: state.admin.efforts[model]} : {};
        return {mode: "quota", admin: model ? {models: [model], efforts} : null, agents: [], models: ["all"]};
      }
      const admin = state.admin.models.length ? {models: [...state.admin.models], efforts: {...state.admin.efforts}} : null;  // as picked
      if (state.mode === "explicit") {
        const agents = state.agents.map((agent) => ({role: agent.role, model: agent.model, effort: agent.effort || null, count: Number(agent.count) || 1}));
        return {mode: "explicit", admin, agents, models: []};
      }
      const models = state.models.map((entry) => (GROUPS.includes(entry.model) ? entry.model
        : {model: entry.model, ...(entry.agents ? {agents: Number(entry.agents)} : {}), ...(entry.effort ? {effort: entry.effort} : {})}));
      return {mode: "quota", admin, agents: [], models};
    }

    function render() {
      if (state.freehand) {
        root.innerHTML = `<div class="form crew-editor">
        ${freeLine(options)}
        <div class="hint">Freehand: its Admin starts agents on every model of F9 AI for the tasks it writes, as many as are free,
          within the caps and the time. F9 AI shares them fairly with the other users' subforums.</div>
        ${adminPart(options, state.admin, disabled, true, true)}
        ${config.editable && config.onSave ? `<div><button type="button" class="primary" data-save>${h(config.saveLabel || "Save the crew")}</button>
          <span class="hint note">${h(note)}</span></div>` : ""}
      </div>`;
        return;
      }
      const explicit = state.mode === "explicit";
      const rows = explicit ? state.agents.map((agent, index) => agentRow(options, agent, index, disabled)).join("")
        : state.models.map((entry, index) => quotaRow(options, entry, index, disabled)).join("");
      const head = explicit ? `<div class="crew-row crew-head"><span>Role</span><span>Model</span><span>Effort</span><span>Agents</span><span></span></div>`
        : `<div class="crew-row quota crew-head"><span>Model</span><span>At most</span><span>Effort</span><span></span></div>`;
      root.innerHTML = `<div class="form crew-editor">
        <div class="choices">
          <label class="choice"><input type="radio" name="crew-mode" value="explicit"${explicit ? " checked" : ""}${disabled}> Pick the agents one by one</label>
          <label class="choice"><input type="radio" name="crew-mode" value="quota"${explicit ? "" : " checked"}${disabled}> Give a quota for the Admin to hire within</label>
          ${config.editable ? `<button type="button" data-max title="A quota of every model F9 AI has, as many agents as it has of each: F9 AI shares them fairly with the other users' subforums that want them too">MAX crew</button>` : ""}
        </div>
        ${freeLine(options)}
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
        // A switch keeps the models: the agents picked one by one make a quota, and a quota agents to pick, in the
        // roles the editor or the subforum had on them.
        const was = state.mode;
        state.mode = target.value;
        if (was === "explicit" && state.mode === "quota") state.models = quotaOf(state.agents);
        if (was === "quota" && state.mode === "explicit") {
          state.agents = agentsOf(state.models, state.agents.length ? state.agents : current(), firstRole());
        }
        if (state.mode === "explicit" && !state.agents.length) state.agents = current();
        if (state.mode === "explicit" && !state.agents.length) state.agents.push({role: firstRole(), model: firstModel(), effort: null, count: 1});
        if (state.mode === "quota" && !state.models.length) state.models.push({model: "local"});
        changed();
        render();
      } else if (target.dataset.field === "admin-model" || target.dataset.field === "admin-high") {
        const models = state.admin.models;
        const routine = target.dataset.field === "admin-model" ? target.value : models[0] || "";
        const high = target.dataset.field === "admin-high" ? target.value : (models.length > 1 ? models[models.length - 1] : "");
        state.admin.models = [routine, high].filter((name, index, both) => name && both.indexOf(name) === index);
        settle();  // a model picked anew at its own effort
        changed();
        render();  // the efforts its models take
      } else if (target.dataset.field === "admin-effort" || target.dataset.field === "admin-high-effort") {
        const models = state.admin.models;
        const model = target.dataset.field === "admin-effort" ? models[0] : models[models.length - 1];
        if (target.value) state.admin.efforts[model] = target.value;
        else delete state.admin.efforts[model];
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
      } else if (target.dataset.max !== undefined) {  // every model F9 AI has, for the Admin to hire within
        state.mode = "quota";
        state.models = maxQuota(options);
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
    // A freehand subforum's Admin is a Claude Code session: on a Claude model, the most expensive one unless one is
    // picked, which the editor shows alone.
    function setFreehand(on) {
      state.freehand = on;
      const claude = options.models.filter((item) => item.backend === "claude").sort((a, b) => price(b) - price(a));
      if (on && !claude.some((item) => item.name === state.admin.models[0])) {
        state.admin.models = claude.length ? [claude[0].name] : [];
        settle();
      }
      render();
    }

    render();
    return {value, setFreehand};
  }

  return {mount, supply, quotaOf, agentsOf, maxQuota, freeLine};
})();
