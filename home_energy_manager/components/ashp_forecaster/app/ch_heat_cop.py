"""Fourteen-day delivered-heat and COP model for space heating."""
from __future__ import annotations

import json
import logging
import math
from bisect import bisect_right
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from statistics import fmean

from ch_schedule import state_for

UTC = timezone.utc
HDD_BASE = 15.5
TRAINING_DAYS = 14
MINIMUM_DAYS = 10
MIN_COP, MAX_COP = 1.0, 7.0
MODEL = "heat_demand_divided_by_cop"
FALLBACK = "heating_degree_days"
LOG = logging.getLogger("ashp_forecast")


def number(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def stamp(value):
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamp has no UTC offset")
    return parsed.astimezone(UTC)


def midnight(day, tz):
    return datetime.combine(day, time.min, tz).astimezone(UTC)


def unit_scale(unit, quantity):
    return {
        "heat": {"Wh": 0.001, "kWh": 1.0},
        "electricity": {"kWh": 1.0, "Wh": 0.001},
        "temperature": {"°C": 1.0},
        "wind": {"km/h": 1.0, "m/s": 3.6, "mph": 1.609344, "kn": 1.852, "ft/s": 1.09728},
        "pv": {"W": 1.0, "kW": 1000.0},
    }[quantity].get(unit)


class History:
    def __init__(self, rows, scale, cutoff):
        points = {}
        for row in rows:
            try:
                at = stamp(row.get("last_changed") or row.get("last_updated"))
            except (TypeError, ValueError):
                continue
            if at > cutoff:
                continue
            value = number(row.get("state"))
            points[at] = value * scale if value is not None else None
        self.times = sorted(points)
        self.values = [points[at] for at in self.times]

    def average(self, start, end):
        i = bisect_right(self.times, start) - 1
        if i < 0:
            return None
        cursor = start
        total = 0.0
        while cursor < end:
            value = self.values[i]
            if value is None:
                return None
            limit = min(end, self.times[i + 1]) if i + 1 < len(self.times) else end
            total += value * (limit - cursor).total_seconds()
            cursor = limit
            i += 1
        return total / (end - start).total_seconds()

    def delta(self, start, end):
        first = bisect_right(self.times, start) - 1
        stop = bisect_right(self.times, end)
        if first < 0:
            return None
        values = self.values[first:stop]
        if any(v is None or v < 0 for v in values):
            return None
        if any(b < a - 1e-6 for a, b in zip(values, values[1:])):
            return None
        return max(0.0, values[-1] - values[0])


def history_units(client, entities):
    units = {}
    for quantity, entity in entities.items():
        try:
            attrs = client.get_state(entity).get("attributes", {})
        except RuntimeError:
            continue
        scale = unit_scale(attrs.get("unit_of_measurement"), quantity)
        if scale is not None:
            units[quantity] = scale
    return units


def read_history(client, entities, start, end, *, units=None):
    if units is None:
        units = history_units(client, entities)
    if not units:
        return {}
    raw = client.get_history_multi(list(dict.fromkeys(entities[q] for q in units)), start, end)
    return {
        quantity: History(raw.get(entities[quantity], []), scale, end)
        for quantity, scale in units.items()
    }


@dataclass(frozen=True)
class Day:
    date: date
    degree_days: float
    temperature: float
    wind: float
    pv: float
    heat: float = 0.0
    electricity: float = 0.0

    @property
    def features(self):
        return (1.0, self.degree_days / 10.0, self.wind / 20.0, self.pv / 100.0)


def period_starts(start, end, step):
    while start < end:
        yield start
        start += step


def summarize(day, observations, step):
    if not observations or any(None in row for row in observations):
        return None
    temperature, wind, pv = zip(*observations)
    if min(wind) < 0 or min(pv) < 0:
        return None
    dd = sum(max(HDD_BASE - temp, 0.0) for temp in temperature) * step.total_seconds() / 86400
    return Day(day, dd, fmean(temperature), fmean(wind), fmean(pv))


def training_days(histories, first, today, tz):
    if len(histories) != 5:
        return []
    result = []
    step = timedelta(minutes=30)
    for offset in range((today - first).days):
        day = first + timedelta(days=offset)
        start, end = midnight(day, tz), midnight(day + timedelta(days=1), tz)
        heat = histories["heat"].delta(start, end)
        electricity = histories["electricity"].delta(start, end)
        if heat is None or electricity is None:
            continue
        if electricity >= 1 and not MIN_COP <= heat / electricity <= MAX_COP:
            continue
        if electricity < 1 and heat >= MAX_COP:
            continue
        summary = summarize(day, [
            tuple(histories[name].average(at, at + step) for name in ("temperature", "wind", "pv"))
            for at in period_starts(start, end, step)
        ], step)
        if summary is not None:
            result.append(Day(day, summary.degree_days, summary.temperature, summary.wind, summary.pv, heat, electricity))
    return result


def rolling_day(histories, start, end):
    if not {"electricity", "temperature"} <= histories.keys():
        return None
    step = timedelta(minutes=30)
    electricity = histories["electricity"].delta(start, end)
    temps = [histories["temperature"].average(at, at + step) for at in period_starts(start, end, step)]
    if electricity is None or None in temps:
        return None
    return electricity, sum(max(HDD_BASE - t, 0.0) for t in temps) / 48


def regression(x, y):
    """Solve a small, scaled least-squares system; reject near-singular fits."""
    size = len(x[0])
    matrix = [
        [sum(row[i] * row[j] for row in x) for j in range(size)]
        + [sum(row[i] * value for row, value in zip(x, y))]
        for i in range(size)
    ]
    for i in range(size):
        pivot = max(range(i, size), key=lambda j: abs(matrix[j][i]))
        matrix[i], matrix[pivot] = matrix[pivot], matrix[i]
        divisor = matrix[i][i]
        if abs(divisor) <= len(x) * 1e-7:
            return None
        matrix[i] = [value / divisor for value in matrix[i]]
        for j in range(size):
            if i != j:
                factor = matrix[j][i]
                matrix[j] = [u - factor * v for u, v in zip(matrix[j], matrix[i])]
    return tuple(row[-1] for row in matrix)


def fit(days):
    cop_days = [d for d in days if d.electricity >= 1]
    if len(days) < MINIMUM_DAYS or len(cop_days) < MINIMUM_DAYS:
        return None, "insufficient_training_days"
    temperatures = [d.temperature for d in cop_days]
    if max(temperatures) - min(temperatures) < 1:
        return None, "insufficient_temperature_range"
    heat = regression([d.features for d in days], [d.heat for d in days])
    cop = regression([(1.0, d.temperature) for d in cop_days], [d.heat / d.electricity for d in cop_days])
    if heat is None or cop is None or not all(map(math.isfinite, (*heat, *cop))) or heat[1] <= 0:
        return None, "unusable_fit"
    return (heat, cop), None


def points_at(points, at):
    times = sorted(points)
    index = bisect_right(times, at) - 1
    if index < 0:
        return None
    before = times[index]
    if before == at:
        return points[before]
    if index + 1 == len(times):
        return None
    after = times[index + 1]
    if after - before > timedelta(hours=1):
        return None
    fraction = (at - before) / (after - before)
    return points[before] + fraction * (points[after] - points[before])


def weather_points(rows, wind_scale):
    temp, wind = {}, {}
    for row in rows:
        try:
            at = stamp(row["datetime"])
        except (KeyError, ValueError, TypeError):
            continue
        value = number(row.get("temperature"))
        if value is not None:
            temp[at] = value
        value = number(row.get("wind_speed"))
        if wind_scale is not None and value is not None and value >= 0:
            wind[at] = value * wind_scale
    return temp, wind


def solcast_slots(client, cfg, now, tz):
    result = {}
    for offset, entity in enumerate(cfg.ch_solcast_entities):
        if not entity:
            continue
        try:
            state = client.get_state(entity)
            updated = stamp(state.get("last_updated"))
            if not timedelta(0) <= now - updated <= timedelta(hours=26):
                continue
            attrs = state.get("attributes") or {}
            rows = attrs.get("detailedForecast") or attrs.get("detailed_forecast") or []
            if isinstance(rows, str):
                rows = json.loads(rows)
        except (RuntimeError, ValueError, TypeError):
            continue
        if not isinstance(rows, list):
            continue
        owner = now.astimezone(tz).date() + timedelta(days=offset)
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                at = stamp(row.get("period_start") or row.get("start"))
            except (ValueError, TypeError):
                continue
            value = number(row.get("pv_estimate"))
            if value is None or value < 0:
                continue
            if at.astimezone(tz).date() == owner:
                result[at] = value * 1000.0
            else:
                result.setdefault(at, value * 1000.0)
    return result


def mean_solcast(slots, start, end):
    if start >= end:
        return None
    cursor = start
    total = 0.0
    while cursor < end:
        slot = cursor.replace(minute=(cursor.minute // 30) * 30, second=0, microsecond=0)
        if slot not in slots:
            return None
        limit = min(end, slot + timedelta(minutes=30))
        total += slots[slot] * (limit - cursor).total_seconds()
        cursor = limit
    return total / (end - start).total_seconds()


def allocate(total, weights):
    """Allocate in the public slot precision while conserving the rounded budget."""
    weight_sum = sum(weights)
    if weight_sum <= 0:
        return [0.0] * len(weights) if total == 0 else None
    ticks = round(total * 10000)
    shares = [ticks * w / weight_sum for w in weights]
    allocated = [math.floor(v) for v in shares]
    remainder = ticks - sum(allocated)
    for i in sorted(range(len(shares)), key=lambda i: shares[i] - allocated[i], reverse=True)[:remainder]:
        allocated[i] += 1
    return [n / 10000 for n in allocated]


class HeatCopForecaster:
    def __init__(self):
        self.training_key = None
        self.completed_days = {}
        self.rolling_days = {}
        self.failed_days = {}

    def refresh_training(self, client, entities, today, tz, now):
        key = (tz.key, tuple(entities.items()))
        if key != self.training_key:
            self.training_key = key
            self.completed_days.clear()
            self.rolling_days.clear()
            self.failed_days.clear()
        requested = [today - timedelta(days=age) for age in range(TRAINING_DAYS, 0, -1)]
        requested_days = set(requested)
        for cache in (self.completed_days, self.rolling_days, self.failed_days):
            for day in cache.keys() - requested_days:
                del cache[day]
        pending = [day for day in requested if day not in self.completed_days]
        pending.sort(key=lambda day: self.failed_days.get(day, datetime.min.replace(tzinfo=UTC)))
        reason = None
        if pending:
            units = history_units(client, entities)
            if len(units) != len(entities):
                reason = "missing_training_inputs_or_units"
            if not {"electricity", "temperature"} <= units.keys():
                pending = []
            for day in pending:
                following = day + timedelta(days=1)
                start, end = midnight(day, tz), midnight(following, tz)
                # Recorder may still be committing the boundary samples just after midnight.
                if end + timedelta(minutes=2) > now:
                    continue
                if reason == "missing_training_inputs_or_units" and day in self.rolling_days:
                    continue
                try:
                    hist = read_history(client, entities, start - timedelta(minutes=5), end, units=units)
                except RuntimeError as exc:
                    self.failed_days[day] = now
                    LOG.warning("ASHP CH Recorder history request failed for %s: %s", day, exc)
                    reason = "training_history_unavailable"
                    # Publish with existing data instead of waiting through another API timeout.
                    break
                self.failed_days.pop(day, None)
                self.rolling_days[day] = rolling_day(hist, start, end)
                if len(units) == len(entities):
                    fitted_days = training_days(hist, day, following, tz)
                    self.completed_days[day] = fitted_days[0] if fitted_days else None
        recent = [self.rolling_days.get(day) for day in requested[-7:]]
        rolling = None
        if all(d is not None for d in recent):
            degree_days = sum(d[1] for d in recent)
            if degree_days > 0:
                rolling = sum(d[0] for d in recent) / degree_days
        training = [self.completed_days[day] for day in requested if self.completed_days.get(day) is not None]
        return training, rolling, reason

    def apply(self, client, cfg, forecast, tz, issued):
        now = issued.astimezone(UTC)
        today = issued.astimezone(tz).date()
        entities = {
            "heat": cfg.ch_thermal_energy_entity,
            "electricity": cfg.ch_energy_entity,
            "temperature": cfg.outdoor_temperature_entity,
            "wind": cfg.ch_wind_speed_entity,
            "pv": cfg.ch_pv_power_entity,
        }
        training, rolling, training_reason = self.refresh_training(client, entities, today, tz, now)
        model, reason = fit(training)
        if model is None:
            return forecast, {"model": FALLBACK, "ch_fallback_reason": training_reason or reason,
                              "ch_heat_cop_training_days": len(training)}, rolling
        try:
            attrs = client.get_state(cfg.weather_entity).get("attributes", {})
            wind_scale = unit_scale(attrs.get("wind_speed_unit"), "wind")
            temperature_scale = unit_scale(attrs.get("temperature_unit"), "temperature")
            temp, wind = weather_points(client.provider_weather, wind_scale)
            if temperature_scale is None:
                temp = {}
            pv = solcast_slots(client, cfg, now, tz)
        except RuntimeError:
            return forecast, {"model": FALLBACK, "ch_fallback_reason": "forecast_inputs_unavailable",
                              "ch_heat_cop_training_days": len(training)}, rolling
        try:
            past = read_history(client, {k: entities[k] for k in ("temperature", "wind", "pv")},
                                midnight(today, tz) - timedelta(hours=1), now)
        except RuntimeError:
            past = {}
        output = [dict(row) for row in forecast]
        by_time = {stamp(row["start"]): row for row in output}
        target_dates = sorted({at.astimezone(tz).date() for at in by_time})
        schedule = getattr(client, "ch_schedule_bits", None)
        rates = getattr(client, "ch_schedule_models", None) or {}
        step = timedelta(minutes=cfg.forecast_interval_minutes)
        daily = {}
        for day in target_dates:
            start, end = midnight(day, tz), midnight(day + timedelta(days=1), tz)
            starts = list(period_starts(start, end, step))
            entry = {"model": FALLBACK}
            daily[day.isoformat()] = entry
            if (end - start) % step or any(
                (at - start) % step for at in by_time if start <= at < end
            ):
                entry["fallback_reason"] = "forecast_slots_do_not_align_with_local_day"
                continue
            observations = []
            for at in starts:
                elapsed_end = min(at + step, now)
                future_start = max(at, now)
                future_midpoint = future_start + (at + step - future_start) / 2
                solar = mean_solcast(pv, future_start, at + step)
                future = (points_at(temp, future_midpoint), points_at(wind, future_midpoint), solar)
                values = []
                for name, predicted in zip(("temperature", "wind", "pv"), future):
                    measured = None
                    if at < elapsed_end and name in past:
                        measured = past[name].average(at, elapsed_end)
                    fraction = max(0.0, (elapsed_end - at) / step)
                    if fraction >= 1:
                        values.append(measured)
                    elif fraction <= 0:
                        values.append(predicted)
                    else:
                        values.append(None if measured is None or predicted is None
                                      else fraction * measured + (1 - fraction) * predicted)
                observations.append(tuple(values))
            summary = summarize(day, observations, step)
            if summary is None:
                entry["fallback_reason"] = "incomplete_weather_pv_or_observations"
                continue
            heat = sum(a * b for a, b in zip(model[0], summary.features))
            cop = model[1][0] + model[1][1] * summary.temperature
            if not math.isfinite(heat) or not MIN_COP <= cop <= MAX_COP:
                entry["fallback_reason"] = "implausible_daily_heat_or_cop"
                continue
            weights = []
            heating = observations[0][0] <= cfg.winter_mode_below_c
            for at, (temperature, _, _) in zip(starts, observations):
                if at in by_time:
                    row = by_time[at]
                    heating = row["heating_mode"] == "winter"
                    enabled = heating and not row["dhw_active"]
                else:
                    if temperature <= cfg.winter_mode_below_c:
                        heating = True
                    elif temperature >= cfg.summer_mode_above_c:
                        heating = False
                    enabled = heating
                state = state_for(schedule, at.astimezone(tz))
                name = {1: "normal", 0: "setback"}.get(state)
                rate = rates.get(name, {}).get("coefficient", 1.0) if name else 1.0
                weights.append(max(HDD_BASE - temperature, 0.0) * rate if enabled else 0.0)
            total = max(0.0, heat) / cop if summary.degree_days > 0 else 0.0
            if not any(weights) and all(at in by_time and by_time[at]["heating_mode"] == "summer" for at in starts):
                total = 0.0
            allocated = allocate(total, weights)
            if allocated is None:
                entry["fallback_reason"] = "no_eligible_heating_slots"
                continue
            for at, value in zip(starts, allocated):
                if at in by_time:
                    row = by_time[at]
                    row["ch_kwh"] = value
                    row["energy_kwh"] = round(value + row["dhw_kwh"], 4)
            entry.update(model=MODEL, daily_ch_kwh=round(total, 4), predicted_heat_kwh=round(heat, 3),
                         predicted_cop=round(cop, 3), degree_days=round(summary.degree_days, 4),
                         mean_temperature_c=round(summary.temperature, 3),
                         mean_wind_kmh=round(summary.wind, 3), mean_pv_w=round(summary.pv, 3))
        models = {entry["model"] for entry in daily.values()}
        return output, {
            "model": next(iter(models)) if len(models) == 1 else "mixed" if models else FALLBACK,
            "ch_fallback_reason": ",".join(sorted({v["fallback_reason"] for v in daily.values() if "fallback_reason" in v})) or None,
            "ch_heat_cop_training_days": len(training),
            "ch_daily_models": daily,
            "ch_recovery_enabled": False,
        }, rolling
