import asyncio
from datetime import datetime, timedelta, timezone

import pytest

import controller_immersion_heater as heater_module
from config_migration import migrate_runtime_options
from controller_immersion_heater import ImmersionHeater, tariff_deadlines

START = datetime(2026, 12, 27, 23, 30, tzinfo=timezone.utc)
END = START + timedelta(minutes=10)
SWITCH = 'switch.immersion_heater'
FORECAST = 'sensor.home_energy_forecast'
WINDOWS = 'confirmed_appliance_zero_import_windows'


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

    async def state(self, entity):
        if entity == FORECAST:
            return self.forecast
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
