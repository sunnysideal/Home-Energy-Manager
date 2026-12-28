"""Metered immersion load and the estimated load of scheduled top-ups."""

from bisect import bisect_right
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import math
from statistics import mean

HALF_HOUR = timedelta(minutes=30)
SCHEDULE_ENTITY = "sensor.home_energy_manager_dhw_top_up"
MIN_SAMPLES = 3


def utc(value):
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.utcoffset() is not None:
            return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError):
        pass
    return None


def reading(value):
    try:
        result = float(value)
        return result if math.isfinite(result) and result >= 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


@dataclass
class ImmersionMeter:
    entity: str
    kwh_per_unit: float | None

    @classmethod
    def from_entity(cls, client, entity):
        state = client.state_optional(entity) or {}
        attrs = state.get("attributes") or {}
        scale = {"Wh": 0.001, "kWh": 1.0}.get(attrs.get("unit_of_measurement"))
        return cls(entity, scale if attrs.get("state_class") in ("total", "total_increasing") else None)

    def series(self, history):
        samples = {}
        if self.kwh_per_unit is not None:
            for row in history.get(self.entity, []):
                timestamp = utc(row.get("last_changed") or row.get("last_updated"))
                if timestamp is not None:
                    samples[timestamp] = reading(row.get("state"))
        timestamps = sorted(samples)
        values = [samples[at] for at in timestamps]

        def energy(start, end):
            left = bisect_right(timestamps, start) - 1
            right = bisect_right(timestamps, end)
            if left < 0:
                return None
            segment = values[left:right]
            if None in segment or any(b < a for a, b in zip(segment, segment[1:])):
                return None
            return (segment[-1] - segment[0]) * self.kwh_per_unit

        return energy


def schedule_windows(state, cheap_windows, now):
    """Intersect dated Controller checks with confirmed cheap electricity."""
    if not isinstance(state, dict) or state.get("state") != "ready":
        return None
    attrs = state.get("attributes") or {}
    issued = utc(attrs.get("generated_at"))
    if issued is None or not -timedelta(minutes=1) <= now - issued <= timedelta(minutes=3):
        return None
    raw_checks = attrs.get("checks")
    margin = attrs.get("cutoff_margin_seconds")
    check_seconds = attrs.get("check_window_seconds")
    if (not isinstance(raw_checks, list) or type(margin) is not int or not 0 <= margin < 3600
            or type(check_seconds) is not int or not 0 < check_seconds <= 3600):
        return None
    checks = [utc(value) for value in raw_checks]
    if None in checks:
        return None
    windows = {}
    for row in cheap_windows:
        start, end = utc(row["start"]), utc(row["end"]) - timedelta(seconds=margin)
        eligible = sorted({check for check in checks if start <= check < end})
        for check, stop in zip(eligible, [*eligible[1:], end]):
            windows[check] = (stop, timedelta(seconds=check_seconds))
    return windows


def estimate(client, store, meter, enabled, now, intervals, cheap_windows, history_days):
    """Learn relative half-hour rates from observed eligible windows, including zeros."""
    if not enabled:
        return [0.0] * len(intervals), "top_up_disabled"
    state = client.state_optional(SCHEDULE_ENTITY)
    windows = schedule_windows(state, cheap_windows, now)
    if windows is None or meter.kwh_per_unit is None:
        return [None] * len(intervals), "schedule_or_meter_unavailable"

    observed = [(check.isoformat(), stop.isoformat()) for check, (stop, check_window) in windows.items()
                if check <= now < min(stop, check + check_window)]
    recorded, loads = store.immersion_history(meter.entity, now - timedelta(days=history_days), observed)
    samples = {}
    for start, stop in recorded.items():
        step = start
        while step < min(stop, now):
            end = min(stop, step + HALF_HOUR)
            energy = loads.get(step)
            if energy is not None and end <= now:
                samples.setdefault(step - start, []).append(energy / (end - step).total_seconds())
            step += HALF_HOUR
    rates = {offset: mean(values) for offset, values in samples.items() if len(values) >= MIN_SAMPLES}
    completed = utc(state["attributes"].get("completed_check"))

    estimates = [0.0] * len(intervals)
    for check, (stop, _) in windows.items():
        if check == completed or (check < now and check not in recorded):
            continue
        for idx, (a, b) in enumerate(intervals):
            start, end = max(a, check), min(b, stop)
            if start >= end or estimates[idx] is None:
                continue
            offset = ((start - check) // HALF_HOUR) * HALF_HOUR
            rate = rates.get(offset)
            estimates[idx] = (None if rate is None else
                              estimates[idx] + rate * (end - start).total_seconds())
    return estimates, "learning" if None in estimates else "ready"
