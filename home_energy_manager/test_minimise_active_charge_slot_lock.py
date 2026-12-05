"""Regression tests: a running regular Minimise Export charge is immutable."""
import asyncio
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from components.controller import controller_plan_applier
from components.controller.controller_plan_applier import (
    apply_plan, desired_inverter_fields, locked_minimise_charge_slot,
)
from controller_legacy_core import Controller as ControllerCore

TZ = ZoneInfo("Europe/London")
NOW = datetime(2026, 9, 22, 5, 50, tzinfo=TZ)
OFFPEAK = {'start': '2026-09-21T23:00:00+01:00',
           'end': '2026-09-22T06:00:00+01:00', 'rate_p': 6.99}


class HA:
    def __init__(self, values):
        self.values = values

    async def state(self, entity):
        value = self.values.get(entity)
        return {'state': str(value)} if value is not None else None


class Controller:
    tz = TZ

    def __init__(self, values=None, now=NOW):
        self.ha = HA({'cs': '02:09:00', 'ce': '06:00:00',
                      'cr': '3296', 'soc': '92', **(values or {})})
        self.clock = now
        self.c = {
            'charge_slot_1_start_entity': 'cs',
            'charge_slot_1_end_entity': 'ce',
            'charge_rate_entity': 'cr',
            'battery_soc_entity': 'soc',
            'charge_safety_margin_minutes': 10,
            'pause_start_entity': 'ps',
            'pause_end_entity': 'pe',
            'discharge_slot_1_start_entity': 'ds',
            'discharge_slot_1_end_entity': 'de',
            'eco_mode_entity': 'eco',
            'charge_schedule_enable_entity': 'ch_enabled',
            'discharge_schedule_enable_entity': 'dis_enabled',
            'pause_mode_entity': 'pause_mode',
            'discharge_rate_entity': 'dr',
            'charge_slot_1_target_entity': 'ct',
            'discharge_slot_1_target_entity': 'dt',
        }

    def now(self):
        return self.clock

    def current_active_offpeak(self):
        start, end = datetime.fromisoformat(OFFPEAK['start']), datetime.fromisoformat(OFFPEAK['end'])
        return {'start': start, 'end': end, 'rate_p': OFFPEAK['rate_p']} if start <= self.clock < end else None

    def tstr(self, value):
        return value.strftime('%H:%M:%S')

    def daily_slot_active(self, start, end):
        try:
            a, b = datetime.strptime(start, '%H:%M:%S').time(), datetime.strptime(end, '%H:%M:%S').time()
        except ValueError:
            return False
        n = self.clock.time()
        return a <= n < b if a < b else a > b and (n >= a or n < b)

    async def preserve_active_slot_start(self, label, start_entity, end_entity, desired_start):
        if label == 'charge' and self.daily_slot_active(
            self.ha.values.get(start_entity, ''), self.ha.values.get(end_entity, '')
        ):
            return self.ha.values[start_entity]
        return desired_start

    def pause_plan(self, window):
        return {'mode': 'Disabled', 'start': '00:00:00', 'end': '00:00:00'}

    async def num(self, *_args):
        return 4, True


def plan(**overrides):
    result = {
        'operation': {'mode': 'minimise_export'},
        'offpeak': dict(OFFPEAK),
        'calibration': {'state': 'disabled'},
        'charge': {'start': '2026-09-22T05:50:00+01:00',
                   'end': '2026-09-22T06:00:00+01:00',
                   'rate_w': 5516, 'target_soc': 92, 'planned_kwh': 0.0},
        'discharge': {'start': '2026-09-22T20:00:00+01:00',
                      'end': '2026-09-22T20:00:00+01:00',
                      'rate_w': 6000, 'target_soc': 4,
                      'planned_kwh': 0.0, 'kind': 'none'},
        'pause': {'mode': 'Disabled', 'start': '00:00:00', 'end': '00:00:00'},
    }
    result.update(overrides)
    return result


def fields(controller, p):
    return {field: desired for field, _entity, desired, _window_end
            in asyncio.run(desired_inverter_fields(controller, p, logging.getLogger(__name__)))}


def test_0550_rate_jump_and_zero_planned_kwh_do_not_modify_running_charge():
    p = plan()
    applied = fields(Controller(), p)
    assert applied['charge_start'] == '02:09:00'
    assert applied['charge_end'] == '06:00:00'
    assert applied['charge_rate'] == 3296
    assert applied['charge_target'] == 92
    assert p['charge']['rate_w'] == 5516  # The new plan may still be published.


def test_active_slot_is_preserved_when_forecast_moves_start_and_end():
    p = plan(charge={'start': '2026-09-22T05:40:00+01:00',
                     'end': '2026-09-22T05:55:00+01:00',
                     'rate_w': 5000, 'target_soc': 92, 'planned_kwh': 0.2})
    applied = fields(Controller(), p)
    assert (applied['charge_start'], applied['charge_end'], applied['charge_rate']) == (
        '02:09:00', '06:00:00', 3296)


def test_future_charge_can_be_replanned():
    c = Controller({'cs': '05:55:00'})
    assert asyncio.run(locked_minimise_charge_slot(c, plan(), logging.getLogger(__name__))) is None
    applied = fields(c, plan())
    assert applied['charge_start'] == '05:50:00'
    assert applied['charge_rate'] == 5516


def test_lock_expires_after_cheap_rate():
    c = Controller(now=datetime(2026, 9, 22, 6, 0, tzinfo=TZ))
    assert asyncio.run(locked_minimise_charge_slot(c, plan(), logging.getLogger(__name__))) is None


def test_confirmed_ev_cannot_rewrite_running_regular_slot():
    p = plan(
        intelligent_go={'confirmed': True, 'pause_mode': 'Disabled',
                        'intelligent_charge_target_soc': None},
        charge={'start': '2026-09-22T05:50:00+01:00',
                'end': '2026-09-22T06:00:00+01:00',
                'rate_w': 5508, 'target_soc': 100, 'planned_kwh': 0.14},
    )
    applied = fields(Controller({'cs': '01:47:00', 'cr': '3991', 'soc': '99'}), p)
    assert (applied['charge_start'], applied['charge_end'], applied['charge_rate']) == (
        '01:47:00', '06:00:00', 3991)
    assert applied['pause_mode'] == 'Disabled'


def test_next_forecast_window_does_not_unlock_tonights_charge():
    p = plan(
        offpeak={'start': '2026-09-22T23:00:00+01:00',
                 'end': '2026-09-23T06:00:00+01:00', 'rate_p': 6.99},
        charge={'start': '2026-09-22T05:50:00+01:00',
                'end': '2026-09-22T06:00:00+01:00',
                'rate_w': 5508, 'target_soc': 100, 'planned_kwh': 0.14},
    )
    applied = fields(Controller({'cs': '01:47:00', 'cr': '3991', 'soc': '99'}), p)
    assert (applied['charge_start'], applied['charge_end'], applied['charge_rate']) == (
        '01:47:00', '06:00:00', 3991)


def test_high_priority_overlays_can_replace_running_slot():
    baseline = plan()
    variants = (
        {'calibration': {'state': 'deep_recharge'}},
        {'calibration': {'state': 'awaiting_deep_low'}},
        {'calibration': {'state': 'top_due'}},
        {'axle': {'action': 'prepare_in_regular_offpeak'}},
        {'power_down': {'active': True}},
        {'operation': {'mode': 'maximise_export'}},
        {'charge': {**baseline['charge'], 'kind': 'calibration_recharge'}},
    )
    for override in variants:
        c = Controller()
        p = plan(**override)
        assert asyncio.run(locked_minimise_charge_slot(c, p, logging.getLogger(__name__))) is None, override


def test_slot_is_not_locked_when_inverter_rate_or_times_are_unavailable():
    for override in ({'cr': 'unknown'}, {'cs': '06:00:00'},
                     {'ce': '05:45:00'}, {'ce': '06:30:00'}):
        c = Controller(override)
        assert asyncio.run(locked_minimise_charge_slot(c, plan(), logging.getLogger(__name__))) is None


def test_20261106_smart_extension_cannot_interrupt_original_overnight_charge():
    # The forecaster moved the end from 06:00 to 06:30 at 05:35.
    # The actual inverter start/end/rate remain authoritative while active.
    c = Controller({'cs': '01:46:00', 'ce': '06:00:00', 'cr': '3512'},
                   now=datetime(2026, 11, 6, 5, 35, tzinfo=TZ))
    # Simulate persisted current regular tariff.
    c.current_active_offpeak = lambda: {
        'start': datetime(2026, 11, 5, 23, tzinfo=TZ),
        'end': datetime(2026, 11, 6, 6, tzinfo=TZ),
        'rate_p': 6.66,
    }
    p = plan(
        offpeak={'start': '2026-11-06T23:00:00+00:00',
                 'end': '2026-11-07T06:30:00+00:00', 'rate_p': 6.66},
        charge={'start': '2026-11-06T05:59:00+00:00',
                'end': '2026-11-06T06:30:00+00:00',
                'rate_w': 3435, 'target_soc': 100, 'planned_kwh': 0.1},
    )
    observed = fields(c, p)
    assert (observed['charge_start'], observed['charge_end'], observed['charge_rate']) == (
        '01:46:00', '06:00:00', 3512)


def test_running_overnight_slot_survives_an_extended_current_tariff():
    # An already-running normal charge still locks if its end is earlier
    # than a new (possibly EV-contaminated) tariff boundary.
    c = Controller({'cs': '01:46:00', 'ce': '06:00:00', 'cr': '3512'},
                   now=datetime(2026, 11, 6, 5, 35, tzinfo=TZ))
    c.current_active_offpeak = lambda: None
    p = plan(
        offpeak={'start': '2026-11-05T23:00:00+00:00',
                 'end': '2026-11-06T06:30:00+00:00', 'rate_p': 6.66},
        charge={'start': '2026-11-06T05:59:00+00:00',
                'end': '2026-11-06T06:30:00+00:00',
                'rate_w': 3435, 'target_soc': 100, 'planned_kwh': 0.1},
    )
    observed = fields(c, p)
    assert (observed['charge_start'], observed['charge_end'], observed['charge_rate']) == (
        '01:46:00', '06:00:00', 3512)


def test_givtcp_charge_rate_check_distinguishes_adjacent_steps():
    c = Controller()
    assert ControllerCore.match(c, 'charge_rate', '3352', 3512)
    assert not ControllerCore.match(c, 'charge_rate', '3352', 3512, exact_rate=True)
    assert ControllerCore.match(c, 'charge_rate', '3353', 3352, exact_rate=True)


def test_givtcp_confirms_rate_before_programming_future_slot():
    c = Controller(now=datetime(2026, 9, 21, 22, tzinfo=TZ))
    applied = []

    async def ensure(field, entity, value, _window_end, *, exact_rate=False):
        applied.append((field, value, exact_rate))
        return True

    c.ensure = ensure
    charge = {**plan()['charge'], 'rate_w': 3352, 'planned_kwh': 13.16,
              'givtcp_rate_window_end': OFFPEAK['end']}
    p = plan(charge=charge)
    assert asyncio.run(apply_plan(c, p, logging.getLogger(__name__)))
    assert applied[0] == ('charge_rate', 3352, True)
    assert sum(field == 'charge_rate' for field, _, _ in applied) == 1
    assert ('charge_end', '06:00:00', False) in applied


def test_givtcp_reschedules_with_the_saved_rate_before_writing_times(monkeypatch):
    c = Controller(now=datetime(2026, 9, 21, 22, tzinfo=TZ))
    applied = []

    async def ensure(field, entity, value, _window_end, *, exact_rate=False):
        applied.append((field, value, exact_rate))
        return not exact_rate

    async def readable(entity):
        assert entity == 'cr'
        return '3352', True

    async def recalculate(controller, forecast, p, window, *, confirmed_rate):
        assert confirmed_rate == 3352
        assert window['end'] == datetime.fromisoformat(OFFPEAK['end'])
        p['charge'].update(start='2026-09-22T01:41:00+01:00', rate_w=3352)
        return p

    c.ensure = ensure
    c.readable = readable
    c.clear = lambda *_args: None
    monkeypatch.setattr(controller_plan_applier, 'coordinate_minimise_offpeak', recalculate)
    charge = {**plan()['charge'], 'start': '2026-09-22T01:47:00+01:00',
              'rate_w': 3512, 'planned_kwh': 13.16, 'givtcp_rate_window_end': OFFPEAK['end']}
    p = plan(charge=charge)

    assert asyncio.run(apply_plan(c, p, logging.getLogger(__name__), forecast={}))
    assert applied[0] == ('charge_rate', 3512, True)
    assert sum(field == 'charge_rate' for field, _, _ in applied) == 1
    assert ('charge_start', '01:41:00', False) in applied
    assert p['charge']['rate_w'] == 3352


def test_givtcp_rate_is_not_reverified_for_running_charge_or_free_overlay():
    async def applied_rates(controller, p):
        rates = []

        async def ensure(field, entity, value, _window_end, *, exact_rate=False):
            if field == 'charge_rate':
                rates.append((value, exact_rate))
            return True

        controller.ensure = ensure
        assert await apply_plan(controller, p, logging.getLogger(__name__))
        return rates

    charge = {**plan()['charge'], 'rate_w': 3352, 'planned_kwh': 13.16,
              'givtcp_rate_window_end': OFFPEAK['end']}
    assert asyncio.run(applied_rates(Controller(), plan(charge=charge))) == [(3296, False)]

    c = Controller(now=datetime(2026, 9, 21, 22, tzinfo=TZ))
    free = {**charge, 'kind': 'free_electricity', 'rate_w': 6000}
    assert asyncio.run(applied_rates(c, plan(charge=free))) == [(6000, False)]
