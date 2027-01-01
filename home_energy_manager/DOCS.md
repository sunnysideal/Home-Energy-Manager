# Home Energy Manager

Home Energy Manager is a Home Assistant app that forecasts household energy use and can control a compatible home battery around tariffs, solar generation, heat-pump demand and optional EV/grid-service events.

This guide is written for a **fresh installation**. Start with `forecast_only`, confirm the data and forecasts are correct, and only then enable battery control.

## What the app does

Home Energy Manager provides four user-visible functions:

- **ASHP forecasting** — central-heating (CH) and domestic-hot-water (DHW) electricity demand.
- **Whole-home forecasting** — household load, PV, battery SOC, import/export and cost.
- **Battery control** — charge, discharge and pause planning using the selected operating mode.
- **Optional event support** — EV Smart Charging and Axle VPP events.

## Requirements

You need:

- Home Assistant with **Apps** support;
- an `aarch64` or `amd64` system;
- Home Assistant entities exposing the energy system measurements/settings described below;
- Recorder history for useful learning from previous household/ASHP behaviour;
- a weather entity with forecast temperatures;
- a compatible inverter integration if you want Home Energy Manager to control the battery.

An MQTT broker is recommended for normal entity discovery. When Home Assistant exposes its MQTT service to the app, no manual broker address is normally required.

## Install the app

1. Open **Settings → Apps → App store**.
2. Open **Repositories**.
3. Add:

   `https://github.com/sunnysideal/Home-Energy-Manager`

4. Refresh the App store.
5. Install **Home Energy Manager**.
6. Start the app and, as a Home Assistant administrator, select **Open Web UI → Settings**.
7. Configure the entities for your installation. Start with **Inverter → House load energy total** and **Battery**.
8. Leave **Operation mode** set to **Forecast only** (`forecast_only`).
9. Select **Review changes**, save, then restart the app from its Home Assistant app page.

Updates are delivered through the Home Assistant App store in the same way as other repository apps.

## Before configuring entities

In **Forecast only**, starting without a house-load energy entity opens the web interface for setup. Forecasting starts after you configure that meter and restart. Choose an entity with recent history in Recorder so Home Energy Manager can learn the household baseline.

The Settings page and the app's **Configuration** tab edit the same options. Entity suggestions show the friendly name, ID, unit and measurement type where available. You can type an ID directly if the entity is unavailable or not listed. Use **Advanced** for tuning and MQTT settings. To clear an existing MQTT password, use the **Configuration** tab.

Web Settings requires Home Assistant Supervisor 2026.11.0 or later. If you cannot open it, update Supervisor or configure the app from the **Configuration** tab.

An entity name is not enough to determine whether it is suitable. Check the entity under **Developer Tools → States** and confirm its state, unit and meaning.

Important distinctions:

- **Cumulative energy** means a total that increases over time, normally measured in `kWh`.
- **Power** is an instantaneous value, normally measured in `W` or `kW`.
- **SOC** is a battery percentage from `0` to `100`.
- **Configured charge/discharge rate** is an inverter setting/limit, not live battery power.

The default heat-pump and solar entity IDs in the app are examples from the development installation. Replace them unless your entities really use those IDs.

# Configuration

## 1. Battery

These inputs describe the physical battery. They are needed for the whole-home battery simulation and for controller operation.

| Setting | What to select |
|---|---|
| **State of charge** (`battery.soc`) | Current battery SOC percentage. |
| **Capacity** (`battery.capacity_kwh`) | Battery usable/configured capacity in kWh. |
| **Reserve SOC** (`battery.reserve_soc`) | Inverter minimum reserve percentage. |
| **Battery power** (`battery.power_w`) | Live battery power in watts. Use the integration's signed battery-power convention. |
| **Charge energy total** (`battery.charge_energy_total_kwh`) | Cumulative battery charging energy in kWh. Used for battery-efficiency learning. |
| **Discharge energy total** (`battery.discharge_energy_total_kwh`) | Cumulative battery discharge energy in kWh. Used for battery-efficiency learning. |

For basic forecasting, SOC and capacity are the most important battery inputs. For accurate learning, provide the cumulative charge/discharge totals as well.

## 2. Grid meters

| Setting | What to select |
|---|---|
| **Grid import energy total** (`grid.import_energy_total_kwh`) | True utility/smart-meter cumulative import in kWh. |
| **Grid export energy total** (`grid.export_energy_total_kwh`) | True utility/smart-meter cumulative export in kWh. |

When available, true grid-meter totals are preferred because they represent what the supplier sees. If these are not available, Home Energy Manager can use the configured inverter import/export totals as fallback inputs.

## 3. Inverter

These settings let the forecast reproduce the battery's current configuration and allow the controller to write future plans.

| Setting | What it represents |
|---|---|
| `inverter.house_load_energy_total_kwh` | Cumulative house/load energy in kWh measured on the battery side of the installation. |
| `inverter.import_energy_total_kwh` | Inverter cumulative grid import in kWh. |
| `inverter.export_energy_total_kwh` | Inverter cumulative grid export in kWh. |
| `inverter.max_rate_w` | Hardware maximum battery charge/discharge rate in watts. |
| `inverter.charge_rate_w` | Configured scheduled charge rate in watts. |
| `inverter.discharge_rate_w` | Configured scheduled discharge rate in watts. |
| `inverter.eco_mode` | Entity reporting the inverter's normal self-consumption/eco setting. |
| `inverter.charge_schedule_enabled` | Whether scheduled charging is enabled. |
| `inverter.discharge_schedule_enabled` | Whether scheduled discharging is enabled. |
| `inverter.pause_mode` | Current pause mode, such as Disabled/PauseCharge/PauseDischarge/PauseBoth. |
| `inverter.pause_start`, `inverter.pause_end` | Pause window start/end settings. |
| `inverter.charge_start_1`, `charge_end_1`, `charge_target_1` | First charge slot settings. |
| `inverter.charge_start_2`, `charge_end_2`, `charge_target_2` | Second charge slot settings. |
| `inverter.discharge_start_1`, `discharge_end_1`, `discharge_target_1` | First discharge slot settings. |
| `inverter.discharge_start_2`, `discharge_end_2`, `discharge_target_2` | Second discharge slot settings. |

For controller modes, configure all inverter settings that Home Energy Manager is expected to read or write. Do not point a schedule field at a live power sensor.

## 4. Tariff

Home Energy Manager can use current rates plus richer current-day/next-day rate entities.

| Setting | What to select |
|---|---|
| `tariff.import_current_rate` | Current import rate. |
| `tariff.export_current_rate` | Current export rate. |
| `tariff.import_current_day_rates` | Entity whose attributes contain today's import rate periods. |
| `tariff.import_next_day_rates` | Entity whose attributes contain tomorrow's import rate periods. |
| `tariff.edf_free_electricity_events` | Defaults to `auto`, which selects the EDF Electricity Free Electricity Session Events entity when exactly one is found. Enter the entity ID if you have multiple EDF accounts or renamed the entity, or enter `off` to disable automatic Power Perks periods. |
| `tariff.export_current_day_rates` | Entity whose attributes contain today's export rate periods. |
| `tariff.export_next_day_rates` | Entity whose attributes contain tomorrow's export rate periods. |

The detailed day-rate entities give the forecaster enough information to identify cheap/off-peak periods and model costs accurately. If tomorrow's import rates are missing, the forecaster can project only a complete, validated recurring tariff pattern using local clock time, including the spring and autumn clock changes. Temporary EDF smart charging discounts are not copied into tomorrow's regular tariff. Forecasts expose whether the selected overnight period is supplier-sourced or projected. If the source tariff is incomplete or contradictory, the add-on does not invent fixed overnight hours; the controller retains its previously programmed charge schedule rather than replacing it with an unverified window. Current-rate data alone is only a degraded fallback.

## 5. Solar

| Setting | What to select |
|---|---|
| `solar.energy_total_kwh` | Cumulative PV generation in kWh. |
| `solar.solcast_today` | Solcast-style forecast entity for today. |
| `solar.solcast_tomorrow` | Solcast-style forecast entity for tomorrow. |
| `solar.solcast_day_3` | Optional third-day forecast used to fill horizon gaps. |

The supplied Solcast entity IDs are examples. Replace them if your Solcast integration uses different names.

## 6. Heat pump / central heating

These inputs drive CH learning and forecasting.

| Setting | Required meaning |
|---|---|
| `heat_pump.ch_energy_total_kwh` | Cumulative electrical energy used for central/space heating, in kWh. |
| `heat_pump.outdoor_temperature` | Outdoor temperature in °C, ideally the heat pump's own shaded external sensor. |
| `heat_pump.weather` | Home Assistant weather entity that supplies forecast temperatures. |
| `heat_pump.summer_mode_off` | Controller threshold below which heating/winter mode becomes active. |
| `heat_pump.summer_mode_on` | Controller threshold above which summer mode suppresses normal space heating. |

All five are required by the current configuration schema.

## 7. Domestic hot water

| Setting | Required meaning |
|---|---|
| `dhw.energy_total_kwh` | Cumulative heat-pump DHW electrical energy in kWh. |
| `dhw.mode` | DHW mode entity, for example Off/On/Schedule. |
| `dhw.tank_temperature` | Main/current cylinder temperature in °C. |
| `dhw.target_temperature` | Configured DHW target temperature in °C. |
| `dhw.hysteresis` | DHW reheating hysteresis in °C. |
| `dhw.schedule_prefix` | Common entity-ID prefix used for the DHW weekday AM/PM schedule entities. |

Optional thermal inputs improve the tank model when available:

- `dhw.tank_upper_temperature` — upper cylinder sensor;
- `dhw.tank_lower_temperature` — lower cylinder sensor;
- `dhw.ambient_temperature` — temperature around the cylinder, useful for standing-loss modelling.

The DHW forecast estimates the electrical energy needed to reach the configured target from the simulated tank state. When the authoritative DHW forecast is temporarily unavailable, CH can continue updating while DHW is reported unavailable rather than being silently treated as zero.

## 8. EV Smart Charging (optional)

| Setting | Purpose |
|---|---|
| `ev.energy_total_kwh` | Cumulative energy measured at the EV charger, if available. |
| `ev.smart_charging_dispatch` | Entity containing planned/confirmed smart-charging dispatches. |
| `ev.smart_charging_active` | Entity indicating that smart charging is currently active/confirmed. |
| `ev.smart_charging_enabled` | Enables EV Smart Charging handling. |

EV energy is modelled separately from ordinary household baseline load when configured.

## 9. Energy strategy / controller

The default mode is `forecast_only`.

Important settings:

| Setting | Default | Meaning |
|---|---:|---|
| `operation_mode` | `forecast_only` | Selects controller behaviour. |
| `safety_buffer_soc` | 20% | Battery SOC buffer the controller aims to protect at the next regular off-peak period. |
| `minimise_export_min_soc` | 25% | Minimum SOC floor used by minimise-export planning; the controller may target higher when required to avoid peak import. |
| `calibration_enabled` | true | Enables periodic battery calibration planning. |
| `top_full_every_days` | 14 | Maximum interval between top-end/full calibration opportunities. |
| `deep_cycle_every_days` | 60 | Interval used for low-end calibration planning. |
| `deep_cycle_floor_soc` | 4% | Low-SOC calibration target/floor. |
| `reserve_dwell_minutes` | 15 | Time to remain at the low endpoint during a requested deep calibration. |
| `export_start` | 20:00 | Earliest normal forced export start in `export_generated`. |
| `preferred_charge_c_rate` | 0.25 | Preferred battery charge rate as a fraction of battery capacity per hour. |
| `max_charge_c_rate` | 0.4 | Normal maximum charge C-rate used by planning. |
| `charge_safety_margin_minutes` | 10 | Margin kept when sizing timed charging. |
| `generic_dwell_minutes` | 15 | Legacy configuration value; no additional top-completion dwell is applied by the current battery model. |
| `forecast_stale_minutes` | 15 | Forecast age after which controller data is treated as stale. |
| `write_retry_attempts` | 4 | Number of attempts for inverter writes. |
| `write_retry_delay_seconds` | 10 | Delay between write retries. |
| `controller_refresh_timeout_seconds` | 90 | Maximum wait for a refreshed forecast after controller changes. |

Most timing/deadband/rate-match settings under this section are advanced tuning values. Leave the defaults unless logs show a specific reason to adjust them.

## 10. Axle (optional)

Home Energy Manager reads Axle event data from Home Assistant entities supplied by the Axle integration; it does not log in to Axle itself.

Configure:

- event start time;
- event end time;
- Import/Export direction;
- event-window state;
- updated-at timestamp;
- package output entity (default `sensor.home_energy_manager_axle`).

Only qualifying **Export** events cause battery action. Import events may be reported but do not trigger battery charging/discharging.

## 11. Advanced settings

### Home forecaster

The defaults are suitable for most installations:

- history: 28 days;
- weekly household routine learning enabled, with same-weekday influence set to 1.5;
- exclusion of free periods from household load learning disabled;
- 5-minute whole-home simulation interval;
- fallback charge/discharge efficiency: 95%;
- minimum baseline load: 200 W;
- log level: INFO.

For each half-hour, the Home Forecaster blends the all-days baseline with the median load from the same weekday. It uses the all-days baseline alone until it has readings from at least three matching dates for that half-hour. This lets regular weekly routines influence the forecast without giving a single unusually busy evening the same influence. Raise **Same-weekday influence** if your household follows a strong weekly routine, or set it to 1.0 to use the all-days baseline alone.

If you run extra appliances when electricity is free, enable **Exclude free periods from household load learning** under **Web UI → Settings → Advanced → Home forecast**. The forecaster skips any half-hour that overlaps a confirmed 0p/kWh import period when learning ordinary household load or adjusting for recent usage. It recognises published supplier rates, EDF Power Perks and saved manual free periods. It remembers free periods it observes with the setting enabled; older samples are only skipped if their tariff can still be verified. Actual usage and costs are still reported, and the rules for free-period battery charging and immersion heating still apply.

### ASHP forecaster

Defaults include:

- degree-day base: 15.5 °C;
- fallback winter/summer thresholds: 11/12 °C;
- initial coefficient: 1.55 kWh/DD;
- 14-day heat-demand and COP training window; 30-day degree-day fallback training window;
- 48-hour forecast horizon;
- 30-minute ASHP output slots;
- 15-minute refresh interval;
- 250 L DHW tank volume;
- 5-minute DHW thermal sampling.

The threshold values in this advanced section are fallbacks; the live summer-mode threshold entities are preferred when available.

The CH model trains on Home Assistant's hourly long-term statistics for the configured space-heating electricity meter (kWh) and outdoor temperature (°C), plus `sensor.ashp_thermal_energy_meter_ch` (cumulative delivered heat in Wh), `sensor.openweathermap_wind_speed` (wind speed), and `sensor.givtcp_ch2423g299_pv_power` (instantaneous PV watts). It looks back 14 days and needs at least 10 usable days. This does not require changing Recorder's raw-history retention. The weather entity must provide hourly temperature and wind, and the configured Solcast entities must provide detailed half-hour PV forecasts. Today uses observations or forecast estimates for elapsed time and needs forecast coverage only for the rest of the day. Missing weather or PV coverage for that time selects the degree-day forecast for the affected day.

The CH schedule distinguishes Comfort from Eco; there is no separate post-setback recovery boost. If a previously available schedule cannot be read, the forecaster leaves the last published forecast in place until the full schedule is readable again. Check the forecast's `last_updated` and the ASHP forecast health sensor if an update is held during a Home Assistant restart.

### Battery learning

Battery learning settings control how charge/discharge sessions and idle periods are accepted. The defaults are deliberately conservative. Configure the cumulative battery charge/discharge energy entities before expecting useful efficiency learning.

### MQTT

Leave MQTT discovery enabled for normal Home Assistant presentation. With **Auto-discover broker** enabled, the app asks Home Assistant for the configured MQTT service. Only enter host/port/credentials when automatic discovery is not suitable.

# First start and verification

Keep `energy_strategy.operation_mode` set to `forecast_only`.

After starting the app, verify these areas in order.

## 1. Check the app log

Open the app's **Log** tab. Look for:

- unavailable/non-numeric required entities;
- missing weather forecast data;
- tariff data that could not be parsed;
- stale forecast warnings;
- DHW thermal model readiness/alignment messages.

Fix input problems before enabling control.

## 2. Check ASHP outputs

Useful entities include:

- `sensor.ashp_forecast_next_30m`
- `sensor.ashp_forecast_remaining_today`
- `sensor.ashp_forecast_next_24h`
- `sensor.ashp_forecast_next_48h`
- `sensor.ashp_forecast_ch_next_48h`
- `sensor.ashp_forecast_dhw_next_48h`
- `sensor.ashp_forecast_kwh_per_degree_day`
- `sensor.ashp_ch_forecast_mae`
- `sensor.ashp_forecast_health`
- `sensor.ashp_dhw_production_source`

The detailed 48-hour forecast is exposed in the `forecast` attribute and contains half-hour rows including `ch_kwh`, `dhw_kwh`, temperature and heating state.

Check `model` and `ch_fallback_reason` on the existing forecast entities to see whether heat demand ÷ COP or the degree-day fallback is in use. `ch_training_rejected_days` shows gaps or invalid values in the training data, and `ch_daily_models` shows the selection per local day when the fit is available. The add-on log reports separate missing and expected slot counts for forecast weather, forecast PV, and elapsed observations. Missing observations alone do not force a fallback while remaining coverage is complete. `sensor.ashp_ch_model_comparison` reports total bias, half-hour MAE, and recovery-window MAE on matching forecast issues and slots. Daily MAE uses one complete, pre-midnight issue per target day. The already-started slot has a separate score.

`sensor.ashp_ch_forecast_mae` validates the CH electrical-energy forecast against completed measured CH energy. It stores every forecast as originally issued, then scores completed target slots without overweighting repeated refreshes: headline, heating-active and temperature-band metrics use the latest forecast before each target slot, while horizon metrics use one representative forecast per target nearest the midpoint checkpoint of each horizon band. The sensor state is rolling CH MAE in kWh; attributes include raw observation count, scored sample count, signed bias (`forecast - actual`), RMSE, WAPE, forecast-horizon buckets, a heating-active summary and dynamic outdoor-temperature bands. This is diagnostic only and does not alter the learned kWh/DD coefficient.

A healthy forecast should update regularly. If DHW becomes unavailable, `sensor.ashp_forecast_health` reports degraded DHW status while CH may remain fresh.

## 3. Check whole-home outputs

Useful entities include:

- `sensor.home_energy_forecast`
- `sensor.home_energy_forecast_health`
- `sensor.home_energy_forecast_comparison`

The detailed forecast should show plausible load, CH, DHW, PV, battery, SOC, import/export and cost values. Compare current SOC and household load with the source entities before trusting future planning.

## 4. Check controller output

`sensor.home_energy_controller` reports controller state/reasoning. In `forecast_only`, it should not make inverter changes.

Battery-learning diagnostics may also be available, including charge-curve and learning/efficiency entities.

# Operating modes

## `forecast_only` — recommended first-run mode

Runs the forecasters and controller diagnostics without writing inverter/battery settings. Use this for installation, validation and troubleshooting.

## `minimise_export`

Designed for situations where exporting energy has little or no value. The controller tries to retain/use energy locally while still prioritising avoidance of peak-rate grid import and protection of the configured safety buffer. Overnight charging is sized from the forecast rather than treating the configured minimum SOC as a fixed target.

## `maximise_export`

Runs the normal optimisation strategy with an export-oriented objective while preserving controller safety rules. Use only when exported energy has sufficient value and your tariff/meter inputs are correctly configured.

## `export_generated`

Targets export related to genuine solar generation. Normal forced export does not begin before the configured `export_start`, must stop by the regular off-peak period, and confirmed EV Smart Charging periods do not permit normal forced export. True grid-export metering is preferred for measuring credited export.

## `axle_only`

Leaves normal battery behaviour alone except when Home Energy Manager needs to prepare for or execute a qualifying Axle **Export** event. Temporary settings are restored/replanned after the event. This is useful when Axle support is wanted without the normal daily optimiser.

## EV Smart Charging handover

During a currently confirmed discounted EV settlement half-hour, Home Energy Manager may charge the battery only where the forecast indicates a genuine need (such as arriving below the configured safety buffer at the next regular off-peak start). Once that need is met, it stops the EV battery top-up, preserves battery energy for the remainder of the confirmed half-hour and restores the separately planned regular overnight charge. EV top-ups cannot run beyond their confirmed settlement half-hour or be joined to the following overnight charge window.

## Axle overlay in normal modes

Qualifying Axle Export events can overlay `minimise_export`, `maximise_export` and `export_generated`. `forecast_only` remains completely write-free.

A known export event is armed in the inverter discharge schedule 15 minutes before it starts (`energy_strategy.axle_discharge_lead_minutes`, adjustable). Discharge starts at the exact Axle start time, at maximum inverter rate, subject to battery reserve. An Axle boundary watcher replans on new events, arming, start and end; the controller removes the one-off slot after the event so it cannot repeat the next day. The next available Axle event then uses the same schedule slot. Existing cheap-rate and last-resort top-up preparation are retained.

# Controller safety behaviour

Home Energy Manager's controller is designed around these priorities:

1. avoid avoidable peak-rate grid import;
2. preserve battery reserve/safety constraints;
3. optimise/export surplus energy.

Normal battery operation remains self-consumption/eco mode outside explicitly planned charge, discharge or pause periods.

The controller never uses the inverter charge-target SOC setting as a normal planning control. Charge quantity is controlled by schedule duration/rate. Forced discharge quantity is likewise controlled by duration while preserving the configured reserve target.

# Calibration

When calibration is enabled, Home Energy Manager can periodically plan top-end and low-end battery calibration opportunities.

**SoC monitoring remains active when automatic calibration is disabled.** Home Energy Manager records observed full (100%), low (the configured low endpoint, normally 4%), and downward 40%/20% crossings without starting an automatic calibration cycle. In Home Assistant, inspect `sensor.home_energy_manager_last_full_charge`, `sensor.home_energy_manager_last_low_soc`, `sensor.home_energy_manager_last_below_40_soc`, and `sensor.home_energy_manager_last_below_20_soc`. The latter two sensors include each crossing's SoC step and a ten-minute energy comparison when the corresponding cumulative battery charge and discharge energy meters are configured. Without those cumulative kWh meters, the crossing timestamps and SoC changes still update but the energy-based correction remains unavailable. These observations do not initiate a discharge or recharge; a manually requested low or high calibration still follows its existing completion rules.

For low calibration in `minimise_export`, the controller prefers natural household consumption to reduce SOC. Forced discharge/export is used only for the remaining shortfall when required, and the controller plans the recharge within the same cheap period when practical. If there is not enough cheap-rate time for the required low dwell and recharge, calibration is postponed rather than deliberately extending the recharge into peak-rate time.

# Troubleshooting

## Check component health in Diagnostics

As a Home Assistant administrator, open **Home Energy Manager → Open Web UI → Diagnostics**. Diagnostics and Settings require Home Assistant Supervisor 2026.11.0 or later.

The overview shows the state and last reported update for each component. Select a component to see more detail:

- **Home Forecaster:** last successful forecast, reported issues, optional tariff and EV inputs, and battery-model status.
- **Heat Pump Forecaster:** central heating and hot water availability separately, with forecast accuracy where available.
- **Controller:** reported operation mode, forecast input readiness, and plan timestamps or issues when published by that mode.
- **Axle:** integration availability and the current or next event, if there is one. “No event scheduled” is a normal status when the integration is available.

Select **Refresh diagnostics** to read the latest Home Assistant states. “Waiting for entity” means Home Assistant has no state for the displayed entity ID yet. If an update time is older than expected or a state is unavailable, check the app’s **Log** tab and look up the displayed entity in **Developer Tools → States**.

## The app starts but forecast entities are missing

- Check the app log for an unavailable required entity.
- Confirm MQTT is working if you expect MQTT-discovered entities.
- Check **Developer Tools → States** for the entity IDs.
- Restart the app after correcting configuration.

If the app log reports `database locked during preparation` or
`sensor.ashp_forecast_health` reports `ashp_database_locked`, heat pump and hot
water forecasts may be stale or unavailable. The app retries automatically
while the other components continue running.

## ASHP CH forecast is zero or implausible

- Confirm `heat_pump.ch_energy_total_kwh` is cumulative CH-only electrical energy.
- Confirm outdoor temperature is in °C and represents outdoor conditions.
- Confirm the weather entity provides hourly forecast temperatures.
- Check summer-mode thresholds and `sensor.ashp_forecast_kwh_per_degree_day`.
- Remember that several valid heating days are needed before learned data becomes representative.

## DHW forecast is unavailable

Check:

- DHW energy total;
- mode, target and hysteresis entities;
- tank temperature sensors;
- schedule prefix/entities;
- `sensor.ashp_dhw_production_source`;
- `sensor.ashp_forecast_health`;
- app log messages mentioning DHW thermal readiness/alignment.

CH should remain able to update during a DHW-specific failure.

## Whole-home forecast looks wrong

Check whether you accidentally selected:

- power (`W`) instead of cumulative energy (`kWh`);
- inverter import/export instead of true grid meters when true meters are available;
- a load meter that includes/excludes the EV differently from your configured EV measurement;
- stale or incomplete tariff/Solcast entities.

Compare the source entities with the forecast's current slot before adjusting advanced tuning values.

## Controller is not writing settings

- Confirm the mode is not `forecast_only`.
- Check `sensor.home_energy_controller` and the app log for the reason.
- Confirm the forecast is fresh.
- Confirm all configured inverter entities are available and writable through the underlying integration.
- Confirm another automation is not immediately overwriting the same settings.

## Unexpected charging/discharging

Return to `forecast_only` first. Then check:

- tariff periods;
- confirmed EV Smart Charging periods;
- Axle events;
- calibration state;
- safety-buffer and reserve values;
- the controller reason/status entity and logs.

Do not troubleshoot control behaviour by repeatedly changing advanced deadbands or timing values before the input data has been verified.

# Getting help

When reporting a problem, include:

- the Home Energy Manager version;
- selected operation mode;
- the relevant entity states/attributes;
- the app log covering the event;
- what you expected to happen and what actually happened.

Do not publish credentials, API keys or other secrets.


## Free electricity periods

EDF Power Perks periods are imported automatically from the EDF integration's **Free Electricity Session Events** entity. The forecaster applies 0 p/kWh to eligible import during the announced times, including adjacent periods across midnight. EDF bills at the underlying tariff and applies a credit separately. If the events entity is unavailable, the app uses the supplier tariff and any saved manual periods. The regular overnight off-peak window still comes from the supplier tariff.

To enter a period manually, open **Settings → Apps → Home Energy Manager → Open Web UI**. In **Free electricity periods**, select the start and end date/time and choose **Add period**. Repeat for separate periods. Saved periods appear below the form, where you can remove one at any time, including while it is active.

Periods are one-off, not recurring. They are stored by the app and remain available after restarting Home Assistant or the app. You do not need to create a template sensor, edit YAML, or restart the app when adding or removing a period. The displayed times use your Home Assistant timezone; ensure your device is set to the same timezone when entering a period.

The forecaster uses 0 p/kWh for import within a saved period and the usual supplier import price outside it. It checks for saved-period changes approximately every five seconds and updates its forecast. The regular overnight off-peak period is still identified from the supplier tariff, not these manual periods. Saved periods can trigger automatic battery charging and, if configured, immersion heating as described below. Supplier billing and any later account credit are not changed by the app.

If **Open Web UI** is missing, confirm you are running an app version that includes the free-electricity editor. If the forecast does not reflect a newly saved period, check the app log and `sensor.home_energy_forecast_health`.


### Automatic battery charging during free periods

In an active battery-control mode (`minimise_export`, `maximise_export` or `export_generated`), the Controller uses dated manual periods and confirmed EDF Power Perks periods to schedule forced battery charging at the inverter's reported maximum charging rate. Only the part of a Power Perks period outside regular off-peak is eligible for separate battery charging. Adjacent eligible periods are combined. Charge slot 1 is programmed **15 minutes before** the eligible period, to begin at its start and finish at its end. The controller automatically restores its usual overnight charge plan afterwards, including following a restart. Neither a second charge slot nor a separate automation is required.

This temporary charge uses the current `battery.inverter_max_rate_w` configured Home Assistant entity; it does not use the normal preferred/max C-rate settings. The controller does **not** write the user-owned inverter charge-target SOC. Charging can stop when that existing inverter SOC target is reached.

In **Minimise Export**, saved free periods, confirmed EDF Power Perks periods, and confirmed 0 p/kWh slots in the supplier's published import tariff can reduce the preceding overnight charge. The planner uses the actual slot times and can combine the benefit of several separate slots. It forecasts how much energy is needed before, between and after them, keeping the configured overnight minimum and enough charge to reach each free slot and the next regular cheap period with the safety buffer. A short free slot can still replace part of the overnight charge. If the forecast or battery inputs are incomplete, or free charging can't safely be relied on, the normal overnight plan applies. The controller sensor's `minimise_export.free_period_deferral` attribute shows the normal target, selected target and reason when the planner evaluates the change.

The **battery SOC forecast** also projects each eligible future free period from when it is configured, rather than waiting for the 15-minute inverter arming point. The physical simulation uses the inverter maximum charge rate, the battery charging efficiency and the current user-owned inverter charge-target SOC. The main forecast includes this charging and its impact on subsequent SOC and grid import; if the same interval is already programmed in the inverter it is counted only once. `forecast_no_slots` remains the unchanged Eco/no-forced-slots baseline. The Controller's Axle preparation can use a separate free-charge-only SOC projection when a free period completes before the Axle event. Free charging is not projected in passive modes or when a conflicting higher-priority action prevents it.

Free charging will not replace an independently owned charging session that is already running, overlap a regular overnight tariff window, or override required Axle, Power Down, calibration or confirmed EV charging controls. In Minimise Export, only the part of a zero-rate slot outside the regular overnight period is treated as separate free charging. Projected supplier tariffs, current-rate fallbacks and planned Intelligent EV dispatches do not qualify. In the other active modes, the normal overnight target still applies. `forecast_only` and `axle_only` do not schedule free charging.

### Automatic immersion heating during free periods

In the add-on's **Configuration → Energy strategy**, set **Immersion heater switch** (`immersion_heater_switch_entity`) to the Home Assistant entity that controls the heater, for example `switch.immersion_heater`. Leave it blank to disable this feature. It works in `minimise_export`, `maximise_export` and `export_generated`.

The add-on turns the relay on for the full duration of confirmed 0 p/kWh import periods from the supplier tariff, EDF Power Perks, or the free-period editor, day or night. Free heating takes priority over scheduled DHW top-ups and lets the immersion's own thermostat control the heating element. HEMS checks the relay on startup and switches it off when free electricity ends, is removed, or tariff data is no longer reliable, unless a scheduled top-up independently qualifies. Use a switch that reports the relay's actual state, and disable any other automations that control it before handing it over to the add-on.

After every switch-off command, the add-on reads the switch state back. If it cannot confirm `off`, it keeps trying and raises a persistent notification in Home Assistant. The notification is cleared once `off` is confirmed. If you see the notification, check the heater directly. The add-on cannot confirm that power draw stopped from switch state alone, or switch the heater off while Home Assistant is unreachable. Turn the heater off before removing or changing the configured switch.

### Scheduled EcoNext DHW immersion top-ups

To also use the switch for scheduled hot-water top-ups during paid cheap electricity, enable **Scheduled DHW immersion top-up** (`energy_strategy.immersion_dhw_top_up_enabled`). In the **DHW** section, use the EcoNext schedule mode and weekly schedule entities, the EcoNext cylinder sensor for `tank_temperature` (°C), and the EcoNext `target_temperature` number entity (°C).

The heat pump gets a 30-minute head start on each scheduled run. Consecutive enabled half-hours count as one run. The immersion can start in the following half-hour only if that run is still scheduled, confirmed cheap electricity covers the 30-minute mark, and the cylinder is below its live target. A single 30-minute run is too short. Once started, a top-up can continue past the scheduled run's end. It stops at the temperature target or five minutes before cheap electricity ends, whichever comes first. A later scheduled run gets its own check, including during the day. The immersion also switches off if the schedule is disabled or the required data becomes unavailable.

Cheap electricity means a confirmed effective import price at or below the regular off-peak rate, including confirmed free periods. If the regular off-peak rate cannot be verified, only confirmed 0 p/kWh periods qualify. Forecast-only prices and planned EV dispatches do not qualify.

### Immersion energy accounting

Under **Configuration → Domestic hot water**, set **Immersion energy total** (`dhw.immersion_energy_total`) to a cumulative immersion-only electricity sensor in Wh or kWh. Use a sensor with `total` or `total_increasing` state class and Recorder history. The whole-house load sensor must include the immersion, and the ASHP electricity meters must exclude it.

The Home Forecaster rebuilds the household baseline without immersion and also excludes immersion from its recent-load correction. `sensor.home_energy_forecast` shows `immersion_kwh` separately from ASHP `dhw_kwh` in the half-hour forecast and daily summaries. The daily summaries also show ordinary household consumption as `baseline_kwh`. Measured immersion remains part of measured total house load and grid consumption.

If the meter’s state history is missing, HEMS tries completed five-minute Recorder energy statistics. If it still cannot separate immersion for a period, it forecasts that period from household history that includes immersion and leaves the separate estimates unavailable. It does not add the same load again as a separate top-up.

HEMS learns free-period heating and scheduled top-ups separately from metered use. It includes eligible periods with zero consumption and does not count a scheduled top-up on top of free heating. It needs at least three metered examples for each part of a window. Estimates are included in total forecast load, battery SOC, grid import and cost; unlearned portions show `null` and contribute no estimate. Look at `immersion_forecast_status` for the learning state. Immersion energy is still measured and kept out of the baseline when scheduled top-up is disabled.

### Current effective import price

The Home Energy Forecaster publishes `sensor.home_energy_effective_import_price` with the current grid-import price in **p/kWh**. Its state incorporates manual import-price overrides and EDF Power Perks periods. It works in forecast-only mode.

The sensor attributes include `window_start`, `window_end`, `next_change` (offset-aware timestamps when known), `source` (`supplier`, `manual_override`, `edf_power_perks`, `supplier_current_rate`, or `unavailable`), and `manual_override_active`. The state is `unavailable` when the price cannot be determined. When only the supplier's current-rate entity is available, the sensor cannot predict the next tariff change.

For example, a Home Assistant automation can use a numeric-state trigger below 0.01 p/kWh to request a DHW boost when electricity becomes free, with a separate action to restore the normal DHW settings afterwards. Add your own cylinder temperature and schedule safeguards. **The sensor describes the grid price, not the source of energy currently supplying the heat pump:** a battery may still discharge during a cheap-price window unless separately configured to preserve its charge.


### Battery charge model and degraded charge scheduling

Home Forecaster learns charging behaviour separately for each battery SoC band. A sudden BMS SoC correction can produce a learned factor above 1.0; this remains visible as the raw/learned value, but the effective factor supplied for charge planning is limited to 0.05–1.0. The source learning history is retained unchanged. Warnings identify any band where the effective factor was constrained.

When the authoritative Home Forecaster battery-model sensor is temporarily invalid or unavailable, the controller cannot calculate a new charge duration. It enters degraded control without substituting a different battery model. If the inverter already has a nonempty charge slot wholly inside the regular cheap-rate window, the existing charge start, end and rate are preserved. When no such slot can be verified, the safe fallback uses the full regular cheap window. Normal delayed-start optimisation resumes when the model is valid again.

For an ordinary regular overnight plan whose logical target is 100%, the Controller keeps a small missed-full allowance in its own persistent state. A fresh SoC reading below 100% at the cheap-window cutoff adds one minute to the next eligible night, up to 30 minutes. Reaching 100% at least 15 minutes before the cutoff removes one minute; reaching it later leaves the allowance unchanged. The allowance is included in the duration feasibility calculation, so it moves the planned start earlier while the charge still ends by the regular cheap-window cutoff. It does not apply to intentional targets below 100%, calibration/event overlays or nights without a fresh cutoff SoC sample. The current value is exposed as `overnight_charge_duration_allowance_minutes` on the Controller sensor, with the pending window/outcome in `overnight_charge_feedback_pending`.

### ASHP CH schedule-aware forecast

`heat_pump.ch_schedule_prefix` points to fourteen EcoMAX CH weekly schedule bitmask number entities (default `number.heatpump_heatpump_schedule_`, such as `number.heatpump_heatpump_schedule_monday_am`). Bit on means normal heating and bit off means setback, not disabled heating. The ASHP Forecaster records the state of each half-hour when observed, and over time learns separate normal/setback kWh per degree-day coefficients. The historic overall coefficient remains the fallback for insufficient or missing observations; there is no retrospective schedule reconstruction. Inspect `sensor.ashp_forecast_normal_kwh_per_degree_day` and `sensor.ashp_forecast_setback_kwh_per_degree_day` for each class’s status.
