"""Regression tests for the day/month reset debounce.

The day ("Energy Today") and month sensors are refreshed from the Emporia API every
15/30 minutes and integrated from minute data in between. If the API refresh is the
first update to observe a new period (before any minute integration has rolled the
tracked total over), a lagging API total used to be carried into the new period.
"""

from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from pyemvue.device import (
    VueDevice,
    VueDeviceChannel,
    VueDeviceChannelUsage,
    VueUsageDevice,
)
from pyemvue.enums import Scale
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components import emporia_vue
from custom_components.emporia_vue import apply_api_update_debounce
from custom_components.emporia_vue.const import (
    DOMAIN,
    ENABLE_1D,
    ENABLE_1M,
    ENABLE_1MON,
    SOLAR_INVERT,
)

TIME_ZONE = "America/Chicago"
TZ = ZoneInfo(TIME_ZONE)
DAY_ID = "1234-1,2,3-1D"
MONTH_ID = "1234-1,2,3-1MON"

YESTERDAY_MIDNIGHT = datetime(2026, 6, 9, tzinfo=TZ)
TODAY_MIDNIGHT = datetime(2026, 6, 10, tzinfo=TZ)
YESTERDAY_TOTAL = 28.0


def make_data(
    identifier: str, usage: float, reset: datetime, timestamp: datetime
) -> dict[str, dict[str, Any]]:
    """Build coordinator data for one channel, shaped like parse_flattened_usage_data."""
    return {
        identifier: {
            "device_gid": 1234,
            "channel_num": "1,2,3",
            "usage": usage,
            "scale": identifier.rsplit("-", 1)[1],
            "info": None,
            "reset": reset,
            "timestamp": timestamp,
        }
    }


def test_day_api_refresh_before_local_reset_does_not_carry_previous_day() -> None:
    """A lagging API total must not survive when the API refresh sees midnight first."""
    existing = make_data(
        DAY_ID,
        YESTERDAY_TOTAL,
        YESTERDAY_MIDNIGHT,
        TODAY_MIDNIGHT - timedelta(seconds=55),
    )
    updated = make_data(
        DAY_ID,
        YESTERDAY_TOTAL + 0.02,
        TODAY_MIDNIGHT,
        TODAY_MIDNIGHT + timedelta(seconds=5),
    )

    apply_api_update_debounce(updated, existing, "day")

    assert updated[DAY_ID]["usage"] == 0
    assert updated[DAY_ID]["reset"] == TODAY_MIDNIGHT
    # The previous data is replaced by the caller and must not be modified in place.
    assert existing[DAY_ID]["usage"] == YESTERDAY_TOTAL
    assert existing[DAY_ID]["reset"] == YESTERDAY_MIDNIGHT


def test_day_debounce_keeps_integrated_value_after_local_reset() -> None:
    """Once the local reset happened, the minute-integrated value bounds the API."""
    existing = make_data(
        DAY_ID, 0.2, TODAY_MIDNIGHT, TODAY_MIDNIGHT + timedelta(minutes=9)
    )
    updated = make_data(
        DAY_ID, YESTERDAY_TOTAL, TODAY_MIDNIGHT, TODAY_MIDNIGHT + timedelta(minutes=10)
    )

    apply_api_update_debounce(updated, existing, "day")

    assert updated[DAY_ID]["usage"] == 0.2


def test_day_debounce_lets_api_lower_integrated_value() -> None:
    """Inside the window the API may still correct the total downwards."""
    existing = make_data(
        DAY_ID, 0.2, TODAY_MIDNIGHT, TODAY_MIDNIGHT + timedelta(minutes=9)
    )
    updated = make_data(
        DAY_ID, 0.15, TODAY_MIDNIGHT, TODAY_MIDNIGHT + timedelta(minutes=10)
    )

    apply_api_update_debounce(updated, existing, "day")

    assert updated[DAY_ID]["usage"] == 0.15


@pytest.mark.parametrize(
    ("existing_usage", "existing_reset"),
    [
        (0.9, TODAY_MIDNIGHT),
        # Even a stale previous-period value must not clamp outside the window.
        (YESTERDAY_TOTAL, YESTERDAY_MIDNIGHT),
    ],
)
def test_day_api_value_passes_through_outside_debounce_window(
    existing_usage: float, existing_reset: datetime
) -> None:
    """After the debounce window the API value is trusted as-is."""
    existing = make_data(
        DAY_ID, existing_usage, existing_reset, TODAY_MIDNIGHT + timedelta(minutes=44)
    )
    updated = make_data(
        DAY_ID, 1.1, TODAY_MIDNIGHT, TODAY_MIDNIGHT + timedelta(minutes=45)
    )

    apply_api_update_debounce(updated, existing, "day")

    assert updated[DAY_ID]["usage"] == 1.1


def test_day_api_refresh_during_the_day_is_unchanged() -> None:
    """A normal mid-day refresh keeps the API value, higher or lower."""
    noon = TODAY_MIDNIGHT + timedelta(hours=12)
    existing = make_data(DAY_ID, 14.0, TODAY_MIDNIGHT, noon - timedelta(minutes=1))
    updated = make_data(DAY_ID, 14.3, TODAY_MIDNIGHT, noon)

    apply_api_update_debounce(updated, existing, "day")

    assert updated[DAY_ID]["usage"] == 14.3


def test_month_api_refresh_before_local_reset_does_not_carry_previous_cycle() -> None:
    """The same race on the billing-cycle start date must not carry the old cycle."""
    previous_cycle_start = datetime(2026, 5, 10, tzinfo=TZ)
    existing = make_data(
        MONTH_ID,
        850.0,
        previous_cycle_start,
        TODAY_MIDNIGHT - timedelta(seconds=55),
    )
    updated = make_data(
        MONTH_ID,
        850.02,
        TODAY_MIDNIGHT,
        TODAY_MIDNIGHT + timedelta(seconds=5),
    )

    apply_api_update_debounce(updated, existing, "month")

    assert updated[MONTH_ID]["usage"] == 0
    assert updated[MONTH_ID]["reset"] == TODAY_MIDNIGHT


def test_month_debounce_keeps_integrated_value_after_local_reset() -> None:
    """Once the cycle rolled over locally, the integrated value bounds the API."""
    existing = make_data(
        MONTH_ID, 0.2, TODAY_MIDNIGHT, TODAY_MIDNIGHT + timedelta(minutes=9)
    )
    updated = make_data(
        MONTH_ID, 850.0, TODAY_MIDNIGHT, TODAY_MIDNIGHT + timedelta(minutes=10)
    )

    apply_api_update_debounce(updated, existing, "month")

    assert updated[MONTH_ID]["usage"] == 0.2


def test_month_api_value_passes_through_after_reset_date() -> None:
    """Outside the billing-cycle reset date the monthly API value is trusted."""
    existing = make_data(
        MONTH_ID, 30.0, TODAY_MIDNIGHT, TODAY_MIDNIGHT + timedelta(days=1, minutes=4)
    )
    updated = make_data(
        MONTH_ID, 30.4, TODAY_MIDNIGHT, TODAY_MIDNIGHT + timedelta(days=1, minutes=5)
    )

    apply_api_update_debounce(updated, existing, "month")

    assert updated[MONTH_ID]["usage"] == 30.4


KWH_PER_MINUTE = 0.02
API_LAG = timedelta(minutes=10)


class FakeVue:
    """Stand-in for PyEmVue with a constant load and a day total that lags at midnight."""

    def login(self, **kwargs: Any) -> bool:
        """Accept any credentials."""
        return True

    def get_devices(self) -> list[VueDevice]:
        """Return one device with a single mains channel."""
        device = VueDevice(gid=1234)
        device.time_zone = TIME_ZONE
        device.billing_cycle_start_day = 1
        device.channels = [
            VueDeviceChannel(
                gid=1234, name="Main", channelNum="1,2,3", channelTypeGid=1
            )
        ]
        return [device]

    def get_device_list_usage(
        self,
        device_gids: list[str],
        instant: datetime,
        scale: str,
        unit: str = "KilowattHours",
    ) -> dict[int, VueUsageDevice]:
        """Return usage for the requested instant and scale."""
        local = instant.astimezone(TZ)
        if scale == Scale.MINUTE.value:
            usage = KWH_PER_MINUTE
        else:
            assert scale == Scale.DAY.value
            midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
            if local - midnight < API_LAG:
                # The API has not rolled over yet: still report all of yesterday.
                midnight -= timedelta(days=1)
            usage = (local - midnight) / timedelta(minutes=1) * KWH_PER_MINUTE
        device = VueUsageDevice(gid=1234, timestamp=instant)
        device.channels = {
            "1,2,3": VueDeviceChannelUsage(
                gid=1234,
                usage=usage,
                channelNum="1,2,3",
                name="Main",
                timestamp=instant,
            )
        }
        return {1234: device}


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_day_sensor_does_not_carry_previous_day_past_midnight(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Drive the real coordinators across midnight with the API refresh landing first."""
    monkeypatch.setattr(emporia_vue, "PyEmVue", FakeVue)
    monkeypatch.setattr(emporia_vue, "PLATFORMS", [])
    for name in ("LAST_MINUTE_DATA", "LAST_DAY_DATA"):
        monkeypatch.setattr(emporia_vue, name, {})
    monkeypatch.setattr(emporia_vue, "LAST_DAY_UPDATE", None)

    # Setup does the first API refresh at 23:45:00, so the next one is due on the
    # first poll more than 15 minutes later: 00:00:05, just after midnight.
    start = TODAY_MIDNIGHT - timedelta(minutes=15)
    freezer.move_to(start.astimezone(UTC))
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_EMAIL: "user@example.com",
            CONF_PASSWORD: "password",
            ENABLE_1M: True,
            ENABLE_1D: True,
            ENABLE_1MON: False,
            SOLAR_INVERT: True,
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.LOADED

    coordinators = hass.data[DOMAIN][entry.entry_id]
    minute_coordinator = coordinators["coordinator_1min"]
    day_coordinator = coordinators["coordinator_day_sensor"]
    assert day_coordinator.data[DAY_ID]["usage"] == pytest.approx(28.5)
    assert day_coordinator.data[DAY_ID]["reset"] == YESTERDAY_MIDNIGHT

    seen_after_midnight = 0
    for minute in range(1, 35):
        now = start + timedelta(minutes=minute, seconds=5)
        freezer.move_to(now.astimezone(UTC))
        await minute_coordinator.async_refresh()
        await day_coordinator.async_refresh()
        assert minute_coordinator.last_update_success
        assert day_coordinator.last_update_success

        day = day_coordinator.data[DAY_ID]
        if now < TODAY_MIDNIGHT:
            assert day["reset"] == YESTERDAY_MIDNIGHT
            assert day["usage"] == pytest.approx(28.5 + minute * KWH_PER_MINUTE)
            continue

        seen_after_midnight += 1
        elapsed_minutes = (now - TODAY_MIDNIGHT) / timedelta(minutes=1)
        assert day["reset"] == TODAY_MIDNIGHT, now
        # Never more than what could have been used since midnight (one sample of slack).
        assert 0 <= day["usage"] <= (elapsed_minutes + 1) * KWH_PER_MINUTE, now

    assert seen_after_midnight == 20
    # By 00:19 the 00:16 API refresh has trued the total up to the real value.
    assert day_coordinator.data[DAY_ID]["usage"] == pytest.approx(
        19 * KWH_PER_MINUTE, abs=2 * KWH_PER_MINUTE
    )

    assert await hass.config_entries.async_unload(entry.entry_id)
