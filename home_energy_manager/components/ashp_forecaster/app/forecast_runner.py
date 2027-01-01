#!/usr/bin/env python3
"""Production ASHP forecaster entrypoint with guaranteed configured horizon.

The learned thermal DHW forecast is the only DHW production path. If its horizon is
unavailable or invalid, CH still publishes from a degraded run while DHW is marked
explicitly unavailable rather than replaced by a fabricated or legacy value.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import main as legacy
from active_dd_training import build_training as build_active_dd_training
from ashp_database import DB_STARTUP_RETRY_SECONDS, is_database_locked
from ch_schedule import capture as capture_ch_schedule, publish_models as publish_ch_models, state_for
from common.forecast_slots import production_slot_start
from ch_heat_cop import HeatCopForecaster
from ha_errors import HomeAssistantUnavailable
from ch_forecast_validation import (
    BAND_ADJUSTED_TABLE,
    BASELINE_TABLE,
    DEGREE_DAY_TABLE,
    ROLLING_DEGREE_DAY_TABLE,
    accuracy_summary as ch_accuracy_summary,
    complete_pending_actuals as complete_pending_ch_actuals,
    ensure_schema as ensure_ch_validation_schema,
    record_published_forecast,
    record_model_diagnostics,
    matched_model_summary,
)
from dhw_production_selector import SelectionResult, select_dhw_forecast
from temperature_bias import temperature_shadow_analysis
from weather_observations import (
    complete_pending_actuals,
    ensure_schema,
    raw_forecast_scores,
    record_forecast_snapshot,
    shadow_weather_calibration,
)

LOG = logging.getLogger("ashp_forecast")
SOURCE_ENTITY = "sensor.ashp_dhw_production_source"
HEALTH_ENTITY = "sensor.ashp_forecast_health"
WEATHER_SCORE_ENTITY = "sensor.ashp_weather_raw_mae"
CH_SCORE_ENTITY = "sensor.ashp_ch_forecast_mae"
CH_BAND_ADJUSTED_SCORE_ENTITY = "sensor.ashp_ch_band_adjusted_forecast_mae"
CH_COMPARISON_ENTITY = "sensor.ashp_ch_model_comparison"
THERMAL_REFRESH_WAIT_SECONDS = 8.0
THERMAL_REFRESH_POLL_SECONDS = 0.25


class DHWProductionUnavailable(RuntimeError):
    """Raised when authoritative thermal DHW cannot provide the production horizon."""


def _recovery_windows(forecast, schedule, tz):
    """Label recovery for validation without changing the published slot weights."""
    if not schedule or not forecast:
        return {}
    step = timedelta(minutes=30)
    start = legacy.parse_dt(forecast[0]["start"]).astimezone(timezone.utc)
    last = legacy.parse_dt(forecast[-1]["start"]).astimezone(timezone.utc)
    cursor = start - timedelta(hours=7)
    setback_slots = 0
    recovery_start = None
    windows = {}
    while cursor <= last:
        local = cursor.astimezone(tz)
        if state_for(schedule, local) == 0:
            setback_slots += 1
            recovery_start = None
        else:
            if setback_slots >= 8:
                recovery_start = cursor
            setback_slots = 0
            if cursor >= start and recovery_start is not None and cursor - recovery_start < timedelta(hours=3):
                windows[local.isoformat()] = recovery_start.isoformat()
        cursor += step
    return windows


def _fallback_timezone_name() -> str:
    candidate = str(os.environ.get("TZ") or "UTC").strip() or "UTC"
    try:
        ZoneInfo(candidate)
    except ZoneInfoNotFoundError:
        LOG.warning("Invalid TZ environment value %r; falling back to UTC", candidate)
        return "UTC"
    return candidate


def _timezone_name(client: legacy.HAClient) -> str:
    fallback = _fallback_timezone_name()
    try:
        ha_cfg = client.get_config()
    except Exception as exc:
        LOG.warning("Could not read Home Assistant timezone during startup; using add-on timezone %s: %s", fallback, exc)
        return fallback
    candidate = str((ha_cfg or {}).get("time_zone") or fallback).strip() or fallback
    try:
        ZoneInfo(candidate)
    except ZoneInfoNotFoundError:
        LOG.warning("Home Assistant returned invalid timezone %r; using %s", candidate, fallback)
        return fallback
    return candidate


class HorizonHAClient(legacy.HAClient):
    def __init__(self, token: str, *, forecast_hours: int, timezone_name: str):
        super().__init__(token)
        self.forecast_hours = max(1, int(forecast_hours))
        self.tz = ZoneInfo(timezone_name)
        self.weather_observation_db = None
        self.ch_validation_db = None
        self.ch_forecast_interval_minutes = 30
        self.heat_cop = HeatCopForecaster()
        self.provider_weather = []
        self.ch_issue = None

    def select_ch_model(self, cfg, forecast, tz):
        issued = datetime.now(tz)
        active, diagnostics, rolling = self.heat_cop.apply(self, cfg, forecast, tz, issued)
        self.ch_issue = (issued, forecast, rolling)
        return active, diagnostics

    def set_sensor(self, entity_id: str, state, attributes: dict) -> None:
        super().set_sensor(entity_id, state, attributes)
        table_by_entity = {
            "sensor.ashp_forecast_next_48h": BASELINE_TABLE,
            "sensor.ashp_forecast_band_adjusted_next_48h": BAND_ADJUSTED_TABLE,
        }
        table = table_by_entity.get(entity_id)
        if table is None:
            return
        validation_db = getattr(self, "ch_validation_db", None)
        forecast = attributes.get("forecast") if isinstance(attributes, dict) else None
        if validation_db is None or not isinstance(forecast, list):
            return
        try:
            comparison = getattr(self, "ch_issue", None) if table == BASELINE_TABLE else None
            issued = comparison[0] if comparison else datetime.now(self.tz)
            daily = attributes.get("ch_daily_models", {})
            labels = {
                slot["start"]: daily.get(slot["start"][:10], {}).get("model", attributes.get("model"))
                for slot in forecast
            } if comparison else None
            stored = record_published_forecast(
                validation_db,
                issued_at=issued,
                forecast=forecast,
                interval_minutes=int(getattr(self, "ch_forecast_interval_minutes", 30)),
                coefficient_kwh_per_dd=attributes.get("kwh_per_degree_day"),
                winter_mode_below_c=attributes.get("winter_mode_below_c"),
                summer_mode_above_c=attributes.get("summer_mode_above_c"),
                forecast_status=str(attributes.get("aggregate_status") or "healthy"),
                table=table,
                active_slot=comparison is not None,
                model_labels=labels,
                recovery_windows=_recovery_windows(forecast, getattr(self, "ch_schedule_bits", None), self.tz)
                if comparison else None,
            )
            if comparison:
                _, degree_day, rolling = comparison
                self.ch_issue = None
                record_model_diagnostics(validation_db, issued, {
                    key: attributes[key] for key in (
                        "model", "ch_fallback_reason", "ch_daily_models", "ch_heat_cop_training_days",
                        "ch_training_source", "ch_training_rejected_days",
                    ) if key in attributes
                })
                variants = [(DEGREE_DAY_TABLE, degree_day)]
                if rolling is not None:
                    variants.append((ROLLING_DEGREE_DAY_TABLE, [
                        {**slot, "ch_kwh": round(float(slot["degree_days"]) * rolling, 4)
                         if slot["heating_enabled"] else 0.0}
                        for slot in degree_day
                    ]))
                for variant, slots in variants:
                    record_published_forecast(
                        validation_db, issued_at=issued, forecast=slots,
                        interval_minutes=self.ch_forecast_interval_minutes,
                        coefficient_kwh_per_dd=rolling if variant == ROLLING_DEGREE_DAY_TABLE
                        else attributes.get("kwh_per_degree_day"),
                        winter_mode_below_c=attributes.get("winter_mode_below_c"),
                        summer_mode_above_c=attributes.get("summer_mode_above_c"),
                        forecast_status=str(attributes.get("aggregate_status") or "healthy"),
                        table=variant,
                        active_slot=True,
                    )
            if stored:
                LOG.debug("Stored %d published CH forecast validation rows", stored)
        except Exception as exc:
            LOG.warning("Could not store published CH forecast validation snapshot: %s", exc)

    def get_hourly_weather(self, entity_id: str):
        raw = super().get_hourly_weather(entity_id)
        self.provider_weather = raw
        parsed: list[tuple[datetime, float]] = []
        for row in raw:
            try:
                parsed.append((legacy.parse_dt(str(row["datetime"])).astimezone(self.tz), float(row["temperature"])))
            except (KeyError, TypeError, ValueError):
                continue
        observation_db = getattr(self, "weather_observation_db", None)
        if observation_db is not None and parsed:
            try:
                stored = record_forecast_snapshot(observation_db, issued_at=datetime.now(self.tz), source_entity=entity_id, points=parsed)
                if stored:
                    LOG.debug("Stored %d provider weather forecast observation rows", stored)
            except Exception as exc:
                LOG.warning("Could not store weather forecast observation snapshot: %s", exc)
        if len(parsed) < 2:
            return raw
        parsed.sort(key=lambda item: item[0].astimezone(timezone.utc))
        last_dt, last_temp = parsed[-1]
        required_end = datetime.now(timezone.utc) + timedelta(hours=self.forecast_hours + 2)
        if last_dt.astimezone(timezone.utc) >= required_end:
            return raw
        extended = list(raw)
        cursor = last_dt.astimezone(timezone.utc)
        appended = 0
        while cursor < required_end:
            cursor += timedelta(hours=1)
            extended.append({"datetime": cursor.astimezone(self.tz).isoformat(), "temperature": last_temp})
            appended += 1
        LOG.info("Weather horizon extended by %d hourly points using last temperature %.1f C to guarantee %dh ASHP forecast", appended, last_temp, self.forecast_hours)
        return extended


def _select_dhw_with_refresh_wait(client: legacy.HAClient, store: legacy.Store, cfg, starts) -> SelectionResult:
    max_age_minutes = max(25.0, float(cfg.update_minutes) * 2.0)
    deadline = time.monotonic() + THERMAL_REFRESH_WAIT_SECONDS
    last_error: RuntimeError | None = None
    last_signature: str | None = None
    attempts = 0
    while True:
        attempts += 1
        try:
            result = select_dhw_forecast(store.db, starts, client.get_state, max_age_minutes=max_age_minutes)
            if last_error is not None:
                LOG.info(
                    "DHW thermal alignment recovered: attempts=%d requested_start=%s requested_end=%s selected_slots=%d",
                    attempts,
                    starts[0].isoformat() if starts and hasattr(starts[0], "isoformat") else (str(starts[0]) if starts else "none"),
                    starts[-1].isoformat() if starts and hasattr(starts[-1], "isoformat") else (str(starts[-1]) if starts else "none"),
                    len(result.values),
                )
            else:
                LOG.info(
                    "DHW thermal alignment OK: requested_start=%s requested_end=%s selected_slots=%d",
                    starts[0].isoformat() if starts and hasattr(starts[0], "isoformat") else (str(starts[0]) if starts else "none"),
                    starts[-1].isoformat() if starts and hasattr(starts[-1], "isoformat") else (str(starts[-1]) if starts else "none"),
                    len(result.values),
                )
            return result
        except HomeAssistantUnavailable:
            raise
        except RuntimeError as exc:
            last_error = exc
            signature = str(exc)
            if signature != last_signature:
                LOG.warning("DHW thermal alignment wait: attempt=%d error=%s", attempts, signature)
                last_signature = signature
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                LOG.error("DHW thermal alignment wait expired: attempts=%d last_error=%s", attempts, last_signature or "unknown")
                raise DHWProductionUnavailable(
                    f"DHW thermal production forecast unavailable after {THERMAL_REFRESH_WAIT_SECONDS:.1f}s; "
                    f"attempts={attempts}; last_error={last_signature or 'unknown'}"
                ) from exc
            time.sleep(min(THERMAL_REFRESH_POLL_SECONDS, remaining))


def _publish_dhw_source(client: legacy.HAClient, source: str, reason: str, *, thermal_selected: bool) -> None:
    try:
        client.set_sensor(
            SOURCE_ENTITY,
            source,
            {
                "friendly_name": "ASHP DHW Production Forecast Source",
                "source": source,
                "reason": reason,
                "thermal_selected": thermal_selected,
                "fallback_available": False,
                "last_updated": datetime.now(client.tz).isoformat() if hasattr(client, "tz") else datetime.now().isoformat(),
            },
        )
    except Exception as exc:
        LOG.debug("Could not publish DHW production source diagnostic: %s", exc)


def _install_dhw_selector(client: legacy.HAClient, store: legacy.Store) -> None:
    last_logged: tuple[str, str] | None = None

    def thermal_builder(client_arg, store_arg, cfg_arg, starts):
        del client_arg, store_arg
        nonlocal last_logged
        try:
            result = _select_dhw_with_refresh_wait(client, store, cfg_arg, starts)
        except DHWProductionUnavailable as exc:
            reason = str(exc)
            marker = ("unavailable", reason)
            if marker != last_logged:
                LOG.error("DHW production forecast source=unavailable reason=%s", reason)
                last_logged = marker
            _publish_dhw_source(client, "unavailable", reason, thermal_selected=False)
            raise
        marker = (result.source, result.reason)
        if marker != last_logged:
            LOG.info("DHW production forecast source=%s reason=%s", result.source, result.reason)
            last_logged = marker
        _publish_dhw_source(client, result.source, result.reason, thermal_selected=True)
        return result.values

    legacy.build_dhw_forecast = thermal_builder
    # main.py still contains the pre-thermal historical DHW learner for migration
    # compatibility, but it is no longer part of runtime production.
    legacy.build_dhw_training = lambda *args, **kwargs: 0


def _build_ch_only_forecast(
    client: legacy.HAClient,
    store: legacy.Store,
    cfg,
    coefficient: float,
    tz: ZoneInfo,
) -> list[dict]:
    """Reuse the canonical forecast path while publishing no DHW claim.

    A zero-valued builder is installed only for the duration of the internal CH
    calculation so the existing CH maths runs without DHW priority suppression.
    Those placeholder DHW values are never published: every returned row is
    rewritten with ``dhw_kwh=None`` and ``energy_kwh=None``.
    """
    production_dhw_builder = legacy.build_dhw_forecast
    legacy.build_dhw_forecast = lambda client_arg, store_arg, cfg_arg, starts: [0.0] * len(starts)
    try:
        forecast = legacy.build_forecast(client, store, cfg, coefficient, tz)
    finally:
        legacy.build_dhw_forecast = production_dhw_builder

    for row in forecast:
        row["dhw_active"] = None
        row["dhw_kwh"] = None
        row["energy_kwh"] = None
        row["dhw_status"] = "unavailable"
        row["ch_priority_applied"] = False
    return forecast


def _publish_health(client: legacy.HAClient, state: str, *, ch_status: str, dhw_status: str, reason: str = "") -> None:
    try:
        client.set_sensor(
            HEALTH_ENTITY,
            state,
            {
                "friendly_name": "ASHP Forecast Health",
                "ch_status": ch_status,
                "dhw_status": dhw_status,
                "reason": reason,
                "last_updated": datetime.now(client.tz).isoformat() if hasattr(client, "tz") else datetime.now().isoformat(),
            },
        )
    except Exception as exc:
        LOG.debug("Could not publish ASHP forecast health diagnostic: %s", exc)


def _publish_degraded_ch_forecast(
    client: legacy.HAClient,
    store: legacy.Store,
    cfg,
    tz: ZoneInfo,
    reason: str,
) -> None:
    cfg = legacy.resolve_dynamic_thresholds(client, cfg)
    store.ensure_training_signature(cfg)
    coefficient, training_days, training_slots = legacy.build_training(client, store, cfg, tz)
    forecast = _build_ch_only_forecast(client, store, cfg, coefficient, tz)
    ch_diagnostics = {}
    select_ch_model = getattr(client, "select_ch_model", None)
    if select_ch_model is not None:
        # Allocate using the CH-only representation; keep the published DHW unknown.
        ch_only = [{**row, "dhw_kwh": 0.0} for row in forecast]
        forecast, ch_diagnostics = select_ch_model(cfg, ch_only, tz)
        for row in forecast:
            row["dhw_kwh"] = row["energy_kwh"] = None
    now = datetime.now(tz)
    next_48_end = (now.astimezone(timezone.utc) + timedelta(hours=48)).astimezone(tz)
    midnight = datetime.combine(now.date() + timedelta(days=1), datetime.min.time(), tzinfo=tz)

    def ch_sum(end: datetime) -> float:
        cutoff = end.astimezone(timezone.utc)
        return sum(float(slot["ch_kwh"]) for slot in forecast
                   if legacy.parse_dt(slot["start"]).astimezone(timezone.utc) < cutoff)

    common = {
        "model": "heating_degree_days",
        "base_temperature_c": cfg.base_temperature_c,
        "winter_mode_below_c": cfg.winter_mode_below_c,
        "summer_mode_above_c": cfg.summer_mode_above_c,
        "kwh_per_degree_day": round(coefficient, 4),
        "training_days_used": training_days,
        "training_slots_used": training_slots,
        "aggregate_status": "degraded",
        "ch_status": "fresh",
        "dhw_status": "unavailable",
        "dhw_reason": reason,
        "dhw_fallback_used": False,
        "last_updated": now.isoformat(),
        **ch_diagnostics,
    }

    def unknown_energy_sensor(entity: str, name: str, extra: dict | None = None) -> None:
        attrs = {
            "friendly_name": name,
            "unit_of_measurement": "kWh",
            "device_class": "energy",
            **common,
        }
        if extra:
            attrs.update(extra)
        client.set_sensor(entity, "unknown", attrs)

    unknown_energy_sensor("sensor.ashp_forecast_next_30m", "ASHP Forecast Next 30m")
    unknown_energy_sensor("sensor.ashp_forecast_remaining_today", "ASHP Forecast Remaining Today")
    unknown_energy_sensor("sensor.ashp_forecast_next_24h", "ASHP Forecast Next 24h", {"forecast": forecast})
    unknown_energy_sensor("sensor.ashp_forecast_next_48h", "ASHP Forecast Next 48h", {"forecast": forecast})
    unknown_energy_sensor(
        "sensor.ashp_forecast_band_adjusted_next_30m",
        "ASHP Forecast Band Adjusted Next 30m",
    )
    unknown_energy_sensor(
        "sensor.ashp_forecast_band_adjusted_remaining_today",
        "ASHP Forecast Band Adjusted Remaining Today",
    )
    unknown_energy_sensor(
        "sensor.ashp_forecast_band_adjusted_next_24h",
        "ASHP Forecast Band Adjusted Next 24h",
        {"model_variant": "temperature_band_shadow"},
    )
    unknown_energy_sensor(
        "sensor.ashp_forecast_band_adjusted_next_48h",
        "ASHP Forecast Band Adjusted Next 48h",
        {"model_variant": "temperature_band_shadow"},
    )

    client.set_sensor(
        "sensor.ashp_forecast_ch_next_48h",
        round(ch_sum(next_48_end), 3),
        {
            "friendly_name": "ASHP CH Forecast Next 48h",
            "unit_of_measurement": "kWh",
            "device_class": "energy",
            **common,
            "forecast": forecast,
        },
    )
    unknown_energy_sensor("sensor.ashp_forecast_dhw_next_48h", "ASHP DHW Forecast Next 48h")
    unknown_energy_sensor(
        "sensor.ashp_forecast_band_adjusted_ch_next_48h",
        "ASHP CH Forecast Band Adjusted Next 48h",
        {"model_variant": "temperature_band_shadow"},
    )
    _publish_health(client, "degraded", ch_status="fresh", dhw_status="unavailable", reason=reason)
    LOG.warning(
        "ASHP forecast published degraded: CH fresh, DHW unavailable, forecast_slots=%d, ch_today=%.2f kWh, reason=%s",
        len(forecast), ch_sum(midnight), reason,
    )


def _fmt_metric(value) -> str:
    return "n/a" if value is None else f"{float(value):.3f}"


def _publish_weather_scores(client: HorizonHAClient, store: legacy.Store, cfg, tz: ZoneInfo) -> None:
    try:
        now = datetime.now(tz)
        scores = raw_forecast_scores(store.db)
        calibration = shadow_weather_calibration(store.db, now=now)
        temperature_analysis = temperature_shadow_analysis(
            store.db,
            now=now,
            winter_threshold_c=cfg.winter_mode_below_c,
        )
        overall = scores["overall"]
        state = overall["mae_c"] if overall["mae_c"] is not None else 0.0
        client.set_sensor(
            WEATHER_SCORE_ENTITY,
            round(float(state), 3),
            {
                "friendly_name": "ASHP Weather Raw Forecast MAE",
                "unit_of_measurement": "°C",
                "device_class": "temperature",
                "phase": "temperature_bias_shadow_learning",
                "samples": overall["samples"],
                "mean_bias_c": overall["mean_bias_c"],
                "mae_c": overall["mae_c"],
                "rmse_c": overall["rmse_c"],
                "horizons": scores["horizons"],
                "max_horizon_hours": scores["max_horizon_hours"],
                "error_definition": "actual_minus_forecast",
                "calibration_applied": False,
                "calibration_window_days": calibration["window_days"],
                "calibration_samples": calibration["samples"],
                "calibration_oldest_sample_at": calibration["oldest_sample_at"],
                "calibration_newest_sample_at": calibration["newest_sample_at"],
                "calibration_min_global_samples": calibration["min_global_samples"],
                "calibration_min_horizon_samples": calibration["min_horizon_samples"],
                "calibration_max_abs_bias_c": calibration["max_abs_bias_c"],
                "global_median_bias_c": calibration["global_median_bias_c"],
                "global_bias_usable": calibration["global_bias_usable"],
                "global_shadow_correction_c": calibration["global_correction_c"],
                "raw_window_mae_c": calibration["raw"]["mae_c"],
                "shadow_corrected_mae_c": calibration["shadow_corrected"]["mae_c"],
                "shadow_improvement_pct": calibration["improvement_pct"],
                "shadow_horizons": calibration["horizons"],
                "temperature_analysis": temperature_analysis,
                "last_updated": now.isoformat(),
            },
        )
        if overall["samples"]:
            LOG.info(
                "Weather raw baseline: samples=%d bias=%.3fC MAE=%.3fC RMSE=%.3fC",
                overall["samples"], overall["mean_bias_c"], overall["mae_c"], overall["rmse_c"],
            )
        LOG.info(
            "Weather bias shadow: window=%dd samples=%d oldest=%s newest=%s global_median=%sC usable=%s correction=%sC raw_MAE=%sC shadow_MAE=%sC improvement=%s%% calibration_applied=false",
            calibration["window_days"],
            calibration["samples"],
            calibration["oldest_sample_at"] or "none",
            calibration["newest_sample_at"] or "none",
            _fmt_metric(calibration["global_median_bias_c"]),
            calibration["global_bias_usable"],
            _fmt_metric(calibration["global_correction_c"]),
            _fmt_metric(calibration["raw"]["mae_c"]),
            _fmt_metric(calibration["shadow_corrected"]["mae_c"]),
            _fmt_metric(calibration["improvement_pct"]),
        )
        horizon_log = []
        for name, result in calibration["horizons"].items():
            horizon_log.append(
                f"{name}:n={result['samples']},median={_fmt_metric(result['median_bias_c'])}C,"
                f"correction={_fmt_metric(result['correction_c'])}C,source={result['correction_source']},"
                f"rawMAE={_fmt_metric(result['raw_mae_c'])}C,shadowMAE={_fmt_metric(result['shadow_mae_c'])}C"
            )
        LOG.info("Weather bias shadow horizons: %s", "; ".join(horizon_log))
        heating = temperature_analysis["heating_active"]
        LOG.info(
            "Weather temperature shadow: winter_threshold=%.2fC heating_samples=%d days=%d evidence=%s median=%sC raw_MAE=%sC shadow_MAE=%sC improvement=%s%% calibration_applied=false",
            temperature_analysis["winter_threshold_c"],
            heating["samples"],
            heating["distinct_days"],
            heating["evidence"],
            _fmt_metric(heating["median_bias_c"]),
            _fmt_metric(heating["raw_mae_c"]),
            _fmt_metric(heating["shadow_mae_c"]),
            _fmt_metric(heating["improvement_pct"]),
        )
        band_log = []
        for name, result in temperature_analysis["bands"].items():
            band_log.append(
                f"{name}:n={result['samples']},days={result['distinct_days']},evidence={result['evidence']},"
                f"median={_fmt_metric(result['median_bias_c'])}C,rawMAE={_fmt_metric(result['raw_mae_c'])}C,"
                f"shadowMAE={_fmt_metric(result['shadow_mae_c'])}C"
            )
        LOG.info("Weather temperature shadow bands: %s", "; ".join(band_log))
        candidate = temperature_analysis["candidate_model"]
        LOG.info(
            "Weather temperature shadow model: eligible=%s range=%s..%sC bands=%s train_days=%d holdout_days=%d selected=%s reason=%s baseline_holdout_MAE=%sC candidate_holdout_MAE=%sC improvement=%s%%",
            candidate["eligible"],
            _fmt_metric(candidate["validated_min_c"]),
            _fmt_metric(candidate["validated_max_c"]),
            ",".join(candidate["validated_bands"]) or "none",
            candidate["training_days"],
            candidate["holdout_days"],
            candidate["selected_model"],
            candidate["reason"],
            _fmt_metric(candidate["baseline_holdout_mae_c"]),
            _fmt_metric(candidate["best_candidate_holdout_mae_c"]),
            _fmt_metric(candidate["best_candidate_improvement_pct"]),
        )
    except Exception as exc:
        LOG.warning("Could not publish weather forecast bias diagnostics: %s", exc)


def _publish_ch_scores(client: HorizonHAClient, store: legacy.Store, cfg, tz: ZoneInfo, *, log_summary: bool) -> None:
    try:
        now = datetime.now(tz)
        band_summary = ch_accuracy_summary(
            store.db,
            now=now,
            winter_threshold_c=cfg.winter_mode_below_c,
            table=BAND_ADJUSTED_TABLE,
        )
        shared_start = None
        if band_summary["oldest_target"]:
            shared_start = datetime.fromisoformat(
                band_summary["oldest_target"].replace("Z", "+00:00")
            )
        baseline_summary = ch_accuracy_summary(
            store.db,
            now=now,
            winter_threshold_c=cfg.winter_mode_below_c,
            table=BASELINE_TABLE,
        )
        matched_baseline_summary = (
            ch_accuracy_summary(
                store.db,
                now=now,
                winter_threshold_c=cfg.winter_mode_below_c,
                table=BASELINE_TABLE,
                window_start=shared_start,
            )
            if shared_start is not None
            else baseline_summary
        )
        summaries = (
            (CH_SCORE_ENTITY, "ASHP CH Forecast MAE", baseline_summary, "baseline"),
            (
                CH_BAND_ADJUSTED_SCORE_ENTITY,
                "ASHP CH Band-Adjusted Forecast MAE",
                band_summary,
                "band_adjusted",
            ),
        )
        for entity, name, summary, variant in summaries:
            overall = summary["overall"]
            state = overall["mae_kwh"] if overall["mae_kwh"] is not None else 0.0
            client.set_sensor(
                entity,
                round(float(state), 4),
                {
                    "friendly_name": name,
                    "unit_of_measurement": "kWh",
                    "device_class": "energy",
                    "phase": "issued_forecast_validation",
                    "model_variant": variant,
                    "samples": overall["samples"],
                    "raw_observations": summary["raw_observations"],
                    "distinct_days": overall["distinct_days"],
                    "mean_bias_kwh": overall["mean_bias_kwh"],
                    "mae_kwh": overall["mae_kwh"],
                    "rmse_kwh": overall["rmse_kwh"],
                    "wape_pct": overall["wape_pct"],
                    "evaluated_forecast_kwh": overall["forecast_kwh"],
                    "evaluated_actual_kwh": overall["actual_kwh"],
                    "error_definition": summary["error_definition"],
                    "selection_definition": summary["selection_definition"],
                    "window_days": summary["window_days"],
                    "window_start": summary["window_start"],
                    "horizons": summary["horizons"],
                    "temperature_analysis": summary["temperature_analysis"],
                    "heating_active": summary["heating_active"],
                    "oldest_target": summary["oldest_target"],
                    "newest_target": summary["newest_target"],
                    "last_updated": now.isoformat(),
                },
            )
            if log_summary and overall["samples"]:
                LOG.info(
                    "CH forecast accuracy model=%s window_start=%s samples=%d days=%d bias=%skWh MAE=%skWh RMSE=%skWh WAPE=%s%%",
                    variant,
                    summary["window_start"],
                    overall["samples"],
                    overall["distinct_days"],
                    _fmt_metric(overall["mean_bias_kwh"]),
                    _fmt_metric(overall["mae_kwh"]),
                    _fmt_metric(overall["rmse_kwh"]),
                    _fmt_metric(overall["wape_pct"]),
                )
                if variant == "baseline":
                    horizon_log = []
                    for horizon_name, result in summary["horizons"].items():
                        horizon_log.append(
                            f"{horizon_name}:raw={result['raw_observations']},n={result['samples']},days={result['distinct_days']},"
                            f"bias={_fmt_metric(result['mean_bias_kwh'])},MAE={_fmt_metric(result['mae_kwh'])},"
                            f"WAPE={_fmt_metric(result['wape_pct'])}%"
                        )
                    LOG.info("CH forecast accuracy horizons: %s", "; ".join(horizon_log))
                    heating = summary["heating_active"]
                    LOG.info(
                        "CH forecast accuracy heating-active: raw=%d samples=%d days=%d evidence=%s bias=%skWh MAE=%skWh WAPE=%s%%",
                        heating["raw_observations"],
                        heating["samples"],
                        heating["distinct_days"],
                        heating["evidence"],
                        _fmt_metric(heating["mean_bias_kwh"]),
                        _fmt_metric(heating["mae_kwh"]),
                        _fmt_metric(heating["wape_pct"]),
                    )
        base = matched_baseline_summary["overall"]
        adjusted = band_summary["overall"]
        if log_summary and base["samples"] and adjusted["samples"]:
            wape_delta = (
                float(adjusted["wape_pct"]) - float(base["wape_pct"])
                if adjusted["wape_pct"] is not None and base["wape_pct"] is not None
                else None
            )
            LOG.info(
                "CH forecast model comparison (matched targets): baseline_MAE=%skWh band_adjusted_MAE=%skWh delta=%+.4fkWh baseline_WAPE=%s%% band_adjusted_WAPE=%s%% delta=%spp baseline_bias=%skWh band_adjusted_bias=%skWh",
                _fmt_metric(base["mae_kwh"]),
                _fmt_metric(adjusted["mae_kwh"]),
                float(adjusted["mae_kwh"]) - float(base["mae_kwh"]),
                _fmt_metric(base["wape_pct"]),
                _fmt_metric(adjusted["wape_pct"]),
                _fmt_metric(wape_delta),
                _fmt_metric(base["mean_bias_kwh"]),
                _fmt_metric(adjusted["mean_bias_kwh"]),
            )
    except Exception as exc:
        LOG.warning("Could not publish CH forecast accuracy diagnostics: %s", exc)


def _complete_ch_observations(client: HorizonHAClient, store: legacy.Store, cfg, tz: ZoneInfo) -> None:
    try:
        completed, invalid, missing = complete_pending_ch_actuals(
            store.db,
            get_history=client.get_history,
            ch_energy_entity=cfg.ch_energy_entity,
            outdoor_temperature_entity=cfg.outdoor_temperature_entity,
            now=datetime.now(tz),
            tables=(BASELINE_TABLE, BAND_ADJUSTED_TABLE, DEGREE_DAY_TABLE, ROLLING_DEGREE_DAY_TABLE),
        )
    except Exception as exc:
        LOG.warning("Could not complete CH forecast validation observations: %s", exc)
        return
    if completed or invalid or missing:
        LOG.debug(
            "CH validation backfill: completed_rows=%d invalid_slots=%d missing_slots=%d",
            completed,
            invalid,
            missing,
        )
    _publish_ch_scores(client, store, cfg, tz, log_summary=bool(completed or invalid))
    try:
        summary = matched_model_summary(store.db, now=datetime.now(tz))
        client.set_sensor(CH_COMPARISON_ENTITY, summary["matched_slots"], {
            "friendly_name": "ASHP CH Matched Forecast Comparison",
            "phase": "issued_forecast_validation",
            **summary,
        })
    except Exception as exc:
        LOG.warning("Could not publish matched CH forecast diagnostics: %s", exc)


def _complete_weather_observations(client: HorizonHAClient, store: legacy.Store, cfg, tz: ZoneInfo) -> None:
    try:
        completed, unmatched = complete_pending_actuals(store.db, get_history=client.get_history, actual_entity=cfg.outdoor_temperature_entity, now=datetime.now(tz))
    except Exception as exc:
        LOG.warning("Could not complete weather forecast observations: %s", exc)
        return
    if completed or unmatched:
        LOG.debug("Weather observation backfill: completed_rows=%d unmatched_targets=%d", completed, unmatched)
    _publish_weather_scores(client, store, cfg, tz)


def _open_forecast_store(client: HorizonHAClient) -> legacy.Store:
    while True:
        store = None
        try:
            store = legacy.Store(legacy.DB_PATH)
            ensure_schema(store.db)
            ensure_ch_validation_schema(store.db)
        except sqlite3.Error as exc:
            if store is not None:
                store.db.close()
            if not is_database_locked(exc):
                raise
            LOG.warning(
                "ASHP forecast database is locked during startup; retrying in %g seconds",
                DB_STARTUP_RETRY_SECONDS,
            )
            _publish_health(
                client, "degraded", ch_status="unavailable", dhw_status="unknown", reason="ashp_database_locked",
            )
            time.sleep(DB_STARTUP_RETRY_SECONDS)
        else:
            return store


def _run_generation(client: HorizonHAClient, store: legacy.Store, cfg, tz: ZoneInfo) -> None:
    bits = capture_ch_schedule(client, store.db, cfg.ch_schedule_prefix, tz)
    if bits is None and client.ch_schedule_bits is not None:
        LOG.warning("CH schedule unavailable/incomplete; retaining last published ASHP forecast")
        _publish_health(client, "degraded", ch_status="stale", dhw_status="unknown",
                        reason="ch_schedule_unavailable")
        return
    _complete_ch_observations(client, store, cfg, tz)
    _complete_weather_observations(client, store, cfg, tz)
    try:
        legacy.run_once(client, store, cfg, tz)
        publish_ch_models(client, client.ch_schedule_models or {}, 0.0)
    except DHWProductionUnavailable as exc:
        _publish_degraded_ch_forecast(client, store, cfg, tz, str(exc))
    else:
        _publish_health(client, "healthy", ch_status="fresh", dhw_status="fresh")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = legacy.Config.load()
    token = os.environ.get("SUPERVISOR_TOKEN", "")
    client = HorizonHAClient(token, forecast_hours=cfg.forecast_hours, timezone_name=_fallback_timezone_name())
    timezone_name = _timezone_name(client)
    client.tz = ZoneInfo(timezone_name)
    tz = client.tz
    store = _open_forecast_store(client)
    client.weather_observation_db = store.db
    client.ch_validation_db = store.db
    client.ch_forecast_interval_minutes = cfg.forecast_interval_minutes
    client.ch_schedule_bits = None
    client.ch_schedule_models = None
    _install_dhw_selector(client, store)
    legacy.build_training = build_active_dd_training
    legacy.ceil_time = production_slot_start
    LOG.info("ASHP Energy Forecaster starting in timezone %s", tz.key)
    LOG.info("CH=%s temperature=%s weather=%s", cfg.ch_energy_entity, cfg.outdoor_temperature_entity, cfg.weather_entity)
    while True:
        try:
            _run_generation(client, store, cfg, tz)
        except HomeAssistantUnavailable as exc:
            LOG.warning("Retaining last published ASHP forecast: %s", exc)
            _publish_health(client, "degraded", ch_status="stale", dhw_status="unknown",
                            reason="home_assistant_unavailable")
        except Exception as exc:
            _publish_health(client, "error", ch_status="error", dhw_status="unknown", reason=str(exc))
            LOG.exception("Forecast update failed")
        time.sleep(cfg.update_minutes * 60)


if __name__ == "__main__":
    main()
