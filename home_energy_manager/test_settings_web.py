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
            yield request, options
        finally:
            server.shutdown()
            worker.join()


def test_ingress_settings_load_entities_and_preserve_other_options_on_save(ingress):
    request, options = ingress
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
    request, options = ingress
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
