"""Fetch device usage without PyEmVue's blocking 2+4+8+16 s null-usage backoff.

``PyEmVue.get_device_list_usage`` (pyemvue/pyemvue.py, ``data_missing`` check) re-requests
the same URL up to 5 times, sleeping 2, 4, 8 and 16 s on a worker thread, whenever *any*
channel reports ``usage: null``. A channel that is null by design (for example an unused
input on a device that otherwise reports) therefore costs ~30 s on every poll.

Here PyEmVue is called once (``max_retry_attempts=1``) and the retry is done on the event
loop with ``asyncio.sleep``, capped, only for channels that are not known to be null by
design, and counted so the "Emporia API Retries" sensor can show it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime
from functools import partial
import logging

from pyemvue import PyEmVue
from pyemvue.device import VueUsageDevice

MAX_NULL_RETRIES = 2
INITIAL_NULL_RETRY_DELAY = 2.0
MAX_NULL_RETRY_DELAY = 4.0

type ChannelKey = tuple[int, str]


async def _sleep(delay: float) -> None:
    """Wait without blocking the event loop (a seam for tests)."""
    await asyncio.sleep(delay)


def null_channels(usage: dict[int, VueUsageDevice]) -> dict[ChannelKey, bool]:
    """Return channels whose usage is None, mapped to "device reports other values"."""
    result: dict[ChannelKey, bool] = {}
    for gid, device in usage.items():
        some_value = any(c.usage is not None for c in device.channels.values())
        for num, channel in device.channels.items():
            if channel.usage is None:
                result[(gid, num)] = some_value
    return result


def merge_usage(
    first: dict[int, VueUsageDevice], retry: dict[int, VueUsageDevice]
) -> dict[int, VueUsageDevice]:
    """Fill null channels (and missing devices) of ``first`` from ``retry``."""
    for gid, device in retry.items():
        existing = first.get(gid)
        if existing is None:
            first[gid] = device
            continue
        for num, channel in device.channels.items():
            current = existing.channels.get(num)
            if current is None or (current.usage is None and channel.usage is not None):
                existing.channels[num] = channel
    return first


class UsageFetcher:
    """Fetch usage for a scale, retrying only for unexpected null channels."""

    def __init__(
        self,
        vue: PyEmVue,
        logger: logging.Logger,
        *,
        max_retries: int = MAX_NULL_RETRIES,
        initial_delay: float = INITIAL_NULL_RETRY_DELAY,
        max_delay: float = MAX_NULL_RETRY_DELAY,
    ) -> None:
        """Initialize the fetcher."""
        self._vue = vue
        self._logger = logger
        self._max_retries = max_retries
        self._initial_delay = initial_delay
        self._max_delay = max_delay
        self.expected_null: dict[str, set[ChannelKey]] = {}
        self.on_retry: dict[str, Callable[[], None]] = {}

    async def _request(
        self,
        loop: asyncio.AbstractEventLoop,
        gids: list[str],
        instant: datetime,
        scale: str,
    ) -> dict[int, VueUsageDevice]:
        return await loop.run_in_executor(
            None,
            partial(
                self._vue.get_device_list_usage,
                gids,
                instant,
                scale,
                max_retry_attempts=1,
            ),
        )

    async def fetch(
        self,
        loop: asyncio.AbstractEventLoop,
        gids: list[str],
        instant: datetime,
        scale: str,
    ) -> dict[int, VueUsageDevice]:
        """Return usage for ``scale``; null channels trigger at most a short retry."""
        usage = await self._request(loop, gids, instant, scale)
        expected = self.expected_null.setdefault(scale, set())
        for attempt in range(self._max_retries):
            unexpected = set(null_channels(usage)) - expected if usage else set()
            if not unexpected:
                break
            delay = min(self._initial_delay * 2**attempt, self._max_delay)
            self._logger.debug(
                "%d channel(s) reported no usage for scale %s (e.g. %s); retrying in "
                "%.0f s (%d/%d)",
                len(unexpected),
                scale,
                sorted(unexpected)[0],
                delay,
                attempt + 1,
                self._max_retries,
            )
            if (callback := self.on_retry.get(scale)) is not None:
                callback()
            await _sleep(delay)
            usage = merge_usage(usage, await self._request(loop, gids, instant, scale))
        self._learn(scale, usage)
        return usage

    def _learn(self, scale: str, usage: dict[int, VueUsageDevice]) -> None:
        """Remember channels that stay null while their device reports other values.

        Those are null by design. If every channel of a device is null that is an
        outage, not a property of the channel, so nothing is learned from it.
        """
        remaining = null_channels(usage)
        self.expected_null[scale] = {key for key, partial_ in remaining.items() if partial_}
        if self.expected_null[scale]:
            self._logger.debug(
                "Scale %s: %d channel(s) are null by design and will not be retried",
                scale,
                len(self.expected_null[scale]),
            )
