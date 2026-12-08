"""First refreshes overlap, null-usage retries are counted, time zones are cached."""

from datetime import UTC, datetime
import threading
import time
from unittest.mock import MagicMock, patch

from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from pyemvue.device import VueDevice, VueDeviceChannel, VueDeviceChannelUsage, VueUsageDevice
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

import custom_components.emporia_vue as emporia
from custom_components.emporia_vue.const import (
    DOMAIN,
    ENABLE_1D,
    ENABLE_1M,
    ENABLE_1MON,
)

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")


@pytest.fixture(autouse=True)
def _reset_globals():
    """Setup writes module-level device and time-zone state."""
    emporia.DEVICE_GIDS.clear()
    emporia.DEVICE_INFORMATION.clear()
    emporia.LAST_MINUTE_DATA.clear()
    emporia.LAST_DAY_DATA.clear()
    emporia.LAST_MONTH_DATA.clear()
    emporia._TZ_CACHE.clear()
    yield
    emporia.DEVICE_GIDS.clear()
    emporia.DEVICE_INFORMATION.clear()
    emporia.LAST_MINUTE_DATA.clear()
    emporia.LAST_DAY_DATA.clear()
    emporia.LAST_MONTH_DATA.clear()
    emporia._TZ_CACHE.clear()


@pytest.fixture
def entry(hass: HomeAssistant) -> MockConfigEntry:
    """A password config entry with only the minute sensors enabled."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_EMAIL: "user@example.com",
            CONF_PASSWORD: "pw",
            ENABLE_1M: True,
            ENABLE_1D: False,
            ENABLE_1MON: False,
        },
    )
    config_entry.add_to_hass(hass)
    return config_entry


def fake_vue() -> MagicMock:
    """A PyEmVue stand-in with one device that has one channel."""
    device = VueDevice(gid=1, manId="m", modelNum="Vue2", firmwareVersion="1")
    device.device_name = "Main"
    device.time_zone = "America/Los_Angeles"
    device.billing_cycle_start_day = 1
    device.channels = [VueDeviceChannel(gid=1, name="Main", channelNum="1,2,3")]
    usage = VueUsageDevice(gid=1, timestamp=datetime.now(UTC))
    usage.channels = {
        "1,2,3": VueDeviceChannelUsage(
            gid=1,
            usage=0.5,
            channelNum="1,2,3",
            name="Main",
            timestamp=datetime.now(UTC),
        )
    }
    vue = MagicMock()
    vue.get_devices.return_value = [device]
    vue.get_device_list_usage.return_value = {1: usage}
    vue.get_devices_status.return_value = ([], [])
    return vue


def patch_login():
    """Replace the networked sign-in."""

    async def login(loop, vue, entry_data):
        return True

    return patch.object(emporia, "async_login_vue", login)


async def test_first_refreshes_run_concurrently(hass: HomeAssistant, entry):
    """Minute, monthly and daily first refreshes overlap instead of running in turn."""
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, ENABLE_1D: True, ENABLE_1MON: True}
    )
    lock = threading.Lock()
    state = {"active": 0, "max": 0, "calls": 0}
    vue = fake_vue()
    usage = vue.get_device_list_usage.return_value

    def slow_usage(*_args, **_kwargs):
        with lock:
            state["active"] += 1
            state["calls"] += 1
            state["max"] = max(state["max"], state["active"])
        time.sleep(0.3)
        with lock:
            state["active"] -= 1
        return usage

    vue.get_device_list_usage.side_effect = slow_usage
    with patch_login(), patch.object(emporia, "PyEmVue", return_value=vue):
        started = time.monotonic()
        assert await hass.config_entries.async_setup(entry.entry_id)
        elapsed = time.monotonic() - started
    assert state["calls"] == 3
    assert state["max"] == 3
    assert elapsed < 0.85  # three sequential 0.3 s calls would take 0.9 s+


async def test_null_usage_retries_are_counted_in_the_sensor_data(
    hass: HomeAssistant, entry
):
    """A transient null channel is retried without blocking and shows in the counter."""
    vue = fake_vue()
    good = vue.get_device_list_usage.return_value
    nulled = fake_vue().get_device_list_usage.return_value
    nulled[1].channels["1,2,3"].usage = None
    vue.get_device_list_usage.side_effect = [nulled, good]
    with (
        patch_login(),
        patch.object(emporia, "PyEmVue", return_value=vue),
        patch("custom_components.emporia_vue.usage._sleep") as sleep,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    sleep.assert_awaited_once_with(2.0)
    method = hass.data[DOMAIN][entry.entry_id]["retry_update_methods"]["minute"]
    assert method.data_retries == 1 and method.total_failures == 0
    assert vue.get_device_list_usage.call_args.kwargs["max_retry_attempts"] == 1


async def test_time_zone_lookup_is_resolved_once():
    """#282: gettz opens files; resolve each zone once, not per device and poll."""
    emporia._TZ_CACHE.clear()
    with patch.object(emporia.dateutil.tz, "gettz", wraps=emporia.dateutil.tz.gettz) as g:
        first = await emporia.change_time_to_local(
            datetime(2026, 12, 2, 12, tzinfo=UTC), "America/Los_Angeles"
        )
        second = await emporia.change_time_to_local(
            datetime(2026, 12, 2, 13, tzinfo=UTC), "America/Los_Angeles"
        )
    assert g.call_count == 1
    assert (first.hour, second.hour) == (4, 5)
    emporia._TZ_CACHE.clear()
