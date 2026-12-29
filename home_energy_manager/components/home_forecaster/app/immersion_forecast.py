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


def paid_segments(windows, free):
    """Return paid-only top-ups, with admission limited to the original check window."""
    for check, (stop, check_window) in windows.items():
        cursor = check
        admission_end = check + check_window
        for a, b in free:
            if b <= cursor:
                continue
            if a >= stop or cursor >= admission_end:
                break
            if a > cursor:
                yield check, cursor, a, admission_end
            cursor = max(cursor, b)
        if cursor < min(stop, admission_end):
            yield check, cursor, stop, admission_end


def learned_rates(recorded, loads, now, *, free=False, excluded=()):
    samples = {}
    for start, stop in recorded.items():
        step = start.replace(minute=start.minute // 30 * 30, second=0, microsecond=0)
        if step < start:
            step += HALF_HOUR
        while step < min(stop, now):
            end = min(stop, step + HALF_HOUR)
            energy = loads.get(step)
            # Half-hour measurements cannot separate a paid run from adjacent
            # free heating. Free rates also require a fully covered meter slot.
            overlaps_other = any(a < step + HALF_HOUR and step < b for a, b in excluded)
            if energy is not None and end <= now and not overlaps_other and (not free or end - step == HALF_HOUR):
                offset = (step - start) // HALF_HOUR
                samples.setdefault(offset, []).append(energy / (end - step).total_seconds())
            step += HALF_HOUR
    return {offset: mean(values) for offset, values in samples.items() if len(values) >= MIN_SAMPLES}


def estimate(client, store, meter, enabled, now, intervals, cheap_windows, history_days, *,
             free_rows=(), free_enabled=False):
    """Learn energy separately for confirmed free heating and paid top-ups."""
    if not enabled and not free_enabled:
        return [0.0] * len(intervals), "top_up_disabled"
    if meter.kwh_per_unit is None:
        return [None] * len(intervals), "schedule_or_meter_unavailable"

    cutoff = now - timedelta(days=history_days)
    free = sorted((utc(row["start"]), utc(row["end"])) for row in free_rows) if free_enabled else []
    recorded_free, free_rates = {}, {}
    if free_enabled:
        observed = [(a.isoformat(), b.isoformat()) for a, b in free if a <= now < b]
        recorded_free, loads = store.immersion_history(meter.entity, cutoff, observed, free=True)
        free_rates = learned_rates(recorded_free, loads, now, free=True)

    state = client.state_optional(SCHEDULE_ENTITY) if enabled else None
    windows = schedule_windows(state, cheap_windows, now) if enabled else {}
    projections = [(a, b, free_rates) for a, b in free]
    if windows is not None and enabled:
        paid = list(paid_segments(windows, free))
        observed = [(a.isoformat(), b.isoformat()) for _, a, b, admission in paid if a <= now < min(b, admission)]
        recorded, loads = store.immersion_history(meter.entity, cutoff, observed)
        rates = learned_rates(recorded, loads, now, excluded=recorded_free.items())
        completed = utc(state["attributes"].get("completed_check"))
        projections.extend((a, b, rates) for check, a, b, _ in paid
                           if check != completed and (a >= now or a in recorded))

    estimates = [0.0] * len(intervals)
    for origin, stop, rates in projections:
        for idx, (a, b) in enumerate(intervals):
            start, end = max(a, origin), min(b, stop)
            while start < end and estimates[idx] is not None:
                offset = (start - origin) // HALF_HOUR
                until = min(end, origin + (offset + 1) * HALF_HOUR)
                rate = rates.get(offset)
                estimates[idx] = None if rate is None else estimates[idx] + rate * (until - start).total_seconds()
                start = until
    if windows is None:
        # Free heating does not depend on the DHW entity being ready.
        return [value if any(a <= start and end <= b for a, b in free) else None
                for value, (start, end) in zip(estimates, intervals)], "schedule_or_meter_unavailable"
    return estimates, "learning" if None in estimates else "ready"
