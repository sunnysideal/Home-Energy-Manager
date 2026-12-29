"""Run a dedicated Home Assistant immersion switch with verified switch-off."""

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from controller_dhw_top_up import CUTOFF_MARGIN, SCHEDULE_ENTITY, SLOT, DhwTopUp
from controller_free_electricity import merge_zero_import_windows
from controller_utils import parse_dt

LOG = logging.getLogger('home_energy_controller')
POLL_SECONDS = 5
REQUEST_SECONDS = 2
OFF_SETTLE_SECONDS = 0.75


def tariff_deadlines(forecast, now, stale_after, future_tolerance):
    """Return the end of permission to run and the next tariff boundary, if known."""
    _, end, boundary = tariff_permission(forecast, now, stale_after, future_tolerance)
    return end, boundary


def tariff_permission(forecast, now, stale_after, future_tolerance, *, top_up=False):
    if not isinstance(forecast, dict) or forecast.get('state') in (None, 'unavailable', 'unknown'):
        return None, None, None
    attrs = forecast.get('attributes')
    if not isinstance(attrs, dict):
        return None, None, None
    generated = parse_dt(attrs.get('forecast_generated_at'))
    if generated is None or generated.utcoffset() is None:
        return None, None, None
    expires = generated + stale_after
    if generated > now + future_tolerance or expires <= now:
        return None, None, None

    if top_up:
        raw = attrs.get('confirmed_appliance_cheap_import_windows')
        # The Forecaster has already qualified these intervals by effective price.
        # Reuse the dated-window validator and merger without checking price again.
        windows = merge_zero_import_windows([
            {**row, 'rate_p': 0} if isinstance(row, dict) else row for row in raw
        ] if isinstance(raw, list) else None)
    else:
        windows = merge_zero_import_windows(attrs.get('confirmed_appliance_zero_import_windows'))
    for window in windows:
        start, end = window['start'], window['end']
        if top_up:
            end -= CUTOFF_MARGIN
        if end <= now or end <= start:
            continue
        if start > now:
            return None, None, min(start, expires)
        permitted_until = min(end, expires)
        return start, permitted_until, permitted_until
    return None, None, None


class ImmersionHeater:
    def __init__(self, ha, entity, forecast_entity, config):
        self.ha = ha
        self.entity = entity
        self.forecast_entity = forecast_entity
        self.stale_after = timedelta(minutes=int(config.get('forecast_stale_minutes', 15)))
        self.future_tolerance = timedelta(minutes=int(config.get('future_tolerance_minutes', 2)))
        self.notification_id = f'home_energy_manager_immersion_{entity.split(".", 1)[1]}'
        self.notification_posted = None
        self.off_pending = False
        self.permitted_until = None
        self.top_up = (DhwTopUp(config, self._entity_state)
                       if config.get('immersion_dhw_top_up_enabled') is True else None)
        self.publish_schedule = bool(self.top_up and config.get('publish_dhw_top_up_schedule'))

    def now(self):
        return datetime.now(timezone.utc)

    async def _request(self, operation, *args, deadline=None):
        timeout = REQUEST_SECONDS
        if deadline is not None:
            timeout = min(timeout, (deadline - self.now()).total_seconds())
        if timeout <= 0:
            return None
        try:
            async with asyncio.timeout(timeout):
                return await operation(*args)
        except Exception as exc:
            LOG.debug('Immersion heater %s: Home Assistant request failed: %r', self.entity, exc)
            return None

    async def _entity_state(self, entity, deadline=None):
        state = await self._request(self.ha.state, entity, deadline=deadline)
        return state.get('state') if isinstance(state, dict) else None

    async def _switch_state(self, deadline=None):
        return await self._entity_state(self.entity, deadline)

    async def _notify(self, service, **data):
        async def send():
            await self.ha.call_service('persistent_notification', service, {
                'notification_id': self.notification_id, **data,
            })
            return True

        return await self._request(send)

    async def _off(self):
        # The request can time out after HA accepted it. Check in all cases,
        # using a new state read rather than the service response.
        await self._request(self.ha.write, self.entity, 'off')
        await asyncio.sleep(OFF_SETTLE_SECONDS)
        state = await self._switch_state()
        if state == 'off':
            LOG.info('Immersion heater %s confirmed off', self.entity)
            await self._off_confirmed()
            return

        if not self.off_pending:
            LOG.error('Cannot confirm immersion heater %s is off (state: %s); retrying',
                      self.entity, state)
        self.off_pending = True
        if not self.notification_posted:
            self.notification_posted = await self._notify(
                'create', title='Immersion heater switch-off unconfirmed',
                message=f'Home Energy Manager could not confirm that `{self.entity}` is off. '
                        'Check the heater now. The controller will retry while it is running.',
            )

    async def _off_confirmed(self):
        self.off_pending = False
        if self.notification_posted is not False:
            if await self._notify('dismiss'):
                self.notification_posted = False

    async def reconcile(self, stop):
        now = self.now()
        if self.off_pending or (self.permitted_until and now >= self.permitted_until):
            # Honour the last accepted end even if the tariff read is slow.
            self.permitted_until = None
            if self.top_up:
                self.top_up.slot = None
            await self._off()
            return None

        previous_end = self.permitted_until
        forecast = await self._request(self.ha.state, self.forecast_entity, deadline=previous_end)
        cheap_start, self.permitted_until, next_boundary = tariff_permission(
            forecast, self.now(), self.stale_after, self.future_tolerance,
            top_up=self.top_up is not None,
        )
        state = None
        if self.permitted_until is not None or previous_end is None:
            state = await self._switch_state(deadline=self.permitted_until)
        if self.top_up:
            if self.permitted_until is None:
                self.top_up.slot = None
            elif not await self.top_up.allowed(self.now(), cheap_start, self.permitted_until, relay_on=state == 'on'):
                self.permitted_until = None
        if self.permitted_until is None and previous_end is not None:
            await self._off()
            return next_boundary

        now = self.now()
        if self.permitted_until and now < self.permitted_until and state in ('on', 'off'):
            start_deadline = self.permitted_until
            if self.top_up:
                start_deadline = min(start_deadline, self.top_up.slot + 2 * SLOT)
            if (state == 'off' and not stop.is_set()
                    and (start_deadline - now).total_seconds() > REQUEST_SECONDS):
                await self._request(self.ha.write, self.entity, 'on', deadline=start_deadline)
            return next_boundary

        self.permitted_until = None
        if state == 'off':
            await self._off_confirmed()
        else:
            await self._off()
        return next_boundary

    async def _publish_schedule(self, stop):
        while not stop.is_set():
            now = self.now()
            checks = await self.top_up.scheduled_checks(now)
            completed = self.top_up.completed_slot
            await self._request(self.ha.publish, SCHEDULE_ENTITY, 'ready' if checks is not None else 'unavailable', {
                'friendly_name': 'Scheduled DHW immersion top-ups',
                'generated_at': now.isoformat(),
                'checks': checks,
                'completed_check': (completed + SLOT).isoformat() if completed is not None else None,
                'cutoff_margin_seconds': int(CUTOFF_MARGIN.total_seconds()),
                'check_window_seconds': int(SLOT.total_seconds()),
            })
            try:
                await asyncio.wait_for(stop.wait(), timeout=60)
            except TimeoutError:
                pass

    async def run(self, stop):
        publisher = asyncio.create_task(self._publish_schedule(stop)) if self.publish_schedule else None
        try:
            while not stop.is_set():
                boundary = await self.reconcile(stop)
                wait = POLL_SECONDS
                if boundary is not None:
                    wait = max(0, min(wait, (boundary - self.now()).total_seconds()))
                try:
                    await asyncio.wait_for(stop.wait(), timeout=wait)
                except TimeoutError:
                    pass
        finally:
            if publisher:
                publisher.cancel()
            try:
                await self._off()
            finally:
                if publisher:
                    await asyncio.gather(publisher, return_exceptions=True)
