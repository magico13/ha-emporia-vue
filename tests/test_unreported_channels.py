"""Channels that have never reported a numeric usage must not become 0.0 W entities."""

from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from pyemvue.device import VueDevice, VueDeviceChannel, VueDeviceChannelUsage, VueUsageDevice
from pyemvue.enums import Scale, Unit
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

import custom_components.emporia_vue as emporia
from custom_components.emporia_vue.const import DOMAIN, ENABLE_1D, ENABLE_1M, ENABLE_1MON

NOW = datetime(2026, 12, 2, 12, tzinfo=UTC)


def fake_vue() -> MagicMock:
    """A PyEmVue stand-in with one device that has one named channel."""
    device = VueDevice(gid=1, manId="m", modelNum="Vue2", firmwareVersion="1")
    device.device_name = "Main"
    device.time_zone = "America/Los_Angeles"
    device.billing_cycle_start_day = 1
    device.channels = [VueDeviceChannel(gid=1, name="Main", channelNum="1,2,3")]
    usage = VueUsageDevice(gid=1, timestamp=NOW)
    usage.channels = {
        "1,2,3": VueDeviceChannelUsage(
            gid=1, usage=0.5, channelNum="1,2,3", name="Main", timestamp=NOW
        )
    }
    vue = MagicMock()
    vue.get_devices.return_value = [device]
    vue.get_devices_v1.return_value = [device]
    vue.get_device_list_usage.return_value = {1: usage}

    def _usage_v1(device_gids, instant, scale, energy_unit=None):
        # The integration prefers the V1 usage call; serve the same usage, and no
        # voltage data (this fake device has no mains voltage channels).
        if energy_unit == Unit.VOLTS:
            return {}
        return vue.get_device_list_usage.return_value

    vue.get_device_list_usage_v1.side_effect = _usage_v1
    vue.get_devices_status.return_value = ([], [])
    return vue


def patch_login():
    async def login(loop, vue, entry_data):
        return True

    return patch.object(emporia, "async_login_vue", login)


def patch_no_stream():
    """Keep the SSE device-status stream out of these setup tests."""
    return patch.object(emporia, "EmporiaStreamClient", None)

MAINS_FROM = "sensor.mainsfromgrid_power_minute_average"
MAINS_TO = "sensor.mainstogrid_power_minute_average"
POWER_SENSOR = "sensor.main_power_minute_average"

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")


def usage_device(gid: int, **channels: float | None) -> VueUsageDevice:
    dev = VueUsageDevice(gid=gid, timestamp=NOW)
    for num, value in channels.items():
        dev.channels[num] = VueDeviceChannelUsage(
            gid=gid, usage=value, channelNum=num, name=num, timestamp=NOW
        )
    return dev


@pytest.fixture(autouse=True)
def _reset_globals():
    """parse_flattened_usage_data reads and writes module-level panel state."""
    emporia.DEVICE_INFORMATION.clear()
    emporia.LAST_MINUTE_DATA.clear()
    emporia.LAST_DAY_DATA.clear()
    emporia.LAST_MONTH_DATA.clear()
    yield
    emporia.DEVICE_INFORMATION.clear()
    emporia.LAST_MINUTE_DATA.clear()
    emporia.LAST_DAY_DATA.clear()
    emporia.LAST_MONTH_DATA.clear()


def _panel(gid: int = 1, *channel_nums: str) -> VueDevice:
    device = VueDevice(gid=gid, manId="m", modelNum="Vue2", firmwareVersion="1")
    device.device_name = "Main"
    device.time_zone = "America/Los_Angeles"
    device.billing_cycle_start_day = 1
    device.channels = [
        VueDeviceChannel(gid=gid, name=num, channelNum=num) for num in channel_nums
    ]
    return device


async def test_handle_none_usage_returns_none_until_a_value_exists():
    """A never-seen channel is not filled with 0; a later gap reuses the last value."""
    assert emporia.handle_none_usage(Scale.MINUTE.value, "1-MainsFromGrid-1MIN") is None
    emporia.LAST_MINUTE_DATA["1-MainsFromGrid-1MIN"] = {"usage": 0.25}
    assert emporia.handle_none_usage(Scale.MINUTE.value, "1-MainsFromGrid-1MIN") == 0.25
    emporia.LAST_MONTH_DATA["1-x-1MON"] = {"usage": 1.5}
    assert emporia.handle_none_usage(Scale.MONTH.value, "1-x-1MON") == 1.5


async def test_parse_skips_null_and_missing_but_keeps_reported_zero():
    """usage 0 is real data; usage null and a missing sample are not."""
    device = _panel(1, "1,2,3", "7")
    emporia.DEVICE_INFORMATION[1] = device
    flattened = {
        "1-1,2,3-1MIN": VueDeviceChannelUsage(
            gid=1, usage=0.0, channelNum="1,2,3", name="Main", timestamp=NOW
        ),
        "1-MainsFromGrid-1MIN": VueDeviceChannelUsage(
            gid=1, usage=None, channelNum="MainsFromGrid", name="MainsFromGrid", timestamp=NOW
        ),
    }
    data: dict = {}
    await emporia.parse_flattened_usage_data(flattened, Scale.MINUTE.value, data, NOW, NOW)
    assert "1-1,2,3-1MIN" in data
    assert data["1-1,2,3-1MIN"]["usage"] == 0.0
    assert "1-7-1MIN" not in data  # listed on the device, missing from this sample
    assert "1-MainsFromGrid-1MIN" not in data
    # Null special channels must not be added to the device either.
    assert all(ch.channel_num != "MainsFromGrid" for ch in device.channels)


async def test_parse_keeps_mains_legs_that_only_have_voltage():
    """Mains_A/B have no usage, only voltage from the separate VOLTS request.

    They must still reach the data so the voltage sensors get a reading, without a
    usage value that could be integrated. A merged branch circuit with voltage but no
    usage is still skipped.
    """
    emporia.DEVICE_INFORMATION[1] = _panel(1, "1,2,3", "Mains_A", "Mains_B", "2")
    flattened = {
        "1-1,2,3-1MIN": VueDeviceChannelUsage(
            gid=1, usage=0.3, channelNum="1,2,3", name="Main", timestamp=NOW
        ),
    }
    voltage = {
        f"1-{num}-1MIN": VueDeviceChannelUsage(
            gid=1, usage=volts, channelNum=num, name=num, timestamp=NOW
        )
        for num, volts in (("Mains_A", 119.3), ("Mains_B", 119.1), ("2", 238.5))
    }
    data: dict = {}
    await emporia.parse_flattened_usage_data(
        flattened, Scale.MINUTE.value, data, NOW, NOW, voltage
    )
    assert data["1-Mains_A-1MIN"]["voltage"] == 119.3
    assert data["1-Mains_B-1MIN"]["voltage"] == 119.1
    assert data["1-Mains_A-1MIN"]["usage"] is None
    assert not emporia.should_integrate_sample(data["1-Mains_A-1MIN"])
    assert "1-2-1MIN" not in data
    assert data["1-1,2,3-1MIN"]["usage"] == 0.3


async def test_parse_reuses_last_value_and_promotes_a_channel_once_it_reports():
    emporia.DEVICE_INFORMATION[1] = _panel(1, "1,2,3")
    emporia.LAST_MINUTE_DATA["1-1,2,3-1MIN"] = {"usage": 0.4}
    data: dict = {}
    await emporia.parse_flattened_usage_data(
        {
            "1-1,2,3-1MIN": VueDeviceChannelUsage(
                gid=1, usage=None, channelNum="1,2,3", timestamp=NOW
            )
        },
        Scale.MINUTE.value,
        data,
        NOW,
        NOW,
    )
    assert data["1-1,2,3-1MIN"]["usage"] == 0.4

    data2: dict = {}
    await emporia.parse_flattened_usage_data(
        {
            "1-1,2,3-1MIN": VueDeviceChannelUsage(
                gid=1, usage=0.5, channelNum="1,2,3", timestamp=NOW
            ),
            "1-MainsFromGrid-1MIN": VueDeviceChannelUsage(
                gid=1, usage=0.1, channelNum="MainsFromGrid", name="MainsFromGrid", timestamp=NOW
            ),
        },
        Scale.MINUTE.value,
        data2,
        NOW,
        NOW,
    )
    assert data2["1-MainsFromGrid-1MIN"]["usage"] == 0.1
    assert any(
        ch.channel_num == "MainsFromGrid"
        for ch in emporia.DEVICE_INFORMATION[1].channels
    )


async def test_unreported_mains_channels_do_not_create_entities(hass: HomeAssistant):
    """The case seen on hass-4: MainsFromGrid/MainsToGrid present with usage null."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_EMAIL: "user@example.com",
            CONF_PASSWORD: "pw",
            ENABLE_1M: True,
            ENABLE_1D: False,
            ENABLE_1MON: False,
        },
    )
    entry.add_to_hass(hass)
    vue = fake_vue()
    usage = vue.get_device_list_usage.return_value[1]
    usage.channels["MainsFromGrid"] = VueDeviceChannelUsage(
        gid=1, usage=None, channelNum="MainsFromGrid", name="MainsFromGrid", timestamp=NOW
    )
    usage.channels["MainsToGrid"] = VueDeviceChannelUsage(
        gid=1, usage=None, channelNum="MainsToGrid", name="MainsToGrid", timestamp=NOW
    )
    # A configured circuit that reported 0 must still get an entity.
    usage.channels["7"] = VueDeviceChannelUsage(
        gid=1, usage=0.0, channelNum="7", name="Spare", timestamp=NOW
    )
    vue.get_devices.return_value[0].channels.append(
        VueDeviceChannel(gid=1, name="Spare", channelNum="7")
    )

    with patch_login(), patch_no_stream(), patch.object(emporia, "PyEmVue", return_value=vue):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)

    sensors = hass.states.async_entity_ids("sensor")
    assert POWER_SENSOR in sensors
    assert "sensor.spare_power_minute_average" in sensors
    assert hass.states.get("sensor.spare_power_minute_average").state == "0.0"
    assert MAINS_FROM not in sensors
    assert MAINS_TO not in sensors


async def test_entity_is_added_when_a_mains_channel_starts_reporting(hass: HomeAssistant):
    """If the API later returns a number, create the entity then, not at 0.0 ahead of time."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_EMAIL: "user@example.com",
            CONF_PASSWORD: "pw",
            ENABLE_1M: True,
            ENABLE_1D: False,
            ENABLE_1MON: False,
        },
    )
    entry.add_to_hass(hass)
    vue = fake_vue()
    first = vue.get_device_list_usage.return_value[1]
    first.channels["MainsFromGrid"] = VueDeviceChannelUsage(
        gid=1, usage=None, channelNum="MainsFromGrid", name="MainsFromGrid", timestamp=NOW
    )

    with patch_login(), patch_no_stream(), patch.object(emporia, "PyEmVue", return_value=vue):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert MAINS_FROM not in hass.states.async_entity_ids("sensor")

        later = fake_vue().get_device_list_usage.return_value[1]
        later.channels["MainsFromGrid"] = VueDeviceChannelUsage(
            gid=1, usage=0.01, channelNum="MainsFromGrid", name="MainsFromGrid", timestamp=NOW
        )
        vue.get_device_list_usage.return_value = {1: later}
        coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator_1min"]
        await coordinator.async_request_refresh()
        await hass.async_block_till_done()

    assert MAINS_FROM in hass.states.async_entity_ids("sensor")
    # 0.01 kWh in a minute is 60 * 1000 * 0.01 = 600 W
    assert float(hass.states.get(MAINS_FROM).state) == 600.0
