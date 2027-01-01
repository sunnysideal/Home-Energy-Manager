FROM python:3.13-alpine
ARG BUILD_VERSION
ARG BUILD_ARCH
ENV HOME_ENERGY_MANAGER_VERSION="${BUILD_VERSION}"
LABEL io.hass.version="${BUILD_VERSION}" io.hass.type="app" io.hass.arch="${BUILD_ARCH}"
WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt
COPY launcher.py /app/launcher.py
COPY tariff_editor.py /app/tariff_editor.py
COPY settings_web.py config.yaml /app/
COPY settings_ui /app/settings_ui
COPY translations/en.yaml /app/translations/en.yaml
COPY config_migration.py /app/config_migration.py
RUN mkdir -p /app/runtime/ashp_forecaster /app/runtime/home_forecaster /app/runtime/axle /app/runtime/controller
COPY components/ashp_forecaster/app/main.py /app/runtime/ashp_forecaster/main.py
COPY components/ashp_forecaster/app/active_dd_training.py /app/runtime/ashp_forecaster/active_dd_training.py
COPY components/ashp_forecaster/app/ashp_database.py /app/runtime/ashp_forecaster/ashp_database.py
COPY components/ashp_forecaster/app/ha_errors.py /app/runtime/ashp_forecaster/ha_errors.py
COPY components/ashp_forecaster/app/ch_schedule.py /app/runtime/ashp_forecaster/ch_schedule.py
COPY components/ashp_forecaster/app/ch_heat_cop.py /app/runtime/ashp_forecaster/ch_heat_cop.py
COPY components/ashp_forecaster/app/forecast_runner.py /app/runtime/ashp_forecaster/forecast_runner.py
COPY components/ashp_forecaster/app/ch_forecast_validation.py /app/runtime/ashp_forecaster/ch_forecast_validation.py
COPY components/ashp_forecaster/app/weather_observations.py /app/runtime/ashp_forecaster/weather_observations.py
COPY components/ashp_forecaster/app/temperature_bias.py /app/runtime/ashp_forecaster/temperature_bias.py
COPY components/ashp_forecaster/app/runner.py /app/runtime/ashp_forecaster/runner.py
COPY components/ashp_forecaster/app/dhw_model.py /app/runtime/ashp_forecaster/dhw_model.py
COPY components/ashp_forecaster/app/dhw_simulator.py /app/runtime/ashp_forecaster/dhw_simulator.py
COPY components/ashp_forecaster/app/dhw_draw_detector.py /app/runtime/ashp_forecaster/dhw_draw_detector.py
COPY components/ashp_forecaster/app/dhw_passive_learner.py /app/runtime/ashp_forecaster/dhw_passive_learner.py
COPY components/ashp_forecaster/app/dhw_cycle_tracker.py /app/runtime/ashp_forecaster/dhw_cycle_tracker.py
COPY components/ashp_forecaster/app/dhw_cycle_learner.py /app/runtime/ashp_forecaster/dhw_cycle_learner.py
COPY components/ashp_forecaster/app/dhw_efficiency_learner.py /app/runtime/ashp_forecaster/dhw_efficiency_learner.py
COPY components/ashp_forecaster/app/dhw_startup_learning.py /app/runtime/ashp_forecaster/dhw_startup_learning.py
COPY components/ashp_forecaster/app/dhw_demand_learner.py /app/runtime/ashp_forecaster/dhw_demand_learner.py
COPY components/ashp_forecaster/app/dhw_history_bootstrap.py /app/runtime/ashp_forecaster/dhw_history_bootstrap.py
COPY components/ashp_forecaster/app/dhw_shadow_forecast.py /app/runtime/ashp_forecaster/dhw_shadow_forecast.py
COPY components/ashp_forecaster/app/dhw_shadow_runner.py /app/runtime/ashp_forecaster/dhw_shadow_runner.py
COPY components/ashp_forecaster/app/dhw_validation.py /app/runtime/ashp_forecaster/dhw_validation.py
COPY components/ashp_forecaster/app/dhw_validation_runner.py /app/runtime/ashp_forecaster/dhw_validation_runner.py
COPY components/ashp_forecaster/app/dhw_diagnostics_runner.py /app/runtime/ashp_forecaster/dhw_diagnostics_runner.py
COPY components/ashp_forecaster/app/dhw_state_validation.py /app/runtime/ashp_forecaster/dhw_state_validation.py
COPY components/ashp_forecaster/app/dhw_collector.py /app/runtime/ashp_forecaster/dhw_collector.py
COPY components/ashp_forecaster/app/dhw_production_selector.py /app/runtime/ashp_forecaster/dhw_production_selector.py
COPY components/home_forecaster/app/main.py /app/runtime/home_forecaster/main.py
COPY components/home_forecaster/app/tariff_calendar.py /app/runtime/home_forecaster/tariff_calendar.py
COPY components/home_forecaster/app/immersion_forecast.py /app/runtime/home_forecaster/immersion_forecast.py
COPY components/home_forecaster/app/axle_pricing_runner.py /app/runtime/home_forecaster/axle_pricing_core.py
COPY components/home_forecaster/app/battery_idle_runtime.py /app/runtime/home_forecaster/battery_idle_core.py
COPY components/home_forecaster/app/health_runtime.py /app/runtime/home_forecaster/health_runtime.py
COPY components/home_forecaster/app/battery_model_contract.py /app/runtime/home_forecaster/battery_model_contract.py
COPY components/home_forecaster/app/battery_model_seed.py /app/runtime/home_forecaster/battery_model_seed.py
COPY components/home_forecaster/app/battery_model_runtime.py /app/runtime/home_forecaster/axle_pricing_runner.py
COPY components/home_forecaster/app/battery_model_runtime.py /app/runtime/home_forecaster/battery_model_core.py
COPY components/home_forecaster/app/battery_model_forecast_runtime.py /app/runtime/home_forecaster/axle_pricing_runner.py
COPY components/home_forecaster/app/battery_model_forecast_runtime.py /app/runtime/home_forecaster/battery_model_forecast_runtime.py
COPY components/home_forecaster/app/offpeak_rollover_runtime.py /app/runtime/home_forecaster/axle_pricing_runner.py
COPY components/axle/main.py /app/runtime/axle/main.py
COPY components/controller/controller_legacy_core.py /app/runtime/controller/controller_legacy_core.py
COPY components/controller/app.py /app/runtime/controller/app_core.py
COPY components/controller/controller_discovery.py /app/runtime/controller/controller_discovery.py
COPY components/controller/controller_minimise_offpeak.py /app/runtime/controller/controller_minimise_offpeak.py
COPY components/controller/controller_free_electricity.py /app/runtime/controller/controller_free_electricity.py
COPY components/controller/controller_immersion_heater.py /app/runtime/controller/controller_immersion_heater.py
COPY components/controller/controller_dhw_top_up.py /app/runtime/controller/controller_dhw_top_up.py
COPY components/controller/controller_export_generated.py /app/runtime/controller/controller_export_generated.py
COPY components/controller/controller_power_down.py /app/runtime/controller/controller_power_down.py
COPY components/controller/controller_battery.py /app/runtime/controller/controller_battery.py
COPY components/controller/controller_overnight_feedback.py /app/runtime/controller/controller_overnight_feedback.py
COPY components/controller/overnight_charge_feedback.py /app/runtime/controller/overnight_charge_feedback.py
COPY components/controller/controller_tariff.py /app/runtime/controller/controller_tariff.py
COPY components/controller/controller_plan_applier.py /app/runtime/controller/controller_plan_applier.py
COPY components/controller/controller_overlay_pipeline.py /app/runtime/controller/controller_overlay_pipeline.py
COPY components/controller/controller_utils.py /app/runtime/controller/controller_utils.py
COPY components/controller/controller_db.py /app/runtime/controller/controller_db.py
COPY components/controller/controller_ha.py /app/runtime/controller/controller_ha.py
COPY components/controller/minimise_export_headroom.py /app/runtime/controller/minimise_export_headroom.py
COPY components/controller/minimise_export_runtime.py /app/runtime/controller/minimise_export_runtime.py
COPY components/controller/minimise_export_runtime.py /app/runtime/controller/legacy_minimise_export_runtime.py
COPY components/controller/minimise_export_runtime.py /app/runtime/controller/minimise_export_core.py
COPY components/controller/offpeak_rollover_runtime.py /app/runtime/controller/legacy_minimise_export_runtime.py
COPY components/controller/controller_overlay_runtime.py /app/runtime/controller/minimise_export_runtime.py
COPY components/controller/calibration_coordinator.py /app/runtime/controller/calibration_coordinator.py
COPY components/controller/active_runtime.py /app/runtime/controller/app.py
COPY components/controller/active_runtime.py /app/runtime/controller/active_runtime.py
COPY components/controller/manual_low_calibration_runtime.py /app/runtime/controller/app.py
COPY components/controller/manual_low_calibration_runtime.py /app/runtime/controller/manual_low_calibration_runtime.py
COPY components/controller/manual_high_calibration_runtime.py /app/runtime/controller/manual_high_calibration_runtime.py
COPY components/controller/calibration_charge_runtime.py /app/runtime/controller/app.py
COPY components/controller/forecast_only.py /app/runtime/controller/forecast_only.py
COPY components/controller/axle_only.py /app/runtime/controller/axle_only_core.py
COPY components/controller/axle_only_runtime.py /app/runtime/controller/axle_only.py
COPY common /app/common
COPY run.sh /run.sh
RUN chmod a+x /run.sh /app/launcher.py
CMD ["/run.sh"]
