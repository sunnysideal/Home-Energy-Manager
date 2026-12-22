from __future__ import annotations

import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent / "components" / "ashp_forecaster" / "app"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import main as legacy
from ch_schedule import (
    ensure_schema,
    ensure_prefix,
    read_schedule,
    state_for,
    capture,
    learned_models,
    learned_temperature_band_models,
    apply_temperature_band_models,
)


def test_half_hour_schedule_and_dst_fold():
    tz = ZoneInfo("Europe/London")
    mask = 1 << 2
    bits = {f"{day}_{half}": 0 for day in ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday") for half in ("am", "pm")}
    bits["sunday_am"] = mask
    a = datetime(2026, 10, 25, 1, 0, tzinfo=tz, fold=0)
    b = a.replace(fold=1)
    assert a.utcoffset() != b.utcoffset()
    assert state_for(bits, a) == state_for(bits, b) == 1
    assert state_for(bits, a.replace(minute=30)) == 0
    assert state_for(bits, datetime(2026, 3, 29, 2, 0, tzinfo=tz)) == 0


class Fake:
    def __init__(self, mask=1):
        self.mask = mask
    def get_state(self, entity):
        return {"state": str(self.mask)}
    def set_sensor(self, *args):
        pass


def test_schedule_requires_all_valid_entities():
    f = Fake()
    bits = read_schedule(f, "number.x_")
    assert len(bits) == 14
    assert bits["monday_am"] == 1
    f.mask = float("nan")
    assert read_schedule(f, "number.x_") is None


def test_capture_is_persistent_and_fail_closed(tmp_path):
    db = legacy.Store(tmp_path / "db").db
    tz = ZoneInfo("Europe/London")
    ensure_schema(db)
    when = datetime(2026, 10, 25, 1, 11, tzinfo=tz, fold=0)
    next_fold = when.replace(fold=1)
    f = Fake(0)
    capture(f, db, "number.x_", tz, now=when)
    capture(f, db, "number.x_", tz, now=next_fold)
    assert db.execute("SELECT COUNT(*) FROM ch_schedule_observations").fetchone()[0] == 2
    f.mask = 1 << 2
    capture(f, db, "number.x_", tz, now=when)
    # Same actual interval observed with conflicting settings is unknown.
    assert db.execute("SELECT state FROM ch_schedule_observations WHERE start_utc=?", (when.astimezone(timezone.utc).replace(minute=0,second=0,microsecond=0).isoformat(),)).fetchone()[0] is None
    ensure_prefix(db, "number.y_")
    assert db.execute("SELECT COUNT(*) FROM ch_schedule_observations").fetchone()[0] == 0


def test_grouped_weighted_learning_and_fallback(tmp_path):
    store = legacy.Store(tmp_path / "db")
    db = store.db
    ensure_schema(db)
    day = "2026-10-24"
    base = datetime(2026, 10, 24, tzinfo=timezone.utc)
    rows = []
    for i in range(8):
        rows.append({
            "start_ts": (base + timedelta(minutes=30*i)).isoformat(),
            "degree_days": 0.1,
            "ch_kwh": 0.2 if i < 4 else 0.05,
            "mean_temperature_c": 10.0,
            "schedule_state": int(i < 4),
        })
    store.replace_day(day, rows, 0.8, 1.0, 10.0, True)
    models = learned_models(db, "2026-10-01", 1.55)
    assert abs(models["normal"]["coefficient"] - 2.0) < 1e-8
    assert abs(models["setback"]["coefficient"] - 0.5) < 1e-8
    assert models["normal"]["learned"] and models["setback"]["learned"]
    db.execute("UPDATE slot_training SET schedule_state=NULL WHERE schedule_state=0")
    models = learned_models(db, "2026-10-01", 1.55)
    assert models["setback"]["coefficient"] == 1.55
    assert models["setback"]["learned"] is False


def test_ch_slot_selected_model_in_forecast(monkeypatch):
    tz = ZoneInfo("UTC")
    now = datetime.now(tz).replace(minute=0, second=0, microsecond=0)
    class Client:
        ch_schedule_bits = {f"{d}_{h}": 0 for d in ("monday","tuesday","wednesday","thursday","friday","saturday","sunday") for h in ("am","pm")}
        ch_schedule_models = {
            "normal": {"coefficient": 2.0},
            "setback": {"coefficient": 0.5},
        }
        def get_hourly_weather(self, entity):
            return [{"datetime": (now+timedelta(hours=i)).isoformat(), "temperature": 5.0} for i in range(72)]
    c = Client()
    cfg = legacy.Config("sensor.ch", "sensor.outside", "weather.x", forecast_hours=2)
    monkeypatch.setattr(legacy, "build_dhw_forecast", lambda *args: [0]*100)
    monkeypatch.setattr(legacy, "infer_current_heating_mode", lambda *args: "winter")
    one = legacy.build_forecast(c, None, cfg, 1.55, tz)
    assert one and all(abs(x["ch_kwh"] - x["degree_days"] * 0.5) < 0.0002 for x in one)
    c.ch_schedule_bits = None
    fallback = legacy.build_forecast(c, None, cfg, 1.55, tz)
    assert all(abs(x["ch_kwh"] - x["degree_days"] * 1.55) < 0.0002 for x in fallback)


def test_temperature_band_model_uses_supported_band_and_falls_back_when_sparse(tmp_path):
    store = legacy.Store(tmp_path / "db")
    db = store.db
    ensure_schema(db)
    for day_number in range(3):
        day = f"2026-10-{day_number + 1:02d}"
        base = datetime(2026, 10, day_number + 1, tzinfo=timezone.utc)
        slots = [
            {
                "start_ts": (base + timedelta(minutes=30 * index)).isoformat(),
                "degree_days": 0.1,
                "ch_kwh": 0.2,
                "mean_temperature_c": 3.0,
                "schedule_state": 1,
            }
            for index in range(8)
        ]
        store.replace_day(day, slots, 0.8, 1.6, 3.0, True)

    models = learned_temperature_band_models(db, "2026-10-01", 1.5, 11.0)
    assert models["normal:2_4c"]["learned"] is True
    assert models["normal:2_4c"]["coefficient"] == 2.0
    # No evidence for setback in this band: use the supported pooled band.
    assert models["setback:2_4c"]["source"] == "pooled_band"
    assert models["setback:2_4c"]["coefficient"] == 2.0
    # No training evidence at 8-10C: retain the existing schedule fallback.
    assert models["normal:8_10c"]["source"] == "normal_schedule_fallback"


def test_band_adjusted_forecast_preserves_baseline_and_dhw_priority():
    forecast = [
        {
            "temperature_c": 3.0,
            "degree_days": 0.1,
            "heating_enabled": True,
            "dhw_kwh": 0.0,
            "ch_kwh": 0.15,
            "energy_kwh": 0.15,
            "schedule_state": "normal",
        },
        {
            "temperature_c": 3.0,
            "degree_days": 0.1,
            "heating_enabled": False,
            "dhw_kwh": 0.5,
            "ch_kwh": 0.0,
            "energy_kwh": 0.5,
            "schedule_state": "normal",
        },
    ]
    models = {
        "normal:2_4c": {
            "coefficient": 2.0,
            "learned": True,
            "source": "normal_band",
        }
    }
    adjusted = apply_temperature_band_models(forecast, models, 11.0)
    assert adjusted[0]["ch_kwh"] == 0.2
    assert adjusted[0]["energy_kwh"] == 0.2
    assert adjusted[0]["band_model_source"] == "normal_band"
    assert adjusted[1]["ch_kwh"] == 0.0
    assert adjusted[1]["energy_kwh"] == 0.5
    assert forecast[0]["ch_kwh"] == 0.15
