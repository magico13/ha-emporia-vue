"""Null-usage retry: capped, non-blocking, only for unexpected channels, and counted."""

import asyncio
from datetime import UTC, datetime
import logging
from unittest.mock import AsyncMock, MagicMock, patch

from pyemvue.device import VueDeviceChannelUsage, VueUsageDevice
import pytest

from custom_components.emporia_vue import usage as usage_mod
from custom_components.emporia_vue.resilience import TolerantUpdateMethod
from custom_components.emporia_vue.sensor import EmporiaApiRetrySensor
from custom_components.emporia_vue.usage import UsageFetcher, merge_usage, null_channels

NOW = datetime(2026, 12, 2, tzinfo=UTC)


def device(gid: int, **channels: float | None) -> VueUsageDevice:
    """A usage device with the given channel usages (None = null)."""
    dev = VueUsageDevice(gid=gid, timestamp=NOW)
    for num, value in channels.items():
        dev.channels[num] = VueDeviceChannelUsage(gid=gid, usage=value, channelNum=num)
    return dev


def make_fetcher(*responses: dict[int, VueUsageDevice]):
    """A fetcher whose PyEmVue returns the given responses in order (last repeats)."""
    vue = MagicMock()
    queue = list(responses)
    vue.get_device_list_usage.side_effect = lambda *a, **k: (
        queue.pop(0) if len(queue) > 1 else queue[0]
    )
    return UsageFetcher(vue, logging.getLogger("test")), vue


async def fetch(fetcher, scale="1MIN"):
    return await fetcher.fetch(asyncio.get_running_loop(), ["1"], NOW, scale)


@pytest.fixture
def sleeps():
    """Capture asyncio.sleep calls made by the fetcher instead of waiting."""
    with patch.object(usage_mod, "_sleep", AsyncMock()) as sleep:
        yield sleep


async def test_complete_data_is_one_request_and_no_wait(sleeps):
    fetcher, vue = make_fetcher({1: device(1, a=1.0, b=2.0)})
    result = await fetch(fetcher)
    assert result[1].channels["a"].usage == 1.0
    assert vue.get_device_list_usage.call_count == 1
    sleeps.assert_not_called()


async def test_pyemvue_own_backoff_is_disabled(sleeps):
    fetcher, vue = make_fetcher({1: device(1, a=1.0)})
    await fetch(fetcher)
    assert vue.get_device_list_usage.call_args.kwargs["max_retry_attempts"] == 1


async def test_transient_null_is_retried_merged_and_counted(sleeps):
    fetcher, vue = make_fetcher(
        {1: device(1, a=1.0, b=None)}, {1: device(1, a=1.1, b=2.0)}
    )
    retries = MagicMock()
    fetcher.on_retry["1MIN"] = retries
    result = await fetch(fetcher)
    assert result[1].channels["a"].usage == 1.0  # first value kept
    assert result[1].channels["b"].usage == 2.0  # null filled from the retry
    assert vue.get_device_list_usage.call_count == 2
    retries.assert_called_once()
    sleeps.assert_awaited_once_with(2.0)


async def test_null_by_design_channel_is_capped_then_never_retried(sleeps):
    """Old behaviour: 2+4+8+16 s = 30 s of sleeping on every poll."""
    fetcher, vue = make_fetcher({1: device(1, a=1.0, unused=None)})
    retries = MagicMock()
    fetcher.on_retry["1MIN"] = retries

    await fetch(fetcher)  # first poll learns the channel is null by design
    assert vue.get_device_list_usage.call_count == 3  # 1 + capped 2 retries
    assert [c.args[0] for c in sleeps.await_args_list] == [2.0, 4.0]
    assert retries.call_count == 2

    vue.get_device_list_usage.reset_mock()
    sleeps.reset_mock()
    for _ in range(3):  # every later poll: one request, no waiting, no retries
        await fetch(fetcher)
    assert vue.get_device_list_usage.call_count == 3
    sleeps.assert_not_called()
    assert retries.call_count == 2


async def test_all_channels_null_is_an_outage_and_not_learned(sleeps):
    fetcher, vue = make_fetcher({1: device(1, a=None, b=None)})
    await fetch(fetcher)
    assert fetcher.expected_null["1MIN"] == set()
    vue.get_device_list_usage.reset_mock()
    await fetch(fetcher)
    assert vue.get_device_list_usage.call_count == 3  # still retried


async def test_channel_that_recovers_is_retried_again_if_it_goes_null(sleeps):
    fetcher, vue = make_fetcher(
        {1: device(1, a=1.0, b=None)},  # learned as null by design (after retries)
        {1: device(1, a=1.0, b=None)},
        {1: device(1, a=1.0, b=None)},
        {1: device(1, a=1.0, b=5.0)},  # recovers
        {1: device(1, a=1.0, b=None)},  # null again: unexpected again
        {1: device(1, a=1.0, b=5.0)},
    )
    await fetch(fetcher)
    await fetch(fetcher)
    assert fetcher.expected_null["1MIN"] == set()
    sleeps.reset_mock()
    await fetch(fetcher)
    sleeps.assert_awaited_once_with(2.0)


async def test_scales_are_tracked_separately(sleeps):
    fetcher, _ = make_fetcher({1: device(1, a=1.0, unused=None)})
    await fetch(fetcher, "1MIN")
    assert fetcher.expected_null["1MIN"] == {(1, "unused")}
    assert "1D" not in fetcher.expected_null


def test_helpers():
    first = {1: device(1, a=None)}
    merged = merge_usage(first, {1: device(1, a=3.0), 2: device(2, z=1.0)})
    assert merged[1].channels["a"].usage == 3.0 and 2 in merged
    assert null_channels({1: device(1, a=None, b=1.0), 2: device(2, c=None)}) == {
        (1, "a"): True,
        (2, "c"): False,
    }


async def test_retries_show_up_in_the_retries_sensor(sleeps):
    method = TolerantUpdateMethod(
        AsyncMock(),
        name="Minute telemetry",
        logger=logging.getLogger("test"),
        recoverable_exceptions=(),
        tolerated_failures=2,
    )
    sensor = EmporiaApiRetrySensor({"minute": method}, "entry")
    listener = MagicMock()
    method.add_listener(listener)
    assert sensor.native_value == 0
    method.record_retry()
    method.record_retry()
    assert method.total_failures == 0 and method.data_retries == 2
    assert sensor.native_value == 2
    assert sensor.extra_state_attributes["retry_totals"] == {"minute": 2}
    assert sensor.extra_state_attributes["null_usage_retries"] == {"minute": 2}
    assert listener.call_count == 2
