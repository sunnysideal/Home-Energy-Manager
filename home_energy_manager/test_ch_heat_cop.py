import sqlite3
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

import ch_heat_cop as ch
import main as legacy
from common.forecast_slots import production_slot_start
from main import Config
from ch_forecast_validation import (
    BASELINE_TABLE, DEGREE_DAY_TABLE, ROLLING_DEGREE_DAY_TABLE,
    complete_pending_actuals, matched_model_summary, record_published_forecast,
)


def test_observation_history_rejects_gaps_and_future_values():
    start = datetime(2026, 12, 23, tzinfo=ch.UTC)
    end = start + timedelta(hours=1)
    rows = [
        {"last_changed": start.isoformat(), "state": "2000"},
        {"last_changed": (start + timedelta(minutes=20)).isoformat(), "state": "5500"},
        {"last_changed": (end + timedelta(seconds=1)).isoformat(), "state": "50"},
    ]
    assert ch.History(rows, 0.001, end).average(start, end) == pytest.approx((2 + 2 * 5.5) / 3)
    bad_rows = rows + [{"last_changed": (start + timedelta(minutes=40)).isoformat(), "state": "unavailable"}]
    assert ch.History(bad_rows, 0.001, end).average(start, end) is None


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


def test_recorder_statistics_retry_gaps_and_cache_complete_days(caplog):
    tz = ZoneInfo("Europe/London")
    today = date(2026, 12, 23)
    issued = datetime(2026, 12, 23, 12, tzinfo=tz)
    entities = {quantity: quantity for quantity in (*ch.METERS, *ch.FEATURES)}
    calls = []
    missing = datetime(2026, 12, 12, 5, tzinfo=tz)

    class Client:
        def get_hourly_statistics(self, ids, start, end):
            calls.append((start, end))
            if len(calls) == 2:
                raise RuntimeError("Home Assistant API request timed out")
            values = {"heat": 2.5, "electricity": 0.625, "temperature": 7, "wind": 20, "pv": 300}
            return {name: [
                {"start": at.timestamp() * 1000, "end": (at + ch.HOUR).timestamp() * 1000,
                 "change" if name in ch.METERS else "mean": values[name]}
                for at in ch.period_starts(start, end, ch.HOUR)
                if not (len(calls) == 1 and name == "temperature" and at == missing)
            ] for name in ids}

    model = ch.HeatCopForecaster()
    client = Client()
    training, rolling, diagnostics, reason = model.refresh_training(client, entities, today, tz, issued)
    assert len(training) == 13
    assert rolling == pytest.approx(15 / 8.5)
    assert reason is None
    assert diagnostics["ch_training_rejected_days"] == {
        "2026-12-12": {"reason": "incomplete_hourly_statistics", "missing_hours": {"temperature": 1}}
    }
    training, rolling, diagnostics, reason = model.refresh_training(client, entities, today, tz, issued + timedelta(minutes=15))
    assert len(training) == 13
    assert rolling == pytest.approx(15 / 8.5)
    assert reason == "training_statistics_unavailable"
    assert "Home Assistant API request timed out" in caplog.text
    training, rolling, diagnostics, reason = model.refresh_training(client, entities, today, tz, issued + timedelta(minutes=30))
    assert len(training) == 14
    assert reason is None
    assert diagnostics["ch_training_rejected_days"] == {}
    assert calls[-1] == (ch.midnight(missing.date(), tz) - ch.HOUR, ch.midnight(date(2026, 12, 13), tz))
    model.refresh_training(client, entities, today, tz, issued + timedelta(minutes=45))
    assert len(calls) == 3


def test_interpolates_only_short_forecast_gaps():
    at = datetime(2026, 12, 23, tzinfo=ch.UTC)
    half = timedelta(minutes=30)
    assert ch.points_at({at: 8, at + 2 * ch.HOUR: 4}, at + ch.HOUR) == 6
    assert ch.points_at({at: 8, at + 3 * ch.HOUR: 4}, at + ch.HOUR) is None
    assert ch.mean_solcast({at: 0, at + 2 * half: 20}, at + half, at + 2 * half) == 10
    assert ch.mean_solcast({at: 0}, at + half, at + 2 * half) is None


def test_history_skips_missing_entity_without_discarding_available_units():
    class Client:
        def get_state(self, entity):
            if entity == "heat":
                raise RuntimeError("sensor not available")
            return {"attributes": {"unit_of_measurement": "°C"}}

        def get_history_multi(self, ids, start, end):
            assert ids == ["temp"]
            return {"temp": [{"last_changed": start.isoformat(), "state": "8"}]}

    start = datetime(2026, 12, 23, tzinfo=ch.UTC)
    end = start + timedelta(minutes=30)
    history = ch.read_history(Client(), {"heat": "heat", "temperature": "temp"}, start, end)
    assert list(history) == ["temperature"]
    assert history["temperature"].average(start, end) == 8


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
    client.get_hourly_statistics = lambda *args: {}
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
    assert attrs["ch_daily_models"]["2026-10-26"]["fallback_reason"] == "incomplete_pv_forecast"
    assert sum(r["ch_kwh"] for r in selected[:50]) == pytest.approx(6)
    assert selected[8] == baseline[8]
    assert selected[50:] == baseline[50:]
    assert [r["start"] for r in selected] == [r["start"] for r in baseline]


def test_partial_day_replay_keeps_primary_and_published_remaining_slots(monkeypatch, caplog):
    tz = ZoneInfo("Europe/London")
    start = datetime(2027, 1, 1, tzinfo=tz)
    end = start + timedelta(days=2)
    step = timedelta(minutes=30)
    starts = list(ch.period_starts(start, end, step))
    pv = dict.fromkeys(starts, 0)
    pv[start] = 120
    sensors = {}
    client = type("Client", (), {})()
    client.get_state = lambda _: {"attributes": {"temperature_unit": "°C", "wind_speed_unit": "km/h"}}
    client.set_sensor = lambda name, state, attrs: sensors.update({name: (state, attrs)})
    cfg = Config("sensor.electricity", "sensor.temperature", "weather.test")
    model = ch.HeatCopForecaster()
    monkeypatch.setattr(ch.HeatCopForecaster, "refresh_training", lambda *args: ([], None, {}, None))
    monkeypatch.setattr(ch, "fit", lambda days: (((0, 100, 2, -4), (3, 0.05)), None))
    monkeypatch.setattr(ch, "solcast_slots", lambda *args: pv)
    monkeypatch.setattr(ch, "read_history", lambda *args: {})
    caplog.set_level("INFO", logger="ashp_forecast")

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return issued.astimezone(tz)

    monkeypatch.setattr(legacy, "datetime", Clock)

    def replay(forecaster=model):
        active = production_slot_start(issued)
        baseline = [
            {"start": at.isoformat(), "heating_mode": "winter", "dhw_active": at == start,
             "ch_kwh": 0 if at == start else 0.1, "dhw_kwh": 0.2 if at == start else 0,
             "energy_kwh": 0.2 if at == start else 0.1}
            for at in starts if at >= active
        ]
        selected, attrs, _ = forecaster.apply(client, cfg, baseline, tz, issued)
        legacy.publish(client, cfg, 1.6, 14, 1, selected, tz, ch_diagnostics=attrs)
        today_state, today_attrs = sensors["sensor.ashp_forecast_remaining_today"]
        return today_state, today_attrs, attrs["ch_daily_models"]["2027-01-02"], selected

    def weather(begin, *, gap=False):
        return [
            {"datetime": at.isoformat(), "temperature": 5, "wind_speed": 10}
            for at in ch.period_starts(begin, end, ch.HOUR)
            if not (gap and 11 <= at.hour <= 13 and at.date() == start.date())
        ]

    client.provider_weather = weather(start)
    issued = start + timedelta(minutes=25)
    before, attrs, tomorrow_before, slots_before = replay()
    assert attrs["model"] == ch.MODEL
    assert "fallback_reason" not in attrs["ch_daily_models"]["2027-01-01"]

    issued = start + timedelta(minutes=36)
    pv.pop(start)
    after, attrs, tomorrow_after, slots_after = replay()
    assert attrs["model"] == ch.MODEL
    assert attrs["ch_fallback_reason"] is None
    assert tomorrow_before == tomorrow_after
    assert slots_before[1:] == slots_after
    assert before - after == pytest.approx(slots_before[0]["energy_kwh"], abs=0.001)

    issued = start + timedelta(hours=12, minutes=6)
    client.provider_weather = weather(issued.replace(minute=0))
    for at in starts:
        if at < production_slot_start(issued):
            pv.pop(at, None)
    _, attrs, tomorrow_midday, _ = replay(ch.HeatCopForecaster())
    assert attrs["model"] == ch.MODEL
    assert tomorrow_midday == tomorrow_before
    assert "observations_missing_slots=25/25" in caplog.text

    missing = issued.replace(minute=30)
    del pv[missing]
    _, attrs, _, _ = replay()
    assert attrs["ch_fallback_reason"] == "incomplete_pv_forecast"
    assert "pv_missing_slots=1/24" in caplog.text

    pv[missing] = 0
    client.provider_weather = weather(start, gap=True)
    _, attrs, tomorrow_after_gap, _ = replay()
    assert attrs["ch_fallback_reason"] == "incomplete_weather_forecast"
    assert "weather_missing_slots=4/24 pv_missing_slots=0/24" in caplog.text
    assert tomorrow_after_gap == tomorrow_before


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


def test_daily_validation_does_not_stitch_different_issues():
    db = sqlite3.connect(":memory:")
    start = datetime(2026, 12, 23, tzinfo=ch.UTC)
    step = timedelta(minutes=30)
    end = start + timedelta(days=1)
    slots = [{"start": at.isoformat(), "ch_kwh": 0.25} for at in ch.period_starts(start, end, step)]
    tables = (BASELINE_TABLE, DEGREE_DAY_TABLE, ROLLING_DEGREE_DAY_TABLE)

    def record(issued, forecast):
        for table in tables:
            record_published_forecast(
                db, issued_at=issued, forecast=forecast, interval_minutes=30,
                coefficient_kwh_per_dd=None, winter_mode_below_c=13, summer_mode_above_c=14,
                forecast_status="healthy", table=table,
            )

    def backfill():
        def history(entity, begin, finish):
            return [{"state": 1 + i * 0.2 if entity == "electricity" else 8,
                     "last_changed": (start + i * step).isoformat()} for i in range(49)]

        complete_pending_actuals(db, get_history=history, ch_energy_entity="electricity",
                                 outdoor_temperature_entity="temp", now=end, tables=tables)
        return matched_model_summary(db, now=end)["daily"]["day_start_0_6h"]

    record(start - 3 * ch.HOUR, slots[:24])
    record(start - 2 * ch.HOUR, slots[24:])
    assert backfill()["complete_days"] == 0

    record(start - 4 * ch.HOUR, slots)
    score = backfill()
    assert score["complete_days"] == 1
    assert score["models"]["active"]["daily_mae_kwh"] == 2.4
