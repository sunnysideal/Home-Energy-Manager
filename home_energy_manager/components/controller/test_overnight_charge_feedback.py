from overnight_charge_feedback import (
    EARLY_FULL_THRESHOLD_MINUTES,
    MAX_MINUTES,
    STEP_MINUTES,
    adjust_allowance,
    regular_full_target_plan,
)
from controller_overnight_feedback import OvernightChargeFeedback
from datetime import datetime, timedelta, timezone


class MemoryDB:
    ok = True

    def __init__(self, values=None):
        self.values = dict(values or {})

    def get(self, key, default=None):
        return self.values.get(key, default)

    def set(self, key, value):
        self.values[key] = value


class FeedbackController(OvernightChargeFeedback):
    LOG = type("Log", (), {"info": lambda *_args: None})()

    def __init__(self, values, prior):
        self.db = MemoryDB(values)
        self.c = {"sample_interval_seconds": 30}
        self.last_sample = prior


def test_feedback_steps_up_and_down_by_one_minute():
    assert STEP_MINUTES == 1
    assert adjust_allowance(7, missed_full=True, reached_early=False) == 8
    assert adjust_allowance(7, missed_full=False, reached_early=True) == 6
    assert adjust_allowance(7, missed_full=False, reached_early=False) == 7


def test_feedback_allowance_is_bounded():
    assert adjust_allowance(MAX_MINUTES, missed_full=True, reached_early=False) == MAX_MINUTES
    assert adjust_allowance(0, missed_full=False, reached_early=True) == 0
    assert adjust_allowance(100, missed_full=False, reached_early=False) == MAX_MINUTES
    assert EARLY_FULL_THRESHOLD_MINUTES == 15


def test_feedback_only_applies_to_ordinary_full_target_overnight_plans():
    plan = {"operation": {"mode": "maximise_export"}, "charge": {"target_soc": 100}}
    assert regular_full_target_plan(plan, "normal")
    assert regular_full_target_plan(plan, "disabled")
    assert not regular_full_target_plan(plan, "awaiting_deep_low")
    assert not regular_full_target_plan(
        {"operation": {"mode": "minimise_export"}, "charge": {"target_soc": 90}}, "normal"
    )
    assert not regular_full_target_plan(
        {**plan, "intelligent_go": {"confirmed": True}}, "normal"
    )
    assert not regular_full_target_plan(
        {"operation": {"mode": "forecast_only"}, "charge": {"target_soc": 100}}, "normal"
    )


def test_fresh_cutoff_miss_steps_allowance_up_once():
    end = datetime(2026, 12, 22, 5, 30, tzinfo=timezone.utc)
    controller = FeedbackController(
        {"overnight_charge_duration_allowance_minutes": 4,
         "overnight_charge_feedback_pending": {
             "start": (end - timedelta(hours=6)).isoformat(),
             "end": end.isoformat(), "eligible": True,
         }},
        (end - timedelta(seconds=20), 99, None),
    )
    now = end + timedelta(seconds=20)
    controller.update_overnight_charge_feedback(now, 99, now.isoformat())
    assert controller.db.get("overnight_charge_duration_allowance_minutes") == 5
    controller.update_overnight_charge_feedback(now, 99, now.isoformat())
    assert controller.db.get("overnight_charge_duration_allowance_minutes") == 5


def test_early_full_steps_allowance_down_and_unchanged_cutoff_soc_counts():
    end = datetime(2026, 12, 22, 5, 30, tzinfo=timezone.utc)
    early = FeedbackController(
        {"overnight_charge_duration_allowance_minutes": 4,
         "overnight_charge_feedback_pending": {
             "start": (end - timedelta(hours=6)).isoformat(),
             "end": end.isoformat(), "eligible": True,
             "reached_100_at": (end - timedelta(minutes=20)).isoformat(),
         }},
        (end - timedelta(seconds=20), 99, None),
    )
    now = end + timedelta(seconds=20)
    early.update_overnight_charge_feedback(now, 99, now.isoformat())
    assert early.db.get("overnight_charge_duration_allowance_minutes") == 3

    unchanged = FeedbackController(
        {"overnight_charge_duration_allowance_minutes": 4,
         "overnight_charge_feedback_pending": {
             "start": (end - timedelta(hours=6)).isoformat(),
             "end": end.isoformat(), "eligible": True,
         }},
        None,
    )
    unchanged.update_overnight_charge_feedback(now, 99, (now - timedelta(minutes=5)).isoformat())
    assert unchanged.db.get("overnight_charge_duration_allowance_minutes") == 5


def test_cutoff_soc_older_than_six_hours_is_rejected():
    end = datetime(2026, 12, 22, 5, 30, tzinfo=timezone.utc)
    controller = FeedbackController(
        {"overnight_charge_duration_allowance_minutes": 4,
         "overnight_charge_feedback_pending": {
             "start": (end - timedelta(hours=6)).isoformat(),
             "end": end.isoformat(), "eligible": True,
         }},
        None,
    )
    now = end + timedelta(seconds=20)
    controller.update_overnight_charge_feedback(now, 99, (now - timedelta(hours=7)).isoformat())
    assert controller.db.get("overnight_charge_duration_allowance_minutes") == 4
