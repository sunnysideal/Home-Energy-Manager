# Runtime policy layer for the active Home Energy Controller.
#
# The core controller remains the common implementation. This layer adds:
#   * minimise_export peak-period energy protection;
#   * minimise_export deep-calibration timing and natural-load preparation; and
#   * a qualifying Axle Export-event overlay for every active optimisation mode.
#
# Axle is deliberately a plan overlay rather than a second controller. When the
# event disappears, the next cycle simply applies a fresh underlying normal plan.

import asyncio
from datetime import datetime, timedelta, timezone
import math
import os

import app_core as core

core.VERSION = os.environ.get('HOME_ENERGY_MANAGER_VERSION', core.VERSION).strip() or core.VERSION
_ORIGINAL_PLAN = core.Controller.plan


def _shift_local_day(controller, value, days):
    """Shift a tariff boundary by local calendar days, preserving wall clock."""
    local = value.astimezone(controller.tz)
    day = local.date() + timedelta(days=days)
    naive_time = local.timetz().replace(tzinfo=None)
    return datetime.combine(day, naive_time, controller.tz)


def _current_regular_offpeak(controller, next_window):
    """Return the active regular cheap window when the forecast skipped it."""
    active = controller.current_active_offpeak()
    now = controller.now()
    if active and active['start'] <= now < active['end']:
        return active
    previous = {
        'start': _shift_local_day(controller, next_window['start'], -1),
        'end': _shift_local_day(controller, next_window['end'], -1),
        'rate_p': next_window['rate_p'],
    }
    if previous['start'] <= now < previous['end']:
        return previous
    return None


def _deep_calibration_due_at(controller):
    """Return the next deep-calibration due timestamp, if it is knowable."""
    if not controller.c.get('calibration_enabled', True) or not controller.db.ok:
        return None
    if controller.db.get('calibration_low_reached_at'):
        return None
    last_deep = core.parse_dt(controller.db.get('last_deep_calibration_at'))
    if last_deep is None:
        return None
    return (last_deep + timedelta(days=int(controller.c.get('deep_cycle_every_days', 60)))).astimezone(controller.tz)


def _minimise_calibration_preparation(controller, window):
    """Identify the cheap window immediately preceding a deep calibration due time."""
    if controller.calibration_state() in ('awaiting_deep_low', 'deep_recharge', 'disabled'):
        return None
    due_at = _deep_calibration_due_at(controller)
    if due_at is None:
        return None

    active = _current_regular_offpeak(controller, window)
    prep_window = active or window
    following_offpeak_start = window['start'] if active else _shift_local_day(controller, prep_window['start'], 1)
    now = controller.now()
    if not (now < due_at < following_offpeak_start):
        return None

    return {
        'state': 'pending_deep_low',
        'strategy': 'natural_load_before_deep_calibration',
        'deep_calibration_due_at': core.iso(due_at),
        'preparation_window_start': core.iso(prep_window['start']),
        'preparation_window_end': core.iso(prep_window['end']),
        'following_offpeak_start': core.iso(following_offpeak_start),
        'action': 'allow_eco_discharge',
    }


def _event_from_state(controller, state):
    attrs = state.get('attributes', {}) if isinstance(state, dict) else {}
    event_type = str(attrs.get('event_type') or '').strip().lower()
    start = core.parse_dt(attrs.get('start'))
    end = core.parse_dt(attrs.get('end'))
    available = bool(attrs.get('event_available'))
    if not available or event_type != 'export' or not start or not end or end <= start:
        return None
    return {'start': start.astimezone(controller.tz), 'end': end.astimezone(controller.tz), 'event_type': event_type}


def _forecast_net_kwh(controller, forecast, start, end):
    """Return load-minus-PV energy and whether forecast fully covers the interval."""
    if not start or not end or end <= start:
        return 0.0, True
    segments = controller.forecast_net_segments(forecast, start, end, 'forecast_no_slots')
    covered = sum(max(0.0, (b - a).total_seconds()) for a, b, _load, _pv in segments)
    wanted = (end - start).total_seconds()
    net = sum(float(load) - float(pv) for _a, _b, load, pv in segments)
    return net, covered >= wanted - 1.0


def _disabled_discharge(controller, plan, anchor):
    """Suppress normal forced discharge without changing the reserve target."""
    # Inverter schedules use HH:MM only. A fixed zero-length slot avoids
    # rewriting both selectors whenever the planning clock advances.
    t = anchor.replace(year=2000, month=1, day=1, hour=20, minute=0, second=0, microsecond=0)
    plan['discharge'] = {
        'start': core.iso(t), 'end': core.iso(t),
        'rate_w': plan.get('discharge', {}).get('rate_w', 0),
        'target_soc': plan.get('discharge', {}).get('target_soc'),
        'planned_kwh': 0.0, 'kind': 'axle_protection',
    }


def _minimise_calibration_discharge(controller, plan, window, capacity, reserve, max_discharge, forecast):
    """Time minimise-export deep discharge to reach reserve at the target point."""
    if controller.calibration_state() != 'awaiting_deep_low':
        return None

    target_minutes = max(0, int(controller.c.get('calibration_reserve_target_minutes_after_offpeak_start', 30)))
    dwell_minutes = max(0, int(controller.c.get('reserve_dwell_minutes', 30)))
    safety_minutes = max(0, int(controller.c.get('charge_safety_margin_minutes', 10)))
    target_floor_time = window['start'] + timedelta(minutes=target_minutes)

    # Natural house consumption may already have reduced SOC during the preceding
    # preparation window/day. Size only the residual forced discharge from the
    # latest no-slots forecast at the regular off-peak boundary.
    start_soc = core.as_float(forecast.get('attributes', {}).get('overnight_start_soc_no_slots'))
    if start_soc is None:
        start_soc = core.as_float(plan.get('initial_soc'))
    if start_soc is None:
        start_soc = 100.0
    start_soc = core.clamp(float(start_soc), float(reserve), 100.0)

    discharge_kwh = float(capacity) * max(0.0, start_soc - float(reserve)) / 100.0
    discharge_hours = discharge_kwh / max(0.001, float(max_discharge) / 1000.0)
    # The reserve point is the invariant. Starting before off-peak is intentional:
    # battery output supplies house load first and exports only the excess.
    discharge_start = (target_floor_time - timedelta(hours=discharge_hours)).replace(second=0, microsecond=0)
    expected_floor = discharge_start + timedelta(hours=discharge_hours)

    # Only the post-floor part must fit in regular off-peak: dwell at reserve,
    # recharge at up to hardware maximum, then retain the configured safety margin.
    recharge_kwh = float(capacity) * max(0.0, 100.0 - float(reserve)) / 100.0
    recharge_hours = recharge_kwh / max(0.001, float(controller._calibration_max_charge_w) / 1000.0)
    expected_complete = expected_floor + timedelta(hours=recharge_hours, minutes=dwell_minutes + safety_minutes)
    feasible = expected_complete <= window['end']

    diagnostics = {
        'state': 'awaiting_deep_low', 'strategy': 'target_reserve_after_offpeak_start',
        'reserve_target_minutes_after_offpeak_start': target_minutes,
        'target_reserve_at': core.iso(target_floor_time), 'expected_reserve_at': core.iso(expected_floor),
        'reserve_dwell_minutes': dwell_minutes, 'expected_complete_by': core.iso(expected_complete),
        'offpeak_end': core.iso(window['end']), 'feasible': bool(feasible),
        'residual_forced_discharge_kwh': round(discharge_kwh, 3),
    }

    if not feasible:
        _disabled_discharge(controller, plan, window['start'])
        plan['discharge']['kind'] = 'calibration_postponed'
        diagnostics['action'] = 'postponed'
        return diagnostics

    plan['discharge'] = {
        'start': core.iso(discharge_start), 'end': core.iso(expected_floor.replace(second=0, microsecond=0)),
        'rate_w': int(round(max_discharge)), 'target_soc': int(round(reserve)),
        'planned_kwh': round(discharge_kwh, 3), 'kind': 'calibration_to_reserve',
    }
    diagnostics['action'] = 'discharge_to_reserve'
    return diagnostics


def _arm_axle_discharge(plan, start, end, max_discharge, reserve):
    """Arm the one-off export interval, ensuring ordinary charge cannot overlap."""
    charge = plan.get('charge') or {}
    charge_start = core.parse_dt(charge.get('start'))
    charge_end = core.parse_dt(charge.get('end'))
    if charge_start and charge_end and charge_start < end and charge_end > start:
        if charge_start < start:
            duration = (charge_end.astimezone(timezone.utc) - charge_start.astimezone(timezone.utc)).total_seconds()
            before_event = (start.astimezone(timezone.utc) - charge_start.astimezone(timezone.utc)).total_seconds()
            charge['end'] = core.iso(start)
            charge['planned_kwh'] = round(max(0.0, float(charge.get('planned_kwh') or 0.0)) *
                                          max(0.0, min(1.0, before_event / max(1.0, duration))), 3)
        else:
            charge['start'] = core.iso(start)
            charge['end'] = core.iso(start)
            charge['planned_kwh'] = 0.0
    plan['pause'] = {'mode': 'Disabled', 'start': '00:00:00', 'end': '00:00:00'}
    plan['discharge'] = {
        'start': core.iso(start), 'end': core.iso(end),
        'rate_w': int(round(max_discharge)), 'target_soc': int(round(reserve)),
        'planned_kwh': round((float(max_discharge) / 1000.0) *
                             max(0.0, (end.astimezone(timezone.utc) -
                                       start.astimezone(timezone.utc)).total_seconds()) / 3600.0, 3),
        'kind': 'axle_export_armed',
    }


async def _apply_axle_overlay(controller, forecast, plan, window, capacity, reserve, max_charge, max_discharge):
    """Overlay Axle preparation/export on a freshly calculated normal plan."""
    axle_entity = str(controller.c.get('axle_entity', 'sensor.home_energy_manager_axle')).strip()
    axle_state = await controller.ha.state(axle_entity)
    event = _event_from_state(controller, axle_state)
    attrs = axle_state.get('attributes', {}) if isinstance(axle_state, dict) else {}
    now = controller.now()
    if not event:
        core.LOG.info(
            'Axle decision: entity=%s state=%s available=%s type=%s start=%s end=%s action=ignored reason=%s',
            axle_entity, axle_state.get('state') if isinstance(axle_state, dict) else 'unavailable',
            attrs.get('event_available'), attrs.get('event_type'), attrs.get('start'), attrs.get('end'),
            'no_valid_export_event',
        )
        return plan

    start, end = event['start'], event['end']
    if end.astimezone(timezone.utc) <= now.astimezone(timezone.utc):
        core.LOG.info('Axle decision: entity=%s event=%s->%s action=ignored reason=expired',
                      axle_entity, core.iso(start), core.iso(end))
        return plan

    original_charge_target = plan.get('charge', {}).get('target_soc')
    original_discharge = dict(plan.get('discharge', {}))
    core.LOG.info(
        'Axle event accepted: entity=%s state=%s event=%s->%s starts_in=%.1fh duration=%.1fh '
        'offpeak=%s->%s initial_charge_target=%s initial_discharge=%s->%s',
        axle_entity, axle_state.get('state') if isinstance(axle_state, dict) else 'unavailable',
        core.iso(start), core.iso(end), (start - now).total_seconds() / 3600.0,
        (end - start).total_seconds() / 3600.0, core.iso(window['start']), core.iso(window['end']),
        original_charge_target, original_discharge.get('start'), original_discharge.get('end'),
    )

    def log_decision():
        charge = plan.get('charge', {})
        discharge = plan.get('discharge', {})
        core.LOG.info(
            'Axle decision: entity=%s event=%s->%s action=%s required_soc=%.1f%% '
            'full_event_possible=%s charge_target=%s->%s discharge=%s->%s kind=%s '
            'bridge_kwh=%s coverage=%s forecast_event_soc=%s shortfall_kwh=%s latest_charge_start=%s',
            axle_entity, core.iso(start), core.iso(end), diagnostics['action'],
            required_soc, full_event_possible, original_charge_target, charge.get('target_soc'),
            discharge.get('start'), discharge.get('end'), discharge.get('kind'),
            diagnostics.get('pre_event_bridge_net_kwh'), diagnostics.get('forecast_coverage_complete'),
            diagnostics.get('forecast_event_start_soc'), diagnostics.get('shortfall_kwh'),
            diagnostics.get('latest_charge_start'),
        )

    discharge_eff = max(0.5, min(1.0, float(controller.c.get('axle_discharge_efficiency', 0.95))))
    charge_eff = 0.95
    duration_h = (end - start).total_seconds() / 3600.0
    required_kwh = (float(max_discharge) / 1000.0) * duration_h / discharge_eff
    raw_required_soc = float(reserve) + required_kwh / float(capacity) * 100.0
    required_soc = min(100.0, raw_required_soc); full_event_possible = raw_required_soc <= 100.0
    diagnostics = {
        'entity': axle_entity, 'event_type': 'export', 'event_start': core.iso(start), 'event_end': core.iso(end),
        'required_event_start_soc': round(required_soc, 1), 'full_event_possible': bool(full_event_possible),
        'max_discharge_rate_w': int(round(max_discharge)), 'action': 'protecting',
    }

    lead_minutes = max(0, int(controller.c.get('axle_discharge_lead_minutes', 15)))
    now_utc = now.astimezone(timezone.utc)
    start_utc = start.astimezone(timezone.utc)
    end_utc = end.astimezone(timezone.utc)
    arm_soon = start_utc - timedelta(minutes=lead_minutes) <= now_utc < start_utc
    diagnostics['discharge_arm_at'] = core.iso((start_utc - timedelta(minutes=lead_minutes)).astimezone(controller.tz))
    intelligent = await controller.intelligent_go_info(); confirmed_intelligent = bool(intelligent.get('confirmed'))
    if start_utc <= now_utc < end_utc:
        if confirmed_intelligent:
            _disabled_discharge(controller, plan, now); diagnostics['action'] = 'suspended_for_confirmed_ev_smart_charging'
        else:
            plan['charge'] = dict(plan.get('charge', {})); plan['charge']['start'] = core.iso(now.replace(second=0, microsecond=0)); plan['charge']['end'] = plan['charge']['start']; plan['charge']['planned_kwh'] = 0.0
            plan['pause'] = {'mode': 'Disabled', 'start': '00:00:00', 'end': '00:00:00'}
            plan['discharge'] = {'start': core.iso(start), 'end': core.iso(end), 'rate_w': int(round(max_discharge)), 'target_soc': int(round(reserve)), 'planned_kwh': round((float(max_discharge) / 1000.0) * max(0.0, (end - now).total_seconds()) / 3600.0, 3), 'kind': 'axle_export'}
            diagnostics['action'] = 'axle_export'
        plan['axle'] = diagnostics; log_decision(); return plan

    _disabled_discharge(controller, plan, now)
    cheap_before_event = window['start'] < start and window['end'] <= start
    if cheap_before_event:
        net_kwh, complete = _forecast_net_kwh(controller, forecast, window['end'], start)
        if complete:
            bridge_stored_kwh = max(0.0, net_kwh) / discharge_eff; cheap_target = min(100.0, required_soc + bridge_stored_kwh / float(capacity) * 100.0)
        else:
            cheap_target = 100.0
        existing_target = core.as_float(plan.get('charge', {}).get('target_soc')) or 0.0
        plan['charge']['target_soc'] = int(math.ceil(max(existing_target, cheap_target)))
        diagnostics.update({'action': 'prepare_in_regular_offpeak', 'pre_event_bridge_net_kwh': round(net_kwh, 3), 'forecast_coverage_complete': bool(complete), 'charge_target_soc': plan['charge']['target_soc']})
        if arm_soon:
            _arm_axle_discharge(plan, start, end, max_discharge, reserve)
            diagnostics['action'] = 'axle_armed'
        plan['axle'] = diagnostics; log_decision(); return plan

    # Forecast the benefit of any *eligible* dated free charge before Axle.
    # Use a no-ordinary-slots counterfactual so programmed overnight/EV slots
    # cannot cause an optimistic reduction in the Axle preparation requirement.
    # When no free charge is projected, preserve the original no-slots policy.
    forecast_attrs = forecast.get('attributes', {}) if isinstance(forecast, dict) else {}
    free_before_event = False
    for free in forecast_attrs.get('projected_free_charge_windows') or []:
        if not isinstance(free, dict):
            continue
        try:
            free_start = core.parse_dt(free.get('start'))
            free_end = core.parse_dt(free.get('end'))
            if (free_start and free_end and free_start < free_end
                    and free_end.astimezone(timezone.utc) <= start.astimezone(timezone.utc)
                    and free_end.astimezone(timezone.utc) > now.astimezone(timezone.utc)):
                free_before_event = True
                break
        except (TypeError, ValueError):
            continue
    soc_source = ('forecast_free_charge_no_slots' if free_before_event and
                  forecast_attrs.get('forecast_free_charge_no_slots') else 'forecast_no_slots')
    forecast_event_soc = controller.soc_at(forecast, start, soc_source); live_soc = await controller.live_soc()
    diagnostics['forecast_soc_source'] = soc_source
    if forecast_event_soc is None:
        forecast_event_soc = live_soc; coverage_complete = False
    else:
        coverage_complete = True
    if forecast_event_soc is None:
        forecast_event_soc = float(reserve); coverage_complete = False

    shortfall_pct = max(0.0, required_soc - float(forecast_event_soc)); shortfall_kwh = float(capacity) * shortfall_pct / 100.0
    stored_kw = max(0.1, (float(max_charge) / 1000.0) * charge_eff); charge_hours = shortfall_kwh / stored_kw
    margin = max(0, int(controller.c.get('axle_charge_margin_minutes', 10))); latest_charge_start = start - timedelta(hours=charge_hours, minutes=margin)
    diagnostics.update({'forecast_event_start_soc': round(float(forecast_event_soc), 1), 'forecast_coverage_complete': bool(coverage_complete), 'shortfall_kwh': round(shortfall_kwh, 3), 'latest_charge_start': core.iso(latest_charge_start)})
    if shortfall_pct <= 0.5:
        diagnostics['action'] = 'ready'
    elif now < latest_charge_start:
        diagnostics['action'] = 'waiting_to_prepare'
    else:
        charge_end = min(start, now + timedelta(hours=charge_hours, minutes=2))
        plan['charge'] = {'start': core.iso(now.replace(second=0, microsecond=0)), 'end': core.iso(charge_end), 'rate_w': int(round(max_charge)), 'target_soc': int(math.ceil(required_soc)), 'planned_kwh': round(shortfall_kwh / charge_eff, 3)}
        plan['pause'] = {'mode': 'Disabled', 'start': '00:00:00', 'end': '00:00:00'}; diagnostics['action'] = 'peak_prepare_last_resort'; diagnostics['charge_target_soc'] = plan['charge']['target_soc']
    if arm_soon:
        preparing = diagnostics['action'] == 'peak_prepare_last_resort'
        _arm_axle_discharge(plan, start, end, max_discharge, reserve)
        diagnostics['action'] = 'axle_armed_preparing' if preparing else 'axle_armed'
    plan['axle'] = diagnostics; log_decision(); return plan


async def _plan_with_policies(self, forecast, soc, window, fallback=False):
    original_floor = self.c.get('minimise_export_min_soc', 25); original_max_c_rate = self.c.get('max_charge_c_rate', 0.4)
    minimise_diagnostics = None; capacity = reserve = max_charge = max_discharge = None; self._calibration_max_charge_w = 0.0
    calibration_preparation = None

    if not fallback and self.operation_mode() == 'minimise_export':
        capacity, _ = await self.num('battery_capacity_entity', 'battery_capacity', True); reserve, _ = await self.num('battery_reserve_entity', 'battery_reserve', True)
        max_charge, _ = await self.num('inverter_max_charge_rate_entity', 'max_charge_rate', False); max_discharge, _ = await self.num('inverter_max_discharge_rate_entity', 'max_discharge_rate', False)
        if capacity is not None and reserve is not None and capacity > 0:
            active = _current_regular_offpeak(self, window)
            if active:
                bridge_start = active['end']; next_offpeak_start = window['start']
            else:
                bridge_start = window['end']; next_offpeak_start = _shift_local_day(self, window['start'], 1)
            protected_soc, required_peak_kwh, complete = self.power_down_protected_soc(forecast, bridge_start, next_offpeak_start, capacity, reserve)
            configured_floor = float(original_floor); dynamic_floor = int(round(core.clamp(max(configured_floor, protected_soc), float(reserve), 100.0)))
            self.c['minimise_export_min_soc'] = dynamic_floor
            minimise_diagnostics = {'configured_floor_soc': int(round(configured_floor)), 'required_target_soc': dynamic_floor, 'protected_arrival_soc': int(round(max(float(reserve), float(self.c.get('safety_buffer_soc', 20))))), 'peak_energy_required_kwh': round(float(required_peak_kwh), 3), 'bridge_start': core.iso(bridge_start), 'next_offpeak_start': core.iso(next_offpeak_start), 'forecast_coverage_complete': bool(complete), 'strategy': 'avoid_peak_import_to_next_regular_offpeak'}
            calibration_preparation = _minimise_calibration_preparation(self, window)

            # Deep-recharge calibration is deadline-driven. Let the core charge
            # solver use the physical inverter maximum rather than the normal
            # max C-rate cap, so it can select any rate required to finish cheaply.
            if self.calibration_state() == 'deep_recharge' and max_charge is not None and max_charge > 0:
                self._calibration_max_charge_w = float(max_charge); self.c['max_charge_c_rate'] = max(float(original_max_c_rate), float(max_charge) / (float(capacity) * 1000.0))
            elif max_charge is not None:
                self._calibration_max_charge_w = float(max_charge)

            core.LOG.info('Minimise export overnight protection: configured_floor=%d%% target=%d%% bridge=%s->%s peak_energy=%.2fkWh coverage=%s', int(round(configured_floor)), dynamic_floor, bridge_start.strftime('%Y-%m-%d %H:%M'), next_offpeak_start.strftime('%Y-%m-%d %H:%M'), float(required_peak_kwh), 'complete' if complete else 'incomplete')
            if calibration_preparation is not None:
                core.LOG.info('Minimise export calibration preparation: due=%s allow Eco discharge during preceding cheap window; overnight protection target remains %d%%', calibration_preparation['deep_calibration_due_at'], dynamic_floor)

    try:
        result = await _ORIGINAL_PLAN(self, forecast, soc, window, fallback=fallback)
    finally:
        self.c['minimise_export_min_soc'] = original_floor; self.c['max_charge_c_rate'] = original_max_c_rate

    if result is None:
        return None
    if minimise_diagnostics is not None:
        result['minimise_export'] = minimise_diagnostics

    # In the cheap window immediately preceding a deep calibration, let ordinary
    # house load consume battery through Eco rather than preserving energy that
    # would later be exported unpaid. The core charge target is deliberately left
    # untouched, so scheduled cheap charging still happens when Rule 7 requires it.
    if calibration_preparation is not None:
        result['pause'] = {'mode': 'Disabled', 'start': '00:00:00', 'end': '00:00:00'}
        result['calibration'] = calibration_preparation

    if (not fallback and self.operation_mode() == 'minimise_export' and None not in (capacity, reserve, max_charge, max_discharge) and capacity > 0 and max_charge > 0 and max_discharge > 0):
        calibration = _minimise_calibration_discharge(self, result, window, float(capacity), float(reserve), float(max_discharge), forecast)
        if calibration is not None:
            result['calibration'] = calibration
            # A feasible calibration discharge must not be blocked by the normal
            # minimise-export PauseDischarge window. Outside the forced slot Eco
            # remains the normal self-consumption mode.
            if calibration.get('action') == 'discharge_to_reserve':
                result['pause'] = {'mode': 'Disabled', 'start': '00:00:00', 'end': '00:00:00'}

    if not fallback and self.operation_mode() in ('minimise_export', 'maximise_export', 'export_generated'):
        if capacity is None: capacity, _ = await self.num('battery_capacity_entity', 'battery_capacity', True)
        if reserve is None: reserve, _ = await self.num('battery_reserve_entity', 'battery_reserve', True)
        if max_charge is None: max_charge, _ = await self.num('inverter_max_charge_rate_entity', 'max_charge_rate', False)
        if max_discharge is None: max_discharge, _ = await self.num('inverter_max_discharge_rate_entity', 'max_discharge_rate', False)
        if None not in (capacity, reserve, max_charge, max_discharge) and capacity > 0 and max_charge > 0 and max_discharge > 0:
            result = await _apply_axle_overlay(self, forecast, result, window, float(capacity), float(reserve), float(max_charge), float(max_discharge))
    return result


core.Controller.plan = _plan_with_policies

if __name__ == '__main__':
    try:
        asyncio.run(core.main())
    except KeyboardInterrupt:
        pass
