"""Minimise-export regular off-peak pause/charge coordination."""
from datetime import datetime, timedelta

from controller_battery import givtcp_aio_charge_rates
from controller_utils import as_float, clamp, iso


def active_or_next_offpeak(controller, window):
    active = controller.current_active_offpeak()
    now = controller.now()
    if active and active['start'] <= now < active['end']:
        return active, True
    # The supplied tariff period can itself be the running overnight window.
    # Do not require a persisted prior plan just to recognise it as active.
    if window['start'] <= now < window['end']:
        return window, True
    local_start = window['start'].astimezone(controller.tz)
    local_end = window['end'].astimezone(controller.tz)
    previous_day = local_start.date() - timedelta(days=1)
    previous = {
        'start': datetime.combine(previous_day, local_start.timetz().replace(tzinfo=None), controller.tz),
        'end': datetime.combine(local_end.date() - timedelta(days=1), local_end.timetz().replace(tzinfo=None), controller.tz),
        'rate_p': window['rate_p'],
    }
    if previous['start'] <= now < previous['end']:
        return previous, True
    return window, False


async def coordinate_minimise_offpeak(controller, state, plan, window, fallback=False, *, confirmed_rate=None):
    """Schedule cheap-rate charging while ordinary Eco discharge remains enabled.

    The no-slots forecast includes household load/PV before charge start; when
    already in the cheap period, correct that forecast using current live SOC.
    """
    if fallback or not plan or controller.operation_mode() != 'minimise_export':
        return plan
    if plan.get('intelligent_go', {}).get('confirmed'):
        # Confirmed EV discount inside the supplier's regular cheap window
        # must not steal or retime the normal overnight battery charge slot.
        _, regular_active = active_or_next_offpeak(controller, window)
        if not regular_active:
            return plan
    if controller.calibration_state() in ('awaiting_deep_low', 'deep_recharge'):
        return plan

    control_window, active = active_or_next_offpeak(controller, window)
    target = as_float((plan.get('charge') or {}).get('target_soc'))
    if target is None:
        return plan

    capacity, _ = await controller.num('battery_capacity_entity', 'battery_capacity', True)
    max_charge, _ = await controller.num('inverter_max_charge_rate_entity', 'max_charge_rate', False)
    reserve, _ = await controller.num('battery_reserve_entity', 'battery_reserve', True)
    if capacity is None or capacity <= 0 or reserve is None:
        return plan

    now = controller.now()
    earliest = max(control_window['start'], now) if active else control_window['start']
    charge = dict(plan.get('charge') or {})
    target = clamp(float(target), float(reserve), 100.0)
    charge_end = control_window['end'].replace(second=0, microsecond=0)

    # Correct the no-forced-slots trajectory with current battery SOC during
    # the active cheap period, including real household consumption to date.
    adjustment = 0.0
    observed_soc = await controller.live_soc() if active else None
    forecast_now = controller.soc_at(state, now, 'forecast_no_slots') if active else None
    if observed_soc is not None and forecast_now is not None:
        adjustment = float(forecast_now) - float(observed_soc)

    projected_end_soc = controller.projected_charge_start_soc(
        state, charge_end, adjustment, float(reserve)
    )
    # soc_at() returns the last known point even when the forecast ends early.
    # Require forecast coverage through the full remaining cheap interval.
    forecast_intervals = controller.intervals(state, 'forecast_no_slots')
    covered_until = earliest
    for segment_start, segment_end, _rate, _slot in forecast_intervals:
        if segment_end <= covered_until:
            continue
        if segment_start > covered_until + timedelta(seconds=1):
            break
        covered_until = max(covered_until, segment_end)
        if covered_until >= charge_end:
            break
    forecast_complete = covered_until >= charge_end
    # No reliable projection: charge promptly instead of assuming the battery
    # will retain energy without a preservation pause.
    forecast_missing = not forecast_complete or projected_end_soc is None or (active and (observed_soc is None or forecast_now is None))
    needs_charge = forecast_missing or target > projected_end_soc + 0.5
    rates = await givtcp_aio_charge_rates(controller, capacity, max_charge) if needs_charge else ()
    if confirmed_rate is not None:
        if not rates or not 0 < confirmed_rate <= rates[-1]:
            return None
        rates = (confirmed_rate,)
    rate_options = {'rates': rates} if rates else {}
    allowance_fn = getattr(controller, 'overnight_charge_duration_allowance', None)
    extra_minutes = allowance_fn(target) if callable(allowance_fn) else 0
    if extra_minutes:
        rate_options['extra_minutes'] = extra_minutes
    feasible = not forecast_missing
    if not needs_charge:
        fallback_rate = max_charge if max_charge is not None else capacity * 250.0
        rate = int(round(as_float(charge.get('rate_w')) or fallback_rate))
        charge_start = charge_end
        start_soc = projected_end_soc
        planned_kwh = 0.0
    elif forecast_missing:
        # Missing forecast requires a conservative immediate cheap-rate charge.
        start_soc = clamp(float(observed_soc) if observed_soc is not None else float(reserve), float(reserve), 100.0)
        rate = controller.choose_rate(float(reserve), target, capacity, control_window, max_charge, **rate_options)
        charge_start = earliest.replace(second=0, microsecond=0)
        planned_kwh = capacity * max(0.0, target - start_soc) / 100.0
    else:
        # Solve start and rate against projected SOC at that actual start,
        # accounting for household load and solar prior to charging.
        rate, charge_start, start_soc, feasible = controller.choose_rate_and_start(
            state, control_window, target, capacity, float(reserve), adjustment,
            max_charge, earliest=earliest, **rate_options,
        )
        if start_soc is None:
            start_soc = float(reserve)
        if not feasible:
            # An unachievable target must not result in a late charge slot.
            charge_start = earliest
        charge_start = charge_start.replace(second=0, microsecond=0)
        planned_kwh = capacity * max(0.0, target - start_soc) / 100.0

    charge.update({
        'start': iso(charge_start),
        'end': iso(charge_end),
        'rate_w': int(round(rate)),
        'target_soc': int(round(target)),
        'planned_kwh': round(planned_kwh, 3),
    })
    if rates:
        charge['givtcp_rate_window_end'] = iso(charge_end)
    plan['pause'] = {'mode': 'Disabled', 'start': '00:00:00', 'end': '00:00:00'}
    plan['charge'] = charge
    forecast = dict(plan.get('forecast') or {})
    forecast['joint_pause_charge_plan'] = True
    forecast['joint_pause_charge_needs_charge'] = bool(needs_charge)
    forecast['projected_cheap_end_soc_no_charge'] = round(projected_end_soc, 1) if projected_end_soc is not None else None
    forecast['projected_charge_start_soc'] = round(start_soc, 1) if start_soc is not None else None
    if rates:
        forecast['estimated_charge_start_soc'] = round(start_soc)
        if not forecast_missing:
            forecast['charge_target_reachable'] = feasible
    plan['forecast'] = forecast
    controller.LOG.info(
        'Minimise export Eco offpeak plan: live_soc=%s projected_end_soc=%s target=%.1f%% charge=%s-%s rate=%dW planned=%.2fkWh',
        observed_soc, projected_end_soc, target,
        charge_start.strftime('%H:%M'), charge_end.strftime('%H:%M'), int(round(rate)), planned_kwh,
    )
    return plan
