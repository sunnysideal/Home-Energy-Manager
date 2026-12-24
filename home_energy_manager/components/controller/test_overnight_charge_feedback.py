from datetime import datetime, timedelta, timezone

import controller_overnight_feedback
from overnight_charge_feedback import (
    EARLY_FULL_THRESHOLD_MINUTES,
    MAX_MINUTES,
    STEP_MINUTES,
    adjust_allowance,
    regular_full_target_plan,
)
from controller_overnight_feedback import OvernightChargeFeedback
from controller_db import DB


class MemoryDB:
    ok = True

    def __init__(self, values=None):
        self.values = dict(values or {})

    def get(self, key, default=None):
        return self.values.get(key, default)

    def set(self, key, value):
        self.values[key] = value

    def set_many(self, values):
        self.values.update(values)


class FeedbackController(OvernightChargeFeedback):
    LOG = type("Log", (), {"info": lambda *_args: None})()

    def __init__(self, values, prior=None, now=None):
        self.db = MemoryDB(values)
        self.tz = timezone.utc
        self.c = {"sample_interval_seconds": 30}
        self.last_sample = prior
        self._now = now

    def now(self):
        return self._now

    def calibration_state(self):
        return "normal"

    def current_active_offpeak(self):
        return None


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


def test_missed_full_is_recorded_after_cutoff_without_another_soc_read():
    end = datetime(2026, 12, 22, 5, 30, tzinfo=timezone.utc)
    controller = FeedbackController(
        {"overnight_charge_duration_allowance_minutes": 4,
         "overnight_charge_feedback_pending": {
             "start": (end - timedelta(hours=6)).isoformat(),
             "end": end.isoformat(), "eligible": True,
         }},
    )
    now = end + timedelta(hours=3)
    controller.update_overnight_charge_feedback(now, None)
    assert controller.db.get("overnight_charge_duration_allowance_minutes") == 5
    assert controller.db.get("overnight_charge_feedback_pending")["processed"]
    controller.update_overnight_charge_feedback(now, None)
    assert controller.db.get("overnight_charge_duration_allowance_minutes") == 5


def test_full_soc_observation_counts_even_with_unchanged_entity_timestamp():
    end = datetime(2026, 12, 22, 5, 30, tzinfo=timezone.utc)
    start = end - timedelta(hours=6)
    controller = FeedbackController(
        {"overnight_charge_duration_allowance_minutes": 4,
         "overnight_charge_feedback_pending": {
             "start": start.isoformat(),
             "end": end.isoformat(), "eligible": True,
         }},
    )
    reached = end - timedelta(minutes=20)
    controller.update_overnight_charge_feedback(reached, 100, (start - timedelta(hours=2)).isoformat())
    assert controller.db.get("overnight_charge_feedback_pending")["reached_100_at"] == reached.isoformat()
    controller.update_overnight_charge_feedback(end + timedelta(hours=3), 99, None)
    assert controller.db.get("overnight_charge_duration_allowance_minutes") == 3


def test_next_window_plan_does_not_lose_unprocessed_miss():
    end = datetime(2026, 12, 22, 5, 30, tzinfo=timezone.utc)
    now = end + timedelta(hours=3)
    controller = FeedbackController(
        {"overnight_charge_duration_allowance_minutes": 4,
         "overnight_charge_feedback_pending": {
             "start": (end - timedelta(hours=6)).isoformat(),
             "end": end.isoformat(), "eligible": True,
         }},
        now=now,
    )
    next_start = end + timedelta(hours=17, minutes=30)
    next_end = next_start + timedelta(hours=7)
    controller.record_overnight_charge_feedback_plan({
        "operation": {"mode": "maximise_export"},
        "charge": {"target_soc": 100},
        "offpeak": {"start": next_start.isoformat(), "end": next_end.isoformat()},
    })
    assert controller.db.get("overnight_charge_duration_allowance_minutes") == 5
    assert controller.db.get("overnight_charge_feedback_pending")["end"] == next_end.isoformat()


def test_minimise_export_tracks_active_window_when_tariff_already_points_to_next_night():
    end = datetime(2026, 12, 24, 6, tzinfo=timezone.utc)
    next_window = {
        "start": end + timedelta(hours=17),
        "end": end + timedelta(days=1),
        "rate_p": 6.66,
    }
    plan = {
        "operation": {"mode": "minimise_export"},
        "charge": {"target_soc": 100},
        "offpeak": {key: next_window[key].isoformat() for key in ("start", "end")},
    }
    controller = FeedbackController({}, now=end - timedelta(minutes=5))
    controller.record_overnight_charge_feedback_plan(plan, next_window)
    controller.record_overnight_charge_feedback_plan(plan)
    assert controller.db.get("overnight_charge_feedback_pending")["end"] == end.isoformat()

    controller._now = end
    controller.record_overnight_charge_feedback_plan(plan, next_window)
    assert controller.db.get("overnight_charge_duration_allowance_minutes") == 1
    assert controller.db.get("overnight_charge_feedback_pending")["end"] == next_window["end"].isoformat()
    controller.record_overnight_charge_feedback_plan(plan, next_window)
    assert controller.db.get("overnight_charge_duration_allowance_minutes") == 1


def test_button_presses_add_individual_minutes_to_persisted_allowance(monkeypatch):
    commands = {}

    def register(_mqtt, entity_id, _name, _icon, on_press):
        commands[entity_id] = on_press

    monkeypatch.setattr(controller_overnight_feedback, "publish_command_button", register)
    controller = FeedbackController({"overnight_charge_duration_allowance_minutes": 27})
    controller.mqtt = object()
    controller.overnight_charge_duration_allowance = (
        lambda _target: controller.db.get("overnight_charge_duration_allowance_minutes")
    )
    controller.install_overnight_charge_allowance_button()
    press = commands["button.home_energy_manager_add_overnight_charge_minute"]
    press()
    press()
    controller.apply_overnight_charge_allowance_presses()
    assert controller.db.get("overnight_charge_duration_allowance_minutes") == 29
    press()
    press()
    controller.apply_overnight_charge_allowance_presses()
    assert controller.db.get("overnight_charge_duration_allowance_minutes") == 30


def test_feedback_result_and_processed_marker_persist_together(tmp_path):
    db = DB(tmp_path / "controller.db")
    db.open()
    try:
        db.set_many({
            "overnight_charge_duration_allowance_minutes": 5,
            "overnight_charge_feedback_pending": {"eligible": True, "processed": True},
        })
        assert db.get("overnight_charge_duration_allowance_minutes") == 5
        assert db.get("overnight_charge_feedback_pending") == {
            "eligible": True, "processed": True,
        }
    finally:
        db.close()
