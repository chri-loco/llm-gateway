import logging
from datetime import UTC, datetime

from app.domain.usage import UsageRecord
from app.services.usage import record_usage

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
