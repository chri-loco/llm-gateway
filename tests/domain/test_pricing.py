from decimal import Decimal

from app.domain.chat import TokenUsage
from app.domain.pricing import DEFAULT_PRICES, ModelPrice, cost_usd


def test_cost_uses_input_and_output_prices_per_million():
    prices = {"m": ModelPrice(input_per_million=Decimal("1"), output_per_million=Decimal("2"))}
    usage = TokenUsage(prompt_tokens=1_000_000, completion_tokens=500_000)

    assert cost_usd("m", usage, prices) == Decimal("2")


def test_cost_of_default_small_model():
    usage = TokenUsage(prompt_tokens=1000, completion_tokens=1000)

    assert cost_usd("openai/gpt-oss-20b", usage) == Decimal("0.00053")


def test_unknown_model_has_no_cost_rather_than_zero():
    assert cost_usd("nope", TokenUsage(prompt_tokens=10)) is None


def test_zero_tokens_cost_zero():
    assert cost_usd("openai/gpt-oss-20b", TokenUsage()) == Decimal(0)


def test_default_prices_are_positive():
    for price in DEFAULT_PRICES.values():
        assert price.input_per_million > 0
        assert price.output_per_million > 0
