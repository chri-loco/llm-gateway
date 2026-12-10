"""Usage pipeline: fan records out to every sink, off the request path, never failing a request.

``record_usage`` sends one record to each sink, isolating failures. ``BufferedUsageSink`` is the
sink the API actually writes to in production: ``record`` only appends to an in-memory queue (no
I/O), and a background task flushes the queue every ``interval_s`` in batches, using one round trip
per batch for sinks that support it (``BatchUsageSink``: the Postgres ledger, the spend counters).

Why: writing the ledger row and the spend counter per request cost ~3.4 ms of the gateway's
overhead on the benchmark machine, because that I/O ran on the same event loop as the next
requests. Trade-offs: a crash loses at most ``interval_s`` of records, and budget counters lag
by as much. The queue is bounded (``max_pending``): beyond it, records are dropped and counted
rather than letting memory grow while a database is down.
"""

import asyncio
import contextlib
import logging
from collections import deque
from collections.abc import Awaitable, Callable, Sequence

from app.domain.ports import BatchUsageSink, UsageSink
from app.domain.usage import UsageRecord

logger = logging.getLogger(__name__)


async def record_usage(sinks: Sequence[UsageSink], record: UsageRecord) -> int:
    """Send the record to each sink; a failing sink is logged and skipped.

    Runs after the response is sent, so a database or collector outage costs data, never
    availability.

    Args:
        sinks: Destinations (ledger, metrics...).
        record: The record to store.

    Returns:
        Number of sinks that stored the record.
    """
    stored = 0
    for sink in sinks:
        try:
            await sink.record(record)
        except Exception:
            logger.warning(
                "usage sink %s failed for request %s",
                type(sink).__name__,
                record.request_id,
                exc_info=True,
            )
        else:
            stored += 1
    return stored


class BufferedUsageSink:
    """``UsageSink`` that queues records in memory and flushes them to the real sinks in batches."""

    def __init__(
        self,
        sinks: Sequence[UsageSink],
        interval_s: float = 0.5,
        max_batch: int = 500,
        max_pending: int = 50_000,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        """Wrap the sinks.

        Args:
            sinks: Real destinations, flushed in this order.
            interval_s: Seconds between flushes.
            max_batch: Records per batch.
            max_pending: Queue bound; further records are dropped and counted.
            sleep: Async sleep (injected in tests).
        """
        self._sinks = list(sinks)
        self._interval_s = interval_s
        self._max_batch = max_batch
        self._max_pending = max_pending
        self._sleep = sleep
        self._pending: deque[UsageRecord] = deque()
        self._task: asyncio.Task[None] | None = None
        self.dropped = 0

    @property
    def sinks(self) -> list[UsageSink]:
        """The wrapped sinks.

        Returns:
            The sinks, in flush order.
        """
        return self._sinks

    @property
    def pending(self) -> int:
        """Records waiting for the next flush.

        Returns:
            The queue length.
        """
        return len(self._pending)

    async def record(self, record: UsageRecord) -> None:
        """Queue a record; no I/O.

        Args:
            record: The record.
        """
        if len(self._pending) >= self._max_pending:
            self.dropped += 1
            return
        self._pending.append(record)

    async def flush(self) -> int:
        """Send every queued record to every sink, in batches.

        Returns:
            Number of records flushed.
        """
        flushed = 0
        if self.dropped:
            logger.warning("usage queue full: %d records dropped", self.dropped)
            self.dropped = 0
        while self._pending:
            size = min(self._max_batch, len(self._pending))
            batch = [self._pending.popleft() for _ in range(size)]
            for sink in self._sinks:
                await self._send(sink, batch)
            flushed += len(batch)
        return flushed

    @staticmethod
    async def _send(sink: UsageSink, batch: list[UsageRecord]) -> None:
        """Deliver a batch to one sink, isolating its failures.

        Args:
            sink: Destination.
            batch: Records.
        """
        if isinstance(sink, BatchUsageSink):
            try:
                await sink.record_many(batch)
            except Exception:
                logger.warning(
                    "usage sink %s failed for a batch of %d records",
                    type(sink).__name__,
                    len(batch),
                    exc_info=True,
                )
            return
        for record in batch:
            await record_usage([sink], record)

    async def run(self) -> None:
        """Flush every ``interval_s`` until cancelled."""
        while True:
            await self._sleep(self._interval_s)
            await self.flush()

    def start(self) -> None:
        """Start the background flush loop."""
        self._task = asyncio.create_task(self.run())

    async def aclose(self) -> None:
        """Stop the loop and flush what is left (graceful shutdown)."""
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        await self.flush()
