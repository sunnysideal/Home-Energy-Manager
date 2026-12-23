import sqlite3
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

import ch_heat_cop as ch
from main import Config
from ch_forecast_validation import (
    BASELINE_TABLE, DEGREE_DAY_TABLE, ROLLING_DEGREE_DAY_TABLE,
    complete_pending_actuals, matched_model_summary, record_published_forecast,
)


def test_history_rejects_resets_gaps_and_future_values():
    start = datetime(2026, 12, 23, tzinfo=ch.UTC)
    end = start + timedelta(hours=1)
    rows = [
        {"last_changed": start.isoformat(), "state": "2000"},
        {"last_changed": (start + timedelta(minutes=20)).isoformat(), "state": "5500"},
        {"last_changed": (end + timedelta(seconds=1)).isoformat(), "state": "50"},
    ]
    assert ch.History(rows, ch.unit_scale("Wh", "heat"), end).delta(start, end) == pytest.approx(3.5)
    for state in ("50", "unavailable"):
        bad_rows = rows + [{"last_changed": (start + timedelta(minutes=40)).isoformat(), "state": state}]
        assert ch.History(bad_rows, 0.001, end).delta(start, end) is None


def test_fit_recovers_heat_and_cop_and_rejects_insufficient_and_singular_history():
    days = []
    for i in range(14):
        temp = 2 + i * 0.4
        wind = 9 + (i % 3) * 2
        pv = (i % 4) * 10
        dd = 15.5 - temp
        heat = 5 + 4 * dd + 0.1 * wind - 0.04 * pv
        days.append(ch.Day(date(2026, 12, i + 1), dd, temp, wind, pv, heat, heat / (3 + 0.2 * temp)))
    model, reason = ch.fit(days)
    assert reason is None
    assert model[0] == pytest.approx((5, 40, 2, -4))
    assert model[1] == pytest.approx((3, 0.2))
    assert ch.fit(days[:8]) == (None, "insufficient_training_days")
    constant_wind = [ch.Day(d.date, d.degree_days, d.temperature, 12, d.pv, d.heat, d.electricity) for d in days]
    assert ch.fit(constant_wind) == (None, "unusable_fit")


def test_daily_allocation_and_day_specific_fallback_keep_public_slot_fields(monkeypatch):
    tz = ZoneInfo("Europe/London")
    issued = datetime(2026, 10, 25, tzinfo=tz)  # 50 half-hours on the day clocks go back.
    start = issued.astimezone(ch.UTC)
    end = ch.midnight(date(2026, 10, 27), tz)
    client = type("Client", (), {})()
    client.provider_weather = [
        {"datetime": at.isoformat(), "temperature": 8, "wind_speed": 10}
        for at in ch.period_starts(start, end + timedelta(hours=1), timedelta(hours=1))
    ]
    client.get_state = lambda _: {"attributes": {"temperature_unit": "°C", "wind_speed_unit": "km/h"}}
    client.ch_schedule_bits = None
    monkeypatch.setattr(ch, "fit", lambda days: (((18, 0, 0, 0), (3, 0)), None))
    monkeypatch.setattr(ch, "read_history", lambda *args: {})
    first_end = ch.midnight(date(2026, 10, 26), tz)
    starts = list(ch.period_starts(start, end, timedelta(minutes=30)))
    monkeypatch.setattr(ch, "solcast_slots", lambda *args: {at: 0 for at in starts if at < first_end})
    baseline = [
        {"start": at.astimezone(tz).isoformat(), "heating_mode": "winter", "dhw_active": i == 8,
         "ch_kwh": 0 if i == 8 else 0.1, "dhw_kwh": 0.2 if i == 8 else 0,
         "energy_kwh": 0.2 if i == 8 else 0.1}
        for i, at in enumerate(starts)
    ]
    cfg = Config("sensor.electricity", "sensor.temperature", "weather.test")
    selected, attrs, _ = ch.HeatCopForecaster().apply(client, cfg, baseline, tz, issued)
    assert attrs["model"] == "mixed"
    assert attrs["ch_daily_models"]["2026-10-25"]["daily_ch_kwh"] == 6
    assert attrs["ch_daily_models"]["2026-10-26"]["fallback_reason"] == "incomplete_weather_pv_or_observations"
    assert sum(r["ch_kwh"] for r in selected[:50]) == pytest.approx(6)
    assert selected[8] == baseline[8]
    assert selected[50:] == baseline[50:]
    assert [r["start"] for r in selected] == [r["start"] for r in baseline]


def test_issued_comparison_matches_only_common_issues_and_separates_active_slot():
    db = sqlite3.connect(":memory:")
    at = datetime(2026, 12, 23, tzinfo=ch.UTC)
    end = at + timedelta(minutes=30)
    tables = (BASELINE_TABLE, DEGREE_DAY_TABLE, ROLLING_DEGREE_DAY_TABLE)
    for table, predicted in zip(tables, (0.3, 0.6, 0.1)):
        for issued_at in (at - timedelta(hours=3), at + timedelta(minutes=10)):
            record_published_forecast(
                db, issued_at=issued_at, forecast=[{"start": at.isoformat(), "ch_kwh": predicted}],
                interval_minutes=30, coefficient_kwh_per_dd=None, winter_mode_below_c=13,
                summer_mode_above_c=14, forecast_status="healthy", table=table, active_slot=True,
            )
    record_published_forecast(
        db, issued_at=at - timedelta(hours=3, seconds=1),
        forecast=[{"start": at.isoformat(), "ch_kwh": 8}],
        interval_minutes=30, coefficient_kwh_per_dd=None, winter_mode_below_c=13,
        summer_mode_above_c=14, forecast_status="healthy",
    )

    def history(entity, start, finish):
        if entity == "electricity":
            return [{"state": "1", "last_changed": at.isoformat()}, {"state": "1.2", "last_changed": end.isoformat()}]
        return [{"state": "8", "last_changed": at.isoformat()}]

    complete_pending_actuals(db, get_history=history, ch_energy_entity="electricity",
                             outdoor_temperature_entity="temp", now=end, tables=tables)
    summary = matched_model_summary(db, now=end)
    assert summary["matched_slots"] == 1
    for name in ("active_slot", "0_6h"):
        horizon = summary["horizons"][name]
        assert horizon["raw_observations"] == 1
        assert horizon["models"]["active"]["half_hour_mae_kwh"] == 0.1
        assert horizon["models"]["production_degree_day"]["total_bias_kwh"] == 0.4
        assert horizon["models"]["rolling_seven_day"]["total_bias_kwh"] == -0.1
