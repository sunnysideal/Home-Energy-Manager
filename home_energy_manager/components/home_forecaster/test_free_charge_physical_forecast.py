"""Regression tests for free-electricity physical SOC simulation before arming."""
import importlib.util
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

source = Path(__file__).resolve().parent / "app" / "main.py"
spec = importlib.util.spec_from_file_location("free_charge_physical_module", source)
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)

TZ = ZoneInfo("Europe/London")
START = datetime.fromisoformat("2026-12-05T14:00:00+00:00")
END = START + timedelta(hours=1)
NOW = START - timedelta(hours=6)


def period(start=START, end=END, rate=0):
    return {"start": start.isoformat(), "end": end.isoformat(), "rate_p": rate}


def controller_status(mode="minimise_export", calibration="disabled", **extra):
    return {"state": "ok", "attributes": {
        "operation_mode": mode, "calibration": {"state": calibration},
        **extra,
    }}


def windows(overrides=None, status=None, now=NOW, regular=None, axle=None, confirmed_ev=False):
    return module.projected_free_charge_windows(
        overrides if overrides is not None else [period()],
        now, START + timedelta(days=1),
        status if status is not None else controller_status(),
        regular if regular is not None else [
            (datetime.fromisoformat("2026-12-05T23:30:00+00:00"),
             datetime.fromisoformat("2026-12-06T05:30:00+00:00"))
        ],
        axle_event=axle, confirmed_ev=confirmed_ev,
    )


def battery(**kwargs):
    return {
        "soc": 50.0, "capacity": 10.0, "reserve": 4.0,
        "max_rate_w": 6000, "charge_rate_w": 3200,
        "discharge_rate_w": 6000, "eco": True,
        "charge_enabled": False, "discharge_enabled": False,
        "charge_slots": [("23:30:00", "05:30:00", 100.0)],
        "discharge_slots": [],
        "pause_mode": "Disabled", "pause_start": "00:00:00",
        "pause_end": "00:00:00", **kwargs,
    }


def simulate(at, capacity_stored=5.0, hours=0.5, free=None, batt=None, axle=None):
    slot = {"start_dt": at, "duration_h": hours, "load_kwh": 0.3 * hours / 0.5,
            "pv_kwh": 0.0}
    return module.simulate_battery_fractional(
        slot, batt or battery(), capacity_stored, 0.95, 0.95,
        axle_event=axle, free_charge_windows=free,
    )


class FreeChargeForecastTest(unittest.TestCase):
    def test_confirmed_zero_windows_respect_manual_prices_and_regular_cutoff(self):
        middle = START + timedelta(minutes=30)
        confirmed = [{"start": START, "end": END, "rate_p": 0}]
        result = module.confirmed_zero_import_windows(
            confirmed, [period(middle, END, rate=12), period(END, END + timedelta(hours=1))],
            NOW, END + timedelta(hours=2), [(NOW, START + timedelta(minutes=15))],
        )
        self.assertEqual(result, [
            period(START + timedelta(minutes=15), middle),
            period(END, END + timedelta(hours=1)),
        ])

    def test_conflicting_supplier_rates_do_not_create_a_zero_slot(self):
        self.assertEqual(module.confirmed_zero_import_windows(
            [{"start": START, "end": END, "rate_p": rate} for rate in (0, 20)],
            [], NOW, END,
        ), [])

    def test_current_zero_slot_keeps_its_original_start_on_refresh(self):
        middle = START + timedelta(minutes=30)
        result = module.confirmed_zero_import_windows(
            [{"start": a, "end": b, "rate_p": 0} for a, b in ((START, middle), (middle, END))],
            [], middle, END,
        )
        self.assertEqual(result, [period()])

    def test_adjacent_windows_merge_and_nonzero_is_excluded(self):
        segments = windows([
            period(START, START + timedelta(minutes=30)),
            period(START + timedelta(minutes=30), END),
            period(END, END + timedelta(minutes=30), rate=0.1),
        ])
        self.assertEqual(segments, [(START, END)])

    def test_future_window_is_projected_hours_before_arming(self):
        intervals = windows()
        self.assertEqual(intervals, [(START, END)])
        ahead = simulate(START, free=intervals)
        normal = simulate(START)
        self.assertAlmostEqual(ahead[1], -3.0, places=5)
        self.assertAlmostEqual(ahead[0], 5.0 + 3.0 * 0.95, places=5)
        self.assertAlmostEqual(ahead[2], 3.3, places=5)
        self.assertGreater(ahead[0], normal[0])
        self.assertEqual(ahead[4], "forced_charge")

    def test_start_boundary_inside_half_hour_is_physical(self):
        interval = (START + timedelta(minutes=7), END)
        from_1350 = simulate(START - timedelta(minutes=10), hours=0.5,
                             free=[interval])
        # 13:50-14:07 Eco; 14:07-14:20 forced charge; no advance charging.
        self.assertEqual(from_1350[4], "forced_charge_partial")
        self.assertLess(-from_1350[1], 6.0 * 0.5)
        self.assertGreater(-from_1350[1], 1.1)

    def test_actual_programmed_charge_is_not_double_counted(self):
        programmed = battery(charge_enabled=True, charge_rate_w=6000,
                             charge_slots=[("14:00:00", "15:00:00", 100.0)])
        only_inverter = simulate(START, batt=programmed)
        with_projected = simulate(START, batt=programmed, free=windows())
        self.assertEqual(only_inverter, with_projected)

    def test_user_owned_charge_target_limits_projection(self):
        b = battery(charge_slots=[("23:30", "05:30", 70.0)])
        result = simulate(START, capacity_stored=6.8, batt=b, free=windows())
        self.assertAlmostEqual(result[0], 7.0, places=5)
        self.assertAlmostEqual(result[1], -(0.2 / 0.95), places=5)
        # The Axle free-only projection has no inverter slots but must still
        # honour the same user-owned charge target as the live forecast.
        no_slots = module.battery_without_forced_slots(b)
        no_slots["_forecast_user_charge_target_soc"] = 70.0
        free_only = simulate(START, capacity_stored=6.8, batt=no_slots, free=windows())
        self.assertAlmostEqual(free_only[0], result[0], places=5)

    def test_regular_window_is_excluded(self):
        self.assertEqual(windows(regular=[(START, END)]), [])

    def test_axle_overlap_is_excluded_but_later_axle_reflects_free_soc(self):
        axle = (START + timedelta(hours=2), START + timedelta(hours=3))
        self.assertEqual(windows(axle=axle), [(START, END)])
        self.assertEqual(windows(axle=(START + timedelta(minutes=20), END)), [])
        with_free = without_free = 5.0
        for hour in range(4):
            at = START + timedelta(minutes=30 * hour)
            with_free = simulate(at, with_free, free=windows(), axle=axle)[0]
            without_free = simulate(at, without_free, free=[], axle=axle)[0]
        self.assertGreater(with_free, without_free)
        self.assertGreater(with_free - without_free, 3.0)

    def test_unavailable_mode_or_higher_priority_blocks_projection(self):
        self.assertEqual(module.projected_free_charge_windows(
            [period()], NOW, END + timedelta(days=1), None, []), [])
        for mode in ("forecast_only", "axle_only"):
            self.assertEqual(windows(status=controller_status(mode=mode)), [])
        self.assertEqual(windows(status=controller_status(calibration="awaiting_deep_low")), [])
        self.assertEqual(windows(status=controller_status(power_down={"active": True})), [])
        self.assertEqual(windows(status=controller_status(axle={"action": "peak_prepare_last_resort"})), [])
        self.assertEqual(windows(confirmed_ev=True, now=START), [])
        self.assertEqual(windows(status=controller_status(discharge={
            "kind": "export", "start": START.isoformat(), "end": END.isoformat(),
        })), [])

    def test_invalid_or_expired_zero_windows_not_projected(self):
        self.assertEqual(windows([period(END, START)]), [])
        self.assertEqual(windows([period(rate=-1)]), [])
        self.assertEqual(windows([period(), {"start": "invalid"}]), [])
        self.assertEqual(windows(now=END), [])

    def test_dst_fallback_one_off_does_not_repeat(self):
        first = datetime.fromisoformat("2026-10-25T01:00:00+01:00")
        second = datetime.fromisoformat("2026-10-25T01:00:00+00:00")
        win = module.projected_free_charge_windows(
            [period(first, second)],
            datetime.fromisoformat("2026-10-24T12:00:00+01:00"),
            datetime.fromisoformat("2026-10-26T00:00:00+00:00"),
            controller_status(), [],
        )
        self.assertEqual(len(win), 1)
        self.assertEqual((win[0][1] - win[0][0]).total_seconds(), 3600)
        soc = simulate(first, free=win, hours=1.0)[0]
        no_free = simulate(first, hours=1.0)[0]
        self.assertGreater(soc, no_free)
        self.assertEqual(simulate(second, free=win)[4], "eco")

    def test_programmed_one_off_free_slot_never_repeats_tomorrow(self):
        programmed = battery(charge_enabled=True, charge_rate_w=6000,
                             charge_slots=[("14:00:00", "15:00:00", 100.0)])
        status = controller_status(charge={
            "kind": "free_electricity", "start": START.isoformat(), "end": END.isoformat(),
        })
        during = module.battery_with_dated_free_slot(programmed, START, status, TZ)
        after = module.battery_with_dated_free_slot(
            programmed, START + timedelta(days=1), status, TZ,
        )
        self.assertIs(during, programmed)
        self.assertEqual(during["charge_slots"][0][:2], ("14:00:00", "15:00:00"))
        self.assertEqual(after["charge_slots"][0][:2], ("00:00", "00:00"))
        self.assertEqual(simulate(START + timedelta(days=1), batt=after)[4], "eco")
        # Do not mask a different, subsequently programmed normal charge slot.
        regular = battery(charge_enabled=True,
                          charge_slots=[("23:30:00", "05:30:00", 100.0)])
        self.assertIs(module.battery_with_dated_free_slot(
            regular, START + timedelta(days=1), status, TZ), regular)

    def test_no_slots_counterfactual_does_not_use_future_free_charge(self):
        base = module.battery_without_forced_slots(battery())
        no_slots = simulate(START, batt=base)
        with_free = simulate(START, batt=base, free=windows())
        self.assertGreater(with_free[0], no_slots[0])
        self.assertEqual(no_slots, simulate(START, batt=base, free=None))


if __name__ == "__main__":
    unittest.main()
