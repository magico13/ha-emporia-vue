"""Tests for handling Emporia API failures.

Covers the legacy usage fallback (channel ids mapped back to v1 ids), the
device status poll tolerating brief failures, and excess-solar results held
through brief fetch failures.
"""

import inspect
import logging
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from pyemvue.device import (
    ChargerDevice,
    EnergyMonitorExcessGeneration,
    ExcessGenerationLoad,
    ExcessGenerationMonitor,
    ExcessGenerationMonitors,
    VueDevice,
    VueDeviceChannel,
    VueDeviceChannelUsage,
    VueUsageDevice,
)
from pytest_homeassistant_custom_component.common import MockConfigEntry

import custom_components.emporia_vue as ev
from custom_components.emporia_vue.const import (
    DOMAIN,
    ENABLE_1D,
    ENABLE_1M,
    ENABLE_1MON,
)
from custom_components.emporia_vue.resilience import TolerantUpdateMethod

NOW = datetime(2026, 12, 14, 20, 0, tzinfo=UTC)


def _channel(gid: int, num: str, channel_id: str = "", name: str = "") -> VueDeviceChannel:
    channel = VueDeviceChannel(gid=gid, name=name, channelNum=num)
    channel.channel_id = channel_id
    return channel


def _usage(gid: int, nums: list[str]) -> dict[int, VueUsageDevice]:
    device = VueUsageDevice(gid=gid, timestamp=NOW)
    for num in nums:
        device.channels[num] = VueDeviceChannelUsage(
            gid=gid, usage=0.001, channelNum=num, timestamp=NOW
        )
    return {gid: device}


@pytest.fixture
def merged_device():
    """A Vue whose v1 channel list has two merged circuits."""
    v1 = VueDevice(gid=500, modelNum="VUE002")
    v1.channels = [
        _channel(500, "1,2,3", "Mains"),
        _channel(500, "2", "Branch_2"),
        _channel(500, "5", "Branch_5"),
        _channel(500, "Merged_100", "Merged_100", "HVAC Downstairs"),
        _channel(500, "Merged_101", "Merged_101", "HVAC Upstairs"),
    ]
    # The legacy device list numbers the merged circuits 97/98 and gives both ids.
    legacy = VueDevice(gid=500, modelNum="VUE002")
    legacy.channels = [
        _channel(500, "1,2,3", "Mains"),
        _channel(500, "2", "Branch_2"),
        _channel(500, "5", "Branch_5"),
        _channel(500, "97", "Merged_100", "HVAC Downstairs"),
        _channel(500, "98", "Merged_101", "HVAC Upstairs"),
    ]
    ev.DEVICE_INFORMATION.clear()
    ev.DEVICE_INFORMATION[500] = v1
    ev.LEGACY_CHANNEL_MAP.clear()
    ev.LEGACY_CHANNEL_MAP_LOADED.clear()
    ev.LEGACY_UNMAPPED_LOGGED.clear()
    yield legacy
    ev.DEVICE_INFORMATION.clear()
    ev.LEGACY_CHANNEL_MAP.clear()
    ev.LEGACY_CHANNEL_MAP_LOADED.clear()
    ev.LEGACY_UNMAPPED_LOGGED.clear()


def test_legacy_fallback_reports_merged_circuits_under_v1_ids(merged_device) -> None:
    """When v1 fails, legacy readings for 97/98 arrive as Merged_100/Merged_101."""
    vue = MagicMock()
    vue.get_devices.return_value = [merged_device]
    ev.load_legacy_channel_map(vue)
    vue.get_device_list_usage_v1.side_effect = RuntimeError("timeout")
    vue.get_device_list_usage.return_value = _usage(500, ["1,2,3", "5", "97", "98"])

    result = ev.fetch_device_usages(vue, ["500"], NOW, "1MIN")

    channels = result[500].channels
    assert sorted(channels) == ["1,2,3", "5", "Merged_100", "Merged_101"]
    assert channels["Merged_100"].channel_num == "Merged_100"
    flattened, _ = ev.flatten_usage_data(result, "1MIN")
    assert "500-Merged_100-1MIN" in flattened
    assert "500-97-1MIN" not in flattened


def test_legacy_map_loads_on_first_fallback_and_reloads_at_most_every_30_minutes(
    merged_device,
) -> None:
    """With no map yet, the first unknown legacy number loads it, rate-limited."""
    vue = MagicMock()
    vue.get_devices.return_value = [merged_device]
    vue.get_device_list_usage_v1.side_effect = RuntimeError("timeout")
    vue.get_device_list_usage.side_effect = lambda *a: _usage(500, ["1,2,3", "97", "99"])

    clock = [1000.0]
    with patch.object(ev.time, "monotonic", side_effect=lambda: clock[0]):
        first = ev.fetch_device_usages(vue, ["500"], NOW, "1MIN")
        assert vue.get_devices.call_count == 1
        # 97 mapped; 99 has no v1 id even after the reload, so it is skipped.
        assert sorted(first[500].channels) == ["1,2,3", "Merged_100"]

        clock[0] += 60
        ev.fetch_device_usages(vue, ["500"], NOW, "1MIN")
        assert vue.get_devices.call_count == 1  # no reload within 30 minutes

        clock[0] += 30 * 60
        ev.fetch_device_usages(vue, ["500"], NOW, "1MIN")
        assert vue.get_devices.call_count == 2


def test_v1_usage_is_not_remapped(merged_device) -> None:
    """Normal v1 polling never touches the map."""
    vue = MagicMock()
    vue.get_device_list_usage_v1.return_value = _usage(500, ["1,2,3", "Merged_100"])

    result = ev.fetch_device_usages(vue, ["500"], NOW, "1MIN")

    assert sorted(result[500].channels) == ["1,2,3", "Merged_100"]
    vue.get_devices.assert_not_called()


async def test_tolerant_update_prefers_retained_data() -> None:
    """A tolerated failure keeps the data returned by retained_data."""
    results: list = [{"v": 1}, RuntimeError("x"), RuntimeError("x"), RuntimeError("x")]

    async def update():
        r = results.pop(0)
        if isinstance(r, BaseException):
            raise r
        return r

    current = {"v": 2}
    method = TolerantUpdateMethod(
        update,
        name="Device status",
        logger=logging.getLogger(__name__),
        recoverable_exceptions=(RuntimeError,),
        tolerated_failures=2,
        retained_data=lambda: current,
    )
    assert await method() == {"v": 1}
    assert await method() is current
    assert await method() is current
    with pytest.raises(RuntimeError):
        await method()


@pytest.fixture
def status_setup():
    """A charger plus a solar monitor, with excess-solar data."""
    vue_evse = VueDevice(gid=1003, modelNum="EVSE-001", firmwareVersion="2.1.0")
    vue_evse.device_name = "Garage Charger"
    vue_evse.manufacturer_id = "MANUF-EVSE-1003"
    vue_evse.parent_device_gid = 1001
    charger = ChargerDevice(gid=1003, on=True)
    vue_evse.ev_charger = charger
    monitor = VueDevice(gid=1001, modelNum="VUE003")
    monitor.device_name = "Main Panel"
    monitor.manufacturer_id = "MANUF-MON-1001"
    excess_monitors = ExcessGenerationMonitors(
        monitors=[ExcessGenerationMonitor(device_id="MANUF-MON-1001", enabled=True)],
        unavailable_monitors=[],
    )
    config = EnergyMonitorExcessGeneration(
        device_id="MANUF-MON-1001",
        loads=[ExcessGenerationLoad(load_gid=1003, enabled=True)],
    )
    vue = MagicMock()
    vue.get_devices_v1.return_value = [vue_evse, monitor]
    vue.get_devices.return_value = []
    vue.get_sites.return_value = []
    vue.get_devices_status.return_value = ([], [charger])
    vue.get_excess_generation_monitors.return_value = excess_monitors
    vue.get_excess_generation.return_value = config
    vue.get_evse_control.return_value = None
    return vue, config


async def _setup(hass: HomeAssistant, vue) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "email": "test@example.com",
            "password": "password",
            ENABLE_1M: False,
            ENABLE_1D: False,
            ENABLE_1MON: False,
        },
    )
    entry.add_to_hass(hass)
    entry.mock_state(hass, ConfigEntryState.SETUP_IN_PROGRESS)
    ev.DEVICE_GIDS.clear()
    ev.DEVICE_INFORMATION.clear()
    with (
        patch.object(ev, "async_login_vue", AsyncMock(return_value=True)),
        patch.object(ev, "PyEmVue", return_value=vue),
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            AsyncMock(return_value=True),
        ),
    ):
        assert await ev.async_setup_entry(hass, entry) is True
    return entry


async def _teardown(entry: MockConfigEntry) -> None:
    while entry._on_unload:
        res = entry._on_unload.pop()()
        if inspect.isawaitable(res):
            await res
    ev.DEVICE_GIDS.clear()
    ev.DEVICE_INFORMATION.clear()


async def test_device_status_poll_tolerates_two_failures(
    hass: HomeAssistant, status_setup
) -> None:
    """Two failed status polls keep the current data; the third fails the poll."""
    vue, _ = status_setup
    entry = await _setup(hass, vue)
    try:
        coord = hass.data[DOMAIN][entry.entry_id]["coordinator_device_status"]
        # Data changed by the status stream since the last poll must be kept.
        streamed = dict(coord.data)
        streamed["marker"] = "from stream"
        coord.async_set_updated_data(streamed)

        vue.get_devices_status.side_effect = RuntimeError("Read timed out")
        for _ in range(2):
            await coord.async_refresh()
            assert coord.last_update_success
            assert coord.data["marker"] == "from stream"
        await coord.async_refresh()
        assert not coord.last_update_success

        vue.get_devices_status.side_effect = None
        await coord.async_refresh()
        assert coord.last_update_success
        assert "device_status" in hass.data[DOMAIN][entry.entry_id][
            "retry_update_methods"
        ]
    finally:
        await _teardown(entry)


async def test_excess_solar_held_through_two_failed_fetches(
    hass: HomeAssistant, status_setup
) -> None:
    """A failed excess-solar fetch keeps the last values for two polls."""
    vue, config = status_setup
    entry = await _setup(hass, vue)
    try:
        coord = hass.data[DOMAIN][entry.entry_id]["coordinator_device_status"]
        assert coord.data["excess_solar_by_device_id"] == {"MANUF-MON-1001": config}

        vue.get_excess_generation.side_effect = RuntimeError("Read timed out")
        for _ in range(2):
            await coord.async_refresh()
            assert coord.last_update_success
            assert coord.data["excess_solar_by_device_id"] == {
                "MANUF-MON-1001": config
            }
            assert coord.data["1003"].excess_solar_by_device_id == {
                "MANUF-MON-1001": config
            }
        await coord.async_refresh()
        assert coord.data["excess_solar_by_device_id"] == {}

        vue.get_excess_generation.side_effect = None
        await coord.async_refresh()
        assert coord.data["excess_solar_by_device_id"] == {"MANUF-MON-1001": config}
    finally:
        await _teardown(entry)


async def test_excess_solar_held_when_the_monitor_list_fails(
    hass: HomeAssistant, status_setup
) -> None:
    """A failed monitor-list fetch keeps the last monitors and values for two polls."""
    vue, config = status_setup
    entry = await _setup(hass, vue)
    try:
        coord = hass.data[DOMAIN][entry.entry_id]["coordinator_device_status"]
        monitors = coord.data["excess_monitors"]

        vue.get_excess_generation_monitors.side_effect = RuntimeError("timeout")
        for _ in range(2):
            await coord.async_refresh()
            assert coord.data["excess_monitors"] is monitors
            assert coord.data["excess_solar_by_device_id"] == {
                "MANUF-MON-1001": config
            }
        await coord.async_refresh()
        assert coord.data["excess_monitors"] is None
        assert coord.data["excess_solar_by_device_id"] == {}
    finally:
        await _teardown(entry)
