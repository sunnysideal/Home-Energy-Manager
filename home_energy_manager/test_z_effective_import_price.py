from datetime import datetime, timedelta, timezone
from pathlib import Path
import importlib.util
import json

import pytest

MODULE_PATH = Path(__file__).resolve().parent / 'components' / 'home_forecaster' / 'app' / 'main.py'
SPEC = importlib.util.spec_from_file_location('effective_import_price_forecaster', MODULE_PATH)
forecaster = importlib.util.module_from_spec(SPEC)
import sys
sys.modules[SPEC.name] = forecaster
SPEC.loader.exec_module(forecaster)


BASE = datetime(2026, 9, 19, 12, tzinfo=timezone.utc)


class Client:
    def __init__(self, rates, event=None):
        self.rates = rates
        self.event = event

    def discover_edf_event_entity(self):
        return "event.edf_energy_test_free_electricity_session_events"

    def state_optional(self, entity):
        if entity == "today":
            return {"attributes": {"rates": self.rates}}
        if entity == self.discover_edf_event_entity():
            return self.event
        return None


class Config:
    def section(self, name):
        assert name == "tariff"
        return {"import_current_day_rates": "today",
                "import_next_day_rates": "tomorrow",
                "import_current_rate": "current",
                "edf_free_electricity_events": "auto"}


def rate(start, end, value):
    return {"start": start.isoformat(), "end": end.isoformat(), "value": value}


def test_supplier_current_price(monkeypatch, tmp_path):
    monkeypatch.setenv("MANUAL_TARIFF_WINDOWS_PATH", str(tmp_path / "none"))
    value, attrs = forecaster.effective_import_price(
        Client([rate(BASE, BASE + timedelta(hours=1), .07)]), Config(), BASE)
    assert value == 7
    assert attrs["source"] == "supplier"
    assert attrs["window_end"] == (BASE + timedelta(hours=1)).isoformat()


def test_manual_zero_and_expiry(monkeypatch, tmp_path):
    path = tmp_path / "windows.json"
    monkeypatch.setenv("MANUAL_TARIFF_WINDOWS_PATH", str(path))
    path.write_text(json.dumps([{"start": (BASE + timedelta(minutes=10)).isoformat(),
                                 "end": (BASE + timedelta(minutes=20)).isoformat(),
                                 "rate_p": 0}]))
    client = Client([rate(BASE, BASE + timedelta(hours=1), .07)])
    assert forecaster.effective_import_price(client, Config(), BASE)[0] == 7
    value, attrs = forecaster.effective_import_price(client, Config(), BASE + timedelta(minutes=15))
    assert value == 0
    assert attrs["manual_override_active"] is True
    assert attrs["next_change"] == (BASE + timedelta(minutes=20)).isoformat()
    value, attrs = forecaster.effective_import_price(client, Config(), BASE + timedelta(minutes=20))
    assert value == 7
    assert attrs["manual_override_active"] is False


def test_overlapping_overrides_use_forecaster_precedence(monkeypatch, tmp_path):
    path = tmp_path / "windows.json"
    monkeypatch.setenv("MANUAL_TARIFF_WINDOWS_PATH", str(path))
    path.write_text(json.dumps([
        {"start": BASE.isoformat(), "end": (BASE + timedelta(minutes=40)).isoformat(), "rate_p": 2},
        {"start": (BASE + timedelta(minutes=10)).isoformat(),
         "end": (BASE + timedelta(minutes=20)).isoformat(), "rate_p": 0}]))
    value, _ = forecaster.effective_import_price(
        Client([rate(BASE, BASE + timedelta(hours=1), .07)]), Config(), BASE + timedelta(minutes=15))
    assert value == 0


def test_missing_supplier_window_is_unavailable(monkeypatch, tmp_path):
    monkeypatch.setenv("MANUAL_TARIFF_WINDOWS_PATH", str(tmp_path / "none"))
    value, attrs = forecaster.effective_import_price(
        Client([rate(BASE, BASE + timedelta(minutes=10), .07)]), Config(), BASE + timedelta(minutes=20))
    assert value == "unavailable"
    assert attrs["source"] == "unavailable"


def test_appliance_cheap_windows_merge_eligible_prices_and_respect_overrides():
    a, b, c, d, e = (BASE + timedelta(minutes=i * 30) for i in range(5))
    supplier = forecaster.parse_rates({"attributes": {"rates": [
        rate(a, b, .07), rate(b, c, .06), rate(c, d, .30), rate(d, e, .07),
    ]}})
    override = {"start": d.isoformat(), "end": e.isoformat(), "rate_p": 15}
    assert forecaster.confirmed_import_windows(supplier, [override], a, e, cheap_rate=7) == [
        {"start": a.isoformat(), "end": c.isoformat(), "rate_p": pytest.approx(7)},
    ]
    assert forecaster.confirmed_import_windows(supplier, [], a, e) == []


def test_edf_auto_discovery_requires_one_account(monkeypatch):
    monkeypatch.setenv("SUPERVISOR_TOKEN", "test")
    monkeypatch.setattr(forecaster, "MQTTPublisher", lambda *_: None)
    client = forecaster.HAClient()
    event = "event.edf_energy_test_free_electricity_session_events"
    rows = [{"entity_id": "sensor.edf_energy_test_next_free_electricity_session_start"},
            {"entity_id": event}]
    calls = []

    def request(method, path, **kwargs):
        calls.append((method, path))
        return rows

    monkeypatch.setattr(client, "request", request)
    assert client.discover_edf_event_entity() == event
    assert client.discover_edf_event_entity() == event
    assert calls == [("GET", "/states")]
    rows.append({"entity_id": "event.edf_energy_other_free_electricity_session_events"})
    other_client = forecaster.HAClient()
    monkeypatch.setattr(other_client, "request", request)
    assert other_client.discover_edf_event_entity() == ""


def test_edf_power_perks_cross_midnight_for_price_and_planning(monkeypatch, tmp_path):
    from config_migration import migrate_runtime_options
    from controller_free_electricity import free_windows
    from controller_immersion_heater import tariff_deadlines

    monkeypatch.setenv("MANUAL_TARIFF_WINDOWS_PATH", str(tmp_path / "none"))
    runtime, *_ = migrate_runtime_options({})
    assert runtime["home_forecaster"]["tariff"]["edf_free_electricity_events"] == "auto"

    start = BASE.replace(hour=22)
    offpeak = start + timedelta(hours=1)
    midnight = start + timedelta(hours=2)
    end = midnight + timedelta(hours=6)
    event = {"state": BASE.isoformat(), "attributes": {"free_electricity_windows": [
        {"source": "power_perks", "start": a.isoformat(), "end": b.isoformat()}
        for a, b in [(midnight, end), (start, offpeak), (offpeak, midnight)]
    ] + [{"source": "flextras_hours", "start": end.isoformat(), "end": (end + timedelta(hours=1)).isoformat()},
         {"source": "power_perks", "start": "2026-09-20T06:00:00", "end": "2026-09-20T07:00:00"}]}}
    client = Client([rate(BASE, offpeak, .29634), rate(offpeak, end, .0666),
                     rate(end, end + timedelta(hours=1), .29634)], event)
    windows = forecaster.edf_power_perks_windows(client, Config().section("tariff"), BASE)
    assert windows == [(start, end)]
    assert forecaster.power_perks_rate(29.634, start, offpeak, windows) == 0
    assert forecaster.power_perks_rate(6.66, midnight, end, windows) == 0
    assert forecaster.power_perks_rate(29.634, end, end + timedelta(hours=1), windows) == 29.634
    assert forecaster.power_perks_rate(20, start - timedelta(minutes=15), start + timedelta(minutes=15), windows) == 10

    assert forecaster.effective_import_price(client, Config(), BASE)[1]["next_change"] == start.isoformat()
    for at in (start, offpeak, midnight):
        value, attrs = forecaster.effective_import_price(client, Config(), at)
        assert value == 0
        assert attrs["source"] == "edf_power_perks"
        assert attrs["next_change"] == end.isoformat()
    assert forecaster.effective_import_price(client, Config(), end)[0] == 29.634

    supplier = forecaster.parse_rates(client.state_optional("today"))
    overrides = forecaster.edf_zero_price_overrides(windows)
    charge = forecaster.confirmed_zero_import_windows(supplier, overrides, start, end, [(offpeak, end)])
    appliance = forecaster.confirmed_zero_import_windows(supplier, overrides, start, end)
    forecast = {"state": "ok", "attributes": {
        "forecast_generated_at": offpeak.isoformat(),
        "confirmed_dated_zero_import_windows": charge,
        "confirmed_zero_import_windows": charge,
        "confirmed_appliance_zero_import_windows": appliance,
    }}
    for include_supplier in (False, True):
        assert free_windows(forecast, include_supplier=include_supplier) == [{"start": start, "end": offpeak}]
    recheck = offpeak + timedelta(minutes=15)
    assert tariff_deadlines(forecast, offpeak, timedelta(minutes=15), timedelta(minutes=2)) == (recheck, recheck)

    event["state"] = "unavailable"
    assert forecaster.edf_power_perks_windows(client, Config().section("tariff"), BASE) == []
    assert forecaster.effective_import_price(client, Config(), start)[0] == 29.634
