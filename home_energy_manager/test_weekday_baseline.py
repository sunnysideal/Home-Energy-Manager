from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from components.home_forecaster.app import main as home


THURSDAY = datetime(2026, 12, 31, 17, 30, tzinfo=timezone.utc)
WEEKDAY_CONFIG = home.Config({"settings": {"same_weekday_weight": 2.1}})
ALL_DAYS_CONFIG = home.Config({"settings": {"day_of_week_weighting": False}})
EXCLUDE_FREE_CONFIG = home.Config({"settings": {"exclude_free_load_samples": True}})
FLOOR = 0.1


def save_history(store, thursday_loads, *, gross):
    for age in range(1, 29):
        at = THURSDAY - timedelta(days=age)
        load = thursday_loads[age // 7 - 1] if age % 7 == 0 else 0.6
        for slot, value in ((at, load), (at.replace(minute=0), 0.6)):
            if gross:
                store.save_fallback(slot.date(), "baseline_with_immersion", slot, home.slot_key(slot), value)
            else:
                store.save_baseline(slot.date(), slot, home.slot_key(slot), value)
    store.commit()


@pytest.mark.parametrize("gross", [False, True])
def test_christmas_eve_spike_does_not_define_thursday(tmp_path, gross):
    store = home.Store(tmp_path / "model.sqlite")
    save_history(store, (2.4, 0.6, 0.6, 0.6), gross=gross)
    load_samples = store.gross_baseline_samples if gross else store.baseline_samples
    for target, expected_previous in ((THURSDAY, 0.788286), (THURSDAY.replace(minute=0), 0.6)):
        previous_samples = []
        for row in load_samples(home.slot_key(target)):
            sample_day = datetime.fromisoformat(row["day"]).date()
            weight = home.recency_weight(sample_day, target.date())
            if sample_day.weekday() == target.weekday():
                weight *= 2.1
            previous_samples.append((row["baseline_kwh"], weight))
        assert home.weighted_winsorized_mean(previous_samples) == pytest.approx(expected_previous)
        assert home.baseline_for(store, WEEKDAY_CONFIG, target, FLOOR, gross=gross) == pytest.approx(0.6)


def test_repeated_thursday_load_gets_most_of_the_blend(tmp_path):
    store = home.Store(tmp_path / "model.sqlite")
    save_history(store, (0.6, 1.2, 1.2, 1.2), gross=False)
    weekday = home.baseline_for(store, WEEKDAY_CONFIG, THURSDAY, FLOOR)
    all_days = home.baseline_for(store, ALL_DAYS_CONFIG, THURSDAY, FLOOR)
    neutral = home.Config({"settings": {"same_weekday_weight": 1.0}})
    assert home.baseline_for(store, neutral, THURSDAY, FLOOR) == all_days
    assert weekday == pytest.approx((2 * all_days + 4.4 * 1.2) / 6.4)
    assert weekday > home.baseline_for(store, WEEKDAY_CONFIG, THURSDAY + timedelta(days=1), FLOOR)


def test_repeated_clock_slot_does_not_supply_a_third_matching_date(tmp_path):
    store = home.Store(tmp_path / "model.sqlite")
    tz = ZoneInfo("Europe/London")
    repeated = datetime(2026, 10, 25, 1, 30, tzinfo=tz)
    target = repeated + timedelta(days=21)
    for at, value in (
        (repeated, 2.0),
        (repeated.replace(fold=1), 3.0),
        (target - timedelta(days=7), 2.0),
        (target - timedelta(days=1), 0.6),
    ):
        store.save_baseline(at.date(), at, home.slot_key(at), value)
    store.commit()
    assert len(store.baseline_samples(home.slot_key(target))) == 4
    assert home.baseline_for(store, WEEKDAY_CONFIG, target, FLOOR) == home.baseline_for(
        store, ALL_DAYS_CONFIG, target, FLOOR
    )


def test_negative_and_empty_slots_use_existing_floor(tmp_path):
    store = home.Store(tmp_path / "model.sqlite")
    assert home.baseline_for(store, WEEKDAY_CONFIG, THURSDAY, FLOOR) == FLOOR
    for age in (7, 14, 21):
        at = THURSDAY - timedelta(days=age)
        store.save_baseline(at.date(), at, home.slot_key(at), -0.2)
    store.commit()
    assert home.baseline_for(store, WEEKDAY_CONFIG, THURSDAY, FLOOR) == FLOOR


@pytest.mark.parametrize("gross", [False, True])
def test_baseline_excludes_only_the_verified_free_slot_after_restart(tmp_path, gross):
    path = tmp_path / "model.sqlite"
    store = home.Store(path)
    tz = ZoneInfo("Europe/London")
    repeated = datetime(2026, 10, 25, 1, 30, tzinfo=tz)
    target = repeated + timedelta(days=1)
    for at, load in ((repeated, 4.0), (repeated.replace(fold=1), 1.0)):
        if gross:
            store.save_fallback(at.date(), "baseline_with_immersion", at, home.slot_key(at), load)
        else:
            store.save_baseline(at.date(), at, home.slot_key(at), load)
    # The event starts partway through the first 01:30, and is seen before it
    # ends. The second occurrence was never observed to be free.
    free_start = repeated + timedelta(minutes=15)
    now = repeated + timedelta(minutes=20)
    windows = home.confirmed_zero_import_windows(
        [{"start": free_start, "end": repeated.replace(minute=45, fold=1), "rate_p": 0.0}],
        [], repeated, now,
    )
    store.observe_free_load_windows(windows, repeated, now)
    store.db.close()

    reopened = home.Store(path)
    assert home.baseline_for(reopened, EXCLUDE_FREE_CONFIG, target, FLOOR, gross=gross) == 1.0
    assert home.baseline_for(reopened, WEEKDAY_CONFIG, target, FLOOR, gross=gross) == 2.5


@pytest.mark.parametrize("rate,expected", [(0.0, 1.0), (25.0, home.RECENT_MULTIPLIER_MAX)])
def test_recent_load_correction_only_ignores_free_usage(tmp_path, rate, expected):
    now = THURSDAY
    start = now - timedelta(hours=2)
    boundaries = home.real_half_hours(start, now)
    store = home.Store(tmp_path / "model.sqlite")
    for at in boundaries[:-1]:
        yesterday = at - timedelta(days=1)
        store.save_baseline(yesterday.date(), yesterday, home.slot_key(yesterday), 0.5)
    windows = home.confirmed_zero_import_windows(
        [{"start": start, "end": boundaries[1], "rate_p": rate}], [], start, now,
    )
    store.observe_free_load_windows(windows, start, now)
    cfg = home.Config({
        "load": {"energy_total_kwh": "sensor.load"},
        "ashp": {"ch_energy_total_kwh": "sensor.ch", "dhw_energy_total_kwh": "sensor.dhw"},
        "settings": {"exclude_free_load_samples": True},
    })

    class Client:
        def history(self, entities, start, end, *, timeout):
            return {"sensor.load": [
                {"last_changed": at.isoformat(), "state": value}
                for at, value in zip(boundaries, (10.0, 14.0, 14.5, 15.0, 15.5))
            ]}

    assert home.recent_baseline_multiplier(Client(), store, cfg, now) == expected
