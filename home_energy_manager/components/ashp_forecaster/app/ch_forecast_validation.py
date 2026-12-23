from __future__ import annotations

import json
import math
import sqlite3
from datetime import datetime, timedelta
from typing import Any, Callable, Iterable

from temperature_bias import temperature_bands

HORIZON_BUCKETS = (
    ("0_6h", 0.0, 6.0, 3.0),
    ("6_12h", 6.0, 12.0, 9.0),
    ("12_24h", 12.0, 24.0, 18.0),
    ("24_36h", 24.0, 36.0, 30.0),
    ("36_48h", 36.0, 48.000001, 42.0),
)
DEFAULT_WINDOW_DAYS = 30
DEFAULT_LOOKBACK_HOURS = 72
OBSERVATIONAL_SAMPLES = 12
OBSERVATIONAL_DAYS = 2
RELIABLE_SAMPLES = 48
RELIABLE_DAYS = 3
BASELINE_TABLE = "ch_forecast_observations"
BAND_ADJUSTED_TABLE = "ch_forecast_band_adjusted_observations"
DEGREE_DAY_TABLE = "ch_forecast_degree_day_observations"
ROLLING_DEGREE_DAY_TABLE = "ch_forecast_rolling_degree_day_observations"


def record_model_diagnostics(db, issued_at, diagnostics):
    """Retain the daily model inputs and fallback decisions available at issuance."""
    with db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS ch_forecast_model_issues (
                issued_at TEXT PRIMARY KEY,
                diagnostics TEXT NOT NULL
            )
        """)
        db.execute("INSERT OR IGNORE INTO ch_forecast_model_issues VALUES (?,?)",
                   (_iso(issued_at), json.dumps(diagnostics, allow_nan=False)))
        db.execute("DELETE FROM ch_forecast_model_issues WHERE issued_at < ?",
                   (_iso(issued_at - timedelta(days=DEFAULT_WINDOW_DAYS + 2)),))


def _table_name(table: str) -> str:
    if table not in {BASELINE_TABLE, BAND_ADJUSTED_TABLE, DEGREE_DAY_TABLE, ROLLING_DEGREE_DAY_TABLE}:
        raise ValueError(f"unsupported CH forecast validation table: {table}")
    return table


def _iso(value: datetime) -> str:
    if value.tzinfo is None:
        raise ValueError("CH forecast validation timestamps must be timezone-aware")
    return value.isoformat()


def _parse_dt(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def ensure_schema(db: sqlite3.Connection, table: str = BASELINE_TABLE) -> None:
    table = _table_name(table)
    db.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {table} (
            issued_at TEXT NOT NULL,
            target_start TEXT NOT NULL,
            target_end TEXT NOT NULL,
            horizon_hours REAL NOT NULL,
            forecast_ch_kwh REAL NOT NULL,
            forecast_temperature_c REAL,
            forecast_degree_days REAL,
            coefficient_kwh_per_dd REAL,
            forecast_heating_mode TEXT,
            forecast_heating_enabled INTEGER NOT NULL,
            dhw_active INTEGER,
            winter_mode_below_c REAL,
            summer_mode_above_c REAL,
            forecast_status TEXT NOT NULL,
            actual_ch_kwh REAL,
            actual_mean_temperature_c REAL,
            error_kwh REAL,
            completed_at TEXT,
            data_quality TEXT,
            ch_model TEXT,
            recovery_window TEXT,
            PRIMARY KEY (issued_at, target_start)
        )
        """
    )
    db.execute(
        f"CREATE INDEX IF NOT EXISTS idx_{table}_target "
        f"ON {table}(target_start, target_end)"
    )
    db.execute(
        f"CREATE INDEX IF NOT EXISTS idx_{table}_pending "
        f"ON {table}(actual_ch_kwh, target_end)"
    )
    columns = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
    for name in ("ch_model", "recovery_window"):
        if name not in columns:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {name} TEXT")
    db.commit()


def record_published_forecast(
    db: sqlite3.Connection,
    *,
    issued_at: datetime,
    forecast: Iterable[dict[str, Any]],
    interval_minutes: int,
    coefficient_kwh_per_dd: float | None,
    winter_mode_below_c: float | None,
    summer_mode_above_c: float | None,
    forecast_status: str,
    table: str = BASELINE_TABLE,
    active_slot: bool = False,
    model_labels: dict | None = None,
    recovery_windows: dict | None = None,
) -> int:
    table = _table_name(table)
    ensure_schema(db, table)
    if issued_at.tzinfo is None:
        raise ValueError("issued_at must be timezone-aware")
    interval = timedelta(minutes=max(1, int(interval_minutes)))
    issued = _iso(issued_at)
    rows: list[tuple[Any, ...]] = []
    for slot in forecast:
        try:
            start = _parse_dt(str(slot["start"]))
            ch_kwh = float(slot["ch_kwh"])
        except (KeyError, TypeError, ValueError):
            continue
        if start.tzinfo is None or not math.isfinite(ch_kwh):
            continue
        horizon = (start - issued_at).total_seconds() / 3600.0
        end = start + interval
        if horizon < 0 and (not active_slot or end <= issued_at):
            continue
        def finite_or_none(value: Any) -> float | None:
            try:
                number = float(value)
            except (TypeError, ValueError):
                return None
            return number if math.isfinite(number) else None

        rows.append(
            (
                issued,
                _iso(start),
                _iso(end),
                horizon,
                ch_kwh,
                finite_or_none(slot.get("temperature_c")),
                finite_or_none(slot.get("degree_days")),
                finite_or_none(coefficient_kwh_per_dd),
                str(slot.get("heating_mode") or ""),
                int(bool(slot.get("heating_enabled"))),
                None if slot.get("dhw_active") is None else int(bool(slot.get("dhw_active"))),
                finite_or_none(winter_mode_below_c),
                finite_or_none(summer_mode_above_c),
                str(forecast_status),
                (model_labels or {}).get(_iso(start)),
                (recovery_windows or {}).get(_iso(start)),
            )
        )
    if not rows:
        return 0
    before = db.total_changes
    with db:
        db.executemany(
            f"""
            INSERT OR IGNORE INTO {table}(
                issued_at,target_start,target_end,horizon_hours,forecast_ch_kwh,
                forecast_temperature_c,forecast_degree_days,coefficient_kwh_per_dd,
                forecast_heating_mode,forecast_heating_enabled,dhw_active,
                winter_mode_below_c,summer_mode_above_c,forecast_status,ch_model,recovery_window
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            rows,
        )
    return db.total_changes - before


def _numeric_history(history: list[dict[str, Any]]) -> list[tuple[datetime, float]]:
    out: list[tuple[datetime, float]] = []
    for row in history:
        try:
            value = float(row["state"])
            stamp = _parse_dt(str(row.get("last_changed") or row.get("last_updated")))
        except (KeyError, TypeError, ValueError):
            continue
        if math.isfinite(value):
            out.append((stamp, value))
    out.sort(key=lambda item: item[0])
    return out


def _value_at_or_before(series: list[tuple[datetime, float]], at: datetime) -> float | None:
    latest: float | None = None
    for stamp, value in series:
        if stamp <= at:
            latest = value
        else:
            break
    return latest


def _energy_delta_strict(series: list[tuple[datetime, float]], start: datetime, end: datetime) -> tuple[float | None, str]:
    start_value = _value_at_or_before(series, start)
    end_value = _value_at_or_before(series, end)
    if start_value is None or end_value is None:
        return None, "missing_energy_history"
    points = [(stamp, value) for stamp, value in series if start < stamp <= end]
    previous = start_value
    total = 0.0
    for _, value in points + [(end, end_value)]:
        delta = value - previous
        if delta < -1e-6:
            return None, "energy_counter_reset"
        if delta > 0:
            total += delta
        previous = value
    return total, "complete"


def _time_weighted_mean(series: list[tuple[datetime, float]], start: datetime, end: datetime) -> float | None:
    current = _value_at_or_before(series, start)
    if current is None:
        return None
    cursor = start
    weighted = 0.0
    seconds = 0.0
    for stamp, value in series:
        if stamp <= start:
            continue
        if stamp >= end:
            break
        span = (stamp - cursor).total_seconds()
        weighted += current * span
        seconds += span
        current = value
        cursor = stamp
    span = (end - cursor).total_seconds()
    weighted += current * span
    seconds += span
    return weighted / seconds if seconds > 0 else None


def complete_pending_actuals(
    db: sqlite3.Connection,
    *,
    get_history: Callable[[str, datetime, datetime], list[dict[str, Any]]],
    ch_energy_entity: str,
    outdoor_temperature_entity: str,
    now: datetime,
    lookback_hours: int = DEFAULT_LOOKBACK_HOURS,
    tables: tuple[str, ...] = (BASELINE_TABLE,),
) -> tuple[int, int, int]:
    tables = tuple(_table_name(table) for table in tables)
    for table in tables:
        ensure_schema(db, table)
    earliest = now - timedelta(hours=max(1, int(lookback_hours)))
    rows = []
    for table in tables:
        rows.extend(db.execute(
            f"""
            SELECT DISTINCT target_start,target_end
            FROM {table}
            WHERE actual_ch_kwh IS NULL
              AND completed_at IS NULL
              AND target_end <= ?
              AND target_end >= ?
            """,
            (_iso(now), _iso(earliest)),
        ).fetchall())
    rows = sorted(set(rows), key=lambda row: row[0])
    if not rows:
        return 0, 0, 0

    slots = [(_parse_dt(str(start)), _parse_dt(str(end))) for start, end in rows]
    history_start = min(start for start, _ in slots) - timedelta(minutes=10)
    history_end = max(end for _, end in slots)
    energy = _numeric_history(get_history(ch_energy_entity, history_start, history_end))
    temperature = _numeric_history(get_history(outdoor_temperature_entity, history_start, history_end))

    completed = invalid = missing = 0
    with db:
        for start, end in slots:
            actual_kwh, quality = _energy_delta_strict(energy, start, end)
            actual_temp = _time_weighted_mean(temperature, start, end)
            if actual_kwh is None:
                if quality == "energy_counter_reset":
                    invalid += 1
                    for table in tables:
                        db.execute(
                            f"""
                            UPDATE {table}
                            SET completed_at=?, data_quality=?
                            WHERE target_start=? AND actual_ch_kwh IS NULL AND completed_at IS NULL
                            """,
                            (_iso(now), quality, _iso(start)),
                        )
                else:
                    missing += 1
                continue
            if actual_temp is None:
                missing += 1
                continue
            before = db.total_changes
            for table in tables:
                db.execute(
                    f"""
                    UPDATE {table}
                    SET actual_ch_kwh=?,
                        actual_mean_temperature_c=?,
                        error_kwh=forecast_ch_kwh-?,
                        completed_at=?,
                        data_quality='complete'
                    WHERE target_start=? AND actual_ch_kwh IS NULL AND completed_at IS NULL
                    """,
                    (actual_kwh, actual_temp, actual_kwh, _iso(now), _iso(start)),
                )
                completed += db.total_changes - before
                before = db.total_changes
    return completed, invalid, missing


def _latest_per_target(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Select the newest issued forecast for each realised target slot."""
    selected: dict[str, dict[str, Any]] = {}
    for row in rows:
        target = str(row["target"])
        current = selected.get(target)
        if current is None or (
            float(row["horizon"]),
            str(row["issued"]),
        ) < (
            float(current["horizon"]),
            str(current["issued"]),
        ):
            selected[target] = row
    return sorted(selected.values(), key=lambda row: (str(row["target"]), str(row["issued"])))


def _one_per_target_for_horizon(
    rows: list[dict[str, Any]],
    *,
    lower: float,
    upper: float,
    checkpoint: float,
) -> tuple[list[dict[str, Any]], int]:
    """Select one representative issued forecast per target within a horizon bucket."""
    bucket = [row for row in rows if float(row["horizon"]) >= lower and float(row["horizon"]) < upper]
    selected: dict[str, dict[str, Any]] = {}
    for row in bucket:
        target = str(row["target"])
        current = selected.get(target)
        candidate_key = (
            abs(float(row["horizon"]) - checkpoint),
            float(row["horizon"]),
            str(row["issued"]),
        )
        if current is None:
            selected[target] = row
            continue
        current_key = (
            abs(float(current["horizon"]) - checkpoint),
            float(current["horizon"]),
            str(current["issued"]),
        )
        if candidate_key < current_key:
            selected[target] = row
    return (
        sorted(selected.values(), key=lambda row: (str(row["target"]), str(row["issued"]))),
        len(bucket),
    )


def _metrics(rows: list[dict[str, Any]]) -> dict[str, Any]:
    if not rows:
        return {
            "samples": 0,
            "distinct_days": 0,
            "forecast_kwh": 0.0,
            "actual_kwh": 0.0,
            "mean_bias_kwh": None,
            "mae_kwh": None,
            "rmse_kwh": None,
            "wape_pct": None,
        }
    errors = [float(row["error"]) for row in rows]
    actual = [float(row["actual"]) for row in rows]
    forecast = [float(row["forecast"]) for row in rows]
    actual_sum = sum(actual)
    return {
        "samples": len(rows),
        "distinct_days": len({row["day"] for row in rows}),
        "forecast_kwh": sum(forecast),
        "actual_kwh": actual_sum,
        "mean_bias_kwh": sum(errors) / len(errors),
        "mae_kwh": sum(abs(value) for value in errors) / len(errors),
        "rmse_kwh": math.sqrt(sum(value * value for value in errors) / len(errors)),
        "wape_pct": (sum(abs(value) for value in errors) / actual_sum * 100.0) if actual_sum > 1e-9 else None,
    }


def _evidence(samples: int, days: int) -> str:
    if samples >= RELIABLE_SAMPLES and days >= RELIABLE_DAYS:
        return "reliable"
    if samples >= OBSERVATIONAL_SAMPLES and days >= OBSERVATIONAL_DAYS:
        return "observational"
    return "insufficient"


def matched_model_summary(db: sqlite3.Connection, *, now: datetime) -> dict[str, Any]:
    """Score the common issue/target pairs for all three CH forecasts."""
    for table in (BASELINE_TABLE, DEGREE_DAY_TABLE, ROLLING_DEGREE_DAY_TABLE):
        ensure_schema(db, table)
    raw = db.execute(f"""
        SELECT a.issued_at,a.target_start,a.target_end,a.horizon_hours,a.actual_ch_kwh,
               a.forecast_ch_kwh,d.forecast_ch_kwh,r.forecast_ch_kwh,a.ch_model,a.recovery_window
        FROM {BASELINE_TABLE} a
        JOIN {DEGREE_DAY_TABLE} d USING (issued_at,target_start)
        JOIN {ROLLING_DEGREE_DAY_TABLE} r USING (issued_at,target_start)
        WHERE a.actual_ch_kwh IS NOT NULL AND a.data_quality='complete'
          AND a.completed_at >= ? AND a.completed_at <= ?
    """, (_iso(now - timedelta(days=DEFAULT_WINDOW_DAYS)), _iso(now))).fetchall()
    rows = [
        {"issued": issue, "target": start, "end": end, "horizon": lead, "actual": actual,
         "forecasts": (active, old, rolling), "model": model, "recovery": recovery,
         "day": _parse_dt(start).astimezone(now.tzinfo).date()}
        for issue, start, end, lead, actual, active, old, rolling, model, recovery in raw
    ]
    variants = ("active", "production_degree_day", "rolling_seven_day")
    buckets = (("active_slot", -0.5, 0.0, -0.25), *HORIZON_BUCKETS)
    result = {}
    for name, lower, upper, checkpoint in buckets:
        selected, count = _one_per_target_for_horizon(rows, lower=lower, upper=upper, checkpoint=checkpoint)
        recovery_windows = {}
        for row in selected:
            if row["recovery"] is not None:
                recovery_windows.setdefault(row["recovery"], []).append(row)
        complete_recoveries = [group for group in recovery_windows.values() if len(group) == 6]
        scores = {}
        for i, variant in enumerate(variants):
            errors = [r["forecasts"][i] - r["actual"] for r in selected]
            recovery_errors = [
                abs(sum(r["forecasts"][i] - r["actual"] for r in group)) for group in complete_recoveries
            ]
            scores[variant] = {
                "forecast_kwh": round(sum(r["forecasts"][i] for r in selected), 4),
                "total_bias_kwh": round(sum(errors), 4) if errors else None,
                "half_hour_mae_kwh": round(sum(map(abs, errors)) / len(errors), 4) if errors else None,
                "recovery_mae_kwh": round(sum(recovery_errors) / len(recovery_errors), 4) if recovery_errors else None,
            }
        result[name] = {
            "raw_observations": count, "matched_slots": len(selected),
            "heat_cop_slots": sum(r["model"] == "heat_demand_divided_by_cop" for r in selected),
            "recovery_windows": len(complete_recoveries),
            "actual_kwh": round(sum(r["actual"] for r in selected), 4), "models": scores,
        }
    issued_days = {}
    for row in rows:
        if row["horizon"] >= 0:
            issued_days.setdefault((row["day"], row["issued"]), []).append(row)
    daily_buckets = (("day_start_0_6h", 0, 6, 3), ("day_start_6_24h", 6, 24, 15))
    daily_groups = {name: {} for name, *_ in daily_buckets}
    for (day, issue), group in issued_days.items():
        start = datetime.combine(day, datetime.min.time(), tzinfo=now.tzinfo).timestamp()
        end = datetime.combine(day + timedelta(days=1), datetime.min.time(), tzinfo=now.tzinfo).timestamp()
        lead = (start - _parse_dt(issue).timestamp()) / 3600
        bucket = next(((name, checkpoint) for name, lower, upper, checkpoint in daily_buckets
                       if lower <= lead < upper), None)
        if bucket is None:
            continue
        spans = sorted((_parse_dt(r["target"]).timestamp(), _parse_dt(r["end"]).timestamp()) for r in group)
        if spans[0][0] != start or spans[-1][1] != end or any(a[1] != b[0] for a, b in zip(spans, spans[1:])):
            continue
        name, checkpoint = bucket
        rank = (abs(lead - checkpoint), lead, issue)
        existing = daily_groups[name].get(day)
        if existing is None or rank < existing[0]:
            daily_groups[name][day] = (rank, group)
    daily = {}
    for name, chosen in daily_groups.items():
        groups = [group for _, group in chosen.values()]
        model_scores = {}
        for i, variant in enumerate(variants):
            errors = [sum(r["forecasts"][i] - r["actual"] for r in group) for group in groups]
            model_scores[variant] = {
                "total_bias_kwh": round(sum(errors), 4) if errors else None,
                "daily_mae_kwh": round(sum(map(abs, errors)) / len(errors), 4) if errors else None,
            }
        daily[name] = {"complete_days": len(groups), "models": model_scores}
    return {"matched_slots": len({r["target"] for r in rows}), "error_definition": "forecast_minus_actual",
            "horizons": result, "daily": daily}


def accuracy_summary(
    db: sqlite3.Connection,
    *,
    now: datetime,
    winter_threshold_c: float,
    window_days: int = DEFAULT_WINDOW_DAYS,
    max_horizon_hours: float = 48.0,
    table: str = BASELINE_TABLE,
    window_start: datetime | None = None,
) -> dict[str, Any]:
    table = _table_name(table)
    ensure_schema(db, table)
    cutoff = window_start or now - timedelta(days=max(1, int(window_days)))
    raw = db.execute(
        f"""
        SELECT issued_at,target_start,horizon_hours,forecast_ch_kwh,actual_ch_kwh,
               error_kwh,actual_mean_temperature_c,forecast_heating_enabled,
               coefficient_kwh_per_dd,forecast_status
        FROM {table}
        WHERE data_quality='complete'
          AND actual_ch_kwh IS NOT NULL
          AND error_kwh IS NOT NULL
          AND completed_at >= ?
          AND completed_at <= ?
          AND horizon_hours >= 0
          AND horizon_hours <= ?
        ORDER BY completed_at,issued_at,target_start
        """,
        (_iso(cutoff), _iso(now), float(max_horizon_hours)),
    ).fetchall()

    rows: list[dict[str, Any]] = []
    for issued, target, horizon, forecast, actual, error, temp, heating_enabled, coefficient, status in raw:
        try:
            values = [float(horizon), float(forecast), float(actual), float(error), float(temp)]
        except (TypeError, ValueError):
            continue
        if not all(math.isfinite(v) for v in values):
            continue
        rows.append(
            {
                "issued": str(issued),
                "target": str(target),
                "horizon": values[0],
                "forecast": values[1],
                "actual": values[2],
                "error": values[3],
                "temperature": values[4],
                "heating_enabled": bool(heating_enabled),
                "coefficient": None if coefficient is None else float(coefficient),
                "status": str(status),
                "day": _parse_dt(str(target)).date().isoformat(),
            }
        )

    scored_rows = _latest_per_target(rows)
    overall = _metrics(scored_rows)
    overall["raw_observations"] = len(rows)

    horizons: dict[str, Any] = {}
    for name, lower, upper, checkpoint in HORIZON_BUCKETS:
        selected, raw_count = _one_per_target_for_horizon(
            rows,
            lower=lower,
            upper=upper,
            checkpoint=checkpoint,
        )
        result = _metrics(selected)
        result["raw_observations"] = raw_count
        result["checkpoint_hours"] = checkpoint
        horizons[name] = result

    bands: dict[str, Any] = {}
    for name, lower, upper in temperature_bands(float(winter_threshold_c)):
        selected = [
            row for row in scored_rows
            if (lower is None or row["temperature"] >= lower)
            and (upper is None or row["temperature"] < upper)
        ]
        raw_band = [
            row for row in rows
            if (lower is None or row["temperature"] >= lower)
            and (upper is None or row["temperature"] < upper)
        ]
        result = _metrics(selected)
        result.update({
            "raw_observations": len(raw_band),
            "lower_c": lower,
            "upper_c": upper,
            "evidence": _evidence(result["samples"], result["distinct_days"]),
        })
        bands[name] = result

    heating_rows = [row for row in scored_rows if row["heating_enabled"]]
    heating = _metrics(heating_rows)
    heating["raw_observations"] = sum(1 for row in rows if row["heating_enabled"])
    heating["evidence"] = _evidence(heating["samples"], heating["distinct_days"])
    heating["definition"] = "latest_forecast_before_target_start_with_heating_enabled"

    return {
        "window_days": max(1, int(window_days)),
        "window_start": _iso(cutoff),
        "window_end": _iso(now),
        "error_definition": "forecast_minus_actual",
        "selection_definition": "latest_forecast_per_target_for_headline_checkpoint_per_target_for_horizons",
        "raw_observations": len(rows),
        "overall": overall,
        "horizons": horizons,
        "temperature_analysis": {
            "winter_threshold_c": float(winter_threshold_c),
            "bands": bands,
        },
        "heating_active": heating,
        "oldest_target": scored_rows[0]["target"] if scored_rows else None,
        "newest_target": scored_rows[-1]["target"] if scored_rows else None,
    }
