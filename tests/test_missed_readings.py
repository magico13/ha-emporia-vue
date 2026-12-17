"""Every way Emporia can fail to give a reading, and what the sensors do.

One rule: the last value is kept through TOLERATED_UPDATE_FAILURES consecutive polls
without a good reading, whatever the cause or mix of causes, and the sensor is
unavailable from the next poll until a good reading arrives. The tests run with
several limits, so a path that ignores the shared limit fails.
"""

import copy
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pyemvue.device import (
    EnergyMonitorExcessGeneration,
    EVSEDevice,
    EvseControlStatus,
    ExcessGenerationMonitor,
    ExcessGenerationMonitors,
    VueDevice,
    VueDeviceChannel,
    VueDeviceChannelUsage,
    VueUsageDevice,
)
from pyemvue.enums import Unit
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

import custom_components.emporia_vue as emporia
from custom_components.emporia_vue.const import (
    DOMAIN,
    ENABLE_1D,
    ENABLE_1M,
    ENABLE_1MON,
)
from custom_components.emporia_vue.resilience import ReadingTracker

NOW = datetime(2026, 12, 2, 17, 0, tzinfo=UTC)  # noon in New York
FAIL = "fail"
EMPTY = "empty"
CHARGER = 9

NORMAL = {
    "power": {1: {"1,2,3": 0.5, "5": 0.02}, 2: {"1,2,3": 0.4, "5": 0.01}},
    "volts": {
        1: {"Mains_A": 120.0, "Mains_B": 121.0},
        2: {"Mains_A": 118.0, "Mains_B": 119.0},
    },
}
VUE1 = {"1 main", "1 oven", "1 A", "1 B"}
VUE2 = {"2 main", "2 oven", "2 A", "2 B"}
VOLTS = {"1 A", "1 B", "2 A", "2 B"}

pytestmark = [
    pytest.mark.usefixtures("enable_custom_integrations"),
    pytest.mark.asyncio,
]


@pytest.fixture(autouse=True)
def _clean():
    def clean() -> None:
        for store in (
            emporia.DEVICE_INFORMATION,
            emporia.LAST_MINUTE_DATA,
            emporia.LAST_DAY_DATA,
            emporia.LAST_MONTH_DATA,
            emporia.READINGS,
            emporia.KNOWN_VOLTAGE_IDS,
        ):
            store.clear()
        emporia.LAST_DAY_UPDATE = None
        emporia.LAST_MONTH_UPDATE = None

    clean()
    yield
    clean()


@pytest.fixture(params=[1, 2, 3], ids=lambda n: f"limit{n}")
def limit(request):
    with patch.object(emporia, "TOLERATED_UPDATE_FAILURES", request.param):
        yield request.param


def answer(**changes) -> dict:
    """A normal answer with changes: FAIL, EMPTY, or {gid: None | {channel: value}}.

    A channel set to "gone" is left out; None is sent as a null value.
    """
    result = copy.deepcopy(NORMAL)
    for section, change in changes.items():
        if section in ("time", "same_time"):
            result[section] = change
        elif change in (FAIL, EMPTY):
            result[section] = change
        else:
            for gid, channels in change.items():
                if channels is None:
                    del result[section][gid]
                    continue
                for num, value in channels.items():
                    if value == "gone":
                        del result[section][gid][num]
                    else:
                        result[section][gid][num] = value
    return result


NULLS = {"1,2,3": None, "5": None}
NULL_VOLTS = {"Mains_A": None, "Mains_B": None}
OVEN_GONE = {2: {"5": "gone"}}


class Cloud:
    """Two Vues and a charger behind a fake Emporia API."""

    def __init__(self, channels: tuple[str, ...] = ("1,2,3", "5", "Mains_A", "Mains_B")):
        self.answer = answer()
        self.minute = 0
        self.start = NOW
        self.day_usage = 1.0
        self.status_fails = False
        self.details: object = None
        self.monitors: object = None
        self.excess: object = None
        self.charger_status = "CHARGING"
        self.devices = []
        for gid in (1, 2):
            device = VueDevice(gid=gid, manId=f"m{gid}", modelNum="VUE003", firmwareVersion="1")
            device.device_name = f"Vue{gid}"
            device.time_zone = "America/New_York"
            device.billing_cycle_start_day = 1
            device.channels = []
            for num in channels:
                channel = VueDeviceChannel(gid=gid, name=f"c{num}", channelNum=num)
                channel.has_data = True
                device.channels.append(channel)
            self.devices.append(device)
        self.vue = MagicMock()
        self.vue.get_devices_v1.side_effect = lambda: self.devices
        self.vue.get_devices.side_effect = lambda: self.devices
        self.vue.get_sites.return_value = []
        self.vue.get_device_list_usage_v1.side_effect = self._usage
        self.vue.get_device_list_usage.side_effect = self._legacy
        self.vue.get_devices_usage.side_effect = self._legacy
        self.vue.get_devices_status.side_effect = self._status
        self.vue.get_evse_control.side_effect = lambda _id: self._value(self.details)
        self.vue.get_excess_generation_monitors.side_effect = lambda: self._value(self.monitors)
        self.vue.get_excess_generation.side_effect = lambda _id: self._value(self.excess)

    def add_charger(self) -> None:
        device = VueDevice(gid=CHARGER, manId="EVSE", modelNum="EVSE-001", firmwareVersion="1")
        device.device_name = "Charger"
        device.time_zone = "America/New_York"
        device.channels = []
        device.evse = EVSEDevice(gid=CHARGER, on=True)
        self.devices.append(device)

    @staticmethod
    def _value(value):
        if value == FAIL:
            raise RuntimeError("Read timed out")
        return None if value == EMPTY else copy.deepcopy(value)

    def _legacy(self, *_args, **_kwargs):
        if self.answer["power"] == FAIL:
            raise RuntimeError("Read timed out")
        return {}

    def _status(self):
        if self.status_fails:
            raise RuntimeError("Read timed out")
        charger = EVSEDevice(gid=CHARGER, on=True)
        charger.status = self.charger_status
        charger.charging_rate = 32
        charger.max_charging_rate = 48
        has_charger = any(d.device_gid == CHARGER for d in self.devices)
        return [], [charger] if has_charger else []

    def _usage(self, device_gids, instant, scale, energy_unit=None):
        if energy_unit != Unit.VOLTS and scale not in ("1MIN", emporia.Scale.MINUTE):
            time = self.start + timedelta(minutes=self.minute)
            section = {
                gid: {num: self.day_usage for num in nums}
                for gid, nums in NORMAL["power"].items()
            }
        else:
            section = self.answer["volts" if energy_unit == Unit.VOLTS else "power"]
            time = self.answer.get("time") or self.start + timedelta(
                minutes=0 if self.answer.get("same_time") else self.minute
            )
        if section == FAIL:
            raise RuntimeError("Read timed out")
        if section == EMPTY:
            return {}
        usages = {}
        for gid, channels in section.items():
            usage = VueUsageDevice(gid=gid, timestamp=time)
            usage.channels = {
                num: VueDeviceChannelUsage(
                    gid=gid, usage=value, channelNum=num, name=num, timestamp=time
                )
                for num, value in channels.items()
            }
            usages[gid] = usage
        return usages


class House:
    """Home Assistant running the integration against a Cloud."""

    def __init__(self, hass: HomeAssistant, cloud: Cloud) -> None:
        self.hass = hass
        self.cloud = cloud
        self.entry = MockConfigEntry(
            domain=DOMAIN,
            data={
                "email": "user@example.com",
                "password": "pw",
                ENABLE_1M: True,
                ENABLE_1D: True,
                ENABLE_1MON: False,
            },
        )
        self.entry.add_to_hass(hass)

    async def start(self) -> None:
        assert await self.hass.config_entries.async_setup(self.entry.entry_id)
        await self.hass.async_block_till_done(wait_background_tasks=True)

    async def restart(self) -> None:
        assert await self.hass.config_entries.async_unload(self.entry.entry_id)
        await self.hass.async_block_till_done()
        emporia.LAST_MINUTE_DATA = {}
        emporia.LAST_DAY_DATA = {}
        emporia.LAST_DAY_UPDATE = None
        self.cloud.minute += 1
        await self.start()

    async def poll(self, new_answer: dict | None = None) -> None:
        if new_answer is not None:
            self.cloud.answer = new_answer
        self.cloud.minute += 1
        coordinators = self.hass.data[DOMAIN][self.entry.entry_id]
        for name in ("coordinator_1min", "coordinator_day_sensor", "coordinator_device_status"):
            if coordinators.get(name) is not None:
                await coordinators[name].async_refresh()
        await self.hass.async_block_till_done()

    def _state(self, unique_id: str):
        entity_id = er.async_get(self.hass).async_get_entity_id("sensor", DOMAIN, unique_id)
        return self.hass.states.get(entity_id) if entity_id else None

    def readings(self) -> dict[str, str]:
        result = {}
        for gid in (1, 2):
            for name, unique_id in (
                ("main", f"sensor.emporia_vue.instant.{gid}-1,2,3"),
                ("oven", f"sensor.emporia_vue.instant.{gid}-5"),
                ("A", f"sensor.emporia_vue.voltage.{gid}-Mains_A"),
                ("B", f"sensor.emporia_vue.voltage.{gid}-Mains_B"),
            ):
                state = self._state(unique_id)
                result[f"{gid} {name}"] = state.state if state else None
        return result

    def unavailable(self) -> set[str]:
        readings = self.readings()
        assert "unknown" not in readings.values()  # there is one failure state
        return {name for name, state in readings.items() if state == "unavailable"}

    def energy(self, gid: int = 2, channel: str = "5") -> str:
        return self._state(f"sensor.emporia_vue.1D.{gid}-{channel}").state

    def charger(self) -> dict[str, str]:
        return {
            key: self._state(f"sensor.emporia_vue.{key}.{CHARGER}").state
            for key in (
                "session_energy",
                "session_cost",
                "plug_in_time",
                "charging_current",
                "charging_power",
            )
        }


@pytest.fixture
async def house(hass: HomeAssistant, limit):
    cloud = Cloud()
    with (
        patch.object(emporia, "async_login_vue", _login),
        patch.object(emporia, "EmporiaStreamClient", None),
        patch.object(emporia, "PyEmVue", return_value=cloud.vue),
    ):
        running = House(hass, cloud)
        yield running


async def _login(loop, vue, entry_data):
    return True


# failure -> (the answer Emporia keeps sending, what must become unavailable)
FAILURES = {
    "power_call_fails": (answer(power=FAIL), VUE1 | VUE2),
    "power_answer_empty": (answer(power=EMPTY), VUE1 | VUE2),
    "voltage_call_fails": (answer(volts=FAIL), VOLTS),
    "voltage_answer_empty": (answer(volts=EMPTY), VOLTS),
    "both_calls_fail": (answer(power=FAIL, volts=FAIL), VUE1 | VUE2),
    "vue_left_out": (answer(power={2: None}, volts={2: None}), VUE2),
    "vue_left_out_of_power_only": (answer(power={2: None}), {"2 main", "2 oven"}),
    "vue_left_out_of_voltage_only": (answer(volts={2: None}), {"2 A", "2 B"}),
    "circuit_left_out": (answer(power=OVEN_GONE), {"2 oven"}),
    "main_leg_left_out": (answer(volts={2: {"Mains_A": "gone"}}), {"2 A"}),
    "both_main_legs_left_out": (
        answer(volts={2: {"Mains_A": "gone", "Mains_B": "gone"}}),
        {"2 A", "2 B"},
    ),
    "null_circuit": (answer(power={2: {"5": None}}), {"2 oven"}),
    "null_leg": (answer(volts={2: {"Mains_A": None}}), {"2 A"}),
    "null_vue": (answer(power={2: NULLS}, volts={2: NULL_VOLTS}), VUE2),
    "old_answer_repeated": (answer(same_time=True), VUE1 | VUE2),
    "older_answer_sent": (answer(time=NOW - timedelta(minutes=5)), VUE1 | VUE2),
    "old_answer_without_a_circuit": (
        answer(power=OVEN_GONE, same_time=True),
        VUE1 | VUE2,
    ),
}


@pytest.mark.parametrize("failure", FAILURES)
async def test_last_values_are_kept_to_the_limit_then_unavailable(house, limit, failure):
    """Each failure: kept for `limit` polls, unavailable on the next, then recovered."""
    bad_answer, lost = FAILURES[failure]
    await house.start()
    normal = house.readings()
    assert house.unavailable() == set()

    for _ in range(limit):
        await house.poll(bad_answer)
        assert house.readings() == normal
    for _ in range(2):
        await house.poll(bad_answer)
        assert house.unavailable() == lost
        assert float(house.energy()) > 0  # energy totals are never blanked

    await house.poll(answer())
    assert house.readings() == normal

    # A good reading starts the count again.
    for _ in range(limit):
        await house.poll(bad_answer)
        assert house.unavailable() == set()


@pytest.mark.parametrize(
    "mix",
    [
        (answer(power=FAIL), answer(power=OVEN_GONE)),
        (answer(power=OVEN_GONE), answer(power=FAIL)),
        (answer(power={2: {"5": None}}), answer(power={2: None})),
        (answer(power=EMPTY), answer(power=OVEN_GONE, same_time=True)),
    ],
    ids=["fail_then_missing", "missing_then_fail", "null_then_vue_gone", "empty_then_old"],
)
async def test_mixed_failures_count_together(house, limit, mix):
    """A circuit runs out after the limit whatever the order of the causes."""
    await house.start()
    normal = house.readings()
    for n in range(limit):
        await house.poll(mix[n % 2])
        assert house.readings() == normal
    await house.poll(mix[limit % 2])
    assert "2 oven" in house.unavailable()


@pytest.mark.parametrize("first", [answer(power=FAIL), answer(volts=FAIL)], ids=["power", "volts"])
async def test_a_leg_lost_right_after_a_failed_call(house, limit, first):
    await house.start()
    leg_out = answer(volts={2: {"Mains_A": "gone"}})
    await house.poll(first)
    for _ in range(limit - 1):
        await house.poll(leg_out)
        assert house.unavailable() == set()
    await house.poll(leg_out)
    assert house.unavailable() == {"2 A"}


async def test_failed_call_keeps_the_others_while_a_missing_circuit_runs_out(house, limit):
    """A tolerated failure keeps the other circuits; the one already missing runs out."""
    await house.start()
    for _ in range(limit):
        await house.poll(answer(power=OVEN_GONE))
    await house.poll(answer(power=FAIL))
    assert house.unavailable() == {"2 oven"}


async def test_one_item_does_not_count_against_another(house, limit):
    """Voltage failures never use up the power count, or one circuit another's."""
    await house.start()
    for _ in range(limit + 3):
        await house.poll(answer(volts=FAIL))
    assert house.unavailable() == VOLTS
    for _ in range(limit):
        await house.poll(answer(power=OVEN_GONE))
        assert house.unavailable() == set()


async def test_energy_stops_while_a_circuit_is_missing(house, limit):
    """Kept values are not added to the totals; other circuits carry on."""
    await house.start()
    before, main_before = float(house.energy()), float(house.energy(2, "1,2,3"))
    for _ in range(limit + 2):
        await house.poll(answer(power=OVEN_GONE))
    assert float(house.energy()) == before
    assert float(house.energy(2, "1,2,3")) > main_before
    await house.poll(answer())
    assert float(house.energy()) == pytest.approx(before + 0.01)


async def test_a_repeated_answer_is_not_added_to_energy_twice(house):
    await house.start()
    await house.poll(answer())
    before = house.energy()
    await house.poll(answer(time=NOW + timedelta(minutes=1)))
    assert house.energy() == before


@pytest.mark.parametrize(
    ("bad_answer", "lost"),
    [
        (answer(power=OVEN_GONE), {"2 oven"}),
        (answer(volts={2: {"Mains_A": "gone"}}), {"2 A"}),
        (answer(power={2: None}, volts={2: None}), VUE2),
        (answer(volts=FAIL), VOLTS),
    ],
    ids=["circuit", "main_leg", "vue", "voltage_call"],
)
@pytest.mark.parametrize("flagged", [True, False], ids=["has_data", "no_data"])
async def test_restart_while_readings_are_missing(house, bad_answer, lost, flagged):
    """No value to keep after a restart: unavailable at once, but not abandoned."""
    await house.start()
    house.cloud.answer = bad_answer
    if not flagged:  # Emporia has turned the channels' has_data flags off
        names = {"main": "1,2,3", "oven": "5", "A": "Mains_A", "B": "Mains_B"}
        gone = {(int(item[0]), names[item[2:]]) for item in lost}
        for device in house.cloud.devices:
            for channel in device.channels:
                if (device.device_gid, channel.channel_num) in gone:
                    channel.has_data = False
    await house.restart()
    assert house.unavailable() == lost
    registry = er.async_get(house.hass)
    for entity in er.async_entries_for_config_entry(registry, house.entry.entry_id):
        state = house.hass.states.get(entity.entity_id)
        assert state is not None, entity.entity_id
        assert not state.attributes.get("restored"), entity.entity_id  # still provided
    await house.poll()
    assert house.unavailable() == lost
    await house.poll(answer())
    assert house.unavailable() == set()


async def test_a_leg_with_no_voltage_yet_gets_a_sensor_when_it_reports(house):
    """A leg that never reported has no sensor; its first voltage adds one."""
    for channel in house.cloud.devices[1].channels:
        if channel.channel_num == "Mains_A":
            channel.has_data = False
    house.cloud.answer = answer(volts={2: {"Mains_A": "gone"}})
    await house.start()
    assert house.readings()["2 A"] is None
    await house.poll(answer())
    assert house.readings()["2 A"] == "118.0"


@pytest.mark.parametrize(
    "bad_answer",
    [
        answer(power=OVEN_GONE),
        answer(power={2: {"5": None}}),
        answer(power={2: None}, volts={2: None}),
        answer(volts=FAIL),
    ],
    ids=["circuit", "null", "vue", "voltage_call"],
)
async def test_midnight_resets_on_time_during_a_failure(house, limit, bad_answer):
    """Totals reset when Emporia's data passes midnight, even for a missing circuit."""
    house.cloud.start = datetime(2026, 12, 3, 4, 58, tzinfo=UTC)  # 11:58 PM New York
    await house.start()
    for _ in range(limit + 2):
        await house.poll(bad_answer)
    assert float(house.energy()) < 0.1  # was 1.0 before midnight
    assert float(house.energy(1, "5")) < 0.1


async def test_midnight_during_failed_calls_resets_with_the_first_answer(house, limit):
    house.cloud.start = datetime(2026, 12, 3, 4, 58, tzinfo=UTC)
    await house.start()
    await house.poll()  # adds the minute read at startup
    before = float(house.energy())
    assert before >= 1.0
    for _ in range(3):
        await house.poll(answer(power=FAIL))
    assert float(house.energy()) == before  # no data past midnight yet
    await house.poll(answer())
    assert float(house.energy()) == pytest.approx(0.01)


async def test_losing_and_regaining_everything_logs_one_line_each(house, limit, caplog):
    """Not one line for every circuit."""
    caplog.set_level("INFO")
    await house.start()
    for _ in range(limit + 1):
        await house.poll(answer(power={1: NULLS, 2: NULLS}, volts=EMPTY))
    await house.poll(answer())
    lines = [record.getMessage() for record in caplog.records]
    lost = [line for line in lines if line.startswith("No reading from Emporia")]
    back = [line for line in lines if line.startswith("Reporting again")]
    assert len(lost) == len(back) == 1


@pytest.mark.parametrize(
    ("scale", "store"),
    [("1MIN", "LAST_MINUTE_DATA"), ("1D", "LAST_DAY_DATA"), ("1MON", "LAST_MONTH_DATA")],
)
async def test_a_null_reading_keeps_the_last_value_at_every_scale(scale, store):
    """The month total used to drop to 0."""
    with patch.object(emporia, store, {f"1-5-{scale}": {"usage": 12.5}}):
        assert emporia.handle_none_usage(scale, f"1-5-{scale}") == 12.5
    assert emporia.handle_none_usage(scale, f"1-5-{scale}") is None


@pytest.mark.parametrize("scale", ["1D", "1MON"])
async def test_a_missing_total_is_not_carried_into_the_next_period(scale):
    store = {"1D": "LAST_DAY_DATA", "1MON": "LAST_MONTH_DATA"}[scale]
    before, after = NOW, NOW + timedelta(days=31)
    with patch.object(emporia, store, {f"1-5-{scale}": {"usage": 12.5, "reset": before}}):
        assert emporia.handle_none_usage(scale, f"1-5-{scale}", before) == 12.5
        assert emporia.handle_none_usage(scale, f"1-5-{scale}", after) == 0


async def test_a_kept_solar_reading_keeps_its_sign(house, limit):
    """The sign is fixed once; it used to flip each time a solar value was reused."""
    for device in house.cloud.devices:
        for channel in device.channels:
            if channel.channel_num == "5":
                channel.channel_type_gid = 13
    house.cloud.answer = answer(power={2: {"5": -0.01}})
    with patch.object(emporia, "INVERT_SOLAR", True):
        await house.start()
        assert float(house.readings()["2 oven"]) == 600.0
        for _ in range(limit):
            await house.poll(answer(power=OVEN_GONE))
            assert float(house.readings()["2 oven"]) == 600.0


# ---- charger details -------------------------------------------------------------

SESSION = EvseControlStatus(
    device_id="EVSE",
    charger_status="CHARGING",
    session_active=True,
    energy_delivered=18.5,
    cost=2.5,
    plug_in=NOW,
    charging_rate_amps=30,
    charging_rate_kw=7.2,
)
NO_SESSION = EvseControlStatus(
    device_id="EVSE", charger_status="DISCONNECTED_ON", session_active=False
)
SESSION_KEYS = ("session_energy", "session_cost", "plug_in_time")


@pytest.fixture
async def charging(house):
    house.cloud.add_charger()
    house.cloud.details = SESSION
    await house.start()
    assert float(house.charger()["session_energy"]) == 18.5
    assert float(house.charger()["session_cost"]) == 2.5
    return house


@pytest.mark.parametrize("failure", [FAIL, EMPTY])
async def test_charger_details_kept_to_the_limit_then_unavailable(charging, limit, failure):
    normal = charging.charger()
    charging.cloud.details = failure
    for _ in range(limit):
        await charging.poll()
        assert charging.charger() == normal
    await charging.poll()
    assert set(charging.charger().values()) == {"unavailable"}
    assert charging.unavailable() == set()  # nothing else is affected
    charging.cloud.details = SESSION
    await charging.poll()
    assert charging.charger() == normal


async def test_unplugging_is_not_a_failure(charging):
    """A good answer without a session shows unknown at once, not unavailable."""
    charging.cloud.details = NO_SESSION
    charging.cloud.charger_status = "DISCONNECTED_ON"
    await charging.poll()
    assert {charging.charger()[key] for key in SESSION_KEYS} == {"unknown"}


async def test_unplugged_during_a_failure_shows_with_the_next_answer(charging, limit):
    charging.cloud.details = FAIL
    for _ in range(limit + 1):
        await charging.poll()
    charging.cloud.details = NO_SESSION
    await charging.poll()
    assert {charging.charger()[key] for key in SESSION_KEYS} == {"unknown"}


async def test_charger_details_count_failed_status_calls_too(charging, limit):
    normal = charging.charger()
    charging.cloud.details = FAIL
    for _ in range(limit):
        await charging.poll()
        assert charging.charger() == normal
    charging.cloud.status_fails = True
    await charging.poll()
    assert set(charging.charger().values()) == {"unavailable"}


async def test_charger_details_failing_from_the_start_are_unavailable(house):
    house.cloud.add_charger()
    house.cloud.details = FAIL
    await house.start()
    assert set(house.charger().values()) == {"unavailable"}
    house.cloud.details = NO_SESSION
    await house.poll()
    assert {house.charger()[key] for key in SESSION_KEYS} == {"unknown"}


# ---- excess solar ----------------------------------------------------------------


@pytest.mark.parametrize("failing", ["monitors", "excess", "both", "status_last"])
async def test_excess_solar_kept_to_the_limit(house, limit, failing):
    house.cloud.add_charger()
    house.cloud.details = NO_SESSION
    house.cloud.monitors = ExcessGenerationMonitors(
        monitors=[ExcessGenerationMonitor(device_id="m1", enabled=True)],
        unavailable_monitors=[],
    )
    house.cloud.excess = EnergyMonitorExcessGeneration(device_id="m1", loads=[])
    await house.start()
    coordinator = house.hass.data[DOMAIN][house.entry.entry_id]["coordinator_device_status"]

    def held() -> list[str]:
        charger = coordinator.data[str(CHARGER)]
        assert charger.excess_solar_by_device_id == coordinator.data["excess_solar_by_device_id"]
        return list(coordinator.data["excess_solar_by_device_id"])

    assert held() == ["m1"]
    good = house.cloud.monitors, house.cloud.excess
    if failing in ("monitors", "both"):
        house.cloud.monitors = FAIL
    if failing in ("excess", "both", "status_last"):
        house.cloud.excess = FAIL
    for _ in range(limit):
        await house.poll()
        assert held() == ["m1"]
    if failing == "status_last":
        house.cloud.status_fails = True
    await house.poll()
    assert held() == []

    house.cloud.status_fails = False
    house.cloud.monitors, house.cloud.excess = good
    await house.poll()
    assert held() == ["m1"]


# ---- the tracker -----------------------------------------------------------------


async def test_tracker_accepts_times_that_advance_again_after_going_back():
    """A corrected clock costs one poll, not every poll until it catches up."""
    tracker = ReadingTracker(lambda: 2)
    assert tracker.record("x", 1.0, "p1", NOW)
    back = NOW - timedelta(hours=1)
    assert not tracker.record("x", 2.0, "p2", back)
    assert not tracker.record("x", 2.0, "p3", back)
    assert tracker.record("x", 3.0, "p4", back + timedelta(minutes=1))


async def test_tracker_counts_a_poll_once_and_cannot_see_old_data_with_a_new_time():
    tracker = ReadingTracker(lambda: 2)
    assert tracker.record("x", 1.0, "p1", NOW)
    for _ in range(5):
        assert not tracker.record("x", None, "p2", NOW)
    assert tracker.missed("x") == 1
    # The same value with a new time is a reading: a steady load looks like this.
    assert tracker.record("x", 1.0, "p3", NOW + timedelta(minutes=1))
    # A corrected value for the same minute is a reading too.
    assert tracker.record("x", 1.5, "p4", NOW + timedelta(minutes=1))
