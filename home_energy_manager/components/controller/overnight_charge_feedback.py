"""Small, bounded feedback adjustment for regular overnight charge duration."""

STEP_MINUTES = 1
MAX_MINUTES = 30
EARLY_FULL_THRESHOLD_MINUTES = 15


def adjust_allowance(current: int, *, missed_full: bool, reached_early: bool) -> int:
    """Move the allowance one minute toward correcting/releasing a valid result."""
    value = max(0, min(MAX_MINUTES, int(current)))
    if missed_full:
        return min(MAX_MINUTES, value + STEP_MINUTES)
    if reached_early:
        return max(0, value - STEP_MINUTES)
    return value


def regular_full_target_plan(plan: dict, calibration_state: str) -> bool:
    """Whether a plan is eligible to provide ordinary overnight feedback."""
    if not isinstance(plan, dict) or calibration_state not in ("normal", "disabled"):
        return False
    operation = plan.get("operation") or {}
    if operation.get("mode") not in ("maximise_export", "export_generated", "minimise_export"):
        return False
    if (plan.get("intelligent_go") or {}).get("confirmed"):
        return False
    if (plan.get("power_down") or {}).get("active"):
        return False
    if (plan.get("axle") or {}).get("active"):
        return False
    charge = plan.get("charge") or {}
    discharge = plan.get("discharge") or {}
    if charge.get("kind") == "free_electricity":
        return False
    if discharge.get("kind") in ("power_down", "axle_export", "intelligent_export_suspended"):
        return False
    try:
        return float(charge.get("target_soc")) >= 99.5
    except (TypeError, ValueError):
        return False
