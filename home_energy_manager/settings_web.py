"""Administrator-only Home Assistant ingress settings and diagnostics."""

import hashlib
import hmac
import json
import math
import os
import re
import secrets
from functools import lru_cache
from pathlib import Path
from threading import Lock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import yaml


APP = Path(__file__).parent
SUPERVISOR_INGRESS = "172.30.32.2"
OPTIONS_INFO = "/addons/self/info"
OPTIONS_SAVE = "/addons/self/options"
CORE_STATES = "/core/api/states"
AXLE_RUNTIME_OPTIONS = Path("/data/options_axle.json")
DIAGNOSTIC_ENTITIES = {
    "home": ("sensor.home_energy_forecast_health", ("last_successful_forecast", "consecutive_failures")),
    "battery": ("sensor.home_energy_manager_battery_model", ("generated_at",)),
    "ashp": ("sensor.ashp_forecast_health", ("last_updated", "ch_status", "dhw_status")),
    "ch_accuracy": ("sensor.ashp_ch_forecast_mae", ("unit_of_measurement",)),
    "dhw_accuracy": ("sensor.ashp_dhw_thermal_energy_mae", ("unit_of_measurement",)),
    "controller": ("sensor.home_energy_controller", (
        "operation_mode", "controller_inputs_ready", "last_successful_plan", "last_plan_attempt",
        "last_status_update", "message",
    )),
    "axle": ("sensor.home_energy_manager_axle", (
        "last_status_update", "source_available", "event_available", "event_type", "start", "end",
    )),
}
MAX_SAVE_BYTES = 65536
SAVE_LOCK = Lock()
REVISION_KEY = secrets.token_bytes(32)
ENTITY_ID = re.compile(r"[a-z0-9_]+\.[a-z0-9_]+")
FIELD_TYPE = re.compile(r"(\w+)(?:\(([^)]*)\))?(\?)?")


class SettingsError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def supervisor_json(path, payload=None):
    token = os.getenv("SUPERVISOR_TOKEN")
    if not token:
        raise SettingsError(503, "Home Assistant Supervisor is unavailable.")
    request = Request(
        f"http://supervisor{path}",
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    try:
        with urlopen(request, timeout=15) as response:
            return json.load(response)
    except HTTPError as exc:
        if path == OPTIONS_SAVE and exc.code == 400:
            raise SettingsError(400, "Home Assistant rejected the settings. Check the field values or use the app’s Configuration tab.") from None
        raise SettingsError(502, f"Home Assistant returned HTTP {exc.code}.") from None
    except (OSError, ValueError):
        raise SettingsError(502, "Unable to contact Home Assistant. Try again shortly.") from None


def is_entity_field(group, key):
    if key.endswith("_prefix") or key == "publish_entity":
        return False
    if group in ("battery", "grid", "inverter", "tariff", "solar", "heat_pump", "dhw", "ev", "axle"):
        return True
    return group == "energy_strategy" and key.endswith("_entity")


@lru_cache(maxsize=1)
def settings_groups():
    schema = yaml.safe_load((APP / "config.yaml").read_text())["schema"]
    labels = yaml.safe_load((APP / "translations/en.yaml").read_text())["configuration"]
    groups = []

    def add_group(path, fields, metadata):
        group = {
            "path": path,
            "name": metadata["name"],
            "description": metadata["description"],
            "fields": [],
        }
        groups.append(group)
        for key, spec in fields.items():
            label = metadata["fields"][key]
            if isinstance(spec, dict):
                add_group(f"{path}.{key}", spec, label)
                continue
            kind, limits, optional = FIELD_TYPE.fullmatch(spec).groups()
            field = {
                "path": f"{path}.{key}",
                "name": label["name"],
                "description": label["description"],
                "type": kind,
                "optional": bool(optional),
                "entity": kind == "str" and is_entity_field(path, key),
            }
            if kind == "list":
                field["choices"] = limits.split("|")
            elif limits:
                low, high = limits.split(",")
                field.update(min=float(low), max=float(high))
            group["fields"].append(field)

    for path, fields in schema.items():
        add_group(path, fields, labels[path])
    return [group for group in groups if group["fields"]]


def load_options():
    result = supervisor_json(OPTIONS_INFO)
    data = result.get("data", {}) if isinstance(result, dict) else {}
    options = data.get("options") if isinstance(data, dict) else None
    if not isinstance(options, dict) or not options:
        raise SettingsError(502, "Home Assistant did not return the add-on’s settings.")
    return options


def revision(options):
    # The browser must not receive a value it can use to guess stored passwords.
    raw = json.dumps(options, sort_keys=True).encode()
    return hmac.new(REVISION_KEY, raw, hashlib.sha256).hexdigest()


def read_config():
    options = load_options()
    values = {}
    for group in settings_groups():
        for field in group["fields"]:
            path = field["path"]
            value = options
            for part in path.split("."):
                value = value.get(part) if isinstance(value, dict) else None
            if field["type"] != "password":
                values[path] = value
    return {"revision": revision(options), "groups": settings_groups(), "values": values}


def validate_value(field, value):
    kind = field["type"]
    valid = False
    if kind in ("str", "password"):
        valid = isinstance(value, str) and (bool(value.strip()) or field["optional"])
    elif kind == "bool":
        valid = type(value) is bool
    elif kind == "list":
        valid = value in field["choices"]
    elif kind in ("int", "float"):
        valid = type(value) is int or (kind == "float" and type(value) is float and math.isfinite(value))
        if valid and "min" in field:
            valid = field["min"] <= value <= field["max"]
    secret_ref = isinstance(value, str) and value.startswith("!secret ") and bool(value[8:].strip())
    if field["entity"] and valid and value and not secret_ref:
        special = field["path"] == "tariff.edf_free_electricity_events" and value in ("auto", "off")
        valid = special or ENTITY_ID.fullmatch(value) is not None
    if not (valid or secret_ref):
        raise SettingsError(400, f"Enter a valid value for {field['name']}.")


def save_config(payload):
    if not isinstance(payload, dict):
        raise SettingsError(400, "Expected a settings object.")
    changes = payload.get("changes")
    if not isinstance(changes, dict) or not changes or not isinstance(payload.get("revision"), str):
        raise SettingsError(400, "Expected changes and a settings revision.")

    fields = {field["path"]: field for group in settings_groups() for field in group["fields"]}
    for path, value in changes.items():
        if path not in fields:
            raise SettingsError(400, "One of the submitted settings cannot be edited here.")
        validate_value(fields[path], value)

    with SAVE_LOCK:
        options = load_options()
        if payload["revision"] != revision(options):
            raise SettingsError(409, "Settings changed elsewhere. Reload this page and review your changes before saving again.")
        for path, value in changes.items():
            *parts, key = path.split(".")
            group = options
            for part in parts:
                group = group.setdefault(part, {})
                if not isinstance(group, dict):
                    raise SettingsError(409, "This settings group could not be edited. Check the app’s Configuration tab.")
            group[key] = value
        response = supervisor_json(OPTIONS_SAVE, {"options": options})
        if not isinstance(response, dict) or response.get("result") != "ok":
            raise SettingsError(502, "Home Assistant did not confirm the save. Reload this page to check the saved settings.")
    return {"saved": True}


def core_states():
    states = supervisor_json(CORE_STATES)
    if not isinstance(states, list):
        raise SettingsError(502, "Home Assistant did not return its entity list.")
    return states


def list_entities():
    entities = []
    for state in core_states():
        entity_id = state.get("entity_id", "")
        if not ENTITY_ID.fullmatch(entity_id):
            continue
        attributes = state.get("attributes") or {}
        entities.append({
            "id": entity_id,
            "name": attributes.get("friendly_name") or entity_id,
            "unit": attributes.get("unit_of_measurement") or "",
            "state_class": attributes.get("state_class") or "",
            "available": state.get("state") not in ("unknown", "unavailable"),
        })
    return sorted(entities, key=lambda entity: (str(entity["name"]).casefold(), entity["id"]))


def axle_diagnostic_entity():
    default = DIAGNOSTIC_ENTITIES["axle"][0]
    try:
        options = json.loads(AXLE_RUNTIME_OPTIONS.read_text())
    except (OSError, ValueError):
        return default
    entity_id = options.get("publish_entity") if isinstance(options, dict) else None
    return entity_id if isinstance(entity_id, str) and ENTITY_ID.fullmatch(entity_id) else default


def diagnostic_messages(value):
    if not isinstance(value, list):
        return []
    return [message for message in value if isinstance(message, str) and message]


def read_diagnostics():
    states = {state.get("entity_id"): state for state in core_states() if isinstance(state, dict)}
    result = {}
    for key, (entity_id, fields) in DIAGNOSTIC_ENTITIES.items():
        if key == "axle":
            entity_id = axle_diagnostic_entity()
        entity = states.get(entity_id, {})
        state = entity.get("state", "missing")
        attributes = entity.get("attributes")
        if not isinstance(attributes, dict) or state in ("missing", "unknown", "unavailable"):
            attributes = {}
        details = {
            field: attributes[field] for field in fields
            if isinstance(attributes.get(field), (str, int, float, bool))
        }
        if key == "home":
            details["reasons"] = diagnostic_messages(attributes.get("reasons"))
            capabilities = attributes.get("capabilities")
            if isinstance(capabilities, dict):
                for capability in ("export_tariff", "ev_smart_charging"):
                    value = capabilities.get(capability)
                    if isinstance(value, dict) and value.get("status") in ("configured", "unconfigured"):
                        details[capability] = value["status"]
        elif key == "ashp":
            details["reasons"] = diagnostic_messages([attributes.get("reason")])
        elif key == "controller":
            errors = attributes.get("last_error")
            if isinstance(errors, list):
                details["reasons"] = diagnostic_messages([
                    error.get("message") for error in errors if isinstance(error, dict)
                ])
        result[key] = {
            "entity_id": entity_id,
            "state": state,
            "updated_at": details.get("last_status_update") or details.get("last_updated") or entity.get("last_updated"),
            "details": details,
        }
    return result


def json_reply(handler, status, payload):
    return handler.reply(status, json.dumps(payload).encode(), "application/json")


def handle_settings(handler, path):
    groups = handler.headers.get("X-Remote-User-Groups", "").split(",")
    if handler.client_address[0] != SUPERVISOR_INGRESS or "system-admin" not in groups:
        return json_reply(handler, 403, {
            "error": "Open this page with a Home Assistant administrator account and Supervisor 2026.11.0 or later.",
        })
    try:
        if handler.command == "GET":
            if path in ("/settings", "/diagnostics"):
                handler.send_response(308)
                handler.send_header("Location", path[1:] + "/")
                handler.send_header("Content-Length", "0")
                handler.end_headers()
                return
            if path == "/settings/":
                return handler.reply(200, (APP / "settings_ui/index.html").read_bytes(), "text/html; charset=utf-8")
            if path == "/settings/app.js":
                return handler.reply(200, (APP / "settings_ui/app.js").read_bytes(), "text/javascript; charset=utf-8")
            if path == "/settings/api/config":
                return json_reply(handler, 200, read_config())
            if path == "/settings/api/entities":
                return json_reply(handler, 200, list_entities())
            if path == "/diagnostics/":
                return handler.reply(200, (APP / "settings_ui/diagnostics.html").read_bytes(), "text/html; charset=utf-8")
            if path == "/diagnostics/diagnostics.js":
                return handler.reply(200, (APP / "settings_ui/diagnostics.js").read_bytes(), "text/javascript; charset=utf-8")
            if path == "/diagnostics/api/status":
                return json_reply(handler, 200, read_diagnostics())
        if path == "/diagnostics" or path.startswith("/diagnostics/"):
            return json_reply(handler, 404, {"error": "Diagnostics page not found."})
        if handler.command == "POST" and path == "/settings/api/config":
            if handler.headers.get_content_type() != "application/json":
                raise SettingsError(415, "Use application/json to save settings.")
            length = int(handler.headers.get("Content-Length", "0"))
            if not 0 < length <= MAX_SAVE_BYTES:
                raise SettingsError(413, "Invalid settings request size.")
            return json_reply(handler, 200, save_config(json.loads(handler.rfile.read(length))))
        return json_reply(handler, 404, {"error": "Settings page not found."})
    except SettingsError as exc:
        return json_reply(handler, exc.status, {"error": str(exc)})
    except ValueError:
        return json_reply(handler, 400, {"error": "Invalid settings request."})
