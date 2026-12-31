from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from components.home_forecaster.app import main as home


THURSDAY = datetime(2026, 12, 31, 17, 30, tzinfo=timezone.utc)
WEEKDAY_CONFIG = home.Config({"settings": {"same_weekday_weight": 2.1}})
ALL_DAYS_CONFIG = home.Config({"settings": {"day_of_week_weighting": False}})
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
