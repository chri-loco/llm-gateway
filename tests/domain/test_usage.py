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
    r = _record()
    assert r.cache_status == "bypass"
    assert (r.cache_kind, r.cache_similarity, r.tokens_saved, r.cost_saved_usd) == (
        None,
        None,
        0,
        None,
    )


def test_record_accepts_hit_details():
    r = _record(cache_status="hit", cache_kind="semantic", cache_similarity=0.97, tokens_saved=9)
    assert (r.cache_kind, r.tokens_saved) == ("semantic", 9)


@pytest.mark.parametrize(
    "overrides",
    [
        {"prompt_tokens": -1},
        {"latency_ms": -0.1},
        {"cache_status": "maybe"},
        {"cache_kind": "fuzzy"},
        {"tokens_saved": -1},
    ],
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


def test_governance_fields_default_and_validate():
    r = _record()
    assert (r.key_id, r.pii_entities) == (None, 0)
    assert _record(key_id=7, pii_entities=2).pii_entities == 2
    with pytest.raises(ValidationError):
        _record(pii_entities=-1)

    ctx = RequestContext(request_id="r", tenant="t", feature="f")
    assert ctx.key_id is None
    assert RequestContext(request_id="r", tenant="t", feature="f", key_id=3).key_id == 3


def test_cascade_fields_default():
    r = _record()
    assert (r.cascade_tier, r.cascade_reason, r.escalated) == (None, None, False)
    assert (r.escalation_tokens, r.escalation_cost_usd) == (0, None)
    with pytest.raises(ValidationError):
        _record(escalation_tokens=-1)
