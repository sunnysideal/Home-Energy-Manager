"""One-off free-electricity charge slot regression tests."""
import asyncio
import logging
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from components.controller.controller_free_electricity import (
    apply_free_electricity, defer_minimise_export_charge, free_event_watch_key, free_windows,
)
from components.controller.controller_plan_applier import desired_inverter_fields

TZ = ZoneInfo('Europe/London')
START = datetime(2026, 12, 5, 14, 0, tzinfo=TZ)
END = datetime(2026, 12, 5, 15, 0, tzinfo=TZ)
REGULAR = {'start': datetime(2026, 12, 5, 23, tzinfo=TZ),
           'end': datetime(2026, 12, 6, 6, tzinfo=TZ), 'rate_p': 6.66}


def period(start=START, end=END, rate_p=0):
    return {'start': start.isoformat(), 'end': end.isoformat(), 'rate_p': rate_p}


def forecast(*periods):
    return {'attributes': {'manual_import_overrides': list(periods)}}


class FakeHA:
    def __init__(self, values=None):
        self.values = {'cs': '01:47:00', 'ce': '06:00:00', 'cr': '3400', **(values or {})}

    async def state(self, entity):
        value = self.values.get(entity)
        return {'state': str(value)} if value is not None else None


class FakeDB:
    ok = True

    def __init__(self, previous=None):
        self.previous = previous

    def get(self, key):
        return self.previous if key == 'status_plan' else None


class FakeController:
    tz = TZ
    LOG = logging.getLogger('test_free_electricity')

    def __init__(self, now=None, previous=None, values=None, max_rate=6000):
        self.clock = now or START - timedelta(minutes=15)
        self.ha = FakeHA(values)
        self.db = FakeDB(previous)
        self.max_rate = max_rate
        self.charge_cap = 100
        self.c = {
            'charge_slot_1_start_entity': 'cs',
            'charge_slot_1_end_entity': 'ce',
            'charge_rate_entity': 'cr',
            'inverter_max_charge_rate_entity': 'hw',
            'battery_capacity_entity': 'cap',
            'battery_reserve_entity': 'res',
            'charge_slot_1_target_entity': 'ct',
            'eco_mode_entity': 'eco',
            'charge_schedule_enable_entity': 'cen',
            'discharge_schedule_enable_entity': 'den',
            'pause_mode_entity': 'pm',
            'pause_start_entity': 'ps',
            'pause_end_entity': 'pe',
            'discharge_slot_1_start_entity': 'ds',
            'discharge_slot_1_end_entity': 'de',
            'discharge_slot_1_target_entity': 'dt',
            'discharge_rate_entity': 'dr',
        }

    def now(self):
        return self.clock

    def operation_mode(self):
        return 'minimise_export'

    def current_active_offpeak(self):
        return None

    def tstr(self, value):
        return value.astimezone(self.tz).strftime('%H:%M:%S')

    def daily_slot_active(self, start, end):
        try:
            a = datetime.strptime(start, '%H:%M:%S').time()
            b = datetime.strptime(end, '%H:%M:%S').time()
        except ValueError:
            return False
        n = self.clock.time()
        return a <= n < b if a < b else a > b and (n >= a or n < b)

    async def num(self, entity, *_):
        return {'inverter_max_charge_rate_entity': self.max_rate,
                'inverter_max_discharge_rate_entity': 6000,
                'battery_capacity_entity': 13.5,
                'battery_reserve_entity': 4,
                'charge_slot_1_target_entity': self.charge_cap}.get(entity), True

    async def live_soc(self):
        return 60

    def pause_plan(self, *_):
        return {'mode': 'Disabled', 'start': '00:00:00', 'end': '00:00:00'}

    async def preserve_active_slot_start(self, *_args):
        return _args[-1]


def basic_plan():
    return {
        'operation': {'mode': 'minimise_export'},
        'offpeak': {'start': REGULAR['start'].isoformat(),
                    'end': REGULAR['end'].isoformat(), 'rate_p': 6.66},
        'calibration': {'state': 'disabled'},
        'charge': {'start': REGULAR['start'].isoformat(),
                   'end': REGULAR['end'].isoformat(), 'rate_w': 3300,
                   'target_soc': 100, 'planned_kwh': 6.0, 'kind': 'regular'},
        'discharge': {'start': START.isoformat(), 'end': START.isoformat(),
                      'rate_w': 6000, 'target_soc': 4,
                      'kind': 'none', 'planned_kwh': 0},
        'pause': {'mode': 'Disabled', 'start': '00:00:00', 'end': '00:00:00'},
        'axle': {'action': 'ignored'},
    }


def apply(controller, periods=None, plan=None):
    return asyncio.run(apply_free_electricity(
        controller, periods if periods is not None else forecast(period()),
        deepcopy(plan or basic_plan()), REGULAR
    ))


def overnight_forecast(*windows):
    start = REGULAR['end']
    end = REGULAR['start'] + timedelta(days=1)
    rows = [
        {'start': (start + timedelta(hours=hour)).isoformat(),
         'end': (start + timedelta(hours=hour + 1)).isoformat(),
         'load_kwh': 0.5, 'pv_kwh': 0.0}
        for hour in range((end - start) // timedelta(hours=1))
    ]
    return {'attributes': {
        'confirmed_zero_import_windows': list(windows),
        'projected_free_charge_windows': list(windows),
        'battery_efficiency': {'charge': 0.95, 'discharge': 0.95},
        'forecast_no_slots': rows,
    }}


def defer(state, controller=None, plan=None, overnight=REGULAR):
    plan = plan or basic_plan()
    asyncio.run(defer_minimise_export_charge(controller or FakeController(), state, plan, overnight))
    return plan


def test_long_free_window_only_charges_overnight_for_the_morning_gap():
    six = REGULAR['end']
    state = overnight_forecast(period(six + timedelta(hours=2), six + timedelta(hours=10)))
    # 20% buffer plus 1 kWh of household demand at 95% discharge efficiency.
    plan = defer(state)
    assert plan['charge']['target_soc'] == 28
    assert plan['minimise_export']['free_period_deferral']['normal_target_soc'] == 100


def test_short_and_separate_free_slots_can_partially_replace_overnight_charge():
    six = REGULAR['end']
    first = period(six + timedelta(hours=2), six + timedelta(hours=2, minutes=20))
    second = period(six + timedelta(hours=6), six + timedelta(hours=6, minutes=10))
    one = defer(overnight_forecast(first))['charge']['target_soc']
    two = defer(overnight_forecast(first, second))['charge']['target_soc']
    assert 28 < two < one < 100


@pytest.mark.parametrize('blocker', ['gap', 'target', 'calibration', 'axle', 'projection', 'mode'])
def test_overnight_deferral_keeps_normal_target_when_assumptions_fail(blocker):
    six = REGULAR['end']
    state = overnight_forecast(period(six + timedelta(hours=2), six + timedelta(hours=10)))
    plan = basic_plan()
    controller = FakeController()
    if blocker == 'gap':
        state['attributes']['forecast_no_slots'].pop(2)
    elif blocker == 'target':
        controller.charge_cap = 25
    elif blocker == 'calibration':
        plan['calibration']['state'] = 'pending_deep_low'
    elif blocker == 'axle':
        plan['axle'].update(action='ready', event_start=(six + timedelta(hours=11)).isoformat(),
                            event_end=(six + timedelta(hours=12)).isoformat())
    elif blocker == 'projection':
        state['attributes']['projected_free_charge_windows'] = []
    else:
        controller.operation_mode = lambda: 'maximise_export'
    assert defer(state, controller, plan)['charge']['target_soc'] == 100


def test_supplier_slot_arms_only_in_minimise_export_and_later_edits_change_watch_key():
    state = overnight_forecast(period())
    controller = FakeController()
    assert apply(controller, state)['charge']['kind'] == 'free_electricity'
    controller.operation_mode = lambda: 'export_generated'
    assert apply(controller, state)['charge']['kind'] == 'regular'
    later = period(START + timedelta(hours=2), END + timedelta(hours=2))
    assert free_event_watch_key(state, controller.now(), include_supplier=True) != (
        free_event_watch_key(overnight_forecast(period(), later), controller.now(), include_supplier=True)
    )


def test_adjacent_half_hours_merged_and_not_extended():
    first = period(end=START + timedelta(minutes=30))
    second = period(start=START + timedelta(minutes=30))
    later = period(start=START + timedelta(hours=3), end=END + timedelta(hours=3))
    assert free_windows(forecast(later, second, first)) == [
        {'start': START, 'end': END},
        {'start': START + timedelta(hours=3), 'end': END + timedelta(hours=3)},
    ]


def test_invalid_manual_windows_fail_closed():
    assert free_windows(forecast({'start': START.isoformat(), 'end': START.isoformat()})) == []
    assert free_windows(forecast({'start': START.isoformat(), 'end': END.isoformat(), 'rate_p': -1})) == []
    assert free_windows(forecast({'start': START.isoformat(), 'end': END.isoformat(), 'rate_p': 0}, {'start': 'invalid'})) == []


def test_arm_at_exact_boundary_at_hardware_rate():
    c = FakeController()
    result = apply(c)
    assert result['charge']['kind'] == 'free_electricity'
    assert result['charge']['rate_w'] == 6000
    assert datetime.fromisoformat(result['charge']['start']) == START.astimezone(timezone.utc)
    assert datetime.fromisoformat(result['charge']['end']) == END.astimezone(timezone.utc)
    assert result['pause']['mode'] == 'Disabled'
    fields = asyncio.run(desired_inverter_fields(c, result, c.LOG))
    by_name = {name: val for name, _entity, val, _window in fields}
    assert by_name['charge_start'] == '14:00:00'
    assert by_name['charge_end'] == '15:00:00'
    assert by_name['charge_rate'] == 6000


def test_not_armed_early_and_nonzero_overrides_ignored():
    assert apply(FakeController(now=START - timedelta(minutes=16)))['charge']['kind'] == 'regular'
    assert apply(FakeController(), forecast(period(rate_p=0.01)))['charge']['kind'] == 'regular'


def test_boundaries_and_next_separate_free_period():
    s = forecast(period(), period(START + timedelta(hours=3), END + timedelta(hours=3)))
    phases = [
        free_event_watch_key(s, START - timedelta(minutes=16))[-1],
        free_event_watch_key(s, START - timedelta(minutes=15))[-1],
        free_event_watch_key(s, START)[-1],
        free_event_watch_key(s, END)[-1],
    ]
    assert phases == ['upcoming', 'armed', 'active', 'upcoming']
    assert free_event_watch_key(s, END + timedelta(hours=3)) is None


def test_active_free_charge_keeps_same_slot_and_rate():
    c = FakeController(now=START + timedelta(minutes=20),
                       previous={'charge': {'kind': 'free_electricity'}},
                       values={'cs': '14:00:00', 'ce': '15:00:00', 'cr': '6000'})
    result = apply(c)
    assert result['charge']['kind'] == 'free_electricity'
    assert result['charge']['rate_w'] == 6000
    # The active inverter rate, even if different from a fresh planning value,
    # is locked for an unchanged one-off free interval.
    c.ha.values['cr'] = '5800'
    actual_fields = asyncio.run(desired_inverter_fields(c, result, c.LOG))
    by_name = {name: val for name, _entity, val, _until in actual_fields}
    assert (by_name['charge_start'], by_name['charge_end'], by_name['charge_rate']) == (
        '14:00:00', '15:00:00', 5800)


def test_active_unowned_charge_is_never_interrupted():
    c = FakeController(now=START + timedelta(minutes=20),
                       values={'cs': '13:50:00', 'ce': '15:10:00'})
    assert apply(c)['charge']['kind'] == 'regular'


def test_expired_or_cancelled_free_charge_returns_to_regular_plan():
    c = FakeController(now=END, previous={'charge': {'kind': 'free_electricity'}},
                       values={'cs': '14:00:00', 'ce': '15:00:00'})
    p = apply(c)
    assert p['charge']['kind'] == 'regular'
    fields = asyncio.run(desired_inverter_fields(c, p, c.LOG))
    mapping = {field: value for field, _entity, value, _until in fields}
    assert (mapping['charge_start'], mapping['charge_end']) == ('23:00:00', '06:00:00')
    c.clock = START + timedelta(minutes=20)
    assert apply(c, forecast())['charge']['kind'] == 'regular'


def test_high_priority_controls_win():
    for override in [
        {'calibration': {'state': 'awaiting_deep_low'}},
        {'power_down': {'active': True}},
        {'intelligent_go': {'confirmed': True}},
        {'axle': {'action': 'peak_prepare_last_resort'}},
        {'discharge': {'start': START.isoformat(), 'end': END.isoformat(),
                       'kind': 'axle_export', 'planned_kwh': 5.0, 'rate_w': 6000}},
    ]:
        p = basic_plan()
        p.update(override)
        assert apply(FakeController(), plan=p)['charge']['kind'] == 'regular', override


def test_regular_offpeak_never_repurposed():
    c = FakeController(now=REGULAR['start'] + timedelta(minutes=5),
                       values={'cs': '23:00:00', 'ce': '06:00:00'})
    s = forecast(period(start=REGULAR['start'], end=REGULAR['start'] + timedelta(hours=1)))
    assert apply(c, s)['charge']['kind'] == 'regular'


def test_missing_hardware_rate_fails_closed():
    assert apply(FakeController(max_rate=None))['charge']['kind'] == 'regular'


def test_one_off_DST_phase_key_is_offset_aware():
    first = datetime.fromisoformat('2026-10-25T01:00:00+01:00')
    second = datetime.fromisoformat('2026-10-25T01:00:00+00:00')
    p = forecast(period(first, first + timedelta(minutes=30)),
                 period(second, second + timedelta(minutes=30)))
    windows = free_windows(p)
    assert len(windows) == 2
    assert free_event_watch_key(p, first - timedelta(minutes=15))[-1] == 'armed'


def test_dockerfile_installs_new_runtime_module():
    from pathlib import Path
    docker = (Path(__file__).parent / 'Dockerfile').read_text()
    assert 'COPY components/controller/controller_free_electricity.py /app/runtime/controller/controller_free_electricity.py' in docker
