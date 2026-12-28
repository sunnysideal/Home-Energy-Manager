"""Metered immersion load and the estimated load of scheduled top-ups."""

from bisect import bisect_right
import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import math
from statistics import mean

HALF_HOUR = timedelta(minutes=30)
STAT_PERIOD = timedelta(minutes=5)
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
        scale = {"wh": 0.001, "kwh": 1.0}.get(str(attrs.get("unit_of_measurement", "")).lower())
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

    def history_energy(self, client, history, start, end):
        """Prefer state history; fill missing intervals from complete Recorder bins."""
        raw = self.series(history)
        stats = None

        def energy(a, b):
            nonlocal stats
            measured = raw(a, b)
            if measured is not None or self.kwh_per_unit is None:
                return measured
            if stats is None:
                stats = client.immersion_statistics(self.entity, start, end)
            a, b = a.astimezone(timezone.utc), b.astimezone(timezone.utc)
            if a.minute % 5 or a.second or a.microsecond or (b - a) % STAT_PERIOD or b <= a:
                return None
            values = [stats.get(a + i * STAT_PERIOD) for i in range((b - a) // STAT_PERIOD)]
            return sum(values) if None not in values else None

        return energy


def recorder_energy_statistics(token, entity, start, end):
    """Get completed five-minute changes in kWh from Home Assistant."""
    import aiohttp

    async def read():
        async with asyncio.timeout(8), aiohttp.ClientSession() as session:
            async with session.ws_connect("ws://supervisor/core/websocket") as ws:
                greeting = await ws.receive_json()
                if greeting.get("type") == "auth_required":
                    await ws.send_json({"type": "auth", "access_token": token})
                    greeting = await ws.receive_json()
                if greeting.get("type") != "auth_ok":
                    raise ValueError("Recorder WebSocket authentication failed")
                await ws.send_json({
                    "id": 1, "type": "recorder/statistics_during_period",
                    "statistic_ids": [entity], "start_time": start.isoformat(), "end_time": end.isoformat(),
                    "period": "5minute", "types": ["change"], "units": {"energy": "kWh"},
                })
                reply = await ws.receive_json()
                if reply.get("id") != 1 or not reply.get("success"):
                    raise ValueError("Recorder statistics request failed")
                rows = reply["result"].get(entity, [])
                return {datetime.fromtimestamp(row["start"] / 1000, timezone.utc): reading(row.get("change"))
                        for row in rows}

    try:
        return asyncio.run(read())
    except (aiohttp.ClientError, OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise RuntimeError(f"Immersion Recorder statistics unavailable: {exc or type(exc).__name__}") from exc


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
