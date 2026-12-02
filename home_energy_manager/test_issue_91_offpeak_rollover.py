from datetime import datetime, timedelta
import importlib.util
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
TZ = ZoneInfo("Europe/London")


def dt(day, hhmm):
    hour, minute = map(int, hhmm.split(":"))
    return datetime.fromisoformat(day).replace(hour=hour, minute=minute, tzinfo=TZ)


def load_module(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_forecaster_rollover_preserves_current_edf_window_until_end(monkeypatch):
    active = (dt("2026-09-14", "23:00"), dt("2026-09-15", "06:00"), 6.99)
    fake_base = SimpleNamespace(
        select_controller_offpeak=lambda rates, now, tz: None,
        find_overnight_blocks=lambda rates, tz: [active],
        LOG=SimpleNamespace(info=lambda *args, **kwargs: None),
        HAError=RuntimeError,
        main=lambda: None,
    )
    fake_runtime = ModuleType("battery_model_forecast_runtime")
    fake_runtime.base = fake_base
    monkeypatch.setitem(sys.modules, "battery_model_forecast_runtime", fake_runtime)
    module = load_module(
        ROOT / "components/home_forecaster/app/offpeak_rollover_runtime.py",
        "issue91_forecaster_runtime",
    )

    for clock in ("23:00", "23:05", "23:29", "23:30"):
        selected = module.select_controller_offpeak([], dt("2026-09-14", clock), TZ)
        assert selected[0] == dt("2026-09-14", "23:00")
        assert selected[1] == dt("2026-09-15", "06:00")
        assert selected[2] == 6.99

    selected = module.select_controller_offpeak([], dt("2026-09-15", "00:15"), TZ)
    assert selected[:2] == (dt("2026-09-14", "23:00"), dt("2026-09-15", "06:00"))


def test_forecaster_never_invents_octopus_hours_when_tariff_unknown(monkeypatch):
    fake_base = SimpleNamespace(
        select_controller_offpeak=lambda rates, now, tz: None,
        find_overnight_blocks=lambda rates, tz: [],
        LOG=SimpleNamespace(info=lambda *args, **kwargs: None),
        HAError=RuntimeError,
        main=lambda: None,
    )
    fake_runtime = ModuleType("battery_model_forecast_runtime")
    fake_runtime.base = fake_base
    monkeypatch.setitem(sys.modules, "battery_model_forecast_runtime", fake_runtime)
    module = load_module(
        ROOT / "components/home_forecaster/app/offpeak_rollover_runtime.py",
        "issue91_forecaster_missing_tariff",
    )
    try:
        module.select_controller_offpeak([], dt("2026-09-14", "23:05"), TZ)
    except RuntimeError as exc:
        assert "fixed tariff hours are not assumed" in str(exc)
    else:
        raise AssertionError("missing tariff data must fail explicitly")


def test_controller_does_not_treat_forecaster_current_window_as_following_window(monkeypatch):
    active = {"start": dt("2026-09-14", "23:00"), "end": dt("2026-09-15", "06:00"), "rate_p": 6.99}
    fake_core = SimpleNamespace()
    fake_runtime = ModuleType("minimise_export_core")
    fake_runtime.core = fake_core
    fake_runtime._shift_local_day = lambda controller, value, days: value + timedelta(days=days)
    fake_runtime._apply_axle_overlay = object()
    fake_runtime._current_regular_offpeak = lambda controller, window: active
    monkeypatch.setitem(sys.modules, "minimise_export_core", fake_runtime)
    module = load_module(
        ROOT / "components/controller/offpeak_rollover_runtime.py",
        "issue91_controller_runtime",
    )

    controller = SimpleNamespace(now=lambda: dt("2026-09-14", "23:05"))
    assert module._current_regular_offpeak(controller, active) is None

    following = {"start": dt("2026-09-15", "23:00"), "end": dt("2026-09-16", "06:00"), "rate_p": 6.99}
    assert module._current_regular_offpeak(controller, following) == active
    assert active["end"] < following["start"]


def test_runtime_image_packages_issue_91_guards():
    docker = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "offpeak_rollover_runtime.py /app/runtime/home_forecaster/axle_pricing_runner.py" in docker
    assert "minimise_export_runtime.py /app/runtime/controller/minimise_export_core.py" in docker
    assert "offpeak_rollover_runtime.py /app/runtime/controller/legacy_minimise_export_runtime.py" in docker


def test_forecast_serialization_allows_missing_overnight_soc():
    """Stale next-day tariff must not crash forecast attribute serialization."""
    import ast

    source = (ROOT / "components/home_forecaster/app/main.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    forecast = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "make_forecast")
    attrs = next(
        node.value for node in ast.walk(forecast)
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "attrs" for target in node.targets)
        and isinstance(node.value, ast.Dict)
        and any(isinstance(key, ast.Constant) and key.value == "overnight_start_soc" for key in node.value.keys)
    )
    expressions = {key.value: value for key, value in zip(attrs.keys, attrs.values) if isinstance(key, ast.Constant)}
    for key, variable in (("overnight_start_soc", "overnight_start_soc"),
                          ("overnight_start_soc_no_slots", "overnight_start_soc_no_slots")):
        expression = ast.Expression(expressions[key])
        compiled = compile(ast.fix_missing_locations(expression), "<forecast-attrs>", "eval")
        assert eval(compiled, {"int": int}, {variable: None}) is None
        assert eval(compiled, {"int": int}, {variable: 42}) == 42
