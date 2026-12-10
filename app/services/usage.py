"""Fan a usage record out to every sink without ever failing the request."""

import logging
from collections.abc import Sequence

from app.domain.ports import UsageSink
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
