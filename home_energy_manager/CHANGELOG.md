# Release notes

## 0.1.163

- Fixed the heat pump forecast switching to degree days after midnight despite having weather and solar forecasts for the rest of today. The add-on log now shows which inputs are missing and how many slots are affected.
- Keeps the last heat pump forecast in place during a Home Assistant outage or while a previously available heating schedule is temporarily unreadable.

## 0.1.162

- Added **Exclude free periods from household load learning** under Advanced → Home forecast. Turn it on to prevent extra appliance use during confirmed 0p/kWh periods from inflating later household load forecasts.

## 0.1.161

- The Home Forecaster now learns typical household load for each weekday and half-hour. It blends the median from at least three matching days with the all-days baseline, so one unusually busy evening has less influence on future forecasts.

## 0.1.160

- Open **Web UI → Diagnostics** to see the latest reported status, update times and issues for the Home Forecaster, Heat Pump Forecaster, Controller and Axle. Each component has a read-only detail page.

## 0.1.159

- Configure Home Energy Manager from **Open Web UI → Settings**. Search Home Assistant entities, see their units and availability, and review changes before saving. Restart the app to apply saved settings. The tariff window editor is still available from the web interface.

## 0.1.158

- Confirmed free electricity now takes priority over scheduled DHW top-ups. The immersion relay stays on for the entire free period, day or night. HEMS learns free heating separately from paid top-ups and counts overlapping periods once.

## 0.1.157

- Scheduled immersion top-ups now start only while the EcoNext DHW run is still scheduled after the 30-minute head start. Single half-hour runs are excluded from control and forecasts. A top-up that has already started can continue to the cylinder target or cheap-rate cutoff.

## 0.1.156

- Fixed whole-home forecasts stopping when immersion-meter state history was unavailable. HEMS now tries five-minute Recorder statistics and falls back to forecast load that includes immersion when it cannot separate the two.

## 0.1.155

- Added optional immersion energy metering. Measured immersion use is excluded from the everyday household baseline and reported separately. Scheduled top-ups are learned from metered history and included in load, battery, grid and cost forecasts.

## 0.1.154

- Added optional immersion top-ups for any scheduled EcoNext hot-water slot during confirmed cheap electricity. Each slot gives the heat pump a 30-minute head start. The immersion uses the EcoNext cylinder temperature and live target, and stops five minutes before cheap electricity ends at the latest.

## 0.1.153

- Automatically detect EDF Power Perks periods and apply 0 p/kWh to import forecasts. Confirmed events also feed battery and immersion planning under the existing free-period rules, while the regular off-peak schedule still comes from the supplier tariff.

## 0.1.152

- Added an optional immersion heater switch that runs during confirmed 0 p/kWh import periods in active controller modes. The controller verifies switch-off using Home Assistant state, retries failures, and raises a persistent notification while switch-off remains unconfirmed.

## 0.1.151

- Added the **Add Overnight Charge Minute** Home Assistant button for manually increasing the saved allowance, up to 30 minutes.
- Fixed overnight charge feedback losing track of the active cheap window when the tariff forecast rolls forward before cutoff.

## 0.1.146

- Overnight charge feedback now adjusts from whether 100% SOC was observed during the regular cheap window. It no longer depends on a fresh cutoff SOC read or a narrow post-cutoff processing window.

## 0.1.145

- Added shadow ASHP forecasts using learned outdoor-temperature-band kWh/DD rates, with per-band training evidence and matched-target accuracy comparisons against the existing forecast.

## 0.1.144

- Overnight charge feedback now uses the SOC value available at the off-peak cutoff even when the entity has not changed recently. SOC readings up to six hours old are accepted; older readings are rejected.

## 0.1.142

- Minimise Export can lower the overnight battery charge before confirmed zero-price import slots, including supplier-published slots. It still honours the configured minimum SOC, protects paid-rate demand and preserves the safety buffer.
