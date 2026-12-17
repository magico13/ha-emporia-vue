"""The Emporia Vue integration."""

import asyncio
import calendar
import logging
import re
import time
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta, tzinfo
from functools import partial
from typing import Any

import dateutil.relativedelta
import dateutil.tz
import requests
import voluptuous as vol
from homeassistant.config_entries import SOURCE_IMPORT, ConfigEntry, ConfigEntryState
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers.typing import ConfigType
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from pyemvue import PyEmVue
from pyemvue.device import (
    EvseControlStatus,
    EVSEDevice,
    OutletDevice,
    VueDevice,
    VueDeviceChannel,
    VueDeviceChannelUsage,
    VueUsageDevice,
)
from pyemvue.enums import Scale, Unit

try:
    from pyemvue.stream import DeviceStatusDelta, EmporiaStreamClient
except ImportError:
    DeviceStatusDelta = None  # type: ignore[assignment, misc]
    EmporiaStreamClient = None  # type: ignore[assignment, misc]

from .charger_entity import resolve_charger_device_id
from .cognito_compat import apply_cognito_compat
from .const import (
    AUTH_METHOD,
    AUTH_METHOD_EMAIL_PASSWORD,
    AUTH_METHOD_TOKENS,
    CONF_ACCESS_TOKEN,
    CONF_ID_TOKEN,
    CONF_REFRESH_TOKEN,
    CONFIG_FLOW_SCHEMA,
    DOMAIN,
    ENABLE_1D,
    ENABLE_1M,
    ENABLE_1MON,
    SOLAR_INVERT,
    SPLIT_PHASE_MAINS_CHANNELS,
    SYNC_CIRCUIT_NAMES,
    VUE_DATA,
)
from .resilience import ReadingTracker, TolerantUpdateMethod, is_newer_sample

apply_cognito_compat()

_LOGGER: logging.Logger = logging.getLogger(__name__)

PLATFORMS: list[str] = ["sensor", "switch", "number", "button"]
SENSITIVE_CONFIG_KEYS = {
    CONF_PASSWORD,
    CONF_ID_TOKEN,
    CONF_ACCESS_TOKEN,
    CONF_REFRESH_TOKEN,
}

CONFIG_SCHEMA = vol.Schema(
    {DOMAIN: CONFIG_FLOW_SCHEMA},
    extra=vol.ALLOW_EXTRA,
)

DEVICE_GIDS: list[str] = []
DEVICE_INFORMATION: dict[int, VueDevice] = {}
DEVICES_ONLINE: list[str] = []
LAST_MINUTE_DATA: dict[str, Any] = {}
LAST_DAY_DATA: dict[str, Any] = {}
LAST_DAY_UPDATE: datetime | None = None
LAST_DAY_INTEGRATED_MINUTE: dict[str, datetime] = {}
LAST_MONTH_DATA: dict[str, Any] = {}
LAST_MONTH_UPDATE: datetime | None = None
LAST_MONTH_INTEGRATED_MINUTE: dict[str, datetime] = {}
INVERT_SOLAR: bool = True
# Channels set up as has_data=False that have since appeared in usage data; the
# device registry is re-synced for them after the update that found them.
CHANNELS_STARTED_REPORTING: set[tuple[int, str]] = set()
# Emporia's per-channel has_data flag is re-read this often while running, to pick up
# circuits that start reporting. It is never used to decide that one has stopped.
HAS_DATA_REFRESH_INTERVAL = timedelta(minutes=15)
LAST_HAS_DATA_REFRESH: datetime | None = None
# Minute identifiers of mains legs whose voltage sensor exists: kept without a voltage.
KNOWN_VOLTAGE_IDS: set[str] = set()
# Day/month channel identifiers whose energy sensor already exists in the entity
# registry: kept (showing the restored value) when Emporia's data has no value.
KNOWN_ENERGY_IDS: set[str] = set()

# The one limit for every kind of failure: the last values are kept through this many
# consecutive polls without a good result, and are unavailable from the next one.
TOLERATED_UPDATE_FAILURES = 2

# Circuit power, mains voltage, charger details and excess solar, each counted alone.
READINGS = ReadingTracker(lambda: TOLERATED_UPDATE_FAILURES)
# Sensors that became unavailable (True) or came back (False) in the current poll.
READING_CHANGES: dict[bool, list[str]] = {}
USAGE_KEY = "usage:"
VOLTAGE_KEY = "voltage:"
CHARGER_KEY = "charger:"
EXCESS_MONITORS_KEY = "excess_monitors"
EXCESS_DEVICE_KEY = "excess_device:"

# When the v1 usage call fails, fetch_device_usages falls back to the legacy usage
# API, which numbers some channels differently (a merged circuit is "97" there and
# "Merged_100" in v1). The legacy device list carries both ids, so it maps them.
LEGACY_CHANNEL_MAP: dict[int, dict[str, str]] = {}
LEGACY_CHANNEL_MAP_LOADED: dict[int, float] = {}
LEGACY_CHANNEL_MAP_RELOAD_SECONDS = 30 * 60
LEGACY_UNMAPPED_LOGGED: set[tuple[int, str]] = set()


def redact_config_data(data: Mapping[str, Any]) -> dict[str, Any]:
    """Return config data with sensitive auth values hidden for logging."""
    return {
        key: "***" if key in SENSITIVE_CONFIG_KEYS else value
        for key, value in data.items()
    }


async def _async_discover_devices(
    vue: PyEmVue, loop: asyncio.AbstractEventLoop
) -> list[VueDevice]:
    """Discover Emporia devices via V1 endpoint with runtime fallback to legacy."""
    devices: list[VueDevice] = []
    if hasattr(vue, "get_devices_v1"):
        try:
            devices = await loop.run_in_executor(None, vue.get_devices_v1)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(
                "V1 device discovery failed, falling back to legacy get_devices: %s",
                err,
            )
            devices = []
    if not devices:
        devices = await loop.run_in_executor(None, vue.get_devices)
    return devices


async def async_refresh_channel_has_data(
    vue: PyEmVue, loop: asyncio.AbstractEventLoop
) -> None:
    """Pick up channels that Emporia now reports as having data.

    Emporia turns has_data off slowly (an hour or more after a CT was removed in our
    tests), so it is used only to add channels, never to judge that one has stopped.
    If the device list cannot be read, nothing changes.
    """
    if not hasattr(vue, "get_devices_v1"):
        return
    try:
        devices = await loop.run_in_executor(None, vue.get_devices_v1)
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("Could not re-read Emporia channel status: %s", err)
        return
    reported: dict[tuple[int, str], bool] = {}
    for device in devices or []:
        for channel in device.channels or []:
            flag = getattr(channel, "has_data", None)
            if isinstance(flag, bool):
                reported[(device.device_gid, channel.channel_num)] = flag
    for gid, info in DEVICE_INFORMATION.items():
        for channel in info.channels:
            key = (gid, channel.channel_num)
            if channel.channel_num == "1,2,3" or not reported.get(key):
                continue
            if channel.has_data is False:
                channel.has_data = True
                CHANNELS_STARTED_REPORTING.add(key)
                _LOGGER.debug(
                    "Emporia reports device %s channel %s has data; adding it",
                    gid,
                    channel.channel_num,
                )


def channel_num_from_channel_id(channel_id: str) -> str:
    """Return the channel number pyemvue derives from a v1 channel id."""
    if channel_id == "Mains":
        return "1,2,3"
    if channel_id.startswith("Branch_"):
        return channel_id.split("_", 1)[1]
    return channel_id


def load_legacy_channel_map(vue: PyEmVue) -> None:
    """Load legacy channel number -> v1 channel number for channels that differ."""
    devices = vue.get_devices()
    now = time.monotonic()
    for device in devices:
        mapping: dict[str, str] = {}
        for channel in device.channels or []:
            channel_id = getattr(channel, "channel_id", "") or ""
            if not channel_id or not channel.channel_num:
                continue
            v1_num = channel_num_from_channel_id(channel_id)
            if v1_num != channel.channel_num:
                mapping[channel.channel_num] = v1_num
        LEGACY_CHANNEL_MAP[device.device_gid] = mapping
        LEGACY_CHANNEL_MAP_LOADED[device.device_gid] = now


def _is_unknown_legacy_num(device_gid: int, num: str) -> bool:
    """Return True for a numeric channel the v1 device list does not have."""
    device = DEVICE_INFORMATION.get(device_gid)
    if device is None or not num.isdigit():
        return False
    return num not in {str(channel.channel_num) for channel in device.channels or []}


def remap_legacy_usage(
    vue: PyEmVue, usage_devices: dict[int, VueUsageDevice]
) -> None:
    """Rename legacy channel numbers in usage data to the v1 numbers in place."""
    for usage in usage_devices.values():
        if not usage.channels:
            continue
        gid = usage.device_gid
        for channel in list(usage.channels.values()):
            num = str(channel.channel_num)
            target = LEGACY_CHANNEL_MAP.get(gid, {}).get(num)
            if (
                target is None
                and _is_unknown_legacy_num(gid, num)
                and time.monotonic() - LEGACY_CHANNEL_MAP_LOADED.get(gid, -1e9)
                >= LEGACY_CHANNEL_MAP_RELOAD_SECONDS
            ):
                LEGACY_CHANNEL_MAP_LOADED[gid] = time.monotonic()
                try:
                    load_legacy_channel_map(vue)
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("Failed to reload legacy channel map: %s", err)
                target = LEGACY_CHANNEL_MAP.get(gid, {}).get(num)
            if target is not None:
                channel.channel_num = target
                usage.channels.pop(num, None)
                usage.channels[target] = channel
            elif _is_unknown_legacy_num(gid, num):
                # A legacy-only number with no v1 equivalent: drop it rather than
                # create an entity that only exists while the fallback is in use.
                usage.channels.pop(num, None)
                if (gid, num) not in LEGACY_UNMAPPED_LOGGED:
                    LEGACY_UNMAPPED_LOGGED.add((gid, num))
                    _LOGGER.debug(
                        "Legacy usage channel %s on device %s has no v1 id; skipped",
                        num,
                        gid,
                    )
                continue
            if channel.nested_devices:
                remap_legacy_usage(vue, channel.nested_devices)


def _merge_discovered_devices(
    devices: list[VueDevice],
    device_gids: list[str],
    device_information: dict[int, VueDevice],
) -> None:
    """Populate global device lists, deduplicating channels and merging device attachments."""
    for device in devices:
        for channel in device.channels:
            if not channel.device_gid:
                channel.device_gid = device.device_gid
        if str(device.device_gid) not in device_gids:
            device_gids.append(str(device.device_gid))
            _LOGGER.info("Adding gid %s to DEVICE_GIDS list", device.device_gid)
            device_information[device.device_gid] = device
        else:
            existing = device_information[device.device_gid]
            existing_nums = {ch.channel_num for ch in existing.channels}
            for channel in device.channels:
                if channel.channel_num not in existing_nums:
                    existing.channels.append(channel)
                    existing_nums.add(channel.channel_num)
            if not getattr(existing, "outlet", None) and getattr(
                device, "outlet", None
            ):
                existing.outlet = device.outlet
            if not getattr(existing, "evse", None) and getattr(device, "evse", None):
                existing.evse = device.evse


def _resolve_device_name(device: VueDevice) -> str:
    """Resolve displayable hardware name with safe fallback chain."""
    return (
        device.device_name
        or getattr(device, "display_name", None)
        or device.model
        or f"Vue Device {device.device_gid}"
    )


def _resolve_parent_device_gids(device_information: dict[int, VueDevice]) -> None:
    """Cross-resolve parent_device_gid from parent_device_id using both device_id and manufacturer_id."""
    devices_by_id: dict[str, VueDevice] = {}
    for d in device_information.values():
        if dev_id := getattr(d, "device_id", None):
            devices_by_id[dev_id] = d
        if manuf_id := getattr(d, "manufacturer_id", None):
            devices_by_id[manuf_id] = d
    for d in device_information.values():
        parent_id = getattr(d, "parent_device_id", None)
        if (
            (not getattr(d, "parent_device_gid", None) or d.parent_device_gid == 0)
            and parent_id
            and parent_id in devices_by_id
        ):
            d.parent_device_gid = devices_by_id[parent_id].device_gid


SYNTHETIC_VIRTUAL_CIRCUITS: dict[str, str] = {
    "Balance": "Virtual circuit (Balance)",
    "TotalUsage": "Virtual circuit (Total usage)",
    "MainsFromGrid": "Virtual circuit (Mains from grid)",
    "MainsToGrid": "Virtual circuit (Mains to grid)",
}


def determine_circuit_model(
    channel: VueDeviceChannel, device: VueDevice | None = None
) -> str:
    """Return a descriptive circuit model for a physical CT or virtual channel."""
    num = str(channel.channel_num or "")
    if num in SYNTHETIC_VIRTUAL_CIRCUITS:
        return SYNTHETIC_VIRTUAL_CIRCUITS[num]

    # Merged Virtual Circuit constituent branch discovery (virtual channels e.g. Merged_100)
    if num.startswith("Merged_"):
        if device and device.channels:
            member_branches = [
                ch.channel_num
                for ch in device.channels
                if (
                    ch.parent_channel_id in (num, channel.channel_id)
                    or ch.parent_channel_num in (num, channel.channel_id)
                )
                and ch.channel_num.isdigit()
            ]
            if member_branches:
                sorted_branches = sorted(member_branches, key=int)
                return f"Merged virtual circuit (Branches {', '.join(sorted_branches)})"
        return "Merged virtual circuit"

    raw_class = (
        getattr(channel, "channel_classification", None)
        or getattr(channel, "type", None)
        or ""
    )
    classification = str(raw_class).strip().lower()

    if "main" in classification or num in ("1,2,3", "Mains_A", "Mains_B", "Mains_C"):
        return "Main CT circuit"
    if (
        "200" in classification
        or "two_hundred" in classification
        or "twohundred" in classification
    ):
        return "200A CT circuit"
    if "merged" in classification:
        return (
            f"Merged CT circuit (Branch {num})"
            if num.isdigit()
            else "Merged CT circuit"
        )

    if num.isdigit():
        return f"50A CT circuit (Branch {num})"

    return "50A CT circuit"


def get_device_depth(d: VueDevice, device_info_map: dict[int, VueDevice]) -> int:
    """Compute nesting depth of a device so parent devices are registered first."""
    depth = 0
    curr = d
    visited = {curr.device_gid}
    parent_gid = curr.parent_device_gid
    while parent_gid and parent_gid != 0 and parent_gid in device_info_map:
        if parent_gid in visited:
            break
        visited.add(parent_gid)
        depth += 1
        curr = device_info_map[parent_gid]
        parent_gid = curr.parent_device_gid
    return depth


def sync_child_device_disabled_state(
    dev_reg: dr.DeviceRegistry,
    child_dev: dr.DeviceEntry,
    parent_dev: dr.DeviceEntry | None,
) -> bool:
    """Mirror parent device disabled state onto child devices. Return True if changed."""
    if not parent_dev:
        return False
    if parent_dev.disabled_by and child_dev.disabled_by is None:
        dev_reg.async_update_device(
            child_dev.id, disabled_by=dr.DeviceEntryDisabler.INTEGRATION
        )
        return True
    if (
        not parent_dev.disabled_by
        and child_dev.disabled_by == dr.DeviceEntryDisabler.INTEGRATION
    ):
        dev_reg.async_update_device(child_dev.id, disabled_by=None)
        return True
    return False


def sync_device_disabled_cascade(
    dev_reg: dr.DeviceRegistry,
    entry_id: str,
    parent_id: str,
    parent_disabled: bool,
    _visited: set[str] | None = None,
) -> None:
    """Recursively cascade parent disabled state down the via_device_id hierarchy."""
    if _visited is None:
        _visited = set()
    if parent_id in _visited:
        return
    _visited.add(parent_id)

    devices = (
        dr.async_entries_for_config_entry(dev_reg, entry_id)
        if hasattr(dr, "async_entries_for_config_entry")
        else list(dev_reg.devices.values())
    )
    for child in devices:
        if child.via_device_id == parent_id:
            if parent_disabled and child.disabled_by is None:
                dev_reg.async_update_device(
                    child.id, disabled_by=dr.DeviceEntryDisabler.INTEGRATION
                )
                sync_device_disabled_cascade(
                    dev_reg, entry_id, child.id, True, _visited
                )
            elif (
                not parent_disabled
                and child.disabled_by == dr.DeviceEntryDisabler.INTEGRATION
            ):
                dev_reg.async_update_device(child.id, disabled_by=None)
                sync_device_disabled_cascade(
                    dev_reg, entry_id, child.id, False, _visited
                )


def async_register_device_registry_listener(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """Register event listener to cascade parent disable states in real time."""
    is_cascading = False

    @callback
    def _async_handle_device_registry_update(
        event: Event[dr.EventDeviceRegistryUpdatedData],
    ) -> None:
        """Handle real-time device registry updates to cascade disabled state."""
        nonlocal is_cascading
        if is_cascading:
            return
        if event.data.get("action") != "update":
            return
        changes = event.data.get("changes", {})
        if "disabled_by" not in changes:
            return

        device_id = event.data.get("device_id")
        if not device_id:
            return
        dev_reg = dr.async_get(hass)
        updated_dev = dev_reg.async_get(device_id)
        dev_entry_id = getattr(updated_dev, "config_entry_id", None)
        dev_entries = getattr(updated_dev, "config_entries", set())
        if not updated_dev or (
            dev_entry_id != entry.entry_id and entry.entry_id not in dev_entries
        ):
            return

        is_cascading = True
        try:
            # If child was manually enabled while its parent remains disabled, keep INTEGRATION disable
            if not updated_dev.disabled_by and updated_dev.via_device_id:
                parent_dev = dev_reg.async_get(updated_dev.via_device_id)
                if parent_dev and parent_dev.disabled_by:
                    dev_reg.async_update_device(
                        updated_dev.id,
                        disabled_by=dr.DeviceEntryDisabler.INTEGRATION,
                    )
                    return

            sync_device_disabled_cascade(
                dev_reg,
                entry.entry_id,
                updated_dev.id,
                bool(updated_dev.disabled_by),
            )
        finally:
            is_cascading = False

    entry.async_on_unload(
        hass.bus.async_listen(
            dr.EVENT_DEVICE_REGISTRY_UPDATED, _async_handle_device_registry_update
        )
    )


def async_setup_device_registry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    device_info_map: dict[int, VueDevice],
) -> None:
    """Register physical devices and CT circuit sub-devices in device registry."""
    dev_reg = dr.async_get(hass)
    entry_config = {**(entry.data or {}), **(entry.options or {})}
    sync_names = bool(entry_config.get(SYNC_CIRCUIT_NAMES, True))

    def _lookup_device_entry(ident: tuple[str, str]) -> dr.DeviceEntry | None:
        """Lookup device entry by identifier respecting Core 2026+ standards."""
        if hasattr(dev_reg, "async_get_device_by_identifier"):
            return dev_reg.async_get_device_by_identifier(ident, entry.entry_id)
        return dev_reg.async_get_device(identifiers={ident})

    # Pass 1: Hardware Physical Devices
    # Sort topologically so root monitors are registered before child monitors/EVSEs
    sorted_physical_devices = sorted(
        device_info_map.values(),
        key=lambda d: get_device_depth(d, device_info_map),
    )
    for device in sorted_physical_devices:
        parent_gid = device.parent_device_gid
        parent_entry = (
            _lookup_device_entry((DOMAIN, f"{parent_gid}-1,2,3"))
            if parent_gid and parent_gid != 0 and parent_gid != device.device_gid
            else None
        )
        device_name = _resolve_device_name(device)
        phys_ident = (DOMAIN, f"{device.device_gid}-1,2,3")
        existing_phys = _lookup_device_entry(phys_ident)
        phys_name = device_name
        if (
            existing_phys is not None
            and (not sync_names or existing_phys.name_by_user is not None)
            and existing_phys.name
        ):
            phys_name = existing_phys.name
            if not sync_names:
                device.device_name = existing_phys.name

        child_dev = dev_reg.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={phys_ident},
            name=phys_name,
            model=device.model,
            sw_version=device.firmware,
            manufacturer="Emporia",
            serial_number=str(device.manufacturer_id)
            if device.manufacturer_id
            else None,
            via_device_id=parent_entry.id if parent_entry else None,
        )
        if (
            sync_names
            and child_dev.name_by_user is None
            and phys_name
            and child_dev.name != phys_name
        ):
            child_dev = (
                dev_reg.async_update_device(child_dev.id, name=phys_name) or child_dev
            )
        sync_child_device_disabled_state(dev_reg, child_dev, parent_entry)

    # Pass 2: CT Circuit Sub-Devices
    for device in device_info_map.values():
        if not device.channels:
            continue
        device_name = _resolve_device_name(device)
        parent_entry = _lookup_device_entry((DOMAIN, f"{device.device_gid}-1,2,3"))
        for channel in device.channels:
            if channel.has_data is False:
                continue
            if (
                channel.channel_num == "1,2,3"
                or channel.channel_num in SPLIT_PHASE_MAINS_CHANNELS
            ):
                continue

            circuit_name = channel.name
            translation_key = None
            translation_placeholders = None
            if not circuit_name:
                if channel.channel_num.isdigit():
                    circuit_name = f"{device_name} circuit {channel.channel_num}"
                    translation_key = "circuit"
                    translation_placeholders = {
                        "device_name": device_name,
                        "channel_number": str(channel.channel_num),
                    }
                else:
                    circuit_name = f"{device_name} {channel.channel_num}"

            ct_ident = (DOMAIN, f"{device.device_gid}-{channel.channel_num}")
            existing_ct = _lookup_device_entry(ct_ident)
            if (
                existing_ct is not None
                and (not sync_names or existing_ct.name_by_user is not None)
                and existing_ct.name
            ):
                circuit_name = existing_ct.name
                translation_key = None
                translation_placeholders = None
                if not sync_names and channel.name:
                    channel.name = existing_ct.name

            ct_dev = dev_reg.async_get_or_create(
                config_entry_id=entry.entry_id,
                identifiers={ct_ident},
                name=circuit_name,
                model=determine_circuit_model(channel, device),
                model_id=None,
                sw_version=device.firmware,
                manufacturer="Emporia",
                via_device_id=parent_entry.id if parent_entry else None,
                translation_key=translation_key,
                translation_placeholders=translation_placeholders,
            )
            if (
                sync_names
                and ct_dev.name_by_user is None
                and circuit_name
                and ct_dev.name != circuit_name
            ):
                ct_dev = (
                    dev_reg.async_update_device(ct_dev.id, name=circuit_name) or ct_dev
                )
            sync_child_device_disabled_state(dev_reg, ct_dev, parent_entry)

    # Pass 2b: Link existing unlinked sub-devices to their parent monitor via_device_id
    # Captures preserved unused CT devices from prior versions or user customizations,
    # merged circuits, and virtual circuits.
    existing_devices = (
        dr.async_entries_for_config_entry(dev_reg, entry.entry_id)
        if hasattr(dr, "async_entries_for_config_entry")
        else list(dev_reg.devices.values())
    )
    for dev_entry in existing_devices:
        for domain, ident in dev_entry.identifiers:
            if domain == DOMAIN and "-" in ident:
                gid_part, ch_part = ident.split("-", 1)
                if (
                    gid_part.isdigit()
                    and ch_part
                    not in (
                        "1,2,3",
                        "1,2",
                        "1,3",
                        "2,3",
                        "Mains_A",
                        "Mains_B",
                        "Mains_C",
                    )
                    and not dev_entry.via_device_id
                ):
                    parent = _lookup_device_entry((DOMAIN, f"{gid_part}-1,2,3"))
                    if parent and parent.id != dev_entry.id:
                        dev_reg.async_update_device(
                            dev_entry.id, via_device_id=parent.id
                        )

    # Pass 3: Cascade disabled state across full via_device_id hierarchy (including virtual circuits)
    for device in sorted_physical_devices:
        ident = (DOMAIN, f"{device.device_gid}-1,2,3")
        parent_dev = _lookup_device_entry(ident)
        if parent_dev:
            sync_device_disabled_cascade(
                dev_reg,
                entry.entry_id,
                parent_dev.id,
                bool(parent_dev.disabled_by),
            )


def keep_known_power_channels(
    hass: HomeAssistant,
    entry: ConfigEntry,
    device_info_map: dict[int, VueDevice],
) -> None:
    """Keep channels that already have a power or voltage sensor.

    Such a channel was reporting before (its sensor is in the entity registry). If it
    is not reporting now, treat it as active so its entities are created and not
    pruned; there is no reading to keep, so the sensor is unavailable until one
    arrives. Channels with no sensor in the registry (empty ports, unused legs) are
    left alone, so no dummy entities are created.
    """
    prefix = "sensor.emporia_vue.instant."
    registry_ids = [
        entity.unique_id
        for entity in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    ]
    known: set[str] = {
        uid[len(prefix):] for uid in registry_ids if uid.startswith(prefix)
    }
    voltage_prefix = "sensor.emporia_vue.voltage."
    known_voltage: set[str] = {
        uid[len(voltage_prefix):]
        for uid in registry_ids
        if uid.startswith(voltage_prefix)
    }
    for scale in (Scale.DAY.value, Scale.MONTH.value):
        energy_prefix = f"sensor.emporia_vue.{scale}."
        KNOWN_ENERGY_IDS.update(
            f"{uid[len(energy_prefix):]}-{scale}"
            for uid in registry_ids
            if uid.startswith(energy_prefix)
        )
    kept: list[str] = []
    for device in device_info_map.values():
        for channel in device.channels or []:
            channel_key = f"{device.device_gid}-{channel.channel_num}"
            identifier = make_channel_id(channel, Scale.MINUTE.value)
            is_known = False
            if channel_key in known_voltage:
                KNOWN_VOLTAGE_IDS.add(identifier)
                READINGS.await_first(VOLTAGE_KEY + identifier)
                is_known = True
            if channel_key in known and not never_has_minute_usage(channel):
                READINGS.await_first(USAGE_KEY + identifier)
                is_known = True
            if not is_known or channel.has_data is not False:
                continue
            channel.has_data = True
            kept.append(channel_key)
    if kept:
        _LOGGER.info(
            "Keeping sensors without data, unavailable until a reading arrives: %s",
            ", ".join(kept),
        )


def async_prune_stale_devices(
    hass: HomeAssistant,
    entry: ConfigEntry,
    device_info_map: dict[int, VueDevice],
) -> None:
    """Safely remove stale dummy circuit devices from Device Registry."""
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)

    inactive_identifiers: set[tuple[str, str]] = set()
    for device in device_info_map.values():
        if not device.channels:
            continue
        for channel in device.channels:
            if channel.channel_num != "1,2,3" and channel.has_data is False:
                inactive_identifiers.add(
                    (DOMAIN, f"{device.device_gid}-{channel.channel_num}")
                )

    if not inactive_identifiers:
        return

    existing_devices = dr.async_entries_for_config_entry(dev_reg, entry.entry_id)
    for device_entry in existing_devices:
        matching_inactive = any(
            ident in inactive_identifiers for ident in device_entry.identifiers
        )
        if not matching_inactive:
            continue

        # Preserve if user customized the device
        if device_entry.name_by_user is not None:
            _LOGGER.debug(
                "Preserving inactive device %s due to user-customized name",
                device_entry.id,
            )
            continue
        if device_entry.area_id is not None:
            _LOGGER.debug(
                "Preserving inactive device %s due to assigned area",
                device_entry.id,
            )
            continue
        if device_entry.labels:
            _LOGGER.debug(
                "Preserving inactive device %s due to user labels",
                device_entry.id,
            )
            continue

        # Check if any entity under this device was customized/disabled/hidden by the user
        device_entities = er.async_entries_for_device(
            ent_reg, device_entry.id, include_disabled_entities=True
        )
        has_user_customized_entity = any(
            entity.disabled_by == er.RegistryEntryDisabler.USER
            or entity.hidden_by == er.RegistryEntryHider.USER
            or entity.name is not None
            or entity.icon is not None
            or entity.area_id is not None
            or bool(entity.labels)
            for entity in device_entities
        )
        if has_user_customized_entity:
            _LOGGER.debug(
                "Preserving inactive device %s due to user-customized entity",
                device_entry.id,
            )
            continue

        for entity in device_entities:
            _LOGGER.info(
                "Pruning inactive entity %s from device %s",
                entity.entity_id,
                device_entry.id,
            )
            ent_reg.async_remove(entity.entity_id)

        _LOGGER.info(
            "Pruning inactive uncustomized dummy device %s (%s)",
            device_entry.id,
            device_entry.identifiers,
        )
        dev_reg.async_remove_device(device_entry.id)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the Emporia Vue component."""
    hass.data.setdefault(DOMAIN, {})
    conf = config.get(DOMAIN)
    if not conf:
        return True

    hass.async_create_task(
        hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": SOURCE_IMPORT},
            data={
                CONF_EMAIL: conf[CONF_EMAIL],
                CONF_PASSWORD: conf[CONF_PASSWORD],
                ENABLE_1M: conf[ENABLE_1M],
                ENABLE_1D: conf[ENABLE_1D],
                ENABLE_1MON: conf[ENABLE_1MON],
                SOLAR_INVERT: conf[SOLAR_INVERT],
                SYNC_CIRCUIT_NAMES: conf.get(SYNC_CIRCUIT_NAMES, True),
            },
        )
    )
    return True


async def async_login_vue(
    loop: asyncio.AbstractEventLoop,
    vue: PyEmVue,
    entry_data: Mapping[str, Any],
) -> bool:
    """Log in to Emporia using the configured authentication method."""
    auth_method = entry_data.get(AUTH_METHOD, AUTH_METHOD_EMAIL_PASSWORD)
    if auth_method == AUTH_METHOD_TOKENS:
        return await loop.run_in_executor(
            None,
            partial(
                vue.login,
                id_token=entry_data[CONF_ID_TOKEN],
                access_token=entry_data[CONF_ACCESS_TOKEN],
                refresh_token=entry_data[CONF_REFRESH_TOKEN],
            ),
        )

    email: str = entry_data[CONF_EMAIL]
    password: str = entry_data[CONF_PASSWORD]
    # support using the simulator by looking at the username
    if email.startswith("vue_simulator@"):
        host = email.split("@")[1]
        return await loop.run_in_executor(None, vue.login_simulator, host)
    return await loop.run_in_executor(
        None,
        partial(vue.login, username=email, password=password),
    )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Emporia Vue from a config entry."""
    hass.data.setdefault(DOMAIN, {})
    global DEVICE_GIDS
    global DEVICE_INFORMATION
    global INVERT_SOLAR
    DEVICE_GIDS = []
    DEVICE_INFORMATION = {}
    LAST_DAY_INTEGRATED_MINUTE.clear()
    LAST_MONTH_INTEGRATED_MINUTE.clear()
    CHANNELS_STARTED_REPORTING.clear()
    READINGS.clear()
    KNOWN_VOLTAGE_IDS.clear()
    KNOWN_ENERGY_IDS.clear()
    global LAST_HAS_DATA_REFRESH
    LAST_HAS_DATA_REFRESH = datetime.now(UTC)
    LEGACY_CHANNEL_MAP.clear()
    LEGACY_CHANNEL_MAP_LOADED.clear()
    LEGACY_UNMAPPED_LOGGED.clear()

    entry_data = {**entry.data, **entry.options}
    _LOGGER.debug(
        "Setting up Emporia Vue with entry data: %s",
        redact_config_data(entry_data),
    )
    if SOLAR_INVERT in entry_data:
        INVERT_SOLAR = entry_data[SOLAR_INVERT]
    vue = PyEmVue()
    loop: asyncio.AbstractEventLoop = asyncio.get_event_loop()
    try:
        result: bool = await async_login_vue(loop, vue, entry_data)
        if not result:
            _LOGGER.error("Failed to login to Emporia Vue")
            raise ConfigEntryAuthFailed("Failed to login to Emporia Vue")
    except ConfigEntryAuthFailed:
        raise
    except Exception as err:  # pylint: disable=broad-exception-caught
        raise ConfigEntryNotReady(f"Failed to login to Emporia Vue: {err}") from err

    if (
        entry_data.get(AUTH_METHOD) == AUTH_METHOD_TOKENS
        and vue.auth
        and vue.auth.tokens
    ):
        # Persist the tokens refreshed during login back to the config entry so
        # that the stored tokens stay current across restarts.
        hass.config_entries.async_update_entry(
            entry,
            data={
                **entry.data,
                CONF_ID_TOKEN: vue.auth.tokens["id_token"],
                CONF_ACCESS_TOKEN: vue.auth.tokens["access_token"],
                CONF_REFRESH_TOKEN: vue.auth.tokens["refresh_token"],
            },
        )

        def _token_updater(tokens: dict[str, Any]) -> None:
            """Persist tokens refreshed mid-session back to the config entry."""
            hass.loop.call_soon_threadsafe(
                lambda: hass.config_entries.async_update_entry(
                    entry,
                    data={
                        **entry.data,
                        CONF_ID_TOKEN: tokens["id_token"],
                        CONF_ACCESS_TOKEN: tokens["access_token"],
                        CONF_REFRESH_TOKEN: tokens["refresh_token"],
                    },
                )
            )

        vue.auth.token_updater = _token_updater

    try:
        devices: list[VueDevice] = await _async_discover_devices(vue, loop)
        _merge_discovered_devices(devices, DEVICE_GIDS, DEVICE_INFORMATION)
        try:
            await loop.run_in_executor(None, load_legacy_channel_map, vue)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Failed to load legacy channel map: %s", err)

        # Cross-resolve parent_device_gid if parent_device_id is provided
        _resolve_parent_device_gids(DEVICE_INFORMATION)

        total_channels = 0
        for device in DEVICE_INFORMATION.values():
            total_channels += len(device.channels)
        _LOGGER.info(
            "Found %s Emporia devices with %s total channels",
            len(DEVICE_INFORMATION.keys()),
            total_channels,
        )

        # Query sites for dynamic location metadata mapping
        site_map: dict[int, str] = {}

        async def _async_refresh_sites(_now: datetime | None = None) -> None:
            """Fetch sites and sync site_map and device site_gid assignments."""
            if not hasattr(vue, "get_sites"):
                return
            try:
                sites = await loop.run_in_executor(None, vue.get_sites)
                _populate_site_map_and_assign_devices(
                    sites, site_map, DEVICE_INFORMATION
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Failed to refresh sites from Emporia: %s", err)

        await _async_refresh_sites()

        # Channels Emporia flags has_data=False but whose power sensor already exists
        # (a CT pulled before this start) keep their entities: power starts unavailable.
        keep_known_power_channels(hass, entry, DEVICE_INFORMATION)

        # Safely prune stale uncustomized dummy CT circuit devices from Device Registry
        async_prune_stale_devices(hass, entry, DEVICE_INFORMATION)

        # Pre-register device hierarchy in Device Registry
        async_setup_device_registry(hass, entry, DEVICE_INFORMATION)

        async_register_device_registry_listener(hass, entry)

        async def _async_maybe_refresh_has_data() -> None:
            """Re-read Emporia's has_data flags every HAS_DATA_REFRESH_INTERVAL."""
            global LAST_HAS_DATA_REFRESH
            now = datetime.now(UTC)
            if (
                LAST_HAS_DATA_REFRESH is not None
                and now - LAST_HAS_DATA_REFRESH < HAS_DATA_REFRESH_INTERVAL
            ):
                return
            LAST_HAS_DATA_REFRESH = now
            await async_refresh_channel_has_data(vue, asyncio.get_running_loop())

        def _async_sync_channels_that_started_reporting() -> None:
            """Register circuit devices for channels that began reporting after setup."""
            if CHANNELS_STARTED_REPORTING:
                CHANNELS_STARTED_REPORTING.clear()
                async_setup_device_registry(hass, entry, DEVICE_INFORMATION)

        async def async_update_data_1min() -> dict:
            """Fetch data from API endpoint at a 1 minute interval.

            This is the place to pre-process the data to lookup tables
            so entities can quickly look up their data.
            """
            await _async_maybe_refresh_has_data()
            try:
                data: dict = await update_sensors(vue, [Scale.MINUTE.value])
            except UpdateFailed:
                expire_minute_readings(datetime.now(UTC))
                raise
            _async_sync_channels_that_started_reporting()
            # store this, then have the daily sensors pull from it and integrate
            # then the daily can "true up" hourly (or more frequent) in case it's incorrect
            if data:
                global LAST_MINUTE_DATA
                LAST_MINUTE_DATA = data
            return data

        async def async_update_day_sensors() -> dict:
            global LAST_DAY_UPDATE
            global LAST_DAY_DATA
            await _async_maybe_refresh_has_data()
            now: datetime = datetime.now(UTC)
            if not LAST_DAY_UPDATE or (now - LAST_DAY_UPDATE) > timedelta(minutes=15):
                _LOGGER.info("Updating day sensors")
                LAST_DAY_UPDATE = now
                updated_day_data = await update_sensors(vue, [Scale.DAY.value])
                _async_sync_channels_that_started_reporting()
                apply_api_update_debounce(updated_day_data, LAST_DAY_DATA, "day")
                LAST_DAY_DATA = updated_day_data
            else:
                # integrate the minute data
                _LOGGER.info("Integrating minute data into day sensors")
                if LAST_MINUTE_DATA:
                    for identifier, data in LAST_MINUTE_DATA.items():
                        device_gid, channel_gid, _ = identifier.split("-")
                        day_id: str = f"{device_gid}-{channel_gid}-{Scale.DAY.value}"
                        if (
                            data
                            and LAST_DAY_DATA
                            and day_id in LAST_DAY_DATA
                            and LAST_DAY_DATA[day_id]
                            and "usage" in LAST_DAY_DATA[day_id]
                            and LAST_DAY_DATA[day_id]["usage"] is not None
                        ):
                            # if we just passed midnight, then reset back to zero
                            timestamp: datetime = data["timestamp"]
                            if not is_newer_sample(
                                LAST_DAY_INTEGRATED_MINUTE, day_id, timestamp
                            ):
                                continue
                            await check_for_midnight(timestamp, int(device_gid), day_id)
                            if not should_integrate_sample(data):
                                LAST_DAY_INTEGRATED_MINUTE[day_id] = timestamp
                                continue

                            LAST_DAY_DATA[day_id]["usage"] += data[
                                "usage"
                            ]  # already in kwh
                            LAST_DAY_INTEGRATED_MINUTE[day_id] = timestamp
            return LAST_DAY_DATA

        async def async_update_month_sensors() -> dict:
            global LAST_MONTH_UPDATE
            global LAST_MONTH_DATA
            await _async_maybe_refresh_has_data()
            now: datetime = datetime.now(UTC)
            if not LAST_MONTH_UPDATE or (now - LAST_MONTH_UPDATE) > timedelta(
                minutes=30
            ):
                _LOGGER.info("Updating month sensors")
                LAST_MONTH_UPDATE = now
                updated_month_data = await update_sensors(vue, [Scale.MONTH.value])
                _async_sync_channels_that_started_reporting()
                apply_api_update_debounce(
                    updated_month_data,
                    LAST_MONTH_DATA,
                    "month",
                )
                LAST_MONTH_DATA = updated_month_data
            else:
                # integrate the minute data
                _LOGGER.info("Integrating minute data into month sensors")
                if LAST_MINUTE_DATA:
                    for identifier, data in LAST_MINUTE_DATA.items():
                        device_gid, channel_gid, _ = identifier.split("-")
                        month_id: str = (
                            f"{device_gid}-{channel_gid}-{Scale.MONTH.value}"
                        )
                        if (
                            data
                            and LAST_MONTH_DATA
                            and month_id in LAST_MONTH_DATA
                            and LAST_MONTH_DATA[month_id]
                            and "usage" in LAST_MONTH_DATA[month_id]
                            and LAST_MONTH_DATA[month_id]["usage"] is not None
                        ):
                            # if we just passed the billing cycle start, reset back to zero
                            timestamp: datetime = data["timestamp"]
                            if not is_newer_sample(
                                LAST_MONTH_INTEGRATED_MINUTE, month_id, timestamp
                            ):
                                continue
                            await check_for_new_month(
                                timestamp, int(device_gid), month_id
                            )
                            if not should_integrate_sample(data):
                                LAST_MONTH_INTEGRATED_MINUTE[month_id] = timestamp
                                continue

                            LAST_MONTH_DATA[month_id]["usage"] += data[
                                "usage"
                            ]  # already in kwh
                            LAST_MONTH_INTEGRATED_MINUTE[month_id] = timestamp
            return LAST_MONTH_DATA

        coordinator_1min = None
        retry_update_methods: dict[str, TolerantUpdateMethod] = {}
        if ENABLE_1M not in entry_data or entry_data[ENABLE_1M]:
            minute_update_method = TolerantUpdateMethod(
                async_update_data_1min,
                name="Minute telemetry",
                logger=_LOGGER,
                recoverable_exceptions=(UpdateFailed,),
                tolerated_failures=TOLERATED_UPDATE_FAILURES,
            )
            retry_update_methods["minute"] = minute_update_method
            coordinator_1min = DataUpdateCoordinator(
                hass,
                _LOGGER,
                config_entry=entry,
                # Name of the data. For logging purposes.
                name="minute telemetry",
                update_method=minute_update_method,
                # Polling interval. Will only be polled if there are subscribers.
                update_interval=timedelta(minutes=1),
            )
            await coordinator_1min.async_config_entry_first_refresh()
            _LOGGER.debug("1min Update data: %s", coordinator_1min.data)
        coordinator_1mon = None
        if ENABLE_1MON not in entry_data or entry_data[ENABLE_1MON]:
            monthly_update_method = TolerantUpdateMethod(
                async_update_month_sensors,
                name="Monthly telemetry",
                logger=_LOGGER,
                recoverable_exceptions=(UpdateFailed,),
                tolerated_failures=TOLERATED_UPDATE_FAILURES,
            )
            retry_update_methods["monthly"] = monthly_update_method
            coordinator_1mon = DataUpdateCoordinator(
                hass,
                _LOGGER,
                config_entry=entry,
                # Name of the data. For logging purposes.
                name="monthly telemetry",
                update_method=monthly_update_method,
                # Polling interval. Will only be polled if there are subscribers.
                update_interval=timedelta(minutes=1),
            )
            await coordinator_1mon.async_config_entry_first_refresh()
            _LOGGER.debug("1mon Update data: %s", coordinator_1mon.data)

        coordinator_day_sensor = None
        if ENABLE_1D not in entry_data or entry_data[ENABLE_1D]:
            daily_update_method = TolerantUpdateMethod(
                async_update_day_sensors,
                name="Daily telemetry",
                logger=_LOGGER,
                recoverable_exceptions=(UpdateFailed,),
                tolerated_failures=TOLERATED_UPDATE_FAILURES,
            )
            retry_update_methods["daily"] = daily_update_method
            coordinator_day_sensor = DataUpdateCoordinator(
                hass,
                _LOGGER,
                config_entry=entry,
                # Name of the data. For logging purposes.
                name="daily telemetry",
                update_method=daily_update_method,
                # Polling interval. Will only be polled if there are subscribers.
                update_interval=timedelta(minutes=1),
            )
            await coordinator_day_sensor.async_config_entry_first_refresh()

        # Check if any devices have outlets or chargers
        has_controllable_devices = any(
            bool(getattr(device, "outlet", None) or getattr(device, "evse", None))
            for device in DEVICE_INFORMATION.values()
        )

        coordinator_device_status = None

        async def async_update_device_status() -> dict[str, Any]:
            """Fetch device status (outlets and chargers)."""
            poll = datetime.now(UTC)
            previous: dict[str, Any] = (
                coordinator_device_status.data or {}
                if coordinator_device_status is not None
                else {}
            )
            try:
                data: dict[str, Any] = {}
                outlets: list[OutletDevice]
                chargers: list[EVSEDevice]

                outlets, chargers = await hass.async_add_executor_job(
                    vue.get_devices_status
                )

                excess_monitors = None
                excess_solar_by_device_id: dict[str, Any] = {}
                if (outlets or chargers) and hasattr(
                    vue, "get_excess_generation_monitors"
                ):
                    excess_monitors, excess_solar_by_device_id = (
                        await async_fetch_excess_solar(hass, vue, poll)
                    )

                data["excess_monitors"] = excess_monitors
                data["excess_solar_by_device_id"] = excess_solar_by_device_id

                if outlets:
                    for outlet in outlets:
                        outlet.excess_monitors = excess_monitors
                        outlet.excess_solar_by_device_id = excess_solar_by_device_id
                        data[str(outlet.device_gid)] = outlet
                if chargers:
                    for charger in chargers:
                        charger.excess_monitors = excess_monitors
                        charger.excess_solar_by_device_id = excess_solar_by_device_id
                        charger.evse_control = None
                        if hasattr(vue, "get_evse_control"):
                            await async_fetch_charger_details(
                                hass,
                                vue,
                                charger,
                                previous.get(str(charger.device_gid)),
                                poll,
                            )
                        data[str(charger.device_gid)] = charger
                return data
            except Exception as err:
                expire_status_readings(previous, poll)
                raise UpdateFailed(
                    f"Error communicating with Emporia API: {err}"
                ) from err

        if has_controllable_devices:
            # The status stream also updates this coordinator's data, so a tolerated
            # failure keeps the current data rather than the last poll's result.
            device_status_update_method = TolerantUpdateMethod(
                async_update_device_status,
                name="Device status",
                logger=_LOGGER,
                recoverable_exceptions=(UpdateFailed,),
                tolerated_failures=TOLERATED_UPDATE_FAILURES,
                retained_data=lambda: (
                    coordinator_device_status.data
                    if coordinator_device_status is not None
                    else None
                ),
            )
            retry_update_methods["device_status"] = device_status_update_method
            coordinator_device_status = DataUpdateCoordinator(
                hass,
                _LOGGER,
                config_entry=entry,
                name="device_status",
                update_method=device_status_update_method,
                update_interval=timedelta(minutes=1),
            )
            await coordinator_device_status.async_config_entry_first_refresh()

        stream_client = None
        stream_task = None
        if EmporiaStreamClient is not None and DEVICE_INFORMATION:
            try:
                session = async_get_clientsession(hass)
                has_connected_once = False

                def _on_stream_connected() -> None:
                    """Adjust polling interval when stream is connected, and heal on reconnect."""
                    nonlocal has_connected_once
                    if coordinator_device_status is None:
                        has_connected_once = True
                        return
                    has_chargers = any(
                        bool(getattr(dev, "evse", None))
                        for dev in DEVICE_INFORMATION.values()
                    )
                    new_interval = (
                        timedelta(minutes=1) if has_chargers else timedelta(minutes=10)
                    )
                    prev_interval = coordinator_device_status.update_interval
                    if has_chargers:
                        _LOGGER.debug(
                            "Emporia SSE stream connected; retaining 1-minute status polling for EVSE session telemetry"
                        )
                    else:
                        _LOGGER.debug(
                            "Emporia SSE stream connected; relaxing status polling to 10 minutes"
                        )
                    coordinator_device_status.update_interval = new_interval
                    if has_connected_once:
                        _LOGGER.debug(
                            "Emporia SSE stream reconnected; requesting immediate status refresh"
                        )
                        hass.async_create_task(
                            coordinator_device_status.async_request_refresh()
                        )
                    elif (
                        prev_interval != new_interval
                        and coordinator_device_status.data is not None
                    ):
                        coordinator_device_status.async_set_updated_data(
                            coordinator_device_status.data
                        )
                    has_connected_once = True

                def _on_stream_disconnected() -> None:
                    """Revert polling interval to 1-minute fallback when stream drops."""
                    _LOGGER.warning(
                        "Emporia SSE stream disconnected%s",
                        "; reverting status polling to 1-minute fallback"
                        if coordinator_device_status is not None
                        else "",
                    )
                    if coordinator_device_status is None:
                        return
                    prev_interval = coordinator_device_status.update_interval
                    coordinator_device_status.update_interval = timedelta(minutes=1)
                    if (
                        prev_interval is not None
                        and prev_interval > timedelta(minutes=1)
                        and not hass.is_stopping
                        and entry.state is ConfigEntryState.LOADED
                    ):
                        hass.async_create_task(
                            coordinator_device_status.async_request_refresh()
                        )

                stream_client = EmporiaStreamClient(
                    auth=vue,
                    session=session,
                    on_connect=_on_stream_connected,
                    on_disconnect=_on_stream_disconnected,
                )

                async def _async_handle_stream_delta(delta: DeviceStatusDelta) -> None:
                    """Handle incoming SSE status delta and update coordinator and registry."""
                    if coordinator_device_status is not None:
                        if not coordinator_device_status.data:
                            coordinator_device_status.data = {}
                        current_data = dict(coordinator_device_status.data)
                        chargers_to_refresh: dict[int, tuple[EVSEDevice, Any, Any]] = {}
                        processed_gids: set[int] = set()

                        # Update EVSE chargers
                        for charger in delta.evses:
                            gid_key = str(charger.device_gid)
                            processed_gids.add(charger.device_gid)
                            extra = (
                                delta
                                if delta.device_gid == charger.device_gid
                                else None
                            )
                            if gid_key in current_data and isinstance(
                                current_data[gid_key], EVSEDevice
                            ):
                                dev = current_data[gid_key]
                                status_changed = _apply_evse_delta_fields(
                                    dev, charger, extra_delta=extra
                                )
                            else:
                                dev = charger
                                status_changed = _apply_evse_delta_fields(
                                    dev, charger, extra_delta=extra
                                )
                                current_data[gid_key] = dev
                            if status_changed or delta.charging_rate_amps is None:
                                chargers_to_refresh[dev.device_gid] = (
                                    dev,
                                    charger,
                                    extra,
                                )

                        # Update Outlets
                        for outlet in delta.outlets:
                            gid_key = str(outlet.device_gid)
                            processed_gids.add(outlet.device_gid)
                            if gid_key in current_data and isinstance(
                                current_data[gid_key], OutletDevice
                            ):
                                if outlet.outlet_on is not None:
                                    current_data[gid_key].outlet_on = outlet.outlet_on
                            else:
                                current_data[gid_key] = outlet

                        # Update single EVSE or outlet delta attributes when not in list envelopes
                        if (
                            delta.device_gid is not None
                            and delta.device_gid not in processed_gids
                        ):
                            gid_key = str(delta.device_gid)
                            if gid_key in current_data:
                                dev = current_data[gid_key]
                                if isinstance(dev, EVSEDevice):
                                    status_changed = _apply_evse_delta_fields(
                                        dev, delta
                                    )
                                    if (
                                        status_changed
                                        or delta.charging_rate_amps is None
                                    ):
                                        chargers_to_refresh[dev.device_gid] = (
                                            dev,
                                            delta,
                                            None,
                                        )
                                elif (
                                    isinstance(dev, OutletDevice)
                                    and delta.outlet_on is not None
                                ):
                                    dev.outlet_on = delta.outlet_on

                        # Fetch live /evses/control telemetry concurrently when delta omits it or status changed
                        if hasattr(vue, "get_evse_control") and chargers_to_refresh:

                            async def _refresh_charger_control(
                                charger_dev: EVSEDevice,
                                source_obj: Any,
                                extra_obj: Any,
                            ) -> None:
                                dev_id = resolve_charger_device_id(
                                    DEVICE_INFORMATION.get(charger_dev.device_gid),
                                    charger_dev,
                                    charger_dev.device_gid,
                                )
                                try:
                                    ctrl = await hass.async_add_executor_job(
                                        vue.get_evse_control, dev_id
                                    )
                                    if ctrl is not None:
                                        _overlay_evse_control_from_source(
                                            ctrl,
                                            source_obj,
                                            extra_obj,
                                            fallback_status=getattr(
                                                charger_dev, "status", None
                                            ),
                                        )
                                        charger_dev.evse_control = ctrl
                                        charger_dev.details_unavailable = False
                                        READINGS.record(
                                            f"{CHARGER_KEY}{charger_dev.device_gid}",
                                            ctrl,
                                            datetime.now(UTC),
                                        )
                                except Exception as err:  # noqa: BLE001
                                    _LOGGER.debug(
                                        "Failed to refresh EVSE control telemetry for %s: %s",
                                        dev_id,
                                        err,
                                    )

                            await asyncio.gather(
                                *(
                                    _refresh_charger_control(dev, src, extra_src)
                                    for dev, src, extra_src in chargers_to_refresh.values()
                                )
                            )

                        # Update device connectivity
                        for item in delta.devices_connected:
                            gid_str = str(item.get("device_gid") or "")
                            if gid_str and gid_str in current_data:
                                dev = current_data[gid_str]
                                if "connected" in item and hasattr(dev, "connected"):
                                    dev.connected = item["connected"]

                    # Update device registry if device or circuit names changed
                    entry_config = {**(entry.data or {}), **(entry.options or {})}
                    sync_names = bool(entry_config.get(SYNC_CIRCUIT_NAMES, True))
                    new_name = delta.get("device_name") or delta.get("deviceName")
                    gid_int: int | None = None
                    if delta.device_gid is not None:
                        try:
                            gid_int = int(delta.device_gid)
                        except (ValueError, TypeError):
                            gid_int = None

                    registry_needs_sync = False
                    if (
                        sync_names
                        and gid_int is not None
                        and gid_int in DEVICE_INFORMATION
                    ):
                        target_dev = DEVICE_INFORMATION[gid_int]
                        if (
                            isinstance(new_name, str)
                            and new_name
                            and target_dev.device_name != new_name
                        ):
                            target_dev.device_name = new_name
                            registry_needs_sync = True

                        raw_channels = delta.get("channels")
                        if isinstance(raw_channels, list) and target_dev.channels:
                            for raw_ch in raw_channels:
                                if not isinstance(raw_ch, dict):
                                    continue
                                ch_id = (
                                    raw_ch.get("channel_num")
                                    or raw_ch.get("channelNum")
                                    or raw_ch.get("channel_id")
                                    or raw_ch.get("channelId")
                                )
                                if ch_id is None:
                                    continue
                                ch_num_str = str(ch_id)
                                if ch_num_str.startswith("Branch_"):
                                    ch_num_str = ch_num_str.split("_", 1)[1]
                                if (
                                    "name" in raw_ch
                                    or "display_name" in raw_ch
                                    or "channel_name" in raw_ch
                                    or "channelName" in raw_ch
                                ):
                                    ch_name = (
                                        raw_ch.get("name")
                                        if "name" in raw_ch
                                        else raw_ch.get("display_name")
                                        if "display_name" in raw_ch
                                        else raw_ch.get("channel_name")
                                        if "channel_name" in raw_ch
                                        else raw_ch.get("channelName")
                                    )
                                    for ch in target_dev.channels:
                                        if (
                                            str(ch.channel_num) == ch_num_str
                                            or str(getattr(ch, "channel_id", ""))
                                            == str(ch_id)
                                        ) and ch.name != ch_name:
                                            ch.name = ch_name
                                            registry_needs_sync = True

                        single_ch_id = (
                            delta.get("channel_num")
                            or delta.get("channelNum")
                            or delta.get("channel_id")
                            or delta.get("channelId")
                        )
                        if single_ch_id is not None and target_dev.channels:
                            ch_num_str = str(single_ch_id)
                            if ch_num_str.startswith("Branch_"):
                                ch_num_str = ch_num_str.split("_", 1)[1]
                            single_ch_name = (
                                delta.get("channel_name")
                                or delta.get("channelName")
                                or delta.get("name")
                            )
                            if single_ch_name is not None:
                                for ch in target_dev.channels:
                                    if (
                                        str(ch.channel_num) == ch_num_str
                                        or str(getattr(ch, "channel_id", ""))
                                        == str(single_ch_id)
                                    ) and ch.name != single_ch_name:
                                        ch.name = single_ch_name
                                        registry_needs_sync = True

                    if registry_needs_sync:
                        async_setup_device_registry(hass, entry, DEVICE_INFORMATION)

                    if coordinator_device_status is not None:
                        # Update coordinator and notify listeners
                        coordinator_device_status.async_set_updated_data(current_data)

                async def _async_run_sse_stream() -> None:
                    """Background stream listener loop."""
                    _LOGGER.debug("Starting Emporia SSE device status push stream...")
                    try:
                        async for delta in stream_client.listen():
                            _LOGGER.debug(
                                "Received SSE push event (%s) for gid=%s",
                                delta.event_type,
                                delta.device_gid,
                            )
                            try:
                                await _async_handle_stream_delta(delta)
                            except Exception as delta_err:  # noqa: BLE001
                                _LOGGER.warning(
                                    "Error handling Emporia SSE status delta: %s",
                                    delta_err,
                                )
                    except asyncio.CancelledError:
                        _LOGGER.debug("Emporia SSE stream background task cancelled.")
                        await stream_client.close()
                        raise
                    except Exception as err:  # noqa: BLE001
                        _LOGGER.warning(
                            "Emporia SSE stream background task encountered error: %s",
                            err,
                        )
                    finally:
                        if coordinator_device_status is not None:
                            prev_interval = coordinator_device_status.update_interval
                            coordinator_device_status.update_interval = timedelta(
                                minutes=1
                            )
                            if (
                                prev_interval is not None
                                and prev_interval > timedelta(minutes=1)
                                and not hass.is_stopping
                                and entry.state is ConfigEntryState.LOADED
                            ):
                                hass.async_create_task(
                                    coordinator_device_status.async_request_refresh()
                                )
                        await stream_client.close()

                if hasattr(entry, "async_create_background_task"):
                    stream_task = entry.async_create_background_task(
                        hass, _async_run_sse_stream(), "emporia_vue_sse_stream"
                    )
                else:
                    stream_task = hass.async_create_background_task(
                        _async_run_sse_stream(), "emporia_vue_sse_stream"
                    )
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Could not initialize Emporia SSE push stream: %s", err)

        # Setup custom services
        async def handle_set_charger_current(call) -> None:
            """Handle setting the EV Charger current."""
            _LOGGER.debug(
                "executing set_charger_current: %s %s",
                str(call.service),
                str(call.data),
            )
            raw_current = call.data.get("current")
            if raw_current is None:
                raise ServiceValidationError("Charging current is required.")
            try:
                current = int(raw_current)
            except (TypeError, ValueError) as err:
                raise ServiceValidationError(
                    f"Invalid charging current: {raw_current}"
                ) from err

            device_id: str | list[str] | None = call.data.get("device_id", None)
            entity_id: str | list[str] | None = call.data.get("entity_id", None)

            # if device or entity ids are strings, convert to list
            if isinstance(device_id, str):
                device_id = [device_id]
            if isinstance(entity_id, str):
                entity_id = [entity_id]

            # technically we should loop through all the passed device and entities and update all
            # but for now we'll just use the first one
            charger_entity: er.RegistryEntry | None = None
            entity_registry: er.EntityRegistry = er.async_get(hass)
            if device_id:
                entities: list[er.RegistryEntry] = er.async_entries_for_device(
                    entity_registry, device_id[0]
                )
                for entity in entities:
                    _LOGGER.info("Entity is %s", str(entity))
                    if entity.entity_id.startswith("switch"):
                        charger_entity = entity
                        break
                if not charger_entity and entities:
                    charger_entity = entities[0]
            elif entity_id:
                charger_entity = entity_registry.async_get(entity_id[0])
            if not charger_entity:
                raise ServiceValidationError("Target device or Entity required.")

            unique_entity_id: str = charger_entity.unique_id
            gid_match: re.Match[str] | None = re.search(r"\d+", unique_entity_id)
            if not gid_match:
                raise ServiceValidationError(
                    f"Could not find device gid from unique id {unique_entity_id}"
                )

            charger_gid = int(gid_match.group(0))
            if (
                charger_gid not in DEVICE_INFORMATION
                or not DEVICE_INFORMATION[charger_gid].evse
            ):
                raise ServiceValidationError(
                    "Set Charging Current called on invalid device with entity id"
                    f" {charger_entity.entity_id} (unique id {unique_entity_id})"
                )

            state = hass.states.get(charger_entity.entity_id)
            _LOGGER.info("State is %s", str(state))
            if not state:
                raise ServiceValidationError(
                    f"Could not find state for entity {charger_entity.entity_id}"
                )
            charger_info: VueDevice = DEVICE_INFORMATION[charger_gid]
            if charger_info.evse is None:
                raise ServiceValidationError(
                    f"Could not find charger info for device {charger_gid}"
                )
            # Scale the current to a minimum of 6 amps and max of the circuit max
            current = max(6, current)
            current = min(current, charger_info.evse.max_charging_rate)
            _LOGGER.info(
                "Setting charger %s to current of %d amps", charger_gid, current
            )

            try:
                dev_id = resolve_charger_device_id(
                    charger_info, charger_info.evse, charger_gid
                )
                if hasattr(vue, "set_evse_settings"):
                    await loop.run_in_executor(
                        None,
                        vue.set_evse_settings,
                        dev_id,
                        current,
                    )
                else:
                    await loop.run_in_executor(
                        None,
                        vue.update_charger,
                        charger_info.evse,
                        state.state == "on",
                        current,
                    )
                if coordinator_device_status:
                    await coordinator_device_status.async_request_refresh()

            except requests.exceptions.HTTPError as err:
                _LOGGER.error(
                    "Error updating charger status: %s \nResponse body: %s",
                    err,
                    err.response.text
                    if getattr(err, "response", None) is not None
                    else "",
                )
                raise

        async_register_admin_service(
            hass,
            DOMAIN,
            "set_charger_current",
            handle_set_charger_current,
            schema=vol.Schema(
                {
                    vol.Optional("current"): vol.Coerce(int),
                    vol.Optional("device_id"): vol.Any(str, [str]),
                    vol.Optional("entity_id"): vol.Any(str, [str]),
                }
            ),
        )

    except Exception as err:
        _LOGGER.warning("Exception while setting up Emporia Vue. Will retry. %s", err)
        raise ConfigEntryNotReady(
            f"Exception while setting up Emporia Vue. Will retry. {err}"
        ) from err

    hass.data[DOMAIN][entry.entry_id] = {
        VUE_DATA: vue,
        "coordinator_1min": coordinator_1min,
        "coordinator_1mon": coordinator_1mon,
        "coordinator_day_sensor": coordinator_day_sensor,
        "coordinator_device_status": coordinator_device_status,
        "device_information": DEVICE_INFORMATION,
        "retry_update_methods": retry_update_methods,
        "site_map": site_map,
        "stream_client": stream_client,
        "stream_task": stream_task,
    }

    try:
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except Exception as err:
        _LOGGER.warning("Error setting up platforms: %s", err)
        raise ConfigEntryNotReady(f"Error setting up platforms: {err}") from err

    entry.async_on_unload(entry.add_update_listener(update_listener))
    entry.async_on_unload(
        async_track_time_interval(
            hass,
            _async_refresh_sites,
            timedelta(hours=1),
            name=f"{DOMAIN}_sites_refresh",
            cancel_on_shutdown=True,
        )
    )

    return True


def _populate_site_map_and_assign_devices(
    sites: list[Any] | None,
    site_map: dict[int, str],
    device_information: Mapping[int, VueDevice],
) -> None:
    """Populate site_map in-place from sites and sync device site_gid assignments."""
    if sites is None:
        return

    site_map.clear()
    device_site_lookup: dict[str, int] = {}
    for site in sites:
        sgid = getattr(site, "site_gid", None)
        if sgid is None:
            continue
        int_sgid = int(sgid)
        site_map[int_sgid] = getattr(site, "display_name", "") or ""
        for did in getattr(site, "device_ids", None) or []:
            if did not in (None, ""):
                device_site_lookup[str(did)] = int_sgid

    for dev in device_information.values():
        dev_identifiers = {
            str(x)
            for x in (
                dev.device_gid,
                getattr(dev, "manufacturer_id", None),
                getattr(dev, "device_id", None),
            )
            if x not in (None, "")
        }
        matched_sgid = next(
            (
                device_site_lookup[did]
                for did in dev_identifiers
                if did in device_site_lookup
            ),
            None,
        )
        if matched_sgid is not None:
            dev.site_gid = matched_sgid


_STALE_PAUSED_SUBTEXTS = frozenset(
    {
        "MANUALLY_STOPPED",
        "VEHICLE_STOPPED",
        "SCHEDULE_STOPPED",
        "TOU_STOPPED",
        "UTILITY_STOPPED",
        "PEAK_DEMAND_STOPPED",
    }
)
_SSE_EVSE_TELEMETRY_FIELDS = (
    "charging_rate_kw",
    "charging_rate_amps",
    "offered_amps",
    "energy_delivered",
    "active_charging_minutes",
    "cost",
    "plug_in",
)


def _overlay_evse_control_from_source(
    ctrl: EvseControlStatus,
    source: Any,
    extra_delta: Any = None,
    *,
    fallback_status: str | None = None,
) -> None:
    """Apply explicit SSE telemetry and status fields onto an EvseControlStatus."""
    src_status = getattr(source, "status", None) or getattr(extra_delta, "status", None)
    effective_status = src_status or fallback_status
    if src_status:
        ctrl.charger_status = src_status
    elif effective_status and not getattr(ctrl, "charger_status", None):
        ctrl.charger_status = effective_status

    if effective_status == "CHARGING":
        ctrl.session_active = True
    elif effective_status in ("DISCONNECTED_OFF", "DISCONNECTED_ON"):
        ctrl.session_active = False

    if effective_status in (
        "CHARGING",
        "CONNECTED_ON",
        "DISCONNECTED_OFF",
        "DISCONNECTED_ON",
    ):
        subtext = getattr(ctrl, "subtext_type", None)
        if (
            subtext in _STALE_PAUSED_SUBTEXTS
            or (
                effective_status in ("CHARGING", "DISCONNECTED_OFF", "DISCONNECTED_ON")
                and subtext == "WAITING_FOR_SOLAR"
            )
            or (
                effective_status in ("DISCONNECTED_OFF", "DISCONNECTED_ON")
                and subtext in ("EXCESS_SOLAR_PAUSED", "PEAK_DEMAND_PAUSED")
            )
        ):
            ctrl.subtext_type = None

    for candidate in (source, extra_delta):
        if candidate is None:
            continue
        if getattr(candidate, "vehicle_charging", None) is True:
            ctrl.session_active = True
        rate = getattr(candidate, "charging_rate", None)
        if rate is not None and (not isinstance(candidate, EVSEDevice) or rate > 0):
            ctrl.offered_amps = rate
        for field in _SSE_EVSE_TELEMETRY_FIELDS:
            val = getattr(candidate, field, None)
            if val is not None:
                setattr(ctrl, field, val)


def _apply_evse_delta_fields(
    dev: EVSEDevice,
    source: Any,
    extra_delta: Any = None,
) -> bool:
    """Apply EVSE fields from a stream EVSEDevice or DeviceStatusDelta.

    Return True when charger status transitioned to a new non-empty value.
    """
    prev_status = getattr(dev, "status", None)
    new_status = getattr(source, "status", None) or getattr(extra_delta, "status", None)
    if new_status:
        dev.status = new_status

    for candidate in (source, extra_delta):
        if candidate is None:
            continue
        for attr in ("charger_on", "vehicle_connected", "vehicle_charging"):
            val = getattr(candidate, attr, None)
            if val is not None:
                setattr(dev, attr, val)
        for text_attr in ("fault_text", "message"):
            text_val = getattr(candidate, text_attr, None)
            if text_val:
                setattr(dev, text_attr, text_val)
        rate = getattr(candidate, "charging_rate", None)
        if rate is not None and (not isinstance(candidate, EVSEDevice) or rate > 0):
            dev.charging_rate = rate

    if getattr(dev, "evse_control", None) is None:
        dev.evse_control = EvseControlStatus(
            device_id=dev.device_id or str(dev.device_gid)
        )
    _overlay_evse_control_from_source(
        dev.evse_control,
        source,
        extra_delta,
        fallback_status=getattr(dev, "status", None),
    )
    return bool(new_status and new_status != prev_status)


async def update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Handle options update."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok: bool = all(
        await asyncio.gather(
            *[
                hass.config_entries.async_forward_entry_unload(entry, component)
                for component in PLATFORMS
            ]
        )
    )
    if unload_ok:
        entry_data = hass.data[DOMAIN].pop(entry.entry_id, {})
        for coord_key in (
            "coordinator_1min",
            "coordinator_1mon",
            "coordinator_day_sensor",
            "coordinator_device_status",
        ):
            coordinator = entry_data.get(coord_key)
            if coordinator and hasattr(coordinator, "async_shutdown"):
                await coordinator.async_shutdown()

        stream_client = entry_data.get("stream_client")
        if stream_client:
            await stream_client.close()
        stream_task = entry_data.get("stream_task")
        if stream_task and not stream_task.done():
            stream_task.cancel()

    return unload_ok


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: ConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
    """Allow deleting inactive or orphaned devices from the device registry."""
    vue_data = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if (
        not isinstance(vue_data, dict)
        or "device_information" not in vue_data
        or not isinstance(vue_data["device_information"], dict)
    ):
        dev_name = device_entry.name_by_user or device_entry.name or "device"
        raise HomeAssistantError(
            f"Cannot remove device '{dev_name}' while integration entry is not loaded."
        )

    device_info_map: dict[int, VueDevice] = vue_data["device_information"]

    active_idents: set[str] = set()
    for dev in device_info_map.values():
        active_idents.add(f"{dev.device_gid}-1,2,3")
        for ch in getattr(dev, "channels", []):
            if getattr(ch, "has_data", None) is not False:
                active_idents.add(f"{dev.device_gid}-{ch.channel_num}")

    for coord_key in (
        "coordinator_1min",
        "coordinator_day_sensor",
        "coordinator_1mon",
    ):
        coord = vue_data.get(coord_key)
        coord_data = getattr(coord, "data", None) if coord else None
        if isinstance(coord_data, dict):
            for ch_data in coord_data.values():
                if isinstance(ch_data, dict):
                    gid = ch_data.get("device_gid")
                    ch_num = ch_data.get("channel_num")
                    if gid is not None and ch_num is not None:
                        active_idents.add(f"{gid}-{ch_num}")

    for dom, ident in device_entry.identifiers:
        if dom == DOMAIN and ident in active_idents:
            dev_name = device_entry.name_by_user or device_entry.name or "device"
            raise HomeAssistantError(
                f"Cannot remove active device '{dev_name}'. Only inactive or decommissioned devices can be deleted."
            )

    return True


def fetch_device_usages(
    vue: PyEmVue,
    gids: list[str],
    instant: datetime,
    scale: str,
    energy_unit: Any = None,
) -> dict[int, VueUsageDevice]:
    """Fetch device usages with v1 and legacy fallbacks."""
    try:
        scale_val = Scale(scale)
    except ValueError:
        scale_val = scale

    if hasattr(vue, "get_device_list_usage_v1"):
        try:
            kwargs: dict[str, Any] = {}
            if energy_unit is not None:
                kwargs["energy_unit"] = energy_unit
            res = vue.get_device_list_usage_v1(
                device_gids=gids,
                instant=instant,
                scale=scale_val,
                **kwargs,
            )
            if res:
                return res
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("get_device_list_usage_v1 failed, trying fallback: %s", err)

    if energy_unit == Unit.VOLTS:
        return {}

    for method_name in ("get_device_list_usage", "get_devices_usage"):
        method = getattr(vue, method_name, None)
        if method:
            try:
                res = method(gids, instant, scale)
                if res:
                    remap_legacy_usage(vue, res)
                    return res
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("%s failed: %s", method_name, err)

    return {}


async def update_sensors(vue: PyEmVue, scales: list[str]) -> dict:
    """Fetch data from API endpoint."""
    try:
        # Note: asyncio.TimeoutError and aiohttp.ClientError are already
        # handled by the data update coordinator.
        data: dict = {}
        loop: asyncio.AbstractEventLoop = asyncio.get_event_loop()
        for scale in scales:
            utcnow: datetime = datetime.now(UTC)
            usage_dict: dict[int, VueUsageDevice] = await loop.run_in_executor(
                None, fetch_device_usages, vue, DEVICE_GIDS, utcnow, scale
            )
            if not usage_dict:
                _LOGGER.warning(
                    "No channels found during update for scale %s. Retrying", scale
                )
                usage_dict = await loop.run_in_executor(
                    None, fetch_device_usages, vue, DEVICE_GIDS, utcnow, scale
                )
            if usage_dict:
                flattened, data_time = flatten_usage_data(usage_dict, scale)
                flattened_voltage: dict[str, VueDeviceChannelUsage] = {}
                voltage_time: datetime | None = None
                if scale == Scale.MINUTE.value and hasattr(
                    vue, "get_device_list_usage_v1"
                ):
                    try:
                        voltage_dict = await loop.run_in_executor(
                            None,
                            fetch_device_usages,
                            vue,
                            DEVICE_GIDS,
                            utcnow,
                            scale,
                            Unit.VOLTS,
                        )
                        if voltage_dict:
                            flattened_voltage, voltage_time = flatten_usage_data(
                                voltage_dict, scale
                            )
                    except Exception as err:  # noqa: BLE001
                        _LOGGER.debug("Failed to fetch voltage telemetry: %s", err)

                await parse_flattened_usage_data(
                    flattened,
                    scale,
                    data,
                    utcnow,
                    data_time,
                    flattened_voltage,
                    voltage_time,
                )
            else:
                raise UpdateFailed(f"No channels found during update for scale {scale}")

        log_reading_changes()
        return data
    except Exception as err:
        _LOGGER.debug("Error communicating with Emporia API", exc_info=True)
        raise UpdateFailed(f"Error communicating with Emporia API: {err}") from err


def flatten_usage_data(
    usage_devices: dict[int, VueUsageDevice],
    scale: str,
) -> tuple[dict[str, VueDeviceChannelUsage], datetime]:
    """Flattens the raw usage data into a dictionary of channel ids and usage info."""
    flattened: dict[str, VueDeviceChannelUsage] = {}
    data_time: datetime = datetime.now(UTC)
    for usage in usage_devices.values():
        data_time = usage.timestamp or data_time
        if usage.channels:
            for channel in usage.channels.values():
                identifier: str = make_channel_id(channel, scale)
                flattened[identifier] = channel
                if channel.nested_devices:
                    nested_flattened, _ = flatten_usage_data(
                        channel.nested_devices, scale
                    )
                    flattened.update(nested_flattened)
    return (flattened, data_time)


async def parse_flattened_usage_data(
    flattened_data: dict[str, VueDeviceChannelUsage],
    scale: str,
    data: dict[str, Any],
    requested_time: datetime,
    data_time: datetime,
    flattened_voltage: dict[str, VueDeviceChannelUsage] | None = None,
    voltage_time: datetime | None = None,
) -> None:
    """Loop through the device list and find the corresponding update data."""
    unused_data: dict[str, VueDeviceChannelUsage] = flattened_data.copy()
    for gid, info in DEVICE_INFORMATION.items():
        local_time: datetime = await change_time_to_local(data_time, info.time_zone)
        requested_time_local: datetime = await change_time_to_local(
            requested_time, info.time_zone
        )
        if abs((local_time - requested_time_local).total_seconds()) > 30:
            _LOGGER.warning(
                "More than 30 seconds have passed between the requested datetime"
                " and the returned datetime. Requested: %s Returned: %s",
                requested_time,
                data_time,
            )
        for info_channel in info.channels:
            identifier: str = make_channel_id(info_channel, scale)
            if info_channel.has_data is False:
                reported = flattened_data.get(identifier)
                if reported is None or reported.usage is None:
                    # A mains leg reports only voltage.
                    reported = (flattened_voltage or {}).get(identifier)
                if reported is None or reported.usage is None:
                    unused_data.pop(identifier, None)
                    continue
                # Emporia returns usage only for channels it considers active, so a
                # channel that was has_data=False at setup (a loose or newly added
                # CT) and now has a reading has started reporting. Treat it as active
                # from now on instead of waiting for a reload.
                _LOGGER.info(
                    "Device %s channel %s started reporting; adding it",
                    gid,
                    info_channel.channel_num,
                )
                info_channel.has_data = True
                CHANNELS_STARTED_REPORTING.add((gid, info_channel.channel_num))
            channel_num = info_channel.channel_num
            channel: VueDeviceChannelUsage | None = flattened_data.get(identifier)
            if not channel:
                _LOGGER.info(
                    "Could not find usage info for device %s channel %s",
                    gid,
                    channel_num,
                )
            unused_data.pop(identifier, None)
            reset_datetime: datetime | None = None

            if scale in [Scale.DAY.value, Scale.MONTH.value]:
                # We need to know when the value reset
                # For day, that should be midnight local time, but we need to use the timestamp
                # returnedto us for month, that should be midnight of the reset day they specify
                # in the app
                reset_datetime = determine_reset_datetime(
                    local_time,
                    info.billing_cycle_start_day,
                    scale == Scale.MONTH.value,
                )

            # No reading (the channel is missing or its usage is null) keeps the last
            # value; see ReadingTracker for how long. With no value to keep, the channel
            # is skipped, so that it does not become a sensor stuck at 0.0 W.
            raw_usage = channel.usage if channel is not None else None
            channel_voltage: float | None = None
            if scale == Scale.MINUTE.value:
                channel_voltage = resolve_voltage(
                    identifier,
                    (flattened_voltage or {}).get(identifier),
                    requested_time,
                    voltage_time,
                    gid,
                    channel_num,
                )
                if not record_usage_reading(
                    identifier, raw_usage, requested_time, data_time, gid, channel_num
                ):
                    raw_usage = None
            # A substituted value is not a measurement: it must not be integrated into
            # the day/month totals (an offline device would otherwise keep adding its
            # last minute's usage every minute until the next API refresh).
            estimated: bool = raw_usage is None
            no_reading = False
            if raw_usage is None:
                fixed_usage = handle_none_usage(scale, identifier, reset_datetime)
                if scale == Scale.MINUTE.value and READINGS.is_expired(
                    USAGE_KEY + identifier
                ):
                    no_reading, fixed_usage = True, None
                elif fixed_usage is None:
                    # The split-phase mains legs never carry usage; they exist for
                    # their voltage, which comes from a separate request. Keep them
                    # (usage stays None and is never integrated) so the voltage
                    # sensors still get their reading.
                    if (
                        scale in (Scale.DAY.value, Scale.MONTH.value)
                        and identifier in KNOWN_ENERGY_IDS
                    ):
                        # An existing energy sensor with no value from Emporia (e.g. a
                        # CT out since before a restart): keep it; it shows its
                        # restored value for the same period until Emporia sends one.
                        pass
                    elif (
                        channel_voltage is None
                        and identifier not in KNOWN_VOLTAGE_IDS
                    ) or channel_num not in SPLIT_PHASE_MAINS_CHANNELS:
                        continue
                elif channel is not None:
                    _LOGGER.info(
                        "Got None usage for device %s channel %s scale %s and timestamp %s. "
                        "Instead using a value of %s",
                        gid,
                        channel_num,
                        scale,
                        local_time.isoformat(),
                        fixed_usage,
                    )
            else:
                # Only a new reading needs its sign fixed; a kept one already has it.
                bidirectional = "bidirectional" in info_channel.type.lower()
                is_solar = info_channel.channel_type_gid == 13
                fixed_usage = fix_usage_sign(
                    channel_num, raw_usage, bidirectional, is_solar, INVERT_SOLAR
                )

            data[identifier] = {
                "device_gid": gid,
                "channel_num": channel_num,
                "usage": fixed_usage,
                "voltage": channel_voltage,
                "scale": scale,
                "info": info,
                "reset": reset_datetime,
                "timestamp": local_time,
                "estimated": estimated,
                "no_reading": no_reading,
                "known_voltage": identifier in KNOWN_VOLTAGE_IDS,
            }
    if unused_data:
        # unused_data is not json serializable because VueDeviceChannelUsage
        # is not JSON serializable instead print out dictionary as a string
        _LOGGER.info(
            "Unused data found during update. Unused data: %s",
            str(unused_data),
        )
        channels_were_added = False
        for channel in unused_data.values():
            if channel.usage is None:
                # Never reported: do not invent a device channel (or an entity).
                continue
            channels_were_added |= await handle_special_channels_for_device(channel)
            # we'll also need to register these entities I think. They might show up
            # automatically on the first run When we're done handling the unused data
            # we need to rerun the update
        if channels_were_added:
            _LOGGER.info("Rerunning update due to added channels")
            await parse_flattened_usage_data(
                flattened_data,
                scale,
                data,
                requested_time,
                data_time,
                flattened_voltage,
                voltage_time,
            )


async def handle_special_channels_for_device(channel: VueDeviceChannel) -> bool:
    """Handle the special channels for a device, if they exist."""
    if channel.device_gid in DEVICE_INFORMATION:
        device_info: VueDevice = DEVICE_INFORMATION[channel.device_gid]
        # if channel.channel_num in [
        #     "MainsFromGrid",
        #     "MainsToGrid",
        #     "Balance",
        #     "TotalUsage",
        # ]:
        found = False
        channel_123: VueDeviceChannel | None = None
        for device_channel in device_info.channels:
            if device_channel.channel_num == channel.channel_num:
                found = True
                break
            if device_channel.channel_num == "1,2,3":
                channel_123 = device_channel
        if not found:
            _LOGGER.info(
                "Adding channel for channel %s-%s",
                channel.device_gid,
                channel.channel_num,
            )
            multiplier = 1.0
            type_gid = 1
            if channel_123:
                multiplier = channel_123.channel_multiplier
                type_gid = channel_123.channel_type_gid

            device_info.channels.append(
                VueDeviceChannel(
                    gid=channel.device_gid,
                    name=channel.name,
                    channelNum=channel.channel_num,
                    channelMultiplier=multiplier,
                    channelTypeGid=type_gid,
                )
            )

            return True
    return False


def make_channel_id(channel: VueDeviceChannel, scale: str) -> str:
    """Format the channel id for a channel and scale."""
    return f"{channel.device_gid}-{channel.channel_num}-{scale}"


def fix_usage_sign(
    channel_num: str,
    usage: float,
    bidirectional: bool,
    is_solar: bool,
    invert_solar: bool,
) -> float:
    """If the channel is not '1,2,3', split-phase mains legs, or 'Balance' we need it to be positive.

    Solar circuits are up to the user to decide. Positive is recommended for the energy dashboard.

    (see https://github.com/magico13/ha-emporia-vue/issues/57)
    """
    if is_solar:
        # Energy dashboard wants solar to be positive, Emporia usually provides negative
        if usage and invert_solar:
            return -1 * usage
        return usage

    if (
        usage
        and not bidirectional
        and channel_num
        not in [
            "1,2,3",
            "Balance",
            *SPLIT_PHASE_MAINS_CHANNELS,
        ]
    ):
        # With bidirectionality, we need to also check if bidirectional. If yes,
        # we either don't abs, or we flip the sign.
        return abs(usage)
    return usage


async def change_time_to_local(time: datetime, tz_string: str) -> datetime:
    """Change the datetime to the provided timezone, if not already."""
    loop: asyncio.AbstractEventLoop = asyncio.get_event_loop()
    tz_info: tzinfo | None = await loop.run_in_executor(
        None, dateutil.tz.gettz, tz_string
    )
    if not time.tzinfo or time.tzinfo.utcoffset(time) is None:
        # unaware, assume it's already utc
        time = time.replace(tzinfo=UTC)
    return time.astimezone(tz_info)


async def check_for_midnight(timestamp: datetime, device_gid: int, day_id: str):
    """If midnight has recently passed, reset the LAST_DAY_DATA for Day sensors to zero."""
    if device_gid in DEVICE_INFORMATION:
        device_info: VueDevice = DEVICE_INFORMATION[device_gid]
        local_time: datetime = await change_time_to_local(
            timestamp, device_info.time_zone
        )
        local_midnight: datetime = local_time.replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        last_reset = LAST_DAY_DATA[day_id]["reset"]
        if local_midnight > last_reset:
            # New reset time found
            _LOGGER.info(
                "Midnight happened recently for id %s! Timestamp is %s, midnight is %s, "
                "previous reset was %s",
                day_id,
                local_time,
                local_midnight,
                last_reset,
            )
            LAST_DAY_DATA[day_id]["usage"] = 0
            LAST_DAY_DATA[day_id]["reset"] = local_midnight


async def check_for_new_month(timestamp: datetime, device_gid: int, month_id: str):
    """If a new billing cycle has started, reset the LAST_MONTH_DATA for Month sensors to zero."""
    if device_gid in DEVICE_INFORMATION:
        device_info: VueDevice = DEVICE_INFORMATION[device_gid]
        local_time: datetime = await change_time_to_local(
            timestamp, device_info.time_zone
        )
        current_reset: datetime = determine_reset_datetime(
            local_time,
            device_info.billing_cycle_start_day,
            True,
        )
        last_reset = LAST_MONTH_DATA[month_id]["reset"]
        if current_reset > last_reset:
            # New billing cycle started
            _LOGGER.info(
                "New billing cycle started for id %s! Timestamp is %s, "
                "current reset is %s, previous reset was %s",
                month_id,
                local_time,
                current_reset,
                last_reset,
            )
            LAST_MONTH_DATA[month_id]["usage"] = 0
            LAST_MONTH_DATA[month_id]["reset"] = current_reset


def determine_reset_datetime(
    local_time: datetime, monthly_cycle_start: int, is_month: bool
) -> datetime:
    """Determine the last reset datetime (aware) based on the passed time and cycle start date."""
    reset_datetime: datetime = local_time.replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    if is_month:
        # Month should use the most recent billing_cycle_start_day midnight.
        # Never return a future reset datetime.
        cycle_start = max(1, int(monthly_cycle_start)) if monthly_cycle_start else 1
        last_day_this_month = calendar.monthrange(
            reset_datetime.year, reset_datetime.month
        )[1]
        target_day_this_month = min(cycle_start, last_day_this_month)
        candidate_this_month = reset_datetime.replace(day=target_day_this_month)

        if local_time >= candidate_this_month:
            reset_datetime = candidate_this_month
        else:
            previous_month = reset_datetime - dateutil.relativedelta.relativedelta(
                months=1
            )
            last_day_previous_month = calendar.monthrange(
                previous_month.year, previous_month.month
            )[1]
            target_day_previous_month = min(cycle_start, last_day_previous_month)
            reset_datetime = previous_month.replace(day=target_day_previous_month)
    return reset_datetime


def record_usage_reading(
    identifier: str,
    usage: float | None,
    poll: datetime,
    data_time: datetime,
    gid: int,
    channel_num: str,
) -> bool:
    """Record a poll's usage for a channel; return whether it is a good reading.

    Channels that have never reported are not counted.
    """
    key = USAGE_KEY + identifier
    if usage is None and not READINGS.is_tracked(key):
        return False
    return _record_reading(key, usage, poll, data_time, gid, channel_num, "power")


def resolve_voltage(
    identifier: str,
    reported: VueDeviceChannelUsage | None,
    poll: datetime,
    voltage_time: datetime | None,
    gid: int,
    channel_num: str,
) -> float | None:
    """Return the voltage to show for a channel, or None if it has none."""
    key = VOLTAGE_KEY + identifier
    voltage = reported.usage if reported is not None else None
    if voltage is None and not READINGS.is_tracked(key):
        return None
    if voltage is not None:
        KNOWN_VOLTAGE_IDS.add(identifier)
        voltage = float(voltage)
    if _record_reading(key, voltage, poll, voltage_time, gid, channel_num, "voltage"):
        return voltage
    return READINGS.held_value(key)


def _record_reading(
    key: str,
    value: float | None,
    poll: datetime,
    answer_time: datetime | None,
    gid: int,
    channel_num: str,
    what: str,
) -> bool:
    """Record a reading and note when its sensor becomes unavailable or recovers."""
    was_expired = READINGS.is_expired(key)
    good = READINGS.record(key, value, poll, answer_time)
    expired = READINGS.is_expired(key)
    has_sensor = what == "power" or channel_num in SPLIT_PHASE_MAINS_CHANNELS
    if expired != was_expired and has_sensor:
        READING_CHANGES.setdefault(expired, []).append(f"{gid} {channel_num} {what}")
    return good


def log_reading_changes() -> None:
    """Log the sensors that this poll made unavailable or brought back, in one line each."""
    for expired, message in (
        (True, "No reading from Emporia in %s polls; unavailable until one arrives (%s): %s"),
        (False, "Reporting again after more than %s missed polls (%s): %s"),
    ):
        if changes := READING_CHANGES.pop(expired, None):
            polls = TOLERATED_UPDATE_FAILURES + (1 if expired else 0)
            _LOGGER.info(message, polls, len(changes), ", ".join(changes))


def expire_minute_readings(poll: datetime) -> None:
    """Count a failed minute request against every circuit and mains leg.

    The last data is kept while the failure is tolerated, so a channel that had
    already missed polls for another reason can run out before the request does.
    """
    READINGS.miss_all(poll, USAGE_KEY)
    READINGS.miss_all(poll, VOLTAGE_KEY)
    for identifier, channel_data in LAST_MINUTE_DATA.items():
        if READINGS.is_expired(USAGE_KEY + identifier):
            channel_data.update(usage=None, no_reading=True, estimated=True)
        if READINGS.is_expired(VOLTAGE_KEY + identifier):
            channel_data["voltage"] = None


async def async_fetch_excess_solar(
    hass: HomeAssistant, vue: PyEmVue, poll: datetime
) -> tuple[Any, dict[str, Any]]:
    """Fetch excess-solar settings, keeping the last ones through brief failures."""
    try:
        monitors = await hass.async_add_executor_job(vue.get_excess_generation_monitors)
        # In a tuple: "no monitors" (None) is an answer, not a failure.
        READINGS.record(EXCESS_MONITORS_KEY, (monitors,), poll)
        listed = {mon.device_id for mon in getattr(monitors, "monitors", None) or []}
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("Failed to fetch excess generation monitors: %s", err)
        READINGS.record(EXCESS_MONITORS_KEY, None, poll)
        READINGS.miss_all(poll, EXCESS_DEVICE_KEY)
        held = READINGS.held_value(EXCESS_MONITORS_KEY)
        if held is None:
            return None, {}
        monitors = held[0]
        listed = {mon.device_id for mon in getattr(monitors, "monitors", None) or []}
    else:
        for device_id in listed:
            settings = None
            try:
                settings = await hass.async_add_executor_job(
                    vue.get_excess_generation, device_id
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug(
                    "Failed to fetch excess generation for monitor %s: %s",
                    device_id,
                    err,
                )
            READINGS.record(EXCESS_DEVICE_KEY + device_id, settings or None, poll)
    by_device_id = {
        device_id: settings
        for device_id in listed
        if (settings := READINGS.held_value(EXCESS_DEVICE_KEY + device_id)) is not None
    }
    return monitors, by_device_id


async def async_fetch_charger_details(
    hass: HomeAssistant,
    vue: PyEmVue,
    charger: EVSEDevice,
    previous: EVSEDevice | None,
    poll: datetime,
) -> None:
    """Fetch a charger's session details, keeping the last ones through brief failures.

    With no vehicle plugged in Emporia still answers, with the session fields empty,
    so an error or an empty answer is always a failure and never an ended session.
    """
    dev_id = resolve_charger_device_id(
        DEVICE_INFORMATION.get(charger.device_gid), charger, charger.device_gid
    )
    details = None
    try:
        details = await hass.async_add_executor_job(vue.get_evse_control, dev_id)
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("Failed to fetch EVSE control status for %s: %s", dev_id, err)
    key = f"{CHARGER_KEY}{charger.device_gid}"
    if not READINGS.record(key, details, poll):
        details = READINGS.held_value(key)
        if details is not None:
            # The status stream may have updated the details since they were fetched.
            details = getattr(previous, "evse_control", None) or details
    charger.evse_control = details
    charger.details_unavailable = details is None


def expire_status_readings(data: dict[str, Any], poll: datetime) -> None:
    """Count a failed status request against charger details and excess solar."""
    for prefix in (CHARGER_KEY, EXCESS_MONITORS_KEY, EXCESS_DEVICE_KEY):
        READINGS.miss_all(poll, prefix)
    monitors_expired = READINGS.is_expired(EXCESS_MONITORS_KEY)
    expired_ids = [
        key[len(EXCESS_DEVICE_KEY) :]
        for key in READINGS.keys(EXCESS_DEVICE_KEY)
        if monitors_expired or READINGS.is_expired(key)
    ]
    for holder in data.values():
        if isinstance(holder, EVSEDevice) and READINGS.is_expired(
            f"{CHARGER_KEY}{holder.device_gid}"
        ):
            holder.evse_control = None
            holder.details_unavailable = True
        by_device_id = getattr(holder, "excess_solar_by_device_id", None)
        if isinstance(by_device_id, dict):
            for device_id in expired_ids:
                by_device_id.pop(device_id, None)
        if monitors_expired and hasattr(holder, "excess_monitors"):
            holder.excess_monitors = None
    if monitors_expired and "excess_monitors" in data:
        data["excess_monitors"] = None


def handle_none_usage(
    scale: str, identifier: str, reset_datetime: datetime | None = None
) -> float | None:
    """Return the last reading for this channel, or None if it has never reported.

    A day or month total is kept only within its own period; a new one starts at 0.
    """
    previous_by_scale = {
        Scale.MINUTE.value: LAST_MINUTE_DATA,
        Scale.DAY.value: LAST_DAY_DATA,
        Scale.MONTH.value: LAST_MONTH_DATA,
    }
    previous = previous_by_scale.get(scale, {}).get(identifier)
    if previous is None or previous.get("usage") is None:
        return None
    previous_reset = previous.get("reset")
    if reset_datetime and previous_reset and previous_reset < reset_datetime:
        return 0
    return previous["usage"]


def apply_api_update_debounce(
    updated_data: dict[str, Any],
    existing_data: dict[str, Any],
    scale_name: str,
) -> None:
    """Prevent API reset lag from inflating totals shortly after local reset time.

    During the debounce window after reset, API values may lag and still include prior
    period usage. In that case, allow API values to lower totals but not raise them
    above the minute-integrated value already tracked in memory.
    """
    if not updated_data or not existing_data:
        return

    for identifier, updated in updated_data.items():
        if identifier not in existing_data or not updated:
            continue

        existing = existing_data[identifier]
        if not existing:
            continue

        updated_usage = updated.get("usage")
        existing_usage = existing.get("usage")
        reset_datetime = updated.get("reset")
        timestamp = updated.get("timestamp")

        if (
            updated_usage is None
            or existing_usage is None
            or reset_datetime is None
            or timestamp is None
        ):
            continue

        if is_in_reset_debounce_window(
            timestamp,
            reset_datetime,
            scale_name,
        ):
            bounded_usage = min(updated_usage, existing_usage)
            if bounded_usage != updated_usage:
                _LOGGER.info(
                    "Debouncing %s API reset lag for %s: keeping %.6f instead of %.6f",
                    scale_name,
                    identifier,
                    bounded_usage,
                    updated_usage,
                )
                updated["usage"] = bounded_usage


def never_has_minute_usage(channel: VueDeviceChannel) -> bool:
    """Return whether Emporia by design sends no usage for this channel.

    The split-phase mains legs carry only voltage, and the member ports of a merged
    circuit (parent_channel_id Merged_NNN in Emporia's device list) are reported
    through the merged circuit. So a reading is never expected from them.
    """
    if channel.channel_num in ("Mains_A", "Mains_B", "Mains_C"):
        return True
    parent = getattr(channel, "parent_channel_id", None)
    return isinstance(parent, str) and parent.startswith("Merged_")


def should_integrate_sample(data: dict[str, Any]) -> bool:
    """Return whether a minute sample is a measurement that may be added to totals."""
    return not data.get("estimated", False)


def is_in_reset_debounce_window(
    local_time: datetime,
    reset_datetime: datetime,
    scale_name: str,
    debounce_minutes: int = 30,
) -> bool:
    """Return true when local_time is in the reset debounce window for the scale."""
    if scale_name == "month" and local_time.date() != reset_datetime.date():
        # Monthly debounce only applies on billing-cycle reset date rollover.
        return False

    elapsed = local_time - reset_datetime
    return timedelta(0) <= elapsed < timedelta(minutes=debounce_minutes)
