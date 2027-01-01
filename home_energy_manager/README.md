# Home Energy Manager

Home Energy Manager is a Home Assistant app that forecasts household energy use and can control a compatible battery around electricity tariffs, solar generation, heat-pump demand and optional grid-service events.

## First start

For a new installation:

1. Start the app and select **Open Web UI → Settings**.
2. Choose the entity inputs for your installation and keep **Operation mode** set to **Forecast only** (`forecast_only`).
3. Disable optional event features you do not use, such as Axle or Power Down handling.
4. Review and save your settings, then restart the app.
5. Open **Web UI → Diagnostics** to check component status and any reported issues. See the app’s **Log** tab if you need more detail.
6. Confirm the ASHP and whole-home forecast entities are updating.
7. Confirm the forecast values and battery state match what you expect from Home Assistant.
8. Only then select a battery-control mode if you want Home Energy Manager to write inverter settings.

`forecast_only` does not write battery/inverter settings and is the recommended setup and troubleshooting mode.

## Main features

### ASHP forecast

Uses the past 14 days of delivered space heat, electricity, outdoor temperature, wind, and PV output to predict heat demand and heat-pump efficiency (COP). Hourly weather and Solcast then drive the existing ASHP forecast entities. The forecaster distributes space-heating electricity using Comfort/Eco schedule weights and gives domestic hot water priority. Today can use the primary model with incomplete observations as long as weather and Solcast cover the remaining slots. The degree-day model is used when training history or the required forecast inputs are unusable. If a previously available schedule becomes unreadable, the last published forecast is held until the schedule returns. See `model`, `ch_fallback_reason`, and `ch_daily_models` in the forecast attributes, and `sensor.ashp_ch_model_comparison` for a matched comparison of issued forecasts.

`sensor.ashp_weather_raw_mae` reports weather-forecast accuracy and shadow calibration diagnostics. Home Energy Manager learns a robust 30-day median temperature bias globally and for the 0–6h, 6–12h, 12–24h, 24–36h and 36–48h forecast horizons. Sparse horizon buckets fall back to the global correction, and learned corrections are limited to ±5°C. The sensor exposes raw MAE, shadow-corrected MAE, improvement percentage, sample counts and oldest/newest calibration samples.

The same sensor now exposes `temperature_analysis`, which focuses on the temperatures that matter for space heating. The configured **winter-mode threshold** is used as the heating-active boundary rather than assuming a fixed 11°C. Below that threshold the analysis uses fine temperature bands, normally 2°C wide with a narrower threshold-adjacent band when required. Warmer, non-heating ranges use broader bands. Each band reports sample count, distinct observed days, evidence state (`insufficient`, `observational` or `reliable`), median bias and raw/shadow MAE and RMSE.

`temperature_analysis.heating_active` summarises only observations whose actual outdoor temperature is below the configured winter threshold. This lets you judge whether weather calibration improves the part of the forecast that actually drives continuous weather-compensated space heating. A large number of repeated forecast snapshots from one day does not make a band reliable: the evidence state also requires observations across multiple distinct days.

Temperature bands mature independently. Home Energy Manager does not wait for the coldest winter temperatures before validating warmer heating-active ranges. When multiple adjacent heating-active bands become reliable, a temperature-dependent candidate model is fitted only across that observed contiguous range and scored chronologically against later days. Both a temperature-only linear model and a temperature-plus-horizon residual model are evaluated against the existing global/horizon correction. The candidate must improve held-out heating-active MAE by at least 5% before it is identified as the better shadow model, and it is never extrapolated beyond its validated temperature interval.

The app log records the global/horizon summary plus three additional temperature diagnostics: the heating-active summary, the per-temperature-band evidence, and the candidate model's validated range, training/holdout day counts, selected shadow model and held-out improvement.

All weather-bias learning remains diagnostic only. `calibration_applied` remains `false`, so neither the global/horizon correction nor any temperature-dependent candidate changes the production ASHP temperature forecast yet.

`sensor.ashp_ch_forecast_mae` scores the published 30-minute CH forecast against measured electricity for completed slots. Headline metrics use the latest forecast before the slot; each horizon bucket scores the issue nearest its midpoint. Its state is rolling MAE in kWh, with signed forecast-minus-actual bias, RMSE, WAPE, and horizon and temperature breakdowns in the attributes.

The `sensor.ashp_forecast_band_adjusted_*` entities provide a parallel shadow forecast using learned kWh/DD rates by outdoor-temperature band. They use schedule-specific rates where supported, then pooled band rates, and fall back to the existing schedule coefficient when band evidence is sparse. The original forecast entities remain unchanged. `sensor.ashp_ch_band_adjusted_forecast_mae` scores the shadow against actual CH energy; the app log reports both models and a matched-target MAE/WAPE/bias comparison. Shadow scoring starts from deployment and does not rewrite earlier forecasts.

### Short-term ASHP weather anchoring

The CH forecast uses the live outdoor temperature to correct the provider forecast
at the current time. The difference decays linearly to zero over
`advanced.ashp_forecaster.weather_anchor_hours` (default **4 hours**;
`0` disables it), using elapsed UTC time so DST transitions do not stretch it.
The adjusted temperature feeds both the 13/14 °C heating-mode hysteresis
(controller-configured thresholds) and fallback CH degree-day demand; DHW and historical
weather-bias training continue to use their existing input sources.

The anchor is skipped if the outdoor measurement is missing/nonfinite, older
than 90 minutes, more than 1 minute in the future, or differs by more than 5 °C
from the predicted current temperature. Each valid live-temperature adjustment is recorded in the ASHP log with the observed temperature, provider temperature, correction and decay duration. The existing forecast-slot schema is preserved.

### Whole-home forecast

Combines normal household load, ASHP demand, PV forecast, battery state/schedules, tariff data and optional EV Smart Charging into a forward simulation of load, SOC, import, export and cost.

`sensor.home_energy_cost_today` exposes the current **net actual energy cost so far today** in GBP. It is calculated from the Home Forecaster's existing actual totals as import cost minus export income, so export income can reduce the value below zero. The sensor also exposes today's import cost and export income as attributes. If actual pricing is incomplete, the sensor reports `unknown` rather than £0.

### Battery model diagnostics

`sensor.home_energy_manager_battery_model` exposes the Home Forecaster's learned SOC-band charging model. The Controller uses this model for charge-duration planning when it is valid and fresh. Charging time is calculated from the SOC-band model without any additional top-completion dwell; the independent configured charge safety margin still applies. In `minimise_export`, once the regular overnight charge slot starts, its programmed start, end and rate are preserved through the cheap-rate cutoff. The controller does not chase the final 1% SOC by increasing charge power or extending the end time. EV Smart Charging confirmed during the regular overnight cheap window does not alter or pause that normal battery charge. If the model is missing, stale, invalid or incompatible, the Controller does not substitute a local battery model; charge planning uses its safe/degraded path.

For an ordinary regular overnight plan with a 100% objective, the Controller also keeps a bounded missed-full time allowance. If a fresh SoC reading shows the battery did not reach 100% by the cheap-window end, the allowance grows by one minute for the next eligible night, up to 30 minutes. If it reaches 100% at least 15 minutes before the cutoff, the allowance decreases by one minute. The allowance shifts the planned charge start earlier but never extends charging beyond the cheap-rate window. It is shown in the Controller sensor attributes as `overnight_charge_duration_allowance_minutes`; stale or missing cutoff SoC data does not change it.

`sensor.home_energy_manager_battery_model_seed` exposes the Controller model used to initialise the Home Forecaster's learned battery state on a fresh data store. It is an internal hand-off entity and normally needs no user action.

### Battery control

Available operating modes can minimise export, maximise export, export an amount related to generated solar, remain forecast-only, or operate only for qualifying Axle events. Controller safety rules prioritise avoiding unwanted peak-rate import and protecting battery reserve/safety constraints.

In `minimise_export`, the overnight cheap-rate objective is adaptive rather than a fixed low SOC. Home Energy Manager charges as high as practical while leaving enough forecast battery headroom to absorb avoidable solar surplus before the next regular cheap period. The target is never allowed below the configured minimise-export floor or the SOC required to avoid forecast peak-rate import and preserve the safety buffer. Low-solar/high-load days therefore naturally tend toward a 100% overnight target, while sunnier surplus days may deliberately leave more battery capacity empty. If the required no-slots forecast coverage or battery inputs are incomplete, the target fails safe to 100%.

When confirmed [free electricity slots](DOCS.md#automatic-battery-charging-during-free-periods) are available after the overnight window, `minimise_export` can defer part of the overnight charge. It protects forecast household demand and the battery safety buffer through the paid gaps.

With MQTT connected, press **Add Overnight Charge Minute** (`button.home_energy_manager_add_overnight_charge_minute`) once for each minute to add to the regular 100% overnight charge allowance, up to 30 minutes. The allowance is saved across restarts and used in subsequent plans. It remains subject to automatic overnight feedback. View the current value in the `overnight_charge_duration_allowance_minutes` attribute on `sensor.home_energy_controller`.

For a GivEnergy All in One using GivTCP's Battery Charge Rate entity, `minimise_export` calculates the overnight start using a charge setting the inverter supports. GivTCP's Invertor Type and battery capacity sensors must be available for the same device. The scheduler checks the saved rate before programming the charge slot and uses the confirmed rate to recalculate the start if it differs.

The **Calibration enabled** setting controls automatic periodic battery calibration only. Battery SoC monitoring continues while it is off: actual 100%, configured low endpoint, and downward 40%/20% observations remain recorded without scheduling an automatic calibration. For energy-based SoC correction measurements at 40%/20%, configure both cumulative battery charge and discharge energy meters (kWh); missing meters do not prevent threshold timestamps from updating. Turning it off does not disable explicit one-shot calibration requests. `button.home_energy_manager_request_low_calibration` requests the normal low/deep calibration cycle. `button.home_energy_manager_request_high_calibration` requests the normal full/top calibration at the next safe/practical charging opportunity. Both requests remain subject to the Controller's tariff, event and safety priorities, survive restart while pending, and do not re-enable automatic calibration when it is disabled. A high request is only completed when the battery actually reports 100% SOC; a 99% or interrupted attempt remains incomplete.

`button.home_energy_manager_clear_calibration_state` abandons persisted calibration intent such as a pending manual request or an incomplete deep-calibration recharge. It preserves historical calibration timestamps, SOC observations and battery-learning data. The button itself does not write inverter settings; the next normal Controller plan converges any stale calibration schedule. If automatic calibration remains enabled and is genuinely due from its historical timer, the normal scheduler may derive a new calibration again.

### Optional integrations

- **EV Smart Charging**: supplies confirmed/planned charging information and optional EV energy measurement. Disable Smart Charging handling if you do not use it.
- **Axle VPP**: reads event information from the Home Assistant Axle integration and can prepare/control the battery for qualifying export events. Set `axle.enabled` to `false` if you do not use Axle.
- **Power Down**: supplier event handling controlled by `energy_strategy.power_down_enabled`. Disable it when no matching event/baseline entities are configured.
- **Immersion heater**: run a dedicated switch throughout confirmed free electricity periods, with optional scheduled EcoNext top-ups during paid cheap periods. An optional energy meter keeps immersion use separate from everyday household load. See [immersion setup](DOCS.md#automatic-immersion-heating-during-free-periods).
- **MQTT**: used for Home Assistant discovery/presentation when a broker is available; explicit broker details are normally unnecessary when Home Assistant can provide the MQTT service.

## Important safety note

Only one controller should write the inverter's charge, discharge and pause settings. Disable other battery-control automations before enabling a Home Energy Manager control mode.

## Complete guide

See [DOCS.md](DOCS.md) for installation, configuration, operating modes, output entities, verification and troubleshooting.
