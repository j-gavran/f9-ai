// The crew editor, on a subforum's Crew page and in the form of a new subforum. Its owner picks the Admin's model,
// a Claude one with its effort, and the models of the pool the Admin starts its agents on, with how many agents at
// once each may have. `options` says what may be picked: the models with their efforts and prices, what F9 AI has of
// each, as its users pledged them, and the crew it suggests.
const CrewEditor = (() => {
  const h = (value) => String(value ?? "").replace(/[&<>"']/g, (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
  const BACKENDS = [["local", "GPU pcs"], ["claude", "Claude"], ["cern", "CERN AI Gateway"]];
  const GROUPS = ["local", "all"];  // in the pool: every model of the GPU pcs, or every model of F9 AI
  const ROOM = {local: "their slots", all: "their room"};  // what bounds the agents on them: slots and pledges

  const modelOf = (options, name) => options.models.find((item) => item.name === name);
  const price = (item) => (item && item.price ? item.price[0] : 0);
  const ASKED = ["low", "medium", "high", "xhigh", "max"];  // the efforts Claude Code asks the Admin's model for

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

  // The largest pool: every model F9 AI has, as many agents as it has of each; F9 AI shares them fairly with the
  // subforums of other users that want them too. On a swarm of your own, every model.
  function maxPool(options) {
    const entries = [];
    for (const item of options.models) {
      const found = (options.supply || {})[item.name];
      if (found && found.agents > 0) entries.push({model: item.name, agents: found.agents});
    }
    return entries.length ? entries : [{model: "all"}];
  }

  function modelSelect(options, selected, disabled) {
    const groups = BACKENDS.map(([backend, title]) => {
      let items = options.models.filter((item) => item.backend === backend)
        .map((item) => `<option value="${h(item.name)}"${item.name === selected ? " selected" : ""}>${h(item.name)}${h(freeOf(options, item.name))}</option>`).join("");
      if (backend === "local") items = `<option value="local"${selected === "local" ? " selected" : ""}>local: every model of the GPU pcs</option>${items}`;
      return items ? `<optgroup label="${title}">${items}</optgroup>` : "";
    }).join("");
    const all = `<option value="all"${selected === "all" ? " selected" : ""}>all: every model of F9 AI</option>`;
    return `<select data-field="model" aria-label="Model"${disabled}>${all}${groups}</select>`;
  }

  // Of the model's efforts, those of `only` alone when given.
  function effortSelect(options, name, selected, blank, field, disabled, only = null) {
    const found = modelOf(options, name);
    const efforts = found ? found.efforts.filter((effort) => !only || only.includes(effort)) : [];
    if (!efforts.length) return `<select data-field="${field}" aria-label="Effort" disabled><option value="">no effort levels</option></select>`;
    const first = `<option value="">${h(blank)}${found.effort ? `: ${h(found.effort)}` : ""}</option>`;
    const others = efforts.map((effort) => `<option${effort === selected ? " selected" : ""}>${h(effort)}</option>`).join("");
    return `<select data-field="${field}" aria-label="Effort"${disabled}>${first}${others}</select>`;
  }

  function drop(index, disabled) {
    return disabled ? "<span></span>" : `<button type="button" class="drop" data-drop="${index}" title="Remove" aria-label="Remove">&times;</button>`;
  }

  // A model of the pool: how many agents at once may run on it, their effort, and what F9 AI has of it.
  function poolRow(options, entry, index, disabled) {
    const group = GROUPS.includes(entry.model);  // every model of the GPU pcs, or of F9 AI: no cap of their own
    const effort = group ? `<select disabled aria-label="Effort"><option>each model's own</option></select>`
      : effortSelect(options, entry.model, entry.effort, "the Admin picks", "effort", disabled);
    return `<div class="crew-row" data-index="${index}">
      ${modelSelect(options, entry.model, disabled)}
      <input data-field="agents" type="number" min="1" max="100" placeholder="${ROOM[entry.model] || "no cap"}" value="${group ? "" : h(entry.agents ?? "")}" aria-label="At most"${group ? " disabled" : disabled}>
      ${effort}
      ${drop(index, disabled)}
      <div class="hint">${h(supply(options, entry.model))}</div>
    </div>`;
  }

  // The Admin: one Claude Code session for the whole run, on any model: a Claude one, or one of the GPU pcs or the CERN
  // AI Gateway through its owner's runner's endpoint.
  function adminPart(options, admin, disabled) {
    const groups = BACKENDS.map(([backend, title]) => {
      const items = options.models.filter((item) => item.backend === backend).sort((a, b) => price(a) - price(b))
        .map((item) => `<option value="${h(item.name)}"${item.name === admin.model ? " selected" : ""}>${h(item.name)}${item.price ? ` ($${item.price[0]} in, $${item.price[1]} out)` : ""}</option>`).join("");
      return items ? `<optgroup label="${title}">${items}</optgroup>` : "";
    }).join("");
    if (!groups) return '<div class="section"><h3>Admin</h3><div class="hint error">F9 AI has no model for the Admin.</div></div>';
    const choices = (admin.model ? "" : '<option value="" selected>Pick its model</option>') + groups;
    return `<div class="section"><h3>Admin</h3>
      <div class="hint">One Claude Code session for the whole run: it is told only that it is the Admin and guides the agents to the goal.
        On a Claude model it runs on your Claude account, or on another's pledge when your runner has no Claude; on a model of the GPU pcs
        or the CERN AI Gateway, on your runner, through its endpoint, at no price. Prices are dollars per million tokens.</div>
      <div class="choices">
        <label class="inline">Model <select data-field="admin-model"${disabled}>${choices}</select></label>
        ${admin.model ? `<label class="inline">at effort ${effortSelect(options, admin.model, admin.effort, "its default", "admin-effort", disabled, ASKED)}</label>` : ""}
      </div></div>`;
  }

  // Show the editor in `root`; `config` has the crew to show (`settings`), whether it may be changed (`editable`),
  // `onChange`, called at the first change, and `onSave`, which gets the crew and returns a promise, for a button of
  // its own. Return {value}, which returns the crew as it is in the editor.
  function mount(root, options, config) {
    const disabled = config.editable ? "" : " disabled";
    const start = config.settings || options.suggested;
    const admin = start.admin || {};
    const state = {
      admin: {model: admin.model || "", effort: admin.effort || null},
      models: (start.models || []).map((entry) => (typeof entry === "string" ? {model: entry} : {...entry})),
    };
    let note = "";
    const firstModel = () => ((options.models[0] || {}).name || "");
    const changed = () => { if (config.onChange) config.onChange(); };

    function value() {
      const models = state.models.map((entry) => (GROUPS.includes(entry.model) ? entry.model
        : {model: entry.model, ...(entry.agents ? {agents: Number(entry.agents)} : {}), ...(entry.effort ? {effort: entry.effort} : {})}));
      return {admin: state.admin.model ? {model: state.admin.model, effort: state.admin.effort} : null, models};
    }

    function render() {
      const rows = state.models.map((entry, index) => poolRow(options, entry, index, disabled)).join("");
      root.innerHTML = `<div class="form crew-editor">
        <div class="choices">
          ${config.editable ? `<button type="button" data-max title="Every model F9 AI has, as many agents as it has of each: F9 AI shares them fairly with the other users' subforums that want them too">MAX crew</button>` : ""}
        </div>
        ${freeLine(options)}
        <div class="hint">The Admin starts agents on these models for the tasks it writes, at most as many at once as you allow, within the caps and the time.</div>
        <div class="rows"><div class="crew-row crew-head"><span>Model</span><span>At most</span><span>Effort</span><span></span></div>${rows || '<div class="hint">None yet.</div>'}</div>
        ${config.editable ? "<div><button type=\"button\" data-add>+ Add a model</button></div>" : ""}
        ${adminPart(options, state.admin, disabled)}
        ${config.editable && config.onSave ? `<div><button type="button" class="primary" data-save>${h(config.saveLabel || "Save the crew")}</button>
          <span class="hint note">${h(note)}</span></div>` : ""}
      </div>`;
    }

    root.addEventListener("input", (event) => {
      const target = event.target;
      const row = target.closest(".crew-row");
      if (target.type !== "number" || !row || row.dataset.index === undefined) return;
      state.models[Number(row.dataset.index)].agents = target.value === "" ? null : Number(target.value);
      changed();
    });
    root.addEventListener("change", (event) => {
      const target = event.target;
      const field = target.dataset.field;
      if (field === "admin-model") {
        state.admin = {model: target.value, effort: null};  // another model takes other efforts
        changed();
        render();
        return;
      }
      if (field === "admin-effort") {
        state.admin.effort = target.value || null;
        changed();
        return;
      }
      const row = target.closest(".crew-row");
      if (!row || row.dataset.index === undefined || target.type === "number") return;
      const entry = state.models[Number(row.dataset.index)];
      entry[field] = target.value || null;
      if (field === "model") {
        entry.effort = null;  // another model takes other efforts
        if (GROUPS.includes(entry.model)) delete entry.agents;
        render();
      }
      changed();
    });
    root.addEventListener("click", async (event) => {
      const target = event.target.closest("button");
      if (!target) return;
      if (target.dataset.drop !== undefined) {
        state.models.splice(Number(target.dataset.drop), 1);
        changed();
        render();
      } else if (target.dataset.add !== undefined) {
        state.models.push({model: firstModel()});
        changed();
        render();
      } else if (target.dataset.max !== undefined) {  // every model F9 AI has
        state.models = maxPool(options);
        changed();
        render();
      } else if (target.dataset.save !== undefined) {
        if (!state.admin.model) {  // the daemon refuses it too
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

  return {mount, supply, maxPool, freeLine};
})();
