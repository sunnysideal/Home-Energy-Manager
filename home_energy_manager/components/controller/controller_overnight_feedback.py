"""Controller-owned persistence and cutoff observations for overnight feedback."""

from datetime import timedelta, timezone
from queue import Empty, SimpleQueue

from common.mqtt_button import publish_command_button
from controller_minimise_offpeak import active_or_next_offpeak
from controller_utils import iso, parse_dt
from overnight_charge_feedback import (
    EARLY_FULL_THRESHOLD_MINUTES,
    MAX_MINUTES,
    adjust_allowance,
    regular_full_target_plan,
)


class OvernightChargeFeedback:
    def install_overnight_charge_allowance_button(self):
        self._overnight_allowance_presses = SimpleQueue()
        publish_command_button(
            self.mqtt, "button.home_energy_manager_add_overnight_charge_minute",
            "Add Overnight Charge Minute", "mdi:timer-plus-outline",
            lambda: self._overnight_allowance_presses.put(None),
        )

    def apply_overnight_charge_allowance_presses(self):
        """Apply MQTT presses on the controller thread, alongside feedback writes."""
        presses = 0
        while True:
            try:
                self._overnight_allowance_presses.get_nowait()
            except Empty:
                break
            presses += 1
        if not presses or not self.db.ok:
            return
        current = self.overnight_charge_duration_allowance(100)
        updated = min(MAX_MINUTES, current + presses)
        self.db.set("overnight_charge_duration_allowance_minutes", updated)
        self.LOG.info("Manual overnight charge allowance: minutes=%d->%d", current, updated)

    def record_overnight_charge_feedback_plan(self, plan, regular_window=None):
        """Persist the ordinary full-target window to evaluate at its cutoff."""
        if not self.db.ok:
            return
        # Finalise the previous window before a new plan can replace its record.
        now = self.now()
        self.update_overnight_charge_feedback(now, None)
        window = plan.get("offpeak") or {}
        start = parse_dt(window.get("start"))
        end = parse_dt(window.get("end"))
        if regular_window and (plan.get("operation") or {}).get("mode") == "minimise_export":
            window, _ = active_or_next_offpeak(self, regular_window)
            start, end = window["start"], window["end"]
        if not start or not end:
            return
        old = self.db.get("overnight_charge_feedback_pending") or {}
        now_utc = now.astimezone(timezone.utc)
        old_start = parse_dt(old.get("start"))
        old_end = parse_dt(old.get("end"))
        if old_start and old_end and old_start <= now_utc < old_end and now_utc < start:
            return
        eligible = (
            regular_full_target_plan(plan, self.calibration_state())
            and not self.db.get("manual_low_calibration_pending", False)
            and not self.db.get("manual_high_calibration_pending", False)
        )
        if not eligible:
            if old.get("end") == iso(end) and old.get("eligible"):
                old["eligible"] = False
                self.db.set("overnight_charge_feedback_pending", old)
            return
        if now_utc >= end:
            return
        record = {
            "start": iso(start),
            "end": iso(end),
            "eligible": True,
            "reached_100_at": old.get("reached_100_at") if old.get("end") == iso(end) else None,
        }
        if record != old:
            self.db.set("overnight_charge_feedback_pending", record)

    def update_overnight_charge_feedback(self, now, soc, soc_updated_at=None):
        """Record any full-SOC observation in-window, then update after cutoff."""
        if not self.db.ok:
            return
        record = self.db.get("overnight_charge_feedback_pending") or {}
        if not record.get("eligible") or record.get("processed"):
            return
        start = parse_dt(record.get("start"))
        end = parse_dt(record.get("end"))
        if not start or not end:
            return
        now_utc = now.astimezone(timezone.utc)
        start_utc = start.astimezone(timezone.utc)
        end_utc = end.astimezone(timezone.utc)
        if (
            start_utc <= now_utc < end_utc
            and soc is not None
            and soc >= 100
            and not record.get("reached_100_at")
        ):
            record["reached_100_at"] = iso(now)
            self.db.set("overnight_charge_feedback_pending", record)
            return
        if now_utc < end_utc:
            return

        reached_at = parse_dt(record.get("reached_100_at"))
        reached = bool(reached_at and reached_at.astimezone(timezone.utc) < end_utc)
        early = bool(
            reached_at
            and reached_at.astimezone(timezone.utc)
            <= end_utc - timedelta(minutes=EARLY_FULL_THRESHOLD_MINUTES)
        )
        current = self.db.get("overnight_charge_duration_allowance_minutes", 0) or 0
        try:
            current = int(current)
        except (TypeError, ValueError):
            current = 0
        updated = adjust_allowance(current, missed_full=not reached, reached_early=early)
        record["processed"] = True
        self.db.set_many({
            "overnight_charge_duration_allowance_minutes": updated,
            "overnight_charge_feedback_pending": record,
        })
        self.LOG.info(
            "Overnight charge feedback: window_end=%s reached_100=%s reached_100_at=%s "
            "early=%s allowance_minutes=%d->%d",
            iso(end), reached, record.get("reached_100_at"), early, current, updated,
        )
