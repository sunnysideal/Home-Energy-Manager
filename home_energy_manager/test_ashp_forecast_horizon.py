import importlib.util
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

ROOT = Path(__file__).resolve().parent
APP = ROOT / "components" / "ashp_forecaster" / "app"

spec = importlib.util.spec_from_file_location("main", APP / "main.py")
legacy = importlib.util.module_from_spec(spec)
sys.modules["main"] = legacy
assert spec.loader is not None
spec.loader.exec_module(legacy)

spec = importlib.util.spec_from_file_location("forecast_runner", APP / "forecast_runner.py")
runner = importlib.util.module_from_spec(spec)
sys.modules["forecast_runner"] = runner
assert spec.loader is not None
spec.loader.exec_module(runner)


def test_weather_extension_reaches_beyond_configured_48_hour_horizon(monkeypatch):
    tz = ZoneInfo("Europe/London")
    now = datetime.now(tz).replace(minute=0, second=0, microsecond=0)
    raw = [{"datetime": (now + timedelta(hours=i)).isoformat(), "temperature": 11.0 + i * 0.1} for i in range(45)]
    client = object.__new__(runner.HorizonHAClient); client.forecast_hours = 48; client.tz = tz
    monkeypatch.setattr(legacy.HAClient, "get_hourly_weather", lambda self, entity_id: list(raw))
    extended = client.get_hourly_weather("weather.test")
    parsed = [legacy.parse_dt(row["datetime"]).astimezone(tz) for row in extended]
    assert len(extended) > len(raw)
    assert parsed[-1].astimezone(timezone.utc) >= datetime.now(timezone.utc) + timedelta(hours=50)
    assert float(extended[-1]["temperature"]) == float(raw[-1]["temperature"])


def test_weather_is_not_extended_when_provider_already_covers_horizon(monkeypatch):
    tz = ZoneInfo("Europe/London")
    now = datetime.now(tz).replace(minute=0, second=0, microsecond=0)
    raw = [{"datetime": (now + timedelta(hours=i)).isoformat(), "temperature": 10.0} for i in range(60)]
    client = object.__new__(runner.HorizonHAClient); client.forecast_hours = 48; client.tz = tz
    monkeypatch.setattr(legacy.HAClient, "get_hourly_weather", lambda self, entity_id: list(raw))
    assert client.get_hourly_weather("weather.test") == raw


def test_timezone_lookup_falls_back_to_addon_timezone_when_ha_config_fails(monkeypatch):
    monkeypatch.setenv("TZ", "Europe/London")
    class FailingClient:
        def get_config(self):
            raise RuntimeError("Home Assistant API GET /config failed: 401 Unauthorized")
    assert runner._timezone_name(FailingClient()) == "Europe/London"


def test_invalid_addon_timezone_falls_back_to_utc(monkeypatch):
    monkeypatch.setenv("TZ", "Not/A-Timezone")
    assert runner._fallback_timezone_name() == "UTC"


def test_startup_recovers_when_another_connection_releases_the_forecast_database(tmp_path, monkeypatch):
    db_path = tmp_path / "ashp.db"
    with closing(legacy.Store(db_path).db) as db, db:
        db.execute("INSERT INTO daily_training VALUES ('2026-12-12', 3, 5, 12, 1, '2026-12-13')")

    monkeypatch.setattr(legacy, "DB_PATH", db_path)
    connect = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda path: connect(path, timeout=0))
    health = []
    client = SimpleNamespace(set_sensor=lambda entity, state, attrs: health.append((state, attrs["reason"])))
    with closing(connect(db_path)) as writer:
        writer.execute("BEGIN EXCLUSIVE")

        def release_database(delay):
            assert delay == runner.DB_STARTUP_RETRY_SECONDS
            assert writer.in_transaction
            writer.commit()

        monkeypatch.setattr(runner.time, "sleep", release_database)
        with closing(runner._open_forecast_store(client).db) as db:
            assert db.execute("SELECT ch_kwh FROM daily_training").fetchone() == (5.0,)
            assert db.execute("SELECT COUNT(*) FROM weather_forecast_observations").fetchone() == (0,)
            assert db.execute("SELECT COUNT(*) FROM ch_forecast_observations").fetchone() == (0,)
    assert health == [("degraded", "ashp_database_locked")]


def test_startup_still_raises_database_errors_other_than_lock_contention(tmp_path, monkeypatch):
    db_path = tmp_path / "ashp.db"
    db_path.write_text("invalid database", encoding="utf-8")
    monkeypatch.setattr(legacy, "DB_PATH", db_path)
    with pytest.raises(sqlite3.DatabaseError) as error:
        runner._open_forecast_store(None)
    assert error.value.sqlite_errorcode == sqlite3.SQLITE_NOTADB


def test_dhw_selector_waits_for_fresh_thermal_horizon(monkeypatch):
    calls = []
    thermal_values = [0.0] * 96; thermal_values[10] = 1.25
    def fake_select(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("DHW thermal forecast unavailable (thermal_forecast_incomplete)")
        return runner.SelectionResult(thermal_values, "thermal", "thermal_authoritative")
    monotonic_values = iter([0.0, 0.0, 0.01])
    monkeypatch.setattr(runner, "select_dhw_forecast", fake_select)
    monkeypatch.setattr(runner, "THERMAL_REFRESH_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(runner.time, "monotonic", lambda: next(monotonic_values, 0.01))
    monkeypatch.setattr(runner.time, "sleep", lambda _: None)
    cfg = SimpleNamespace(update_minutes=15); client = SimpleNamespace(get_state=lambda entity_id: {}); store = SimpleNamespace(db=object())
    starts = [datetime.now(ZoneInfo("Europe/London")) + timedelta(minutes=30 * i) for i in range(96)]
    result = runner._select_dhw_with_refresh_wait(client, store, cfg, starts)
    assert len(calls) == 2
    assert result.source == "thermal" and result.reason == "thermal_authoritative" and result.values == thermal_values


def test_dhw_selector_fails_when_thermal_remains_unavailable(monkeypatch):
    calls = []
    def fake_select(*args, **kwargs):
        calls.append(1)
        raise RuntimeError("DHW thermal model is not structurally ready")
    monotonic_values = iter([0.0, 0.0, 0.1])
    monkeypatch.setattr(runner, "select_dhw_forecast", fake_select)
    monkeypatch.setattr(runner, "THERMAL_REFRESH_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(runner.time, "monotonic", lambda: next(monotonic_values, 0.1))
    monkeypatch.setattr(runner.time, "sleep", lambda _: None)
    cfg = SimpleNamespace(update_minutes=15); client = SimpleNamespace(get_state=lambda entity_id: {}); store = SimpleNamespace(db=object())
    starts = [datetime.now(ZoneInfo("Europe/London")) + timedelta(minutes=30 * i) for i in range(96)]
    with pytest.raises(RuntimeError, match="thermal production forecast unavailable"):
        runner._select_dhw_with_refresh_wait(client, store, cfg, starts)
    assert len(calls) >= 1
