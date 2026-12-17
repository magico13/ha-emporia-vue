"""Helpers for tolerating brief Emporia cloud interruptions."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from time import monotonic
from typing import Any, Generic, TypeVar, cast

_DataT = TypeVar("_DataT")
_MISSING = object()


def is_newer_sample(
    integrated_samples: dict[str, datetime],
    identifier: str,
    timestamp: datetime,
) -> bool:
    """Return whether a minute sample is newer than the last integrated one."""
    previous_timestamp = integrated_samples.get(identifier)
    return previous_timestamp is None or timestamp > previous_timestamp


class _Reading:
    """The last reading of one item and the polls missed since."""

    def __init__(self) -> None:
        """Start with nothing reported and nothing missed."""
        self.value: Any = None
        self.reading_time: datetime | None = None
        self.answer_time: datetime | None = None
        self.poll: object = None
        self.good = False
        self.reported = False
        self.missed = 0
        self.awaiting_first = False


class ReadingTracker:
    """Count consecutive polls without a good reading, separately for each item.

    An item is anything that gets its own reading from a poll: a circuit's power, a
    mains leg's voltage, a charger's details. It keeps its last reading for as many
    polls as TolerantUpdateMethod tolerates failures, whatever the reason: the request
    failed, or the answer left the item out, held no value or repeated an old answer.
    """

    def __init__(self, tolerated: Callable[[], int]) -> None:
        """Initialize with a callable returning the number of polls to tolerate."""
        self._tolerated = tolerated
        self._items: dict[str, _Reading] = {}

    def record(
        self,
        key: str,
        value: Any,
        poll: object,
        answer_time: datetime | None = None,
    ) -> bool:
        """Record a poll's result for an item; return whether it is a good reading.

        ``value`` is None when there is no reading. ``poll`` identifies the poll, so
        an answer that is parsed twice is counted once.
        """
        item = self._items.setdefault(key, _Reading())
        if item.poll is not None and item.poll == poll:
            return item.good
        item.poll = poll
        item.good = value is not None and not self._is_repeat(item, value, answer_time)
        if answer_time is not None:
            item.answer_time = answer_time
        if item.good:
            item.value = value
            item.reading_time = answer_time
            item.reported = True
            item.missed = 0
            item.awaiting_first = False
        else:
            item.missed += 1
        return item.good

    @staticmethod
    def _is_repeat(item: _Reading, value: Any, answer_time: datetime | None) -> bool:
        """Return whether this is an old answer sent again."""
        if answer_time is None or item.reading_time is None:
            return False
        if answer_time == item.reading_time:
            return bool(value == item.value)
        # Older than the last reading. Times that went back but advance again are new
        # readings (a corrected clock), not repeats.
        return answer_time < item.reading_time and (
            item.answer_time is None or answer_time <= item.answer_time
        )

    def await_first(self, key: str) -> None:
        """Expect a reading from an item that has none to keep (after a restart)."""
        self._items.setdefault(key, _Reading()).awaiting_first = True

    def is_tracked(self, key: str) -> bool:
        """Return whether the item has reported, or is expected to."""
        item = self._items.get(key)
        return item is not None and (item.reported or item.awaiting_first)

    def is_expired(self, key: str) -> bool:
        """Return whether the item has no reading left to show."""
        item = self._items.get(key)
        if item is None:
            return False
        return item.awaiting_first or item.missed > self._tolerated()

    def missed(self, key: str) -> int:
        """Return the consecutive polls without a good reading."""
        item = self._items.get(key)
        return item.missed if item is not None else 0

    def held_value(self, key: str) -> Any:
        """Return the last reading while it may still be shown, else None."""
        item = self._items.get(key)
        if item is None or not item.reported or self.is_expired(key):
            return None
        return item.value

    def miss_all(self, poll: object, prefix: str = "") -> None:
        """Record a failed request: no reading for any tracked item."""
        for key in [k for k in self._items if k.startswith(prefix)]:
            if self.is_tracked(key):
                self.record(key, None, poll)

    def keys(self, prefix: str = "") -> list[str]:
        """Return the known items, optionally only those starting with prefix."""
        return [key for key in self._items if key.startswith(prefix)]

    def clear(self) -> None:
        """Forget every item."""
        self._items.clear()


class TolerantUpdateMethod(Generic[_DataT]):
    """Reuse the last successful result during a bounded run of failures."""

    def __init__(
        self,
        update_method: Callable[[], Awaitable[_DataT]],
        *,
        name: str,
        logger: logging.Logger,
        recoverable_exceptions: tuple[type[BaseException], ...],
        tolerated_failures: int,
        retained_data: Callable[[], _DataT | None] | None = None,
    ) -> None:
        """Initialize a timeout-tolerant update method.

        ``retained_data`` optionally returns the data to keep during a tolerated
        failure (for example a coordinator's current data, when something other
        than this method also updates it). Without it, or when it returns None,
        the last successful result is kept.
        """
        if tolerated_failures < 0:
            raise ValueError("tolerated_failures must not be negative")

        self._update_method = update_method
        self._name = name
        self._logger = logger
        self._recoverable_exceptions = recoverable_exceptions
        self._tolerated_failures = tolerated_failures
        self._consecutive_failures = 0
        self._total_failures = 0
        self._last_failure: datetime | None = None
        self._last_attempt: datetime | None = None
        self._last_duration_ms: float | None = None
        self._last_data: _DataT | object = _MISSING
        self._retained_data = retained_data
        self._listeners: set[Callable[[], None]] = set()

    @property
    def consecutive_failures(self) -> int:
        """Return the current number of consecutive recoverable failures."""
        return self._consecutive_failures

    @property
    def total_failures(self) -> int:
        """Return the total recoverable failures since initialization."""
        return self._total_failures

    @property
    def last_failure(self) -> datetime | None:
        """Return the timestamp of the most recent recoverable failure."""
        return self._last_failure

    @property
    def last_attempt(self) -> datetime | None:
        """Return the timestamp of the most recent update attempt."""
        return self._last_attempt

    @property
    def last_duration_ms(self) -> float | None:
        """Return the duration of the most recent update attempt."""
        return self._last_duration_ms

    def add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Register a listener for retry telemetry changes."""
        self._listeners.add(listener)

        def remove_listener() -> None:
            self._listeners.discard(listener)

        return remove_listener

    def _notify_listeners(self) -> None:
        """Notify retry telemetry listeners without disrupting updates."""
        for listener in tuple(self._listeners):
            try:
                listener()
            except Exception:  # pylint: disable=broad-exception-caught
                self._logger.exception("Error notifying %s retry listener", self._name)

    async def __call__(self) -> _DataT:
        """Fetch fresh data or briefly retain the last successful result."""
        started = monotonic()
        try:
            data = await self._update_method()
        except self._recoverable_exceptions as err:
            self._consecutive_failures += 1
            self._total_failures += 1
            self._last_failure = datetime.now(UTC)
            retained: _DataT | object = self._last_data
            if self._retained_data is not None:
                current = self._retained_data()
                if current is not None:
                    retained = current
            if (
                retained is _MISSING
                or self._consecutive_failures > self._tolerated_failures
            ):
                raise

            self._logger.warning(
                "%s update failed (%d/%d tolerated); retaining the last "
                "successful data: %s",
                self._name,
                self._consecutive_failures,
                self._tolerated_failures,
                err,
            )
            return cast(_DataT, retained)
        else:
            if self._consecutive_failures:
                self._logger.info(
                    "%s update recovered after %d failed attempt(s)",
                    self._name,
                    self._consecutive_failures,
                )
            self._consecutive_failures = 0
            self._last_data = data
            return data
        finally:
            self._last_duration_ms = (monotonic() - started) * 1000
            self._last_attempt = datetime.now(UTC)
            self._notify_listeners()
