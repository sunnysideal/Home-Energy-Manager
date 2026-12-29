import json
from copy import deepcopy
from http.client import HTTPConnection
from threading import Thread

import pytest
import yaml

import settings_web
import tariff_editor


@pytest.fixture
def ingress(monkeypatch, tmp_path):
    options = yaml.safe_load((settings_web.APP / "config.yaml").read_text())["options"]
    options["advanced"]["mqtt"]["password"] = "test-password"
    options["advanced"]["mqtt"]["host"] = "mqtt.local"
    options["battery"]["soc"] = "sensor.missing_soc"
    options["battery"]["reserve_soc"] = "!secret battery_reserve"
    core_states = [{
        "entity_id": "sensor.house_load",
        "state": "unavailable",
        "attributes": {
            "friendly_name": "House load",
            "unit_of_measurement": "kWh",
            "state_class": "total_increasing",
            "private_attribute": "not emitted",
        },
    }]

    def supervisor(path, payload=None):
        if path == settings_web.OPTIONS_INFO:
            return {"result": "ok", "data": {"options": deepcopy(options)}}
        if path == settings_web.CORE_STATES:
            return core_states
        assert path == settings_web.OPTIONS_SAVE
        assert payload.keys() == {"options"}
        options.clear()
        options.update(deepcopy(payload["options"]))
        return {"result": "ok"}

    monkeypatch.setattr(settings_web, "supervisor_json", supervisor)
    monkeypatch.setattr(settings_web, "SUPERVISOR_INGRESS", "127.0.0.1")
    monkeypatch.setattr(settings_web, "AXLE_RUNTIME_OPTIONS", tmp_path / "options_axle.json")
    monkeypatch.setattr(tariff_editor, "STORE", tmp_path / "manual_tariff_windows.json")
    with tariff_editor.ThreadingHTTPServer(("127.0.0.1", 0), tariff_editor.Handler) as server:
        worker = Thread(target=server.serve_forever)
        worker.start()

        def request(method, path, body=None, *, group="system-admin", content_type="application/json"):
            conn = HTTPConnection(*server.server_address, timeout=3)
            try:
                headers = {"X-Remote-User-Groups": group, "Content-Type": content_type}
                conn.request(method, path, json.dumps(body) if body is not None else None, headers)
                response = conn.getresponse()
                data = response.read().decode()
                return response.status, json.loads(data) if response.headers.get_content_type() == "application/json" else data
            finally:
                conn.close()

        try:
            yield request, options, core_states
        finally:
            server.shutdown()
            worker.join()


def test_ingress_settings_load_entities_and_preserve_other_options_on_save(ingress):
    request, options, _ = ingress
    assert "Settings" in request("GET", "/")[1]
    assert "Home Energy Manager Settings" in request("GET", "/settings/")[1]
    assert request("GET", "/api/windows")[1]["windows"] == []
    status, config = request("GET", "/settings/api/config")
    assert status == 200
    assert config["values"]["energy_strategy.operation_mode"] == "forecast_only"
    assert config["values"]["battery.soc"] == "sensor.missing_soc"
    assert not any("password" in field for field in config["values"])
    assert "test-password" not in json.dumps(config)
    assert request("GET", "/settings/api/entities") == (200, [{
        "id": "sensor.house_load", "name": "House load", "unit": "kWh",
        "state_class": "total_increasing", "available": False,
    }])

    payload = {"revision": config["revision"], "changes": {
        "inverter.house_load_energy_total_kwh": "sensor.house_load",
        "battery.soc": "",
        "energy_strategy.power_down_enabled": False,
        "energy_strategy.discharge_rate_w": 0,
    }}
    assert request("POST", "/settings/api/config", payload) == (200, {"saved": True})
    assert options["inverter"]["house_load_energy_total_kwh"] == "sensor.house_load"
    assert options["battery"]["soc"] == ""
    assert options["battery"]["reserve_soc"] == "!secret battery_reserve"
    assert options["energy_strategy"]["power_down_enabled"] is False
    assert options["advanced"]["mqtt"]["password"] == "test-password"
    assert options["advanced"]["mqtt"]["host"] == "mqtt.local"
    assert request("POST", "/settings/api/config", payload)[0] == 409


def test_settings_reject_unauthorised_and_invalid_saves(ingress, monkeypatch):
    request, options, _ = ingress
    path = "/settings/api/config"
    assert request("GET", path, group="system-users")[0] == 403
    assert request("POST", path, {}, group="")[0] == 403
    original = deepcopy(options)
    config = request("GET", path)[1]
    for changes in (
        {"migration_action": "import"},
        {"battery.soc": "not_an_entity"},
        {"advanced.mqtt.port": 65536},
        {"advanced.mqtt.ssl": 1},
        {"energy_strategy.operation_mode": "invalid"},
    ):
        assert request("POST", path, {"revision": config["revision"], "changes": changes})[0] == 400
    assert request("POST", path, {}, content_type="text/plain")[0] == 415
    options["energy_strategy"]["safety_buffer_soc"] = 35
    assert request("POST", path, {"revision": config["revision"], "changes": {"battery.soc": ""}})[0] == 409
    assert options["battery"] == original["battery"]
    monkeypatch.setattr(settings_web, "SUPERVISOR_INGRESS", "172.30.32.2")
    assert request("GET", path)[0] == 403


def test_ingress_diagnostics_are_read_only_and_report_selected_states(ingress):
    request, options, states = ingress
    original = deepcopy(options)
    settings_web.AXLE_RUNTIME_OPTIONS.write_text('{"publish_entity":"sensor.custom_axle"}')
    states.extend([
        {
            "entity_id": "sensor.ashp_forecast_health",
            "state": "degraded",
            "attributes": {"ch_status": "fresh", "dhw_status": "unavailable", "reason": "DHW model unavailable"},
        },
        {
            "entity_id": "sensor.home_energy_forecast_health",
            "state": "healthy",
            "last_updated": "2026-12-29T10:00:00+00:00",
            "attributes": {
                "capabilities": {"export_tariff": {"status": "unconfigured", "private": "not emitted"}},
                "private": "not emitted",
            },
        },
        {
            "entity_id": "sensor.home_energy_controller",
            "state": "unavailable",
            "attributes": {"operation_mode": "minimise_export"},
        },
        {
            "entity_id": "sensor.custom_axle",
            "state": "idle",
            "attributes": {"source_available": True, "event_available": False},
        },
    ])

    assert 'href="./diagnostics/"' in request("GET", "/")[1]
    assert "../diagnostics/" in request("GET", "/settings/")[1]
    assert "Refresh diagnostics" in request("GET", "/diagnostics/")[1]
    assert request("GET", "/diagnostics/diagnostics.js")[0] == 200
    assert request("POST", "/diagnostics/api/status", {})[0] == 404
    assert options == original

    status, diagnostics = request("GET", "/diagnostics/api/status")
    assert status == 200
    assert "not emitted" not in json.dumps(diagnostics)
    assert diagnostics["home"]["details"]["export_tariff"] == "unconfigured"
    assert diagnostics["home"]["updated_at"] == "2026-12-29T10:00:00+00:00"
    assert diagnostics["ashp"]["details"] == {
        "ch_status": "fresh", "dhw_status": "unavailable", "reasons": ["DHW model unavailable"],
    }
    assert diagnostics["controller"]["state"] == "unavailable"
    assert diagnostics["controller"]["details"] == {}
    assert diagnostics["battery"]["state"] == "missing"
    assert diagnostics["axle"]["entity_id"] == "sensor.custom_axle"
    assert diagnostics["axle"]["details"]["event_available"] is False


def test_ingress_diagnostics_reject_unauthorised_requests_and_report_core_errors(ingress, monkeypatch):
    request, _, _ = ingress

    def unavailable(path, payload=None):
        assert path == settings_web.CORE_STATES and payload is None
        raise settings_web.SettingsError(502, "Unable to contact Home Assistant.")

    monkeypatch.setattr(settings_web, "supervisor_json", unavailable)
    for path in ("/diagnostics/", "/diagnostics/diagnostics.js", "/diagnostics/api/status"):
        assert request("GET", path, group="system-users")[0] == 403
    assert request("GET", "/diagnostics/api/status") == (502, {"error": "Unable to contact Home Assistant."})
    monkeypatch.setattr(settings_web, "SUPERVISOR_INGRESS", "172.30.32.2")
    assert request("GET", "/diagnostics/api/status")[0] == 403
