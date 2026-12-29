const views = document.querySelector("#views");
const cards = document.querySelector("#cards");
const heading = document.querySelector("#view-title");
const refreshButton = document.querySelector("#refresh");
const status = document.querySelector("#status");
const components = {
  home: "Home Forecaster",
  ashp: "Heat Pump Forecaster",
  controller: "Controller",
  axle: "Axle",
};
const unavailable = ["missing", "unknown", "unavailable"];
const labels = {
  missing: "Waiting for entity",
  unconfigured: "Not configured",
  forecast_only: "Forecast only",
  axle_only: "Axle only",
  idle: "No event scheduled",
  finished: "No event scheduled",
};
let snapshot = null;

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function label(value) {
  if (!value) return "Not reported";
  const words = String(value).replaceAll("_", " ");
  return Object.hasOwn(labels, value) ? labels[value] : words[0].toUpperCase() + words.slice(1);
}

function date(value) {
  const parsed = new Date(value || "");
  return Number.isNaN(parsed.valueOf()) ? "Not reported" : parsed.toLocaleString();
}

function yesNo(value) {
  if (typeof value !== "boolean") return "Not reported";
  return value ? "Yes" : "No";
}

function metric(entity) {
  if (unavailable.includes(entity.state)) return label(entity.state);
  return [entity.state, entity.details.unit_of_measurement].filter(Boolean).join(" ");
}

function rowsFor(key, entity) {
  const d = entity.details;
  switch (key) {
    case "home":
      return [
        ["Last successful forecast", date(d.last_successful_forecast)],
        ["Consecutive failures", d.consecutive_failures ?? "Not reported"],
        ["Export tariff", label(d.export_tariff)],
        ["EV Smart Charging", label(d.ev_smart_charging)],
        ["Battery model", label(snapshot.battery.state)],
        ["Battery model generated", date(snapshot.battery.details.generated_at)],
      ];
    case "ashp":
      return [
        ["Central heating forecast", label(d.ch_status)],
        ["Hot water forecast", label(d.dhw_status)],
        ["Central heating energy mean absolute error", metric(snapshot.ch_accuracy)],
        ["Hot water energy mean absolute error", metric(snapshot.dhw_accuracy)],
      ];
    case "controller":
      return [
        ["Operating mode", label(d.operation_mode)],
        ["Forecast inputs ready", yesNo(d.controller_inputs_ready)],
        ["Last plan attempt", date(d.last_plan_attempt)],
        ["Last successful plan", date(d.last_successful_plan)],
      ];
    case "axle": {
      const rows = [["Home Assistant integration detected", yesNo(d.source_available)]];
      if (d.event_available === true) {
        rows.push(["Event type", label(d.event_type)], ["Starts", date(d.start)], ["Ends", date(d.end)]);
      }
      return rows;
    }
  }
}

function componentCard(key, overview) {
  const entity = snapshot[key];
  const title = element("h3", overview ? undefined : components[key]);
  if (overview) {
    const link = element("a", components[key]);
    link.href = `#${key}`;
    title.append(link);
  }
  const card = element("article");
  const badge = element("span", label(entity.state), "badge");
  if (["healthy", "ok", "fresh"].includes(entity.state)) badge.dataset.tone = "good";
  if ([...unavailable, "degraded", "error", "blocked"].includes(entity.state)) badge.dataset.tone = "attention";
  card.append(title, badge, element("p", `Last update: ${date(entity.updated_at)}`));
  if (!overview) {
    const details = element("dl");
    for (const [name, value] of rowsFor(key, entity)) {
      details.append(element("dt", name), element("dd", value));
    }
    card.append(details);
    if (entity.details.message) card.append(element("p", entity.details.message));
    if (entity.details.reasons?.length) {
      const reasons = element("ul");
      for (const reason of entity.details.reasons) reasons.append(element("li", reason));
      card.append(element("p", "Reported issues"), reasons);
    }
    const source = element("p", "Entity: ", "entity");
    source.append(element("code", entity.entity_id));
    card.append(source);
  }
  return card;
}

function render() {
  const requested = location.hash.slice(1);
  const overview = !Object.hasOwn(components, requested);
  const current = overview ? "overview" : requested;
  heading.textContent = overview ? "Overview" : `${components[current]} details`;
  for (const link of views.querySelectorAll("a")) {
    if (link.hash === `#${current}`) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  const keys = overview ? Object.keys(components) : [current];
  cards.replaceChildren(...(snapshot ? keys.map(key => componentCard(key, overview)) : []));
}

async function refresh() {
  refreshButton.disabled = true;
  status.textContent = "Loading diagnostics…";
  try {
    const response = await fetch("./api/status");
    const data = await response.json();
    if (!response.ok) throw new Error(data.error);
    snapshot = data;
    status.textContent = `Checked Home Assistant at ${new Date().toLocaleTimeString()}.`;
  } catch {
    snapshot = null;
    status.textContent = "Unable to load diagnostics. Check that Home Assistant is running and try refreshing.";
  } finally {
    render();
    refreshButton.disabled = false;
  }
}

window.addEventListener("hashchange", render);
refreshButton.addEventListener("click", refresh);
render();
refresh();
