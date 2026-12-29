from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from components.home_forecaster.app import main as home
from components.home_forecaster.app.immersion_forecast import ImmersionMeter, SCHEDULE_ENTITY, estimate
from config_migration import migrate_runtime_options

UTC = timezone.utc
START = datetime(2026, 12, 28, 4, tzinfo=UTC)
HALF = timedelta(minutes=30)
METER = "sensor.dhw_immersion_meter"
LOAD = "sensor.house_load"


def rows(*samples):
    return [{"last_changed": at.isoformat(), "state": str(value)} for at, value in samples]


class Client:
    def __init__(self):
        self.states = {METER: {"state": "101500", "attributes": {
            "unit_of_measurement": "Wh", "state_class": "total_increasing",
        }}}
        self.history_rows = {}
        self.statistics = {}

    def state_optional(self, entity):
        return self.states.get(entity)

    def history(self, entities, start, end, timeout):
        return {e: self.history_rows.get(e, []) for e in entities}

    def immersion_statistics(self, entity, start, end):
        assert entity == METER
        return self.statistics


def test_meter_does_not_invent_energy_or_zeros_across_bad_readings():
    meter = ImmersionMeter.from_entity(Client(), METER)
    end = START + HALF
    good = rows((START, 1000), (end, 1500))
    assert meter.series({METER: good})(START, end) == 0.5
    assert meter.series({METER: good[:1]})(START, end) == 0
    for bad in ("unavailable", 0):
        broken = [*good, *rows((START + timedelta(minutes=5), bad))]
        assert meter.series({METER: broken})(START, end) is None
    assert meter.series({})(START, end) is None


def test_immersion_is_measured_but_excluded_from_household_baseline(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(home.__file__).parent))
    runtime, *_ = migrate_runtime_options({
        "dhw": {"immersion_energy_total": METER},
        "inverter": {"house_load_energy_total_kwh": LOAD},
        "energy_strategy": {
            "operation_mode": "minimise_export",
            "immersion_dhw_top_up_enabled": True,
            "immersion_heater_switch_entity": "switch.immersion",
        },
    })
    assert runtime["controller"]["publish_dhw_top_up_schedule"]
    assert runtime["home_forecaster"]["immersion"]["free_heating"]
    assert runtime["home_forecaster"]["immersion"]["scheduled_top_up"]
    cfg = home.Config(runtime["home_forecaster"])
    store = home.Store(tmp_path / "model.sqlite")
    client = Client()
    midnight = START.replace(hour=0)
    end = START + HALF
    client.history_rows = {
        LOAD: rows((midnight, 600), (START, 601), (end, 603)),
        METER: rows((midnight, 100000), (end, 101500)),
    }
    home.model_day(client, store, cfg, START.date(), ZoneInfo("Europe/London"))
    assert store.baseline_samples("04:00")[0]["baseline_kwh"] == pytest.approx(0.5)
    assert store.fallback(START.date(), f"immersion:{METER}", "04:00") == 1.5

    actual, _ = home.actual_today(client, cfg, end, [], [], [], None, "", "",
                                  meter=ImmersionMeter.from_entity(client, METER))
    assert actual["load_kwh"] == 3
    assert actual["immersion_kwh"] == 1.5
    assert actual["baseline_kwh"] == 1.5


def test_missing_immersion_states_fall_back_to_recorder_then_gross_load(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(home.__file__).parent))
    runtime, *_ = migrate_runtime_options({
        "dhw": {"immersion_energy_total": METER},
        "inverter": {"house_load_energy_total_kwh": LOAD},
    })
    cfg = home.Config(runtime["home_forecaster"])
    store = home.Store(tmp_path / "model.sqlite")
    client = Client()
    day = START.date()
    tz = ZoneInfo("Europe/London")
    client.history_rows[LOAD] = rows((START, 100), (START + HALF, 102), (START + 2 * HALF, 105))
    client.statistics = {START + timedelta(minutes=5 * i): 0.25 for i in range(6)}

    home.model_day(client, store, cfg, day, tz)
    assert home.baseline_for(store, cfg, START, 0.1) == pytest.approx(0.5)
    assert store.fallback(day, f"immersion:{METER}", "04:00") == 1.5
    assert not store.baseline_samples("04:30")
    assert home.baseline_for(store, cfg, START + HALF, 0.1, gross=True) == pytest.approx(3.0)
    assert store.fallback(day, f"immersion:{METER}", "04:30") is None

    client.statistics.clear()
    home.model_day(client, store, cfg, day, tz)
    assert store.count_days("baseline_slots") == 0
    assert home.baseline_for(store, cfg, START, 0.1, gross=True) == pytest.approx(2.0)


def test_forecast_learns_zero_runs_and_honours_the_exact_tariff_cutoff(tmp_path):
    store = home.Store(tmp_path / "model.sqlite")
    client = Client()
    meter = ImmersionMeter.from_entity(client, METER)
    now = START - HALF
    end = START + HALF
    client.states[SCHEDULE_ENTITY] = {"state": "ready", "attributes": {
        "generated_at": now.isoformat(),
        "checks": [START.isoformat(), end.isoformat()],
        "cutoff_margin_seconds": 300,
        "check_window_seconds": 1800,
    }}
    intervals = [(now, START), (START, end), (end, end + HALF)]
    cheap = [{"start": now.isoformat(), "end": end.isoformat()}]
    assert estimate(client, store, meter, True, now, intervals, cheap, 28) == ([0.0, None, 0.0], "learning")

    for days, energy in enumerate((0.0, 1.0, 2.0), 1):
        check = START - timedelta(days=days)
        stop = check + timedelta(minutes=25)
        store.immersion_history(METER, now - timedelta(days=28), [(check.isoformat(), stop.isoformat())])
        store.save_fallback(check.date(), f"immersion:{METER}", check, "04:00", energy)
    store.commit()
    values, status = estimate(client, store, meter, True, now, intervals, cheap, 28)
    assert status == "ready"
    assert values == pytest.approx([0, 1, 0])

    # A shorter cheap period uses only its available fraction of the learned load.
    short = [{"start": now.isoformat(), "end": (START + timedelta(minutes=15)).isoformat()}]
    values, _ = estimate(client, store, meter, True, now, intervals, short, 28)
    assert values == pytest.approx([0, 0.4, 0])
    assert estimate(client, store, meter, True, now + timedelta(minutes=4), intervals, cheap, 28) == (
        [None, None, None], "schedule_or_meter_unavailable",
    )


def test_free_forecast_uses_a_separate_meter_profile_without_counting_top_up_twice(tmp_path):
    store = home.Store(tmp_path / "model.sqlite")
    client = Client()
    meter = ImmersionMeter.from_entity(client, METER)
    now = START - HALF
    free_end = START + 2 * HALF
    cheap_end = free_end + HALF
    free = [{"start": START.isoformat(), "end": free_end.isoformat()}]
    cheap = [{"start": START.isoformat(), "end": cheap_end.isoformat()}]
    client.states[SCHEDULE_ENTITY] = {"state": "ready", "attributes": {
        "generated_at": now.isoformat(),
        "checks": [START.isoformat(), free_end.isoformat()],
        "cutoff_margin_seconds": 300,
        "check_window_seconds": 1800,
    }}
    for days in (1, 2, 3):
        check = START - timedelta(days=days)
        stop = check + 2 * HALF
        store.immersion_history(METER, now - timedelta(days=28), [(check.isoformat(), stop.isoformat())], free=True)
        paid_end = stop + timedelta(minutes=25)
        store.immersion_history(METER, now - timedelta(days=28), [(stop.isoformat(), paid_end.isoformat())])
        for slot, load in ((check, 1.0), (check + HALF, 0.5), (stop, 0.75)):
            store.save_fallback(slot.date(), f"immersion:{METER}", slot, slot.strftime("%H:%M"), load)
    store.commit()

    intervals = [(START, START + HALF), (START + HALF, free_end), (free_end, cheap_end)]
    values, status = estimate(client, store, meter, True, now, intervals, cheap, 28, free_rows=free, free_enabled=True)
    assert values == pytest.approx([1.0, 0.5, 0.75])
    assert status == "ready"

    # The free-period rule also works on its own, without the schedule sensor.
    del client.states[SCHEDULE_ENTITY]
    values, status = estimate(client, store, meter, False, now, intervals, cheap, 28, free_rows=free, free_enabled=True)
    assert values == pytest.approx([1.0, 0.5, 0])
    assert status == "ready"
