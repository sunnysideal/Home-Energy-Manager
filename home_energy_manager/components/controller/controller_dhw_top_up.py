"""Authorize immersion top-ups from the live EcoNext DHW schedule and target."""

import asyncio
import math
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

SLOT = timedelta(minutes=30)
CUTOFF_MARGIN = timedelta(minutes=5)
SCHEDULE_ENTITY = 'sensor.home_energy_manager_dhw_top_up'
WEEKDAYS = ('monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday')


def schedule_bit(prefix, local):
    half = 'am' if local.hour < 12 else 'pm'
    return f'{prefix}{WEEKDAYS[local.weekday()]}_{half}', (local.hour % 12) * 2 + local.minute // 30


def number(value):
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


class DhwTopUp:
    def __init__(self, config, read_state):
        self.read_state = read_state
        self.tz = ZoneInfo(config.get('timezone', 'Europe/London'))
        self.mode = config.get('dhw_mode_entity')
        self.temperature = config.get('dhw_tank_temperature_entity')
        self.target = config.get('dhw_target_temperature_entity')
        self.schedule_prefix = config.get('dhw_schedule_prefix')
        self.slot = None
        self.completed_slot = None

    async def scheduled_checks(self, now):
        """Date each eligible check without consulting the tariff."""
        if not all((self.mode, self.temperature, self.target, self.schedule_prefix)):
            return None
        day = now.astimezone(self.tz).date()
        start = datetime.combine(day - timedelta(days=1), time.min, self.tz).astimezone(timezone.utc)
        end = datetime.combine(day + timedelta(days=2), time.min, self.tz).astimezone(timezone.utc)
        bits = [schedule_bit(self.schedule_prefix, (start + i * SLOT).astimezone(self.tz))
                for i in range((end - start) // SLOT)]
        entities = dict.fromkeys((self.mode, self.temperature, self.target, *(entity for entity, _ in bits)))
        states = dict(zip(entities, await asyncio.gather(*(self.read_state(entity) for entity in entities))))
        mode = str(states[self.mode]).lower()
        if mode in ('on', 'off'):
            return []
        if mode != 'schedule' or any(number(states[entity]) is None for entity in (self.temperature, self.target)):
            return None
        enabled = [self._enabled(states[entity], bit) for entity, bit in bits]
        if None in enabled:
            return None
        return [(start + (i + 1) * SLOT).isoformat() for i, (before, first, second) in
                enumerate(zip(enabled, enabled[1:], enabled[2:]), 1) if not before and first and second]

    async def allowed(self, now, cheap_start, deadline, *, relay_on):
        if not all((self.mode, self.temperature, self.target, self.schedule_prefix)):
            return False
        local = now.astimezone(self.tz)
        boundary = now - timedelta(minutes=local.minute % 30, seconds=local.second,
                                   microseconds=local.microsecond)
        # Admission needs two consecutive scheduled blocks. An already running
        # top-up can finish past the end of those blocks.
        running = relay_on and self.slot is not None
        slot = self.slot if running else boundary - SLOT
        if slot == self.completed_slot or slot + SLOT < cheap_start:
            self.slot = None
            return False
        start_entity, start_bit = schedule_bit(self.schedule_prefix, slot.astimezone(self.tz))
        prior_entity, prior_bit = schedule_bit(self.schedule_prefix, (slot - SLOT).astimezone(self.tz))
        next_entity, next_bit = schedule_bit(self.schedule_prefix, (slot + SLOT).astimezone(self.tz))
        entities = dict.fromkeys((self.mode, start_entity, prior_entity, self.temperature, self.target))
        if not running:
            entities[next_entity] = None
        states = dict(zip(entities, await asyncio.gather(*(
            self.read_state(entity, deadline=deadline) for entity in entities
        ))))
        if (str(states[self.mode]).lower() != 'schedule'
                or self._enabled(states[start_entity], start_bit) is not True
                or self._enabled(states[prior_entity], prior_bit) is not False
                or (not running and self._enabled(states[next_entity], next_bit) is not True)):
            self.slot = None
            return False
        temperature, target = number(states[self.temperature]), number(states[self.target])
        if temperature is None or target is None:
            self.slot = None
            return False
        if temperature >= target:
            self.completed_slot = slot
            self.slot = None
            return False
        self.slot = slot
        return True

    @staticmethod
    def _enabled(value, bit):
        mask = number(value)
        if mask is None or not mask.is_integer() or not 0 <= mask < 2**24:
            return None
        return bool(int(mask) & (1 << bit))
