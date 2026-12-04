"""One-off free-electricity charging using the existing inverter charge slot 1.

Free windows are the user's dated manual import-price overrides published by
Home Forecaster. This module makes control decisions only; it does not write HA.
"""
import math
from datetime import datetime, timedelta, timezone

from controller_minimise_offpeak import active_or_next_offpeak
from controller_utils import iso, parse_dt

ARM_MINUTES = 15
ACTIVE_MODES = frozenset(('minimise_export', 'maximise_export', 'export_generated'))
SAFE_AXLE_ACTIONS = frozenset((None, 'ignored', 'ready', 'waiting_to_prepare',
                              'prepare_in_regular_offpeak', 'protecting', 'axle_armed'))


def _utc(when):
    return when.astimezone(timezone.utc)


def _overlaps(first, second):
    return _utc(first['start']) < _utc(second['end']) and _utc(second['start']) < _utc(first['end'])


def free_windows(forecast):
    """Validate ALL manual windows, then merge contiguous zero-price intervals.

    Fail closed if the manual source is invalid, as the forecaster itself does.
    A missing rate_p is zero in the forecaster's override schema.
    """
    attrs = forecast.get('attributes', {}) if isinstance(forecast, dict) else {}
    raw = attrs.get('manual_import_overrides')
    if not isinstance(raw, list):
        return []
    windows = []
    for item in raw:
        if not isinstance(item, dict):
            return []
        try:
            start, end = parse_dt(item['start']), parse_dt(item['end'])
            price = float(item.get('rate_p', 0))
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


def next_free_window(forecast, now):
    """Return the active free period, or the next future one, if present."""
    for window in free_windows(forecast):
        if _utc(window['end']) > _utc(now):
            return window
    return None


def free_event_watch_key(forecast, now, lead_minutes=ARM_MINUTES):
    """Stable phase key: changes on edits, arming, start and expiry."""
    window = next_free_window(forecast, now)
    if window is None:
        return None
    start, end, current = map(_utc, (window['start'], window['end'], now))
    arm_at = start - timedelta(minutes=max(0, lead_minutes))
    phase = 'active' if current >= start else 'armed' if current >= arm_at else 'upcoming'
    return (iso(start), iso(end), phase)


def _minute_window(window):
    """Inverter selectors are minute-based; never charge outside free time."""
    start, end = _utc(window['start']), _utc(window['end'])
    if start.second or start.microsecond:
        start = (start + timedelta(minutes=1)).replace(second=0, microsecond=0)
    end = end.replace(second=0, microsecond=0)
    return {'start': start, 'end': end} if end > start else None


async def apply_free_electricity(controller, forecast, plan, regular_window, fallback=False):
    """Overlay a single fixed-rate, single-slot charge shortly before a free period."""
    if fallback or not plan or controller.operation_mode() not in ACTIVE_MODES:
        return plan
    now = controller.now()
    window = next_free_window(forecast, now)
    if not window or _utc(now) < _utc(window['start']) - timedelta(minutes=ARM_MINUTES):
        return plan
    minute_window = _minute_window(window)
    if minute_window is None or _utc(now) >= _utc(minute_window['end']):
        return plan

    # Never repurpose the scheduled charge during a regular supplier cheap
    # window, even if a manual free interval overlaps its beginning or end.
    current_regular, regular_active = active_or_next_offpeak(controller, regular_window)
    if (regular_active or _overlaps(window, regular_window)
            or (current_regular and _overlaps(window, current_regular))):
        return plan

    calibration = plan.get('calibration') or {}
    if calibration.get('state') not in ('disabled', 'normal'):
        return plan
    if plan.get('power_down') or (plan.get('intelligent_go') or {}).get('confirmed'):
        return plan
    if (plan.get('axle') or {}).get('action') not in SAFE_AXLE_ACTIONS:
        return plan
    charge_kind = str((plan.get('charge') or {}).get('kind') or '')
    if charge_kind.startswith(('calibration_', 'deep_')):
        return plan

    # Forced discharge must retain precedence; free charging cannot occupy
    # the same time as a genuine export/discharge interval.
    discharge = plan.get('discharge') or {}
    ds, de = parse_dt(discharge.get('start')), parse_dt(discharge.get('end'))
    if (discharge.get('kind') not in ('none', None) and ds and de
            and _utc(de) > _utc(ds) and _overlaps(window, {'start': ds, 'end': de})):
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
