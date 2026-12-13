"""Day/month totals must not grow from substituted minute values; the API stays the source of truth."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from custom_components.emporia_vue import (
    apply_api_update_debounce,
    should_integrate_sample,
)

TZ = ZoneInfo("America/New_York")
MIDNIGHT = datetime(2026, 12, 2, 0, 0, tzinfo=TZ)


def _entry(usage: float, when: datetime, reset: datetime = MIDNIGHT) -> dict:
    return {"usage": usage, "reset": reset, "timestamp": when}


def test_lower_api_total_mid_day_is_taken() -> None:
    """Outside the reset debounce window the API total is used even when lower."""
    when = MIDNIGHT + timedelta(hours=15, minutes=11)
    existing = {"255396-1,2,3-1D": _entry(71.342, when - timedelta(minutes=1))}
    updated = {"255396-1,2,3-1D": _entry(68.116, when)}

    apply_api_update_debounce(updated, existing, "day")

    assert updated["255396-1,2,3-1D"]["usage"] == 68.116


def test_higher_api_total_mid_day_is_taken() -> None:
    """When the API catches up (backfill), its higher total is used."""
    when = MIDNIGHT + timedelta(hours=16, minutes=13)
    existing = {"255396-1,2,3-1D": _entry(68.17, when - timedelta(minutes=1))}
    updated = {"255396-1,2,3-1D": _entry(70.52, when)}

    apply_api_update_debounce(updated, existing, "day")

    assert updated["255396-1,2,3-1D"]["usage"] == 70.52


def test_new_period_may_start_lower() -> None:
    """After the reset, a lower value for the new period is not held up."""
    new_midnight = MIDNIGHT + timedelta(days=1)
    when = new_midnight + timedelta(hours=2)
    existing = {"255396-1,2,3-1D": _entry(80.0, when - timedelta(minutes=1), MIDNIGHT)}
    updated = {"255396-1,2,3-1D": _entry(1.5, when, new_midnight)}

    apply_api_update_debounce(updated, existing, "day")

    assert updated["255396-1,2,3-1D"]["usage"] == 1.5


def test_reset_debounce_still_lowers_lagging_total() -> None:
    """Inside the post-reset debounce window the existing min() rule still applies."""
    new_midnight = MIDNIGHT + timedelta(days=1)
    when = new_midnight + timedelta(minutes=5)
    existing = {"255396-1,2,3-1D": _entry(0.2, when - timedelta(minutes=1), new_midnight)}
    updated = {"255396-1,2,3-1D": _entry(80.3, when, new_midnight)}

    apply_api_update_debounce(updated, existing, "day")

    assert updated["255396-1,2,3-1D"]["usage"] == 0.2


def test_estimated_minute_samples_are_not_integrated() -> None:
    """A minute value substituted for a missing reading is not added to totals."""
    assert should_integrate_sample({"usage": 0.0096, "estimated": False})
    assert not should_integrate_sample({"usage": 0.0096, "estimated": True})
    # samples from before this change have no flag and are treated as measurements
    assert should_integrate_sample({"usage": 0.0096})
