import asyncio
import logging
from datetime import UTC, datetime

import pytest

from app.domain.usage import UsageRecord
from app.services.usage import BufferedUsageSink, record_usage

RECORD = UsageRecord(
    request_id="r1",
    created_at=datetime(2026, 12, 10, tzinfo=UTC),
    tenant="t",
    feature="f",
    prompt_version=None,
    provider="groq",
    model="m",
    status_code=200,
    prompt_tokens=1,
    completion_tokens=1,
    cost_usd=None,
    latency_ms=1.0,
)


class GoodSink:
    def __init__(self):
        self.records = []

    async def record(self, record):
        self.records.append(record)


class BrokenSink:
    async def record(self, record):
        raise ConnectionError("db down")


async def test_all_sinks_receive_the_record():
    a, b = GoodSink(), GoodSink()

    assert await record_usage([a, b], RECORD) == 2
    assert a.records == [RECORD]
    assert b.records == [RECORD]


async def test_failing_sink_is_logged_and_others_still_run(caplog):
    good = GoodSink()

    with caplog.at_level(logging.WARNING):
        stored = await record_usage([BrokenSink(), good], RECORD)

    assert stored == 1
    assert good.records == [RECORD]
    assert "BrokenSink failed for request r1" in caplog.text


async def test_no_sinks_is_fine():
    assert await record_usage([], RECORD) == 0


def _rec(request_id):
    return RECORD.model_copy(update={"request_id": request_id})


class BatchSink(GoodSink):
    def __init__(self):
        super().__init__()
        self.batches = []

    async def record_many(self, records):
        self.batches.append([r.request_id for r in records])


class BrokenBatchSink:
    async def record(self, record):
        raise AssertionError("batch sinks get batches")

    async def record_many(self, records):
        raise ConnectionError("db down")


async def test_record_only_queues_until_flush():
    sink = GoodSink()
    buffer = BufferedUsageSink([sink])

    await buffer.record(RECORD)

    assert buffer.pending == 1
    assert sink.records == []
    assert buffer.sinks == [sink]
    assert await buffer.flush() == 1
    assert buffer.pending == 0
    assert sink.records == [RECORD]


async def test_batch_sinks_get_batches_and_plain_sinks_get_records():
    batch, plain = BatchSink(), GoodSink()
    buffer = BufferedUsageSink([batch, plain], max_batch=2)
    for i in range(5):
        await buffer.record(_rec(f"r{i}"))

    assert await buffer.flush() == 5

    assert batch.batches == [["r0", "r1"], ["r2", "r3"], ["r4"]]
    assert batch.records == []
    assert [r.request_id for r in plain.records] == ["r0", "r1", "r2", "r3", "r4"]


async def test_failing_sinks_do_not_stop_the_others(caplog):
    good = BatchSink()
    buffer = BufferedUsageSink([BrokenBatchSink(), BrokenSink(), good])
    await buffer.record(RECORD)

    with caplog.at_level(logging.WARNING):
        assert await buffer.flush() == 1

    assert good.batches == [["r1"]]
    assert "BrokenBatchSink failed for a batch of 1 records" in caplog.text
    assert "BrokenSink failed for request r1" in caplog.text


async def test_full_queue_drops_and_reports_once(caplog):
    sink = GoodSink()
    buffer = BufferedUsageSink([sink], max_pending=2)
    for i in range(4):
        await buffer.record(_rec(f"r{i}"))

    assert buffer.pending == 2
    assert buffer.dropped == 2
    with caplog.at_level(logging.WARNING):
        await buffer.flush()

    assert "2 records dropped" in caplog.text
    assert buffer.dropped == 0
    assert [r.request_id for r in sink.records] == ["r0", "r1"]


async def test_run_flushes_every_interval():
    sink = GoodSink()
    sleeps = []

    async def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 3:
            raise asyncio.CancelledError
        await buffer.record(_rec(f"r{len(sleeps)}"))

    buffer = BufferedUsageSink([sink], interval_s=0.25, sleep=sleep)

    with pytest.raises(asyncio.CancelledError):
        await buffer.run()

    assert sleeps == [0.25, 0.25, 0.25]
    assert [r.request_id for r in sink.records] == ["r1", "r2"]


async def test_start_and_aclose_flush_what_is_left():
    sink = GoodSink()
    buffer = BufferedUsageSink([sink], interval_s=60)
    buffer.start()
    await buffer.record(RECORD)
    await asyncio.sleep(0)

    await buffer.aclose()

    assert sink.records == [RECORD]
    await buffer.aclose()  # idempotent, nothing left


async def test_background_loop_flushes_without_shutdown():
    sink = GoodSink()
    buffer = BufferedUsageSink([sink], interval_s=0.01)
    buffer.start()
    await buffer.record(RECORD)

    for _ in range(100):
        if sink.records:
            break
        await asyncio.sleep(0.01)

    assert sink.records == [RECORD]
    await buffer.aclose()
