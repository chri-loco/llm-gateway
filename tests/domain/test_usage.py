from datetime import UTC, datetime
from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.domain.usage import RequestContext, UsageRecord


def _record(**overrides):
    data = {
        "request_id": "r1",
        "created_at": datetime(2026, 12, 10, tzinfo=UTC),
        "tenant": "t",
        "feature": "f",
        "prompt_version": None,
        "provider": "groq",
        "model": "m",
        "status_code": 200,
        "prompt_tokens": 1,
        "completion_tokens": 2,
        "cost_usd": Decimal("0.1"),
        "latency_ms": 5.0,
    }
    return UsageRecord(**(data | overrides))


def test_record_defaults_cache_status_to_bypass():
    assert _record().cache_status == "bypass"


@pytest.mark.parametrize(
    "overrides", [{"prompt_tokens": -1}, {"latency_ms": -0.1}, {"cache_status": "maybe"}]
)
def test_record_rejects_invalid_values(overrides):
    with pytest.raises(ValidationError):
        _record(**overrides)


def test_context_limits_and_required_fields():
    ctx = RequestContext(request_id="r", tenant="t", feature="f")
    assert ctx.prompt_version is None
    with pytest.raises(ValidationError):
        RequestContext(request_id="r", tenant="", feature="f")
    with pytest.raises(ValidationError):
        RequestContext(request_id="r", tenant="t" * 129, feature="f")
