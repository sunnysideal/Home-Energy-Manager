"""One-off free-electricity charging using the existing inverter charge slot 1.

Free windows are dated zero-price intervals published by Home Forecaster.
This module makes control decisions only; it does not write HA.
"""
import math
from datetime import datetime, timedelta, timezone

from controller_minimise_offpeak import active_or_next_offpeak
from controller_utils import as_float, iso, parse_dt

ARM_MINUTES = 15
ACTIVE_MODES = frozenset(('minimise_export', 'maximise_export', 'export_generated'))
SAFE_AXLE_ACTIONS = frozenset((None, 'ignored', 'ready', 'waiting_to_prepare',
                              'prepare_in_regular_offpeak', 'protecting', 'axle_armed'))


def _utc(when):
    return when.astimezone(timezone.utc)


def _overlaps(first, second):
    return _utc(first['start']) < _utc(second['end']) and _utc(second['start']) < _utc(first['end'])


def free_windows(forecast, *, include_supplier=False):
    """Validate the chosen dated tariff source and merge contiguous free intervals."""
    attrs = forecast.get('attributes', {}) if isinstance(forecast, dict) else {}
    if include_supplier and 'confirmed_zero_import_windows' in attrs:
        raw = attrs['confirmed_zero_import_windows']
    else:
        raw = attrs.get('confirmed_dated_zero_import_windows', attrs.get('manual_import_overrides'))
    return merge_zero_import_windows(raw, default_rate=0)


def merge_zero_import_windows(raw, *, default_rate=None):
    if not isinstance(raw, list):
        return []
    windows = []
    for item in raw:
        if not isinstance(item, dict):
            return []
        try:
            start, end = parse_dt(item['start']), parse_dt(item['end'])
            rate = item.get('rate_p', default_rate)
            if isinstance(rate, bool) and default_rate is None:
                return []
            price = float(rate)
        except (KeyError, TypeError, ValueError, OverflowError):
            return []
        if (start is None or end is None or start.utcoffset() is None
                or end.utcoffset() is None or _utc(end) <= _utc(start)
                or not math.isfinite(price) or price < 0):
            return []
        if price == 0:
            windows.append({'start': start, 'end': end})
    windows.sort(key=lambda item: _utc(item['start']))
    merged = []
    for item in windows:
        if merged and _utc(item['start']) <= _utc(merged[-1]['end']):
            if _utc(item['end']) > _utc(merged[-1]['end']):
                merged[-1]['end'] = item['end']
        else:
            merged.append(dict(item))
    return merged


def next_free_window(forecast, now, *, include_supplier=False):
    """Return the active free period, or the next future one, if present."""
    for window in free_windows(forecast, include_supplier=include_supplier):
        minute_window = _minute_window(window)
        if minute_window and minute_window['end'] > _utc(now):
            return window
    return None


def free_event_watch_key(forecast, now, lead_minutes=ARM_MINUTES, *, include_supplier=False):
    """Stable phase key: changes on edits, arming, start and expiry."""
    window = next_free_window(forecast, now, include_supplier=include_supplier)
    if window is None:
        return None
    start, end, current = map(_utc, (window['start'], window['end'], now))
    arm_at = start - timedelta(minutes=max(0, lead_minutes))
    phase = 'active' if current >= start else 'armed' if current >= arm_at else 'upcoming'
    key = (iso(start), iso(end), phase)
    if include_supplier:
        # An edit to a later window also changes the preceding overnight target.
        return key + (tuple((iso(w['start']), iso(w['end'])) for w in
                            free_windows(forecast, include_supplier=True)),)
    return key


def _minute_window(window):
    """Inverter selectors are minute-based; never charge outside free time."""
    start, end = _utc(window['start']), _utc(window['end'])
    if start.second or start.microsecond:
        start = (start + timedelta(minutes=1)).replace(second=0, microsecond=0)
    end = end.replace(second=0, microsecond=0)
    return {'start': start, 'end': end} if end > start else None


def _ambiguous_selector(window, tz):
    # A daily HH:MM selector cannot specify which occurrence of a repeated
    # clock minute it should use.
    return any(local.replace(fold=0).utcoffset() != local.replace(fold=1).utcoffset()
               for local in (at.astimezone(tz) for at in window.values()))


def _free_charge_blocked(plan):
    calibration = plan.get('calibration') or {}
    charge_kind = str((plan.get('charge') or {}).get('kind') or '')
    return (calibration.get('state') not in ('disabled', 'normal')
            or plan.get('power_down') or (plan.get('intelligent_go') or {}).get('confirmed')
            or (plan.get('axle') or {}).get('action') not in SAFE_AXLE_ACTIONS
            or charge_kind.startswith(('calibration_', 'deep_')))


def _discharge_overlap(plan, window):
    discharge = plan.get('discharge') or {}
    ds, de = parse_dt(discharge.get('start')), parse_dt(discharge.get('end'))
    return (discharge.get('kind') not in ('none', None) and ds and de
            and _utc(de) > _utc(ds) and _overlaps(window, {'start': ds, 'end': de}))


def _required_bridge_soc(rows, start, end, windows, *, capacity, reserve, buffer,
                         charge_cap, charge_kw, discharge_kw, charge_eff, discharge_eff):
    """Work backwards over the published load/PV curve and exact free boundaries."""
    boundaries = sorted({at for window in windows for at in window.values()})
    free_starts = {window['start'] for window in windows}
    segments = []
    cursor = start
    for row in rows:
        if not isinstance(row, dict):
            return None
        a, b = parse_dt(row.get('start')), parse_dt(row.get('end'))
        if not a or not b or a.utcoffset() is None or b.utcoffset() is None:
            return None
        a, b = _utc(a), _utc(b)
        if b <= start or a >= end:
            continue
        duration = (b - a).total_seconds()
        lo, hi = max(a, start), min(b, end)
        load, pv = as_float(row.get('load_kwh')), as_float(row.get('pv_kwh'))
        if lo != cursor or duration <= 0 or load is None or pv is None or min(load, pv) < 0:
            return None
        points = [lo, *(at for at in boundaries if lo < at < hi), hi]
        for left, right in zip(points, points[1:]):
            seconds = (right - left).total_seconds()
            free = any(window['start'] <= left < window['end'] for window in windows)
            segments.append((left, seconds / 3600, (load - pv) * seconds / duration, free))
        cursor = hi
    if cursor != end:
        return None

    reserve_kwh = capacity * reserve / 100
    buffer_kwh = capacity * max(reserve, buffer) / 100
    cap_kwh = capacity * charge_cap / 100
    required = buffer_kwh
    for left, hours, demand, free in reversed(segments):
        if free:
            # If the remaining bridge needs more than the inverter's charge cap,
            # that energy must already be in the battery when free charging starts.
            if required <= cap_kwh + 1e-9:
                required -= charge_kw * hours * charge_eff
            if left in free_starts:
                required = max(required, buffer_kwh)
        elif demand > 0:
            required += min(demand, discharge_kw * hours) / discharge_eff
        else:
            required -= min(-demand, charge_kw * hours) * charge_eff
        required = max(reserve_kwh, required)
        if required > capacity + 1e-9:
            return None
    return math.ceil(100 * required / capacity - 1e-9)


async def defer_minimise_export_charge(controller, forecast, plan, regular_window, fallback=False):
    """Reduce only the normal overnight target, before choosing its rate and time."""
    if fallback or not plan or controller.operation_mode() != 'minimise_export':
        return
    attrs = forecast.get('attributes', {})
    if 'confirmed_zero_import_windows' not in attrs:
        return
    windows = free_windows(forecast, include_supplier=True)
    target = as_float((plan.get('charge') or {}).get('target_soc'))
    if not windows or target is None:
        return
    control_window, active = active_or_next_offpeak(controller, regular_window)
    start = _utc(control_window['end'])
    next_start = regular_window['start'].astimezone(controller.tz)
    if not active or _utc(next_start) < start:
        next_start = control_window['start'].astimezone(controller.tz) + timedelta(days=1)
    end = _utc(next_start)
    if start >= end:
        return
    windows = [w for w in map(_minute_window, windows)
               if w and start <= w['start'] < w['end'] <= end]
    if not windows:
        return
    diagnostics = {'normal_target_soc': target, 'selected_target_soc': target,
                   'windows': [{'start': iso(w['start']), 'end': iso(w['end'])} for w in windows]}
    plan.setdefault('minimise_export', {})['free_period_deferral'] = diagnostics

    axle = plan.get('axle') or {}
    axle_start, axle_end = parse_dt(axle.get('event_start')), parse_dt(axle.get('event_end'))
    axle_in_bridge = (axle_start and axle_end and _overlaps(
        {'start': _utc(control_window['start']), 'end': end}, {'start': axle_start, 'end': axle_end}))
    if _free_charge_blocked(plan) or axle_in_bridge:
        diagnostics['reason'] = 'higher_priority_control'
        return
    windows = [w for w in windows if not _discharge_overlap(plan, w)
               and not _ambiguous_selector(w, controller.tz)]
    if not windows:
        diagnostics['reason'] = 'no_schedulable_free_period'
        return
    # The Forecaster independently filters known event conflicts when projecting
    # the actual free charge. Do not credit a window it couldn't project.
    projected = attrs.get('projected_free_charge_windows') or []
    confirmed = {(parse_dt(w.get('start')), parse_dt(w.get('end')))
                 for w in projected if isinstance(w, dict)}
    windows = [w for w in windows if (w['start'], w['end']) in confirmed]
    if not windows:
        diagnostics['reason'] = 'no_eligible_free_charge_projection'
        return

    capacity, _ = await controller.num('battery_capacity_entity')
    reserve, _ = await controller.num('battery_reserve_entity')
    charge_w, _ = await controller.num('inverter_max_charge_rate_entity')
    discharge_w, _ = await controller.num('inverter_max_discharge_rate_entity')
    charge_cap, _ = await controller.num('charge_slot_1_target_entity')
    efficiency = attrs.get('battery_efficiency') or {}
    charge_eff, discharge_eff = (as_float(efficiency.get(key)) for key in ('charge', 'discharge'))
    if (None in (capacity, reserve, charge_w, discharge_w, charge_cap, charge_eff, discharge_eff)
            or min(capacity, charge_w, discharge_w) <= 0 or not 0 <= reserve < charge_cap <= 100
            or not 0 < charge_eff <= 1 or not 0 < discharge_eff <= 1):
        diagnostics['reason'] = 'battery_inputs_unavailable'
        return

    required = _required_bridge_soc(
        attrs.get('forecast_no_slots') or [], start, end, windows,
        capacity=capacity, reserve=reserve, buffer=float(controller.c.get('safety_buffer_soc', 20)),
        charge_cap=charge_cap, charge_kw=charge_w / 1000, discharge_kw=discharge_w / 1000,
        charge_eff=charge_eff, discharge_eff=discharge_eff,
    )
    if required is None:
        diagnostics['reason'] = 'incomplete_or_unachievable_bridge'
        return
    selected = max(required, math.ceil(float(controller.c.get('minimise_export_min_soc', 25))))
    # The same user-owned charge cap limits both the overnight and free slots.
    if selected >= target or selected > charge_cap:
        diagnostics['reason'] = 'normal_target_preferred'
        return
    plan['charge']['target_soc'] = selected
    plan['minimise_export']['required_target_soc'] = selected
    diagnostics.update(
        reason='defer_to_free_electricity', selected_target_soc=selected,
        windows=[{'start': iso(w['start']), 'end': iso(w['end'])} for w in windows],
    )
    return True


async def apply_free_electricity(controller, forecast, plan, regular_window, fallback=False):
    """Overlay a single fixed-rate, single-slot charge shortly before a free period."""
    if fallback or not plan or controller.operation_mode() not in ACTIVE_MODES:
        return plan
    now = controller.now()
    minimise_export = controller.operation_mode() == 'minimise_export'
    window = next_free_window(forecast, now, include_supplier=minimise_export)
    if not window or _utc(now) < _utc(window['start']) - timedelta(minutes=ARM_MINUTES):
        return plan
    minute_window = _minute_window(window)
    if minute_window is None or _utc(now) >= _utc(minute_window['end']):
        return plan
    if minimise_export and _ambiguous_selector(minute_window, controller.tz):
        return plan

    # Never repurpose the scheduled charge during a regular supplier cheap
    # window, even if a manual free interval overlaps its beginning or end.
    current_regular, regular_active = active_or_next_offpeak(controller, regular_window)
    if (regular_active or _overlaps(window, regular_window)
            or (current_regular and _overlaps(window, current_regular))):
        return plan

    # Forced discharge must retain precedence; free charging cannot occupy
    # the same time as a genuine export/discharge interval.
    if _free_charge_blocked(plan) or _discharge_overlap(plan, window):
        return plan

    # Do not interrupt an independently owned active charge (EV, calibration,
    # or overnight). A previously armed free charge may be amended/cancelled.
    observed_start = await controller.ha.state(controller.c['charge_slot_1_start_entity'])
    observed_end = await controller.ha.state(controller.c['charge_slot_1_end_entity'])
    start_text = str((observed_start or {}).get('state') or '')
    end_text = str((observed_end or {}).get('state') or '')
    if controller.daily_slot_active(start_text, end_text):
        previous = controller.db.get('status_plan') if controller.db.ok else None
        previous_kind = str(((previous or {}).get('charge') or {}).get('kind') or '')
        if previous_kind != 'free_electricity':
            return plan

    maximum, _ = await controller.num('inverter_max_charge_rate_entity', 'max_charge_rate', False)
    if maximum is None or not math.isfinite(float(maximum)) or maximum <= 0:
        controller.LOG.warning('Free electricity: hardware maximum charge rate unavailable; keeping normal plan')
        return plan

    capacity, _ = await controller.num('battery_capacity_entity', 'battery_capacity', True)
    soc = await controller.live_soc()
    headroom = (max(0.0, float(capacity) * (100.0 - max(0.0, min(100.0, float(soc)))) / 100.0)
                if capacity is not None and soc is not None else 0.0)
    remaining_h = max(0.0, (_utc(minute_window['end']) -
                             max(_utc(now), _utc(minute_window['start']))).total_seconds() / 3600.0)
    planned_kwh = min(headroom, float(maximum) / 1000.0 * remaining_h)

    charge = dict(plan.get('charge') or {})
    charge.update(start=iso(minute_window['start']), end=iso(minute_window['end']),
                  rate_w=int(round(maximum)), target_soc=100,
                  planned_kwh=round(planned_kwh, 3), kind='free_electricity')
    plan['charge'] = charge
    plan['pause'] = {'mode': 'Disabled', 'start': '00:00:00', 'end': '00:00:00'}
    plan['free_electricity'] = {
        'start': iso(window['start']), 'end': iso(window['end']),
        'action': 'active' if _utc(now) >= _utc(window['start']) else 'armed',
        'charge_rate_w': int(round(maximum)),
    }
    controller.LOG.info('Free electricity %s: charging slot 1 %s-%s at %dW (SOC=%s)',
                        plan['free_electricity']['action'],
                        plan['charge']['start'], plan['charge']['end'],
                        plan['charge']['rate_w'], soc)
    return plan
