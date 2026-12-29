import asyncio
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

import controller_immersion_heater as heater_module
from config_migration import migrate_runtime_options
from controller_dhw_top_up import WEEKDAYS, schedule_bit
from controller_immersion_heater import ImmersionHeater, tariff_deadlines

START = datetime(2026, 12, 27, 23, 30, tzinfo=timezone.utc)
END = START + timedelta(minutes=10)
SWITCH = 'switch.immersion_heater'
FORECAST = 'sensor.home_energy_forecast'
WINDOWS = 'confirmed_appliance_zero_import_windows'
CHEAP_WINDOWS = 'confirmed_appliance_cheap_import_windows'


def forecast(*windows, generated=START):
    return {'state': 'ok', 'attributes': {
        'forecast_generated_at': generated.isoformat(),
        WINDOWS: list(windows),
    }}


def window(start=START, end=END, rate=0):
    return {'start': start.isoformat(), 'end': end.isoformat(), 'rate_p': rate}


class HomeAssistant:
    def __init__(self, switch='off'):
        self.switch = switch
        self.forecast = forecast(window())
        self.turn_off_works = True
        self.turn_off_errors = False
        self.actions = []
        self.states = {}

    async def state(self, entity):
        if entity == FORECAST:
            return self.forecast
        if entity in self.states:
            return {'state': self.states[entity]}
        assert entity == SWITCH
        self.actions.append(('read', self.switch))
        return {'state': self.switch}

    async def write(self, entity, state):
        assert entity == SWITCH
        self.actions.append(('write', state))
        if state == 'on' or self.turn_off_works:
            self.switch = state
        if state == 'off' and self.turn_off_errors:
            raise TimeoutError

    async def call_service(self, domain, service, data):
        assert domain == 'persistent_notification'
        assert data['notification_id'] == 'home_energy_manager_immersion_immersion_heater'
        self.actions.append(('notice', service))


@pytest.fixture(autouse=True)
def no_device_delay(monkeypatch):
    monkeypatch.setattr(heater_module, 'OFF_SETTLE_SECONDS', 0)


def deadlines(data, now):
    return tariff_deadlines(data, now, timedelta(minutes=15), timedelta(minutes=2))


def test_config_is_routed_to_controller():
    runtime, *_ = migrate_runtime_options({'energy_strategy': {
        'immersion_heater_switch_entity': SWITCH,
    }})
    assert runtime['controller']['immersion_heater_switch_entity'] == SWITCH


def test_exact_boundaries_and_adjacent_zero_rate_windows():
    data = forecast(window(end=START + timedelta(minutes=5)),
                    window(start=START + timedelta(minutes=5)))
    assert deadlines(data, START - timedelta(seconds=1)) == (None, START)
    assert deadlines(data, START) == (END, END)
    assert deadlines(data, END) == (None, None)


@pytest.mark.parametrize('row', [window(rate=-1), window(rate=0.01), window(rate=False),
                                {'start': START.isoformat(), 'end': END.isoformat()}])
def test_no_permission_without_explicit_zero_rate(row):
    assert deadlines(forecast(row), START) == (None, None)


@pytest.mark.parametrize('payload', [
    None,
    forecast(window(), generated=START - timedelta(minutes=16)),
    forecast(window(), generated=START + timedelta(minutes=3)),
    {'state': 'unavailable', 'attributes': forecast(window())['attributes']},
    {'state': 'ok', 'attributes': {'forecast_generated_at': START.isoformat(),
                                   'confirmed_zero_import_windows': [window()]}},
])
def test_missing_or_untrusted_tariff_has_no_permission(payload):
    assert deadlines(payload, START) == (None, None)


@pytest.mark.parametrize('cancelled', [False, True])
def test_turns_on_and_confirms_off_at_end_or_on_cancellation(cancelled):
    async def run():
        ha = HomeAssistant()
        heater = ImmersionHeater(ha, SWITCH, FORECAST, {})
        now = START
        heater.now = lambda: now
        stop = asyncio.Event()
        assert await heater.reconcile(stop) == END
        assert ha.switch == 'on'

        if cancelled:
            ha.forecast = forecast()
        else:
            now = END
        await heater.reconcile(stop)
        off_index = ha.actions.index(('write', 'off'))
        assert ha.actions[off_index + 1] == ('read', 'off')
        assert ha.switch == 'off'

    asyncio.run(run())


@pytest.mark.parametrize('reported_state', ['on', 'unavailable', None])
def test_unconfirmed_off_alerts_and_retries_even_if_period_becomes_free(reported_state):
    async def run():
        ha = HomeAssistant(reported_state)
        ha.turn_off_works = False
        ha.turn_off_errors = True
        ha.forecast = None
        heater = ImmersionHeater(ha, SWITCH, FORECAST, {})
        heater.now = lambda: START
        stop = asyncio.Event()

        await heater.reconcile(stop)
        assert ha.actions[-3:] == [('write', 'off'), ('read', reported_state), ('notice', 'create')]
        ha.forecast = forecast(window())
        await heater.reconcile(stop)
        assert ha.actions[-2:] == [('write', 'off'), ('read', reported_state)]
        assert heater.off_pending

        # The service times out after acting; the read-back still confirms OFF.
        ha.turn_off_works = True
        await heater.reconcile(stop)
        assert ha.actions[-3:] == [('write', 'off'), ('read', 'off'), ('notice', 'dismiss')]
        assert not heater.off_pending

    asyncio.run(run())


def test_shutdown_verifies_switch_off():
    async def run():
        ha = HomeAssistant('on')
        heater = ImmersionHeater(ha, SWITCH, FORECAST, {})
        stop = asyncio.Event()
        stop.set()
        await heater.run(stop)
        assert ha.actions[:2] == [('write', 'off'), ('read', 'off')]

    asyncio.run(run())


@pytest.mark.parametrize('start', [START, START.replace(hour=12)])
def test_free_electricity_overrides_schedule_and_keeps_the_exact_tariff_end(start):
    async def run():
        runtime, *_ = migrate_runtime_options({'energy_strategy': {'immersion_dhw_top_up_enabled': True}})
        config = runtime['controller']
        ha = HomeAssistant()
        ha.states = {
            config['dhw_mode_entity']: 'off',
            config['dhw_tank_temperature_entity']: '55',
            config['dhw_target_temperature_entity']: '55',
        }
        heater = ImmersionHeater(ha, SWITCH, FORECAST, config)
        stop = asyncio.Event()
        end = start + timedelta(minutes=10)
        ha.forecast = forecast(window(start, end), generated=start)
        ha.forecast['attributes'][CHEAP_WINDOWS] = [window(start, end)]
        now = start
        heater.now = lambda: now
        await heater.reconcile(stop)
        assert ha.switch == 'on'
        assert heater.top_up.slot is None
        now = end - timedelta(minutes=1)
        await heater.reconcile(stop)
        assert ha.switch == 'on'  # No five-minute margin for free heating.
        now = end
        await heater.reconcile(stop)
        assert ha.switch == 'off'
        off = ha.actions.index(('write', 'off'))
        assert ha.actions[off + 1] == ('read', 'off')

    asyncio.run(run())


@pytest.mark.parametrize('still_eligible', [True, False])
def test_free_heating_handoff_requires_independent_paid_permission(still_eligible):
    async def run():
        runtime, *_ = migrate_runtime_options({'energy_strategy': {'immersion_dhw_top_up_enabled': True}})
        config = runtime['controller']
        ha = HomeAssistant()
        prefix = config['dhw_schedule_prefix']
        ha.states = {
            config['dhw_mode_entity']: 'schedule',
            config['dhw_tank_temperature_entity']: '30',
            config['dhw_target_temperature_entity']: '55',
            prefix + 'sunday_pm': str(1 << 23),
            prefix + 'monday_am': '1',
        }
        heater = ImmersionHeater(ha, SWITCH, FORECAST, config)
        stop = asyncio.Event()
        midnight = START + timedelta(minutes=30)
        free_end = midnight if still_eligible else midnight + timedelta(minutes=30)
        now = free_end - timedelta(minutes=5)
        heater.now = lambda: now
        ha.forecast = forecast(window(START, free_end), generated=now)
        ha.forecast['attributes'][CHEAP_WINDOWS] = [window(START, midnight + timedelta(hours=2), rate=7)]
        await heater.reconcile(stop)
        assert ha.switch == 'on'
        assert heater.top_up.slot is None
        now = free_end
        await heater.reconcile(stop)
        if still_eligible:
            assert ha.switch == 'on'
            assert heater.top_up.slot == START
            assert ('write', 'off') not in ha.actions
        else:
            assert ha.switch == 'off'
            assert ('write', 'off') in ha.actions

    asyncio.run(run())


def test_each_cheap_dhw_slot_gets_a_top_up_using_the_live_target():
    async def run():
        runtime, *_ = migrate_runtime_options({'energy_strategy': {
            'immersion_dhw_top_up_enabled': True,
        }})
        config = runtime['controller']
        ha = HomeAssistant()
        heater = ImmersionHeater(ha, SWITCH, FORECAST, config)
        midnight = START + timedelta(minutes=30)
        end = midnight + timedelta(hours=3)
        temp = config['dhw_tank_temperature_entity']
        target = config['dhw_target_temperature_entity']
        prefix = config['dhw_schedule_prefix']
        ha.states = {
            config['dhw_mode_entity']: 'Schedule',
            temp: '51',
            target: '52',
            prefix + 'sunday_pm': str(1 << 23),
            prefix + 'monday_am': str((1 << 0) | (1 << 3) | (1 << 4)),
        }
        stop = asyncio.Event()

        async def check(now, expected, cheap_start=START):
            heater.now = lambda: now
            ha.forecast = forecast(generated=now)
            ha.forecast['attributes'][CHEAP_WINDOWS] = [window(cheap_start, end, rate=7)]
            await heater.reconcile(stop)
            assert ha.switch == expected

        await check(START + timedelta(minutes=29), 'off')
        await check(midnight, 'on')
        ha.states[target] = '51'
        await check(midnight + timedelta(seconds=5), 'off')
        ha.states[temp] = '50'
        # Target reached; do not cycle the relay for this slot.
        await check(midnight + timedelta(seconds=10), 'off')
        # The second contiguous block at midnight is not a new slot.
        await check(midnight + timedelta(minutes=30), 'off')
        # The second run is still scheduled when it qualifies, then can finish
        # the top-up even after the scheduled run ends.
        await check(midnight + timedelta(hours=2), 'on')
        for minutes in (10, 20, 30, 40, 50):
            await check(midnight + timedelta(hours=2, minutes=minutes), 'on')
        await check(end - timedelta(minutes=5, seconds=1), 'on')
        await check(end - timedelta(minutes=5), 'off')

    asyncio.run(run())


@pytest.mark.parametrize('delay', [timedelta(), timedelta(minutes=25)])
def test_cold_tank_does_not_start_immersion_after_a_single_block_dhw_run(delay):
    async def run():
        runtime, *_ = migrate_runtime_options({'energy_strategy': {'immersion_dhw_top_up_enabled': True}})
        config = runtime['controller']
        ha = HomeAssistant()
        heater = ImmersionHeater(ha, SWITCH, FORECAST, config)
        slot_end = START
        prefix = config['dhw_schedule_prefix']
        ha.states = {
            config['dhw_mode_entity']: 'Schedule',
            config['dhw_tank_temperature_entity']: '30',
            config['dhw_target_temperature_entity']: '55',
            prefix + 'sunday_pm': str(1 << 22),
        }
        now = slot_end + delay
        ha.forecast = forecast(generated=now)
        ha.forecast['attributes'][CHEAP_WINDOWS] = [
            window(slot_end - timedelta(minutes=30), now + timedelta(hours=2), rate=7),
        ]
        heater.now = lambda: now
        await heater.reconcile(asyncio.Event())
        assert ha.switch == 'off'
        assert ('write', 'on') not in ha.actions

    asyncio.run(run())


@pytest.mark.parametrize('missing', [
    'dhw_mode_entity', 'dhw_tank_temperature_entity', 'dhw_target_temperature_entity', 'schedule',
])
def test_missing_econext_data_switches_off_an_active_top_up(missing):
    async def run():
        runtime, *_ = migrate_runtime_options({'energy_strategy': {
            'immersion_dhw_top_up_enabled': True,
        }})
        config = runtime['controller']
        ha = HomeAssistant()
        heater = ImmersionHeater(ha, SWITCH, FORECAST, config)
        slot = START - timedelta(minutes=30)
        schedule, bit = schedule_bit(config['dhw_schedule_prefix'], slot.astimezone(ZoneInfo('Europe/London')))
        ha.states = {
            config['dhw_mode_entity']: 'Schedule',
            config['dhw_tank_temperature_entity']: '50',
            config['dhw_target_temperature_entity']: '52',
            schedule: str((1 << bit) | (1 << (bit + 1))),
        }
        ha.forecast = forecast()
        ha.forecast['attributes'][CHEAP_WINDOWS] = [window(rate=7)]
        heater.now = lambda: START
        stop = asyncio.Event()
        await heater.reconcile(stop)
        assert ha.switch == 'on'
        ha.states[config.get(missing, schedule)] = 'unavailable'
        await heater.reconcile(stop)
        assert ha.switch == 'off'
        index = ha.actions.index(('write', 'off'))
        assert ha.actions[index + 1] == ('read', 'off')

    asyncio.run(run())


def test_dhw_top_up_waits_30_elapsed_minutes_across_the_spring_clock_change():
    async def run():
        runtime, *_ = migrate_runtime_options({'energy_strategy': {
            'immersion_dhw_top_up_enabled': True,
        }})
        config = runtime['controller']
        slot = datetime(2027, 3, 28, 0, 30, tzinfo=timezone.utc)  # 00:30 GMT
        check_at = slot + timedelta(minutes=30)  # 02:00 BST
        schedule = config['dhw_schedule_prefix'] + 'sunday_am'
        ha = HomeAssistant()
        ha.states = {
            config['dhw_mode_entity']: 'Schedule',
            config['dhw_tank_temperature_entity']: '50',
            config['dhw_target_temperature_entity']: '52',
            schedule: str((1 << 1) | (1 << 4)),
        }
        heater = ImmersionHeater(ha, SWITCH, FORECAST, config)
        stop = asyncio.Event()

        async def check(now, cheap_start, expected):
            heater.now = lambda: now
            ha.forecast = forecast(generated=now)
            ha.forecast['attributes'][CHEAP_WINDOWS] = [
                window(cheap_start, check_at + timedelta(hours=1), rate=7),
            ]
            await heater.reconcile(stop)
            assert ha.switch == expected

        await check(check_at - timedelta(seconds=1), slot, 'off')
        await check(check_at + timedelta(seconds=2), check_at + timedelta(seconds=1), 'off')
        await check(check_at + timedelta(seconds=3), slot, 'on')

    asyncio.run(run())


def test_schedule_for_forecaster_dates_each_check_once():
    async def run():
        runtime, *_ = migrate_runtime_options({'energy_strategy': {'immersion_dhw_top_up_enabled': True}})
        config = runtime['controller']
        ha = HomeAssistant()
        heater = ImmersionHeater(ha, SWITCH, FORECAST, config)
        prefix = config['dhw_schedule_prefix']
        ha.states = {f'{prefix}{day}_{half}': '0' for day in WEEKDAYS for half in ('am', 'pm')}
        ha.states.update({
            config['dhw_mode_entity']: 'Schedule',
            config['dhw_tank_temperature_entity']: '50',
            config['dhw_target_temperature_entity']: '52',
            prefix + 'sunday_pm': str(1 << 23),
            prefix + 'monday_am': str((1 << 0) | (1 << 3) | (1 << 4) | (1 << 6)),
        })
        assert await heater.top_up.scheduled_checks(START + timedelta(hours=1)) == [
            '2026-12-28T00:00:00+00:00',
            '2026-12-28T02:00:00+00:00',
        ]

    asyncio.run(run())
