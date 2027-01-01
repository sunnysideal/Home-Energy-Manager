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
from ha_errors import HomeAssistantUnavailable

UTC = timezone.utc
HDD_BASE = 15.5
TRAINING_DAYS = 14
MINIMUM_DAYS = 10
MIN_COP, MAX_COP = 1.0, 7.0
MODEL = "heat_demand_divided_by_cop"
FALLBACK = "heating_degree_days"
LOG = logging.getLogger("ashp_forecast")
HOUR = timedelta(hours=1)
FEATURES = ("temperature", "wind", "pv")
METERS = ("heat", "electricity")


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


def hour_start(at):
    return at.replace(minute=0, second=0, microsecond=0)


def hourly_values(raw, entities, cutoff):
    """Index Recorder hour buckets. The API returns kWh, °C, km/h and W."""
    series = {quantity: {} for quantity in entities}
    for quantity, entity in entities.items():
        field = "change" if quantity in METERS else "mean"
        for row in raw.get(entity, []):
            begin, end = number(row.get("start")), number(row.get("end"))
            value = number(row.get(field))
            if begin is None or end is None or value is None or end - begin != 3600000:
                continue
            if (quantity in METERS or quantity in ("wind", "pv")) and value < 0:
                continue
            if end <= cutoff.timestamp() * 1000:
                series[quantity][datetime.fromtimestamp(begin / 1000, UTC)] = value
    return series


def statistics_day(series, day, tz):
    start, end = midnight(day, tz), midnight(day + timedelta(days=1), tz)
    hours = list(period_starts(hour_start(start), end, HOUR))
    # For local midnight at a fractional UTC offset, weight the overlapping
    # portion of the boundary hour rather than borrowing a full hour from either day.
    weights = [(min(at + HOUR, end) - max(at, start)) / HOUR for at in hours]
    totals = {}
    missing = {}
    for quantity in (*FEATURES, *METERS):
        values = series[quantity]
        gaps = sum(at not in values for at in hours)
        if gaps:
            missing[quantity] = gaps
        else:
            totals[quantity] = sum(values[at] * weight for at, weight in zip(hours, weights))
    degree_days = None
    if "temperature" not in missing:
        degree_days = sum(max(HDD_BASE - series["temperature"][at], 0.0) * weight
                          for at, weight in zip(hours, weights)) / 24
    rolling = (totals["electricity"], degree_days) if degree_days is not None and "electricity" in totals else None
    if missing:
        return None, rolling, {"reason": "incomplete_hourly_statistics", "missing_hours": missing}
    heat, electricity = totals["heat"], totals["electricity"]
    if (electricity >= 1 and not MIN_COP <= heat / electricity <= MAX_COP) or (electricity < 1 and heat >= MAX_COP):
        return None, rolling, {"reason": "implausible_measured_cop"}
    duration = sum(weights)
    return Day(day, degree_days, *(totals[name] / duration for name in FEATURES), heat, electricity), rolling, None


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
        return points[times[0]] if times and times[0] - at <= HOUR else None
    before = times[index]
    if before == at:
        return points[before]
    if index + 1 == len(times):
        return points[before] if at - before <= HOUR else None
    after = times[index + 1]
    if after - before > 2 * HOUR:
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
        except HomeAssistantUnavailable:
            raise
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


def mean_solcast(slots, start, end, *, allow_interpolation=True):
    if start >= end:
        return None
    cursor = start
    total = 0.0
    while cursor < end:
        slot = cursor.replace(minute=(cursor.minute // 30) * 30, second=0, microsecond=0)
        step = timedelta(minutes=30)
        value = slots.get(slot)
        if value is None:
            if not allow_interpolation:
                return None
            before, after = slots.get(slot - step), slots.get(slot + step)
            if before is None or after is None:
                return None
            value = (before + after) / 2
        limit = min(end, slot + step)
        total += value * (limit - cursor).total_seconds()
        cursor = limit
    return total / (end - start).total_seconds()


def daily_inputs(day, starts, step, now, elapsed_history, temp, wind, pv, saved_forecast):
    """Build full-day model features, requiring live forecast coverage only after issue time."""
    missing_weather = missing_pv = missing_observations = 0
    remaining_slots = elapsed_slots = 0
    portions = []
    for at in starts:
        end = at + step
        elapsed = min(1.0, max(0.0, (now - at) / step))
        future = (None,) * len(FEATURES)
        if elapsed < 1:
            begin = max(at, now)
            midpoint = begin + (end - begin) / 2
            future = (
                points_at(temp, midpoint),
                points_at(wind, midpoint),
                mean_solcast(pv, begin, end, allow_interpolation=False),
            )
            remaining_slots += 1
            missing_weather += None in future[:2]
            missing_pv += future[2] is None

        observed = (None,) * len(FEATURES)
        if elapsed > 0:
            elapsed_slots += 1
            observed = tuple(elapsed_history[name].average(at, min(now, end))
                             if name in elapsed_history else None for name in FEATURES)
            observed = tuple(None if i > 0 and value is not None and value < 0 else value
                             for i, value in enumerate(observed))
            missing_observations += None in observed

        # A previous issue can cover elapsed slots after providers roll their forecasts forward.
        saved = saved_forecast.get(at, (None,) * len(FEATURES))
        if elapsed == 0:
            saved_forecast[at] = tuple(value if value is not None else old
                                       for value, old in zip(future, saved))
        elif None in observed:
            elapsed_end = min(now, end)
            midpoint = at + (elapsed_end - at) / 2
            forecast = points_at(temp, midpoint), points_at(wind, midpoint), mean_solcast(pv, at, elapsed_end)
            observed = tuple(measured if measured is not None else old if old is not None else predicted
                             for measured, old, predicted in zip(observed, saved, forecast))
        if 0 < elapsed < 1 and None not in (*observed, *future):
            # Save the active slot's blended estimate too, including on the first run after startup.
            saved_forecast[at] = tuple(elapsed * a + (1 - elapsed) * b for a, b in zip(observed, future))
        portions.append((elapsed, observed, future))

    if missing_weather or missing_pv or missing_observations:
        LOG.info(
            "ASHP CH inputs day=%s weather_missing_slots=%d/%d pv_missing_slots=%d/%d "
            "observations_missing_slots=%d/%d",
            day, missing_weather, remaining_slots, missing_pv, remaining_slots,
            missing_observations, elapsed_slots,
        )
    reasons = []
    if missing_weather:
        reasons.append("incomplete_weather_forecast")
    if missing_pv:
        reasons.append("incomplete_pv_forecast")
    if reasons:
        return None, ",".join(reasons)

    if elapsed_slots == 0:
        return [future for _, _, future in portions], None

    # A cold start may have neither history nor a saved forecast for some elapsed time.
    # Estimate only that elapsed portion from the same day's available inputs.
    means = []
    for i in range(len(FEATURES)):
        available = [(value, fraction) for elapsed, observed, future in portions
                     for value, fraction in ((observed[i], elapsed), (future[i], 1 - elapsed))
                     if value is not None]
        duration = sum(fraction for _, fraction in available)
        if not duration:
            return None, "incomplete_observations"
        means.append(sum(value * fraction for value, fraction in available) / duration)

    observations = []
    for elapsed, observed, future in portions:
        if elapsed == 0:
            observations.append(future)
        else:
            past = tuple(value if value is not None else mean for value, mean in zip(observed, means))
            observations.append(past if elapsed == 1 else
                                tuple(elapsed * a + (1 - elapsed) * b for a, b in zip(past, future)))
    return observations, None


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
        self.saved_forecast = {}
        self.saved_slot_modes = {}

    def refresh_training(self, client, entities, today, tz, now):
        key = (tz.key, tuple(entities.items()))
        if key != self.training_key:
            self.training_key = key
            self.completed_days.clear()
            self.rolling_days.clear()
        requested = [today - timedelta(days=age) for age in range(TRAINING_DAYS, 0, -1)]
        requested_days = set(requested)
        for cache in (self.completed_days, self.rolling_days):
            for day in cache.keys() - requested_days:
                del cache[day]
        pending = [day for day in requested if day not in self.completed_days]
        reason = None
        rejected = {}
        if pending:
            start = hour_start(midnight(pending[0], tz)) - HOUR
            last_midnight = midnight(pending[-1] + timedelta(days=1), tz)
            end = min(hour_start(now), hour_start(last_midnight + HOUR - timedelta(microseconds=1)))
            try:
                raw = client.get_hourly_statistics(entities.values(), start, end)
            except RuntimeError as exc:
                LOG.warning("ASHP CH hourly Recorder statistics request failed: %s", exc)
                reason = "training_statistics_unavailable"
                rejected = {day.isoformat(): {"reason": reason} for day in pending}
            else:
                series = hourly_values(raw, entities, now)
                for day in pending:
                    sample, rolling_sample, rejection = statistics_day(series, day, tz)
                    if rolling_sample is not None:
                        self.rolling_days[day] = rolling_sample
                    if sample is not None:
                        self.completed_days[day] = sample
                    else:
                        rejected[day.isoformat()] = rejection
        recent = [self.rolling_days.get(day) for day in requested[-7:]]
        rolling = None
        if all(d is not None for d in recent):
            degree_days = sum(d[1] for d in recent)
            if degree_days > 0:
                rolling = sum(d[0] for d in recent) / degree_days
        training = [self.completed_days[day] for day in requested if day in self.completed_days]
        return training, rolling, {"ch_training_source": "recorder_hourly_statistics",
                                   "ch_heat_cop_training_days": len(training),
                                   "ch_training_rejected_days": rejected}, reason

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
        training, rolling, training_diagnostics, training_reason = self.refresh_training(client, entities, today, tz, now)
        model, reason = fit(training)
        if model is None:
            return forecast, {"model": FALLBACK, "ch_fallback_reason": training_reason or reason,
                              **training_diagnostics}, rolling
        try:
            attrs = client.get_state(cfg.weather_entity).get("attributes", {})
        except HomeAssistantUnavailable:
            raise
        except RuntimeError as exc:
            LOG.warning("ASHP CH weather forecast metadata unavailable: %s", exc)
            attrs = {}
        wind_scale = unit_scale(attrs.get("wind_speed_unit"), "wind")
        temp, wind = weather_points(client.provider_weather, wind_scale)
        if unit_scale(attrs.get("temperature_unit"), "temperature") is None:
            temp = {}
        pv = solcast_slots(client, cfg, now, tz)
        day_start = midnight(today, tz)
        self.saved_forecast = {at: values for at, values in self.saved_forecast.items() if at >= day_start}
        try:
            past = read_history(client, {k: entities[k] for k in ("temperature", "wind", "pv")},
                                day_start - HOUR, now)
        except RuntimeError:
            past = {}
        output = [dict(row) for row in forecast]
        by_time = {stamp(row["start"]): row for row in output}
        self.saved_slot_modes = {at: mode for at, mode in self.saved_slot_modes.items()
                                 if day_start <= at < now}
        self.saved_slot_modes.update(
            (at, (row["heating_mode"] == "winter", row["dhw_active"]))
            for at, row in by_time.items()
        )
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
            observations, reason = daily_inputs(day, starts, step, now, past, temp, wind, pv, self.saved_forecast)
            if reason:
                entry["fallback_reason"] = reason
                continue
            summary = summarize(day, observations, step)
            if summary is None:
                entry["fallback_reason"] = "invalid_daily_inputs"
                continue
            heat = sum(a * b for a, b in zip(model[0], summary.features))
            cop = model[1][0] + model[1][1] * summary.temperature
            if not math.isfinite(heat) or not MIN_COP <= cop <= MAX_COP:
                entry["fallback_reason"] = "implausible_daily_heat_or_cop"
                continue
            weights = []
            heating = observations[0][0] <= cfg.winter_mode_below_c
            for at, (temperature, _, _) in zip(starts, observations):
                if at in self.saved_slot_modes:
                    heating, dhw_active = self.saved_slot_modes[at]
                    enabled = heating and not dhw_active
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
            "ch_fallback_reason": ",".join(sorted({
                reason for entry in daily.values() for reason in entry.get("fallback_reason", "").split(",") if reason
            })) or None,
            **training_diagnostics,
            "ch_daily_models": daily,
            "ch_recovery_enabled": False,
        }, rolling
