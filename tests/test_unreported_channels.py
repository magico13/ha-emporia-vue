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
    emporia.READINGS.clear()
    emporia.KNOWN_VOLTAGE_IDS.clear()
    yield
    emporia.DEVICE_INFORMATION.clear()
    emporia.LAST_MINUTE_DATA.clear()
    emporia.LAST_DAY_DATA.clear()
    emporia.LAST_MONTH_DATA.clear()
    emporia.READINGS.clear()
    emporia.KNOWN_VOLTAGE_IDS.clear()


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


async def test_parse_promotes_a_has_data_false_channel_once_it_reports():
    """A CT port that was has_data=False at setup is used once Emporia returns a reading."""
    device = _panel(1, "1,2,3", "9", "10")
    for ch in device.channels:
        if ch.channel_num in ("9", "10"):
            ch.has_data = False
    emporia.DEVICE_INFORMATION[1] = device
    emporia.CHANNELS_STARTED_REPORTING.clear()
    flattened = {
        "1-1,2,3-1MIN": VueDeviceChannelUsage(
            gid=1, usage=0.3, channelNum="1,2,3", name="Main", timestamp=NOW
        ),
        "1-10-1MIN": VueDeviceChannelUsage(
            gid=1, usage=0.025, channelNum="10", name="10", timestamp=NOW
        ),
    }
    data: dict = {}
    await emporia.parse_flattened_usage_data(flattened, Scale.MINUTE.value, data, NOW, NOW)
    assert data["1-10-1MIN"]["usage"] == 0.025
    assert "1-9-1MIN" not in data  # still empty: not in the usage data
    has_data = {ch.channel_num: ch.has_data for ch in device.channels}
    assert has_data["10"] is True
    assert has_data["9"] is False
    assert emporia.CHANNELS_STARTED_REPORTING == {(1, "10")}


async def test_parse_keeps_a_has_data_false_channel_off_while_its_usage_is_null():
    device = _panel(1, "1,2,3", "9")
    device.channels[1].has_data = False
    emporia.DEVICE_INFORMATION[1] = device
    emporia.CHANNELS_STARTED_REPORTING.clear()
    flattened = {
        "1-9-1MIN": VueDeviceChannelUsage(
            gid=1, usage=None, channelNum="9", name="9", timestamp=NOW
        ),
    }
    data: dict = {}
    await emporia.parse_flattened_usage_data(flattened, Scale.MINUTE.value, data, NOW, NOW)
    assert "1-9-1MIN" not in data
    assert device.channels[1].has_data is False
    assert not emporia.CHANNELS_STARTED_REPORTING


def _has_circuit_device(hass: HomeAssistant, entry_id: str, ident: str) -> bool:
    from homeassistant.helpers import device_registry as dr

    return any(
        (DOMAIN, ident) in device.identifiers
        for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry_id)
    )


async def test_ct_port_that_starts_reporting_gets_a_sensor_and_device_without_reload(
    hass: HomeAssistant,
):
    """A CT plugged in after setup (has_data=False then) appears without a reload."""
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
    port = VueDeviceChannel(gid=1, name="Spare", channelNum="7")
    port.has_data = False
    vue.get_devices.return_value[0].channels.append(port)

    with patch_login(), patch_no_stream(), patch.object(emporia, "PyEmVue", return_value=vue):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert "sensor.spare_power_minute_average" not in hass.states.async_entity_ids("sensor")
        assert not _has_circuit_device(hass, entry.entry_id, "1-7")

        later = fake_vue().get_device_list_usage.return_value[1]
        later.channels["7"] = VueDeviceChannelUsage(
            gid=1, usage=0.025, channelNum="7", name="Spare", timestamp=NOW
        )
        vue.get_device_list_usage.return_value = {1: later}
        coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator_1min"]
        await coordinator.async_request_refresh()
        await hass.async_block_till_done()

    assert "sensor.spare_power_minute_average" in hass.states.async_entity_ids("sensor")
    # 0.025 kWh in a minute is 60 * 1000 * 0.025 = 1500 W
    assert float(hass.states.get("sensor.spare_power_minute_average").state) == 1500.0
    assert _has_circuit_device(hass, entry.entry_id, "1-7")


def _device_list(port_has_data: bool) -> list[VueDevice]:
    """A fresh device list as Emporia would return it, with port 7's has_data flag."""
    device = VueDevice(gid=1, manId="m", modelNum="Vue2", firmwareVersion="1")
    main = VueDeviceChannel(gid=1, name="Main", channelNum="1,2,3")
    main.has_data = True
    port = VueDeviceChannel(gid=1, name="Spare", channelNum="7")
    port.has_data = port_has_data
    device.channels = [main, port]
    return [device]


async def test_refresh_only_adds_channels_and_never_removes_them():
    """has_data turns off slowly and from old history: it is used only to add."""
    emporia.DEVICE_INFORMATION[1] = _panel(1, "1,2,3", "7", "8")
    port = emporia.DEVICE_INFORMATION[1].channels[1]
    port.has_data = True
    unused = emporia.DEVICE_INFORMATION[1].channels[2]
    unused.has_data = False
    emporia.LAST_MINUTE_DATA["1-7-1MIN"] = {"usage": 0.02}
    emporia.CHANNELS_STARTED_REPORTING.clear()
    vue = MagicMock()
    loop = __import__("asyncio").get_running_loop()

    def listing(port7: bool, port8: bool) -> list[VueDevice]:
        devices = _device_list(port7)
        extra = VueDeviceChannel(gid=1, name="Other", channelNum="8")
        extra.has_data = port8
        devices[0].channels.append(extra)
        return devices

    # Emporia marks port 7 has_data=False: nothing changes.
    vue.get_devices_v1.return_value = listing(False, False)
    await emporia.async_refresh_channel_has_data(vue, loop)
    assert port.has_data is True
    assert emporia.LAST_MINUTE_DATA["1-7-1MIN"] == {"usage": 0.02}
    assert not emporia.CHANNELS_STARTED_REPORTING

    # The device list cannot be read: nothing changes.
    vue.get_devices_v1.side_effect = RuntimeError("API down")
    await emporia.async_refresh_channel_has_data(vue, loop)
    assert unused.has_data is False

    # Port 8 (False at setup) gets data: it is added.
    vue.get_devices_v1.side_effect = None
    vue.get_devices_v1.return_value = listing(True, True)
    await emporia.async_refresh_channel_has_data(vue, loop)
    assert unused.has_data is True
    assert (1, "8") in emporia.CHANNELS_STARTED_REPORTING


def _minute(n: int) -> datetime:
    return NOW.replace(minute=n)


async def _parse_port7(n: int, usage: float | None, include: bool = True) -> dict:
    """One minute of usage for a panel with port 7; include=False leaves it out."""
    flattened = {
        "1-1,2,3-1MIN": VueDeviceChannelUsage(
            gid=1, usage=0.5, channelNum="1,2,3", timestamp=_minute(n)
        )
    }
    if include:
        flattened["1-7-1MIN"] = VueDeviceChannelUsage(
            gid=1, usage=usage, channelNum="7", timestamp=_minute(n)
        )
    data: dict = {}
    await emporia.parse_flattened_usage_data(
        flattened, Scale.MINUTE.value, data, _minute(n), _minute(n)
    )
    emporia.LAST_MINUTE_DATA.clear()
    emporia.LAST_MINUTE_DATA.update(data)
    return data.get("1-7-1MIN")


@pytest.mark.parametrize("include", [False, True], ids=["missing", "null"])
async def test_no_reading_keeps_the_last_one_for_two_polls_then_has_no_reading(include):
    emporia.DEVICE_INFORMATION[1] = _panel(1, "1,2,3", "7")
    first = await _parse_port7(1, 0.025)
    assert first["usage"] == 0.025 and not first["no_reading"]

    for n in (2, 3):
        kept = await _parse_port7(n, None, include)
        assert kept["usage"] == 0.025  # last reading kept for two polls
        assert not kept["no_reading"]
        assert kept["estimated"]  # not added to energy

    for n in (4, 5):
        gone = await _parse_port7(n, None, include)
        assert gone["no_reading"] and gone["usage"] is None and gone["estimated"]

    back = await _parse_port7(6, 0.02)
    assert back["usage"] == 0.02 and not back["no_reading"]
    assert emporia.READINGS.missed("usage:1-7-1MIN") == 0

    # A later single miss starts counting again.
    again = await _parse_port7(7, None, include)
    assert again["usage"] == 0.02 and not again["no_reading"]


async def test_a_zero_reading_is_a_reading():
    emporia.DEVICE_INFORMATION[1] = _panel(1, "1,2,3", "7")
    await _parse_port7(1, 0.025)
    await _parse_port7(2, None, include=False)
    zero = await _parse_port7(3, 0.0)
    assert zero["usage"] == 0.0 and not zero["no_reading"]
    zero = await _parse_port7(4, 0.0)
    assert zero["usage"] == 0.0 and not zero["no_reading"]


async def test_the_same_minute_parsed_twice_counts_once():
    """The parse is re-run within one update when channels are added."""
    emporia.DEVICE_INFORMATION[1] = _panel(1, "1,2,3", "7")
    await _parse_port7(1, 0.025)
    emporia.LAST_MINUTE_DATA["1-7-1MIN"]["no_reading"] = False
    for _ in range(3):
        data: dict = {}
        await emporia.parse_flattened_usage_data(
            {
                "1-1,2,3-1MIN": VueDeviceChannelUsage(
                    gid=1, usage=0.5, channelNum="1,2,3", timestamp=_minute(2)
                )
            },
            Scale.MINUTE.value,
            data,
            _minute(2),
            _minute(2),
        )
        assert not data["1-7-1MIN"]["no_reading"]
    assert emporia.READINGS.missed("usage:1-7-1MIN") == 1


async def test_a_channel_that_never_reported_is_not_counted():
    emporia.DEVICE_INFORMATION[1] = _panel(1, "1,2,3", "7")
    for n in (1, 2, 3):
        assert await _parse_port7(n, None, include=False) is None
    assert not emporia.READINGS.is_tracked("usage:1-7-1MIN")


async def test_power_goes_unavailable_and_energy_stays_when_emporia_sends_no_reading(
    hass: HomeAssistant,
):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_EMAIL: "user@example.com",
            CONF_PASSWORD: "pw",
            ENABLE_1M: True,
            ENABLE_1D: True,
            ENABLE_1MON: False,
        },
    )
    entry.add_to_hass(hass)
    emporia.LAST_DAY_UPDATE = None  # module state left by earlier tests
    emporia.LAST_MONTH_UPDATE = None
    vue = fake_vue()
    port = VueDeviceChannel(gid=1, name="Spare", channelNum="7")
    port.has_data = True
    vue.get_devices.return_value[0].channels.append(port)
    reporting = fake_vue().get_device_list_usage.return_value[1]
    reporting.channels["7"] = VueDeviceChannelUsage(
        gid=1, usage=0.025, channelNum="7", name="Spare", timestamp=NOW
    )
    silent = fake_vue().get_device_list_usage.return_value[1]
    power = "sensor.spare_power_minute_average"
    energy = "sensor.spare_energy_today"

    def serve(usage_device: VueUsageDevice, n: int) -> None:
        usage_device.timestamp = _minute(n)
        vue.get_device_list_usage.return_value = {1: usage_device}

    serve(reporting, 0)
    with patch_login(), patch_no_stream(), patch.object(emporia, "PyEmVue", return_value=vue):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert float(hass.states.get(power).state) == 1500.0
        energy_before = hass.states.get(energy).state
        assert energy_before not in ("unavailable", "unknown")
        minute = hass.data[DOMAIN][entry.entry_id]["coordinator_1min"]
        day = hass.data[DOMAIN][entry.entry_id]["coordinator_day_sensor"]

        # CT pulled: the port leaves the usage data. The last power is kept twice.
        for n in (1, 2):
            serve(silent, n)
            await minute.async_refresh()
            await day.async_refresh()
            await hass.async_block_till_done()
            assert hass.states.get(power).state == "1500.0"

        # Third poll without a reading: power unavailable, energy unchanged.
        serve(silent, 3)
        await minute.async_refresh()
        await day.async_refresh()
        await hass.async_block_till_done()
        assert hass.states.get(power).state == "unavailable"
        assert hass.states.get(energy).state == energy_before

        # CT back: power returns with the first reading.
        serve(reporting, 4)
        await minute.async_refresh()
        await hass.async_block_till_done()
        assert float(hass.states.get(power).state) == 1500.0


def _entry(hass: HomeAssistant) -> MockConfigEntry:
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
    return entry


async def test_power_stays_available_when_emporia_briefly_reports_a_disconnect(
    hass: HomeAssistant,
):
    """The connected flag alone doesn't make power unavailable; missing readings do."""
    entry = _entry(hass)
    vue = fake_vue()
    with patch_login(), patch_no_stream(), patch.object(emporia, "PyEmVue", return_value=vue):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        before = hass.states.get(POWER_SENSOR).state
        assert before not in ("unavailable", "unknown")

        for device in emporia.DEVICE_INFORMATION.values():
            device.connected = False
        hass.data[DOMAIN][entry.entry_id]["coordinator_1min"].async_update_listeners()
        await hass.async_block_till_done()
        assert hass.states.get(POWER_SENSOR).state == before


async def test_a_pulled_ct_keeps_its_power_sensor_across_a_restart(hass: HomeAssistant):
    entry = _entry(hass)
    vue = fake_vue()
    port = VueDeviceChannel(gid=1, name="Spare", channelNum="7")
    port.has_data = True
    vue.get_devices.return_value[0].channels.append(port)
    reporting = vue.get_device_list_usage.return_value[1]
    reporting.channels["7"] = VueDeviceChannelUsage(
        gid=1, usage=0.025, channelNum="7", name="Spare", timestamp=NOW
    )
    power = "sensor.spare_power_minute_average"
    with patch_login(), patch_no_stream(), patch.object(emporia, "PyEmVue", return_value=vue):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert float(hass.states.get(power).state) == 1500.0

        # CT pulled, then a restart: Emporia flags the port has_data=False and it is
        # missing from the usage data.
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        silent = VueDevice(gid=1, manId="m", modelNum="Vue2", firmwareVersion="1")
        silent.device_name = "Main"
        silent.time_zone = "America/Los_Angeles"
        silent.billing_cycle_start_day = 1
        main = VueDeviceChannel(gid=1, name="Main", channelNum="1,2,3")
        gone = VueDeviceChannel(gid=1, name="Spare", channelNum="7")
        gone.has_data = False
        silent.channels = [main, gone]
        vue.get_devices.return_value = [silent]
        vue.get_devices_v1.return_value = [silent]
        del reporting.channels["7"]
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert hass.states.get(power).state == "unavailable"
        assert _has_circuit_device(hass, entry.entry_id, "1-7")

        # CT back: power returns with the first reading.
        reporting.channels["7"] = VueDeviceChannelUsage(
            gid=1, usage=0.02, channelNum="7", name="Spare", timestamp=_minute(5)
        )
        reporting.timestamp = _minute(5)
        minute = hass.data[DOMAIN][entry.entry_id]["coordinator_1min"]
        await minute.async_refresh()
        await hass.async_block_till_done()
        assert float(hass.states.get(power).state) == 1200.0


async def test_an_empty_port_with_no_power_sensor_still_gets_nothing(hass: HomeAssistant):
    entry = _entry(hass)
    vue = fake_vue()
    empty = VueDeviceChannel(gid=1, name="Empty", channelNum="9")
    empty.has_data = False
    vue.get_devices.return_value[0].channels.append(empty)
    with patch_login(), patch_no_stream(), patch.object(emporia, "PyEmVue", return_value=vue):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get("sensor.empty_power_minute_average") is None
    assert not emporia.READINGS.is_tracked("usage:1-9-1MIN")


async def test_energy_today_keeps_its_value_across_a_restart_while_emporia_has_none(
    hass: HomeAssistant,
):
    from homeassistant.core import State
    from pytest_homeassistant_custom_component.common import (
        mock_restore_cache_with_extra_data,
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_EMAIL: "user@example.com",
            CONF_PASSWORD: "pw",
            ENABLE_1M: True,
            ENABLE_1D: True,
            ENABLE_1MON: False,
        },
    )
    entry.add_to_hass(hass)
    emporia.LAST_DAY_UPDATE = None
    emporia.LAST_MONTH_UPDATE = None
    vue = fake_vue()
    port = VueDeviceChannel(gid=1, name="Spare", channelNum="7")
    port.has_data = True
    vue.get_devices.return_value[0].channels.append(port)
    usage = vue.get_device_list_usage.return_value[1]
    usage.channels["7"] = VueDeviceChannelUsage(
        gid=1, usage=0.025, channelNum="7", name="Spare", timestamp=NOW
    )
    energy = "sensor.spare_energy_today"
    with patch_login(), patch_no_stream(), patch.object(emporia, "PyEmVue", return_value=vue):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        before = hass.states.get(energy)
        assert float(before.state) == 0.025
        reset = before.attributes["last_reset"]
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()

        # Restart with the CT out: Emporia flags it has_data=False and sends no value.
        mock_restore_cache_with_extra_data(
            hass,
            [
                (
                    State(energy, "0.025", {"last_reset": reset}),
                    {"native_value": 0.025, "native_unit_of_measurement": "kWh"},
                )
            ],
        )
        vue.get_devices.return_value[0].channels[-1].has_data = False
        del usage.channels["7"]
        emporia.LAST_DAY_UPDATE = None
        emporia.LAST_DAY_DATA.clear()
        emporia.LAST_MINUTE_DATA.clear()
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        after = hass.states.get(energy)
        assert after.state == "0.025"
        assert hass.states.get("sensor.spare_power_minute_average").state == "unavailable"
