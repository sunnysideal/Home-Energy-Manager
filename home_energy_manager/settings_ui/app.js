"use strict";

const byId = (id) => document.getElementById(id);
const form = byId("settings");
const dialog = byId("confirm");
const modePath = "energy_strategy.operation_mode";
const loadPath = "inverter.house_load_energy_total_kwh";
const modeNames = {
  forecast_only: "Forecast only",
  axle_only: "Axle only",
  minimise_export: "Minimise export",
  maximise_export: "Maximise export",
  export_generated: "Export generated energy",
};
const modeHelp = {
  forecast_only: "For initial setup. Forecasts without writing inverter settings. Configure the cumulative house-load meter to start forecasting.",
  axle_only: "Can write inverter settings to prepare for or deliver a qualifying Axle Export event. Check the Axle and inverter mappings.",
  minimise_export: "Can write inverter settings to avoid peak-rate import and make room for solar generation.",
  maximise_export: "Can write inverter settings to optimise battery charging and export.",
  export_generated: "Can write inverter settings to export forecast surplus generation within the configured time window.",
};
const batteryInputs = new Set(["battery.soc", "battery.capacity_kwh", "battery.reserve_soc"]);
const inverterInputs = new Set([
  "max_rate_w", "charge_rate_w", "discharge_rate_w", "eco_mode",
  "charge_schedule_enabled", "discharge_schedule_enabled",
  "pause_mode", "pause_start", "pause_end",
  "charge_start_1", "charge_end_1", "charge_target_1",
  "discharge_start_1", "discharge_end_1", "discharge_target_1",
]);

const editors = new Map();
const changes = new Map();
let config;
let entities;
let saving = false;

function element(tag, text, parent) {
  const node = document.createElement(tag);
  if (text) node.textContent = text;
  parent?.append(node);
  return node;
}

async function api(path, options) {
  const response = await fetch(`./api/${path}`, options);
  const data = await response.json().catch(() => null);
  if (!response.ok || data === null) {
    const error = new Error(data?.error || `Could not reach Settings (HTTP ${response.status}).`);
    error.status = response.status;
    throw error;
  }
  return data;
}

function entityLabel(entity) {
  const context = [entity.name, entity.unit, entity.state_class].filter(Boolean);
  if (!entity.available) context.push("Unavailable");
  return context.join(" · ");
}

function updateGuide() {
  const mode = editors.get(modePath).input.value;
  byId("mode-guide").textContent = (modeHelp[mode] || "Choose an operation mode.") + (mode === "forecast_only"
    ? "" : " Check the marked inputs and the forecast and health entities before enabling control.");
  for (const [path, { field, input, badge, status }] of editors) {
    const [group, key] = path.split(".");
    const important = path === loadPath || batteryInputs.has(path)
      || (mode !== "forecast_only" && group === "inverter" && inverterInputs.has(key))
      || (mode !== "forecast_only" && path === "solar.energy_total_kwh")
      || (mode !== "forecast_only" && mode !== "axle_only" && path === "tariff.import_current_day_rates")
      || (mode === "axle_only" && group === "axle" && field.entity);
    badge.textContent = important ? (input.value ? "Key input" : "Key input · not set") : "Optional";
    badge.hidden = !important && !(field.entity && field.optional);

    if (!field.entity) continue;
    const value = input.value.trim();
    const entity = entities?.get(value);
    status.textContent = "";
    status.classList.remove("warning");
    if (entity) {
      status.textContent = entityLabel(entity);
      status.classList.toggle("warning", !entity.available);
    } else if (entities && value && value.includes(".") && !value.startsWith("!secret ")) {
      status.textContent = "Entity not found in Home Assistant’s current states.";
      status.classList.add("warning");
    }
  }
}

function changed(editor) {
  const { field, input } = editor;
  const original = config.values[field.path];
  let value = field.type === "bool" ? input.checked : input.value;
  if ((field.type === "int" || field.type === "float") && input.type === "number" && value !== "") {
    value = input.valueAsNumber;
  }
  if (field.entity) value = value.trim();
  if (value === (original ?? "") || (field.type === "bool" && original == null && !value)) {
    changes.delete(field.path);
  } else {
    changes.set(field.path, value);
  }
  byId("review").disabled = changes.size === 0;
  updateGuide();
}

function renderField(field, parent) {
  const value = config.values[field.path];
  const root = element("div", "", parent);
  const label = element("label", field.name, root);
  label.htmlFor = field.path;
  const badge = element("span", "", label);
  badge.className = "badge";

  const secretRef = typeof value === "string" && value.startsWith("!secret ");
  const input = element(field.type === "list" && !secretRef ? "select" : "input", "", root);
  input.id = field.path;
  if (input.tagName === "SELECT") {
    for (const choice of field.choices) {
      const option = element("option", modeNames[choice] || choice, input);
      option.value = choice;
    }
  } else if (field.type === "bool" && !secretRef) {
    input.type = "checkbox";
    input.checked = value === true;
  } else if (field.type === "password") {
    input.type = "password";
    input.autocomplete = "new-password";
    input.placeholder = "Leave blank to keep existing password";
  } else if ((field.type === "int" || field.type === "float") && !secretRef) {
    input.type = "number";
    input.step = field.type === "int" ? "1" : "any";
    if ("min" in field) {
      input.min = field.min;
      input.max = field.max;
    }
  } else {
    input.type = "text";
  }
  if (input.type !== "checkbox" && input.type !== "password") input.value = value ?? "";
  if (field.entity) {
    input.setAttribute("list", "ha-entities");
    input.autocomplete = "off";
    input.spellcheck = false;
  }
  const help = element("small", field.description, root);
  help.id = `${field.path}-help`;
  const status = element("small", "", root);
  status.id = `${field.path}-status`;
  status.className = "field-status";
  input.setAttribute("aria-describedby", `${help.id} ${status.id}`);
  const editor = { field, input, badge, status };
  editors.set(field.path, editor);
  input.addEventListener("input", () => changed(editor));
}

function render() {
  const openGroups = new Set([...form.querySelectorAll("details[open]")].map((group) => group.id));
  const initial = editors.size === 0;
  editors.clear();
  changes.clear();
  byId("review").disabled = true;
  byId("groups").replaceChildren();
  byId("strategy").replaceChildren();
  byId("advanced").replaceChildren(element("summary", "Advanced"));

  for (const group of config.groups) {
    let fields = group.fields;
    let container;
    if (group.path === "energy_strategy") {
      renderField(fields.find((field) => field.path === modePath), byId("strategy"));
      fields = fields.filter((field) => field.path !== modePath);
      container = element("details", "", byId("advanced"));
    } else {
      const parent = group.path.startsWith("advanced.") ? byId("advanced") : byId("groups");
      container = element("details", "", parent);
    }
    container.id = `group-${group.path}`;
    container.open = openGroups.has(container.id)
      || (initial && (group.path === "battery" || (group.path === "inverter" && !config.values[loadPath])));
    element("summary", group.name, container);
    element("p", group.description, container);
    const grid = element("div", "", container);
    grid.className = "fields";
    for (const field of fields) renderField(field, grid);
  }
  form.hidden = false;
  updateGuide();
}

async function loadConfig(message = "") {
  byId("status").textContent = message || "Loading settings…";
  byId("reload").hidden = true;
  try {
    config = await api("config");
    render();
    byId("status").textContent = message;
  } catch (error) {
    form.hidden = true;
    byId("status").textContent = [message, error.message].filter(Boolean).join(" ");
    byId("reload").hidden = false;
  }
}

async function loadEntities() {
  try {
    const list = await api("entities");
    entities = new Map(list.map((entity) => [entity.id, entity]));
    const options = document.createDocumentFragment();
    for (const entity of list) {
      const option = element("option", entityLabel(entity), options);
      option.value = entity.id;
    }
    byId("ha-entities").replaceChildren(options);
    if (editors.size) updateGuide();
  } catch (error) {
    byId("entity-guide").textContent = `Entity search unavailable: ${error.message} You can still type entity IDs directly.`;
  }
}

form.addEventListener("submit", (event) => {
  event.preventDefault();
  if (!changes.size) return;
  const list = byId("changes");
  list.replaceChildren();
  for (const [path, value] of changes) {
    const { field } = editors.get(path);
    if (field.type === "password") {
      element("li", `${field.name}: replace stored password`, list);
      continue;
    }
    const display = (item) => {
      if (path === modePath && Object.hasOwn(modeNames, item)) return modeNames[item];
      return item === "" || item == null ? "Not set" : String(item);
    };
    element("li", `${field.name}: ${display(config.values[path])} → ${display(value)}`, list);
  }
  const mode = changes.get(modePath);
  const warning = byId("mode-warning");
  warning.hidden = !mode;
  warning.textContent = mode ? `Operation mode will change on restart. ${modeHelp[mode]}` : "";
  dialog.showModal();
});

form.addEventListener("invalid", (event) => {
  for (let node = event.target.parentElement; node !== form; node = node.parentElement) {
    if (node.tagName === "DETAILS") node.open = true;
  }
}, true);

byId("back").addEventListener("click", () => dialog.close());
byId("reload").addEventListener("click", () => loadConfig());
dialog.addEventListener("cancel", (event) => {
  if (saving) event.preventDefault();
});

byId("save").addEventListener("click", async () => {
  saving = true;
  byId("save").disabled = true;
  byId("back").disabled = true;
  try {
    await api("config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ revision: config.revision, changes: Object.fromEntries(changes) }),
    });
    dialog.close();
    await loadConfig("Settings saved. Restart Home Energy Manager to apply them.");
  } catch (error) {
    dialog.close();
    byId("status").textContent = error.message;
    byId("reload").hidden = error.status !== 409;
    byId("status").scrollIntoView({ block: "nearest" });
  } finally {
    saving = false;
    byId("save").disabled = false;
    byId("back").disabled = false;
  }
});

loadConfig();
loadEntities();
