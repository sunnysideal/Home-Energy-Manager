# IMPORTANT PROJECT INSTRUCTIONS
# Before modifying controller behaviour, read AGENTS.md.
# AGENTS.md contains authoritative hard invariants and change-control rules.
# Optimisation logic must never override those rules without explicit user approval.
"""Controller composition root for staged behaviour-preserving extractions."""
import os
import controller_legacy_core as _legacy
from common.mqtt import MQTTPublisher
from controller_db import DB
from controller_ha import HA
from controller_utils import as_float, parse_dt, clamp, iso, weighted_quantile, recency_weight
from controller_discovery import discover_from_forecast as _discover_from_forecast
from controller_minimise_offpeak import coordinate_minimise_offpeak as _coordinate_minimise_offpeak
from controller_export_generated import (
    update_effective_export_accounting as _update_effective_export_accounting,
    effective_export_accounting as _effective_export_accounting,
    export_generated_inputs as _export_generated_inputs,
    forecast_export_kwh_between as _forecast_export_kwh_between,
    forced_incremental_grid_export_kwh as _forced_incremental_grid_export_kwh,
    export_generated_end as _export_generated_end,
    export_generated_guardrail_end as _export_generated_guardrail_end,
    export_generated_topup_need as _export_generated_topup_need,
)
from controller_power_down import (
    power_down_protected_soc as _power_down_protected_soc,
    power_down_info as _power_down_info,
)
from controller_battery import (
    soc_at as _soc_at, forecast_battery_kwh_between as _forecast_battery_kwh_between,
    planned_discharge_soc_adjustment as _planned_discharge_soc_adjustment, projected_charge_start_soc as _projected_charge_start_soc,
    latest_charge_start_for_rate as _latest_charge_start_for_rate, choose_rate_and_start as _choose_rate_and_start,
    charge_minutes as _charge_minutes, choose_rate as _choose_rate,
    refresh_forecaster_model as _refresh_forecaster_model,
)
from controller_overnight_feedback import OvernightChargeFeedback
from controller_tariff import (
    offpeak_from_forecast as _offpeak_from_forecast, persist_offpeak as _persist_offpeak,
    fallback_offpeak as _fallback_offpeak, current_active_offpeak as _current_active_offpeak,
)
from controller_plan_applier import apply_plan as _apply_plan, apply_safe_fallback as _apply_safe_fallback
from controller_legacy_core import *  # noqa: F401,F403

_legacy.VERSION = os.environ.get('HOME_ENERGY_MANAGER_VERSION', _legacy.VERSION).strip() or _legacy.VERSION
VERSION = _legacy.VERSION

class Controller(_legacy.Controller, OvernightChargeFeedback):
    """Controller composed from the staged behaviour-preserving extractions."""
    LOG = _legacy.LOG

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.install_overnight_charge_allowance_button()

    def discover_from_forecast(self, state): return _discover_from_forecast(self, state)
    async def update_effective_export_accounting(self): return await _update_effective_export_accounting(self)
    def effective_export_accounting(self): return _effective_export_accounting(self)
    def export_generated_inputs(self, state): return _export_generated_inputs(self, state)
    def forecast_export_kwh_between(self, state, start, end, attr='forecast_no_slots'): return _forecast_export_kwh_between(self, state, start, end, attr)
    def forced_incremental_grid_export_kwh(self, state, start, end, rate_w): return _forced_incremental_grid_export_kwh(self, state, start, end, rate_w)
    def export_generated_end(self, state, start, latest, remaining_kwh, rate_w): return _export_generated_end(self, state, start, latest, remaining_kwh, rate_w)
    def export_generated_guardrail_end(self, state, start, latest, rate_w, arrival_soc, cap, reserve): return _export_generated_guardrail_end(self, state, start, latest, rate_w, arrival_soc, cap, reserve)
    def export_generated_topup_need(self, state, export_info, arrival_soc, cap, reserve, discharge_rate_w, window): return _export_generated_topup_need(self, state, export_info, arrival_soc, cap, reserve, discharge_rate_w, window)
    def power_down_protected_soc(self, state, session_end, next_offpeak_start, cap, reserve): return _power_down_protected_soc(self, state, session_end, next_offpeak_start, cap, reserve)
    async def power_down_info(self, state, window, cap, reserve, discharge_rate_w): return await _power_down_info(self, state, window, cap, reserve, discharge_rate_w)
    def soc_at(self,state,when,attr='forecast_no_slots'):return _soc_at(self,state,when,attr)
    def forecast_battery_kwh_between(self,state,start,end,attr='forecast_no_slots'):return _forecast_battery_kwh_between(self,state,start,end,attr)
    def planned_discharge_soc_adjustment(self,state,ds,de,rate_w,cap,reserve):return _planned_discharge_soc_adjustment(self,state,ds,de,rate_w,cap,reserve)
    def projected_charge_start_soc(self,state,when,adjust,reserve):return _projected_charge_start_soc(self,state,when,adjust,reserve)
    def latest_charge_start_for_rate(self,state,window,target,rate,cap,reserve,adjust,earliest=None,extra_minutes=0):return _latest_charge_start_for_rate(self,state,window,target,rate,cap,reserve,adjust,earliest,extra_minutes)
    def choose_rate_and_start(self,state,window,target,cap,reserve,adjust,hw,earliest=None,*,rates=(),extra_minutes=0):return _choose_rate_and_start(self,state,window,target,cap,reserve,adjust,hw,earliest,rates=rates,extra_minutes=extra_minutes)
    def charge_minutes(self,soc,target,rate,cap):return _charge_minutes(self,soc,target,rate,cap)
    def choose_rate(self,soc,target,cap,window,hw,*,rates=(),extra_minutes=0):return _choose_rate(self,soc,target,cap,window,hw,rates=rates,extra_minutes=extra_minutes)
    def offpeak_from_forecast(self,state):return _offpeak_from_forecast(self,state)
    def persist_offpeak(self,window):return _persist_offpeak(self,window)
    def fallback_offpeak(self):return _fallback_offpeak(self)
    def current_active_offpeak(self):return _current_active_offpeak(self)
    def pause_plan(self, window, state=None):
        plan = super().pause_plan(window, state)
        if self.operation_mode() == 'minimise_export' and plan.get('mode') == 'PauseDischarge':
            plan = dict(plan); plan['mode'] = 'Disabled'; plan['start'] = '00:00:00'; plan['end'] = '00:00:00'
        return plan
    async def learn_pending(self):
        """Controller no longer owns or updates the physical battery model."""
        return None
    async def plan(self, state, soc, window, fallback=False):
        source=await _refresh_forecaster_model(self)
        if source!='forecaster':
            reason=getattr(self,'_battery_model_unavailable_reason','forecaster_model_unavailable')
            self.err('planning','battery_model',f'Authoritative Home Forecaster battery model unavailable ({reason}); no Controller fallback is permitted',95)
            return None
        self.clear('planning','battery_model')
        plan = await super().plan(state, soc, window, fallback)
        plan = await _coordinate_minimise_offpeak(self, state, plan, window, fallback)
        if plan and plan.get('intelligent_go', {}).get('confirmed'):
            intelligent = plan['intelligent_go']
            if intelligent.get('pause_mode') == 'PauseDischarge': intelligent['pause_mode'] = 'PauseBoth'
        return plan
    async def publish_learning_entities(self):
        """Battery learning entities are published by Home Forecaster, not Controller."""
        return None
    async def finish_session(self,n,end_soc):
        # Keep non-model session/accounting lifecycle in the compatibility core,
        # but do not run Controller top-completion learning.
        await super().finish_session(n,end_soc)
    async def apply(self,plan,forecast=None):return await _apply_plan(self,plan,_legacy.LOG,forecast=forecast)
    async def safe(self,window,cap=None,hw=None):return await _apply_safe_fallback(self,window,cap,hw)

_legacy.Controller = Controller
