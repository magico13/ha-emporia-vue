"""Config entry setup must return at once; sign-in and discovery run in the background."""

import asyncio
from datetime import UTC, datetime
import time
from unittest.mock import MagicMock, patch

from homeassistant.config_entries import ConfigEntryState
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

POWER_SENSOR = "sensor.main_power_minute_average"

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")


@pytest.fixture
def entry(hass: HomeAssistant) -> MockConfigEntry:
    """A password config entry with only the minute sensors enabled."""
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


def fake_vue() -> MagicMock:
    """A PyEmVue stand-in with one device that has one channel."""
    device = VueDevice(gid=1, manId="m", modelNum="Vue2", firmwareVersion="1")
    device.device_name = "Main"
    device.channels = [VueDeviceChannel(gid=1, name="Main", channelNum="1,2,3")]
    usage = VueUsageDevice(gid=1, timestamp=datetime.now(UTC))
    usage.channels = {
        "1,2,3": VueDeviceChannelUsage(
            gid=1, usage=0.5, channelNum="1,2,3", name="Main", timestamp=datetime.now(UTC)
        )
    }
    vue = MagicMock()
    vue.get_devices.return_value = [device]
    vue.get_device_list_usage.return_value = {1: usage}
    vue.get_devices_status.return_value = ([], [])
    return vue


def patch_login(result=True, gate: asyncio.Event | None = None, error=None):
    """Replace the (blocking, networked) sign-in."""

    async def login(loop, vue, entry_data):
        if gate is not None:
            await gate.wait()
        if error is not None:
            raise error
        return result

    return patch.object(emporia, "async_login_vue", login)


async def test_setup_returns_before_login_finishes(hass, entry):
    """A hung sign-in no longer holds up setup (or Home Assistant's startup)."""
    gate = asyncio.Event()
    with patch_login(gate=gate), patch.object(emporia, "PyEmVue", return_value=fake_vue()):
        started = time.monotonic()
        assert await hass.config_entries.async_setup(entry.entry_id)
        assert time.monotonic() - started < 1
        assert entry.state is ConfigEntryState.LOADED
        assert entry.entry_id not in hass.data[DOMAIN]  # nothing connected yet
        assert hass.states.async_entity_ids("sensor") == []

        gate.set()
        await hass.async_block_till_done(wait_background_tasks=True)

    assert entry.entry_id in hass.data[DOMAIN]
    assert POWER_SENSOR in hass.states.async_entity_ids("sensor")
    assert entry.state is ConfigEntryState.LOADED


async def test_unload_while_still_connecting(hass, entry):
    """Unloading cancels the pending connection and leaves nothing behind."""
    gate = asyncio.Event()
    with patch_login(gate=gate), patch.object(emporia, "PyEmVue", return_value=fake_vue()):
        assert await hass.config_entries.async_setup(entry.entry_id)
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert entry.entry_id not in hass.data[DOMAIN]


async def test_unload_after_connected(hass, entry):
    """The normal unload path still works once the platforms were forwarded."""
    with patch_login(), patch.object(emporia, "PyEmVue", return_value=fake_vue()):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert POWER_SENSOR in hass.states.async_entity_ids("sensor")
        assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.entry_id not in hass.data[DOMAIN]


async def test_bad_credentials_start_reauth(hass, entry):
    """A rejected login starts re-authentication instead of retrying forever."""
    with (
        patch_login(result=False),
        patch.object(emporia, "PyEmVue", return_value=fake_vue()),
        patch.object(type(entry), "async_start_reauth") as start_reauth,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    start_reauth.assert_called_once_with(hass)
    assert entry.entry_id not in hass.data[DOMAIN]


async def test_transient_failure_is_retried(hass, entry, monkeypatch):
    """Network errors back off and retry in the background until sign-in works."""
    monkeypatch.setattr(emporia, "CONNECT_RETRY_INITIAL_DELAY", 0)
    attempts = []

    async def login(loop, vue, entry_data):
        attempts.append(1)
        if len(attempts) < 3:
            raise OSError("network is unreachable")
        return True

    with patch.object(emporia, "async_login_vue", login), patch.object(
        emporia, "PyEmVue", return_value=fake_vue()
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert len(attempts) == 3
    assert POWER_SENSOR in hass.states.async_entity_ids("sensor")
