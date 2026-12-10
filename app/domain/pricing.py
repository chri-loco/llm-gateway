"""Token prices and cost calculation.

Costs are computed from list prices even on free tiers, so the ledger shows what the traffic
would cost at production rates and later milestones can measure savings.
"""

from collections.abc import Mapping
from decimal import Decimal

from pydantic import BaseModel, ConfigDict

from app.domain.chat import TokenUsage

_MILLION = Decimal(1_000_000)


class ModelPrice(BaseModel):
    """List price of a model in USD per million tokens.

    Attributes:
        input_per_million: Price of one million prompt tokens.
        output_per_million: Price of one million completion tokens.
    """

    model_config = ConfigDict(frozen=True)

    input_per_million: Decimal
    output_per_million: Decimal


# Groq list prices, from https://console.groq.com/docs/models, checked 2026-12-10.
DEFAULT_PRICES: Mapping[str, ModelPrice] = {
    "openai/gpt-oss-20b": ModelPrice(
        input_per_million=Decimal("0.17"), output_per_million=Decimal("0.36")
    ),
    "openai/gpt-oss-120b": ModelPrice(
        input_per_million=Decimal("0.33"), output_per_million=Decimal("0.71")
    ),
}


def cost_usd(
    model: str, usage: TokenUsage, prices: Mapping[str, ModelPrice] = DEFAULT_PRICES
) -> Decimal | None:
    """Compute the cost of one call.

    Args:
        model: Model id the call was billed for.
        usage: Tokens billed.
        prices: Price table; defaults to ``DEFAULT_PRICES``.

    Returns:
        Cost in USD, or None when the model has no known price (so unknown costs are never
        silently reported as zero).
    """
    price = prices.get(model)
    if price is None:
        return None
    return (
        usage.prompt_tokens * price.input_per_million
        + usage.completion_tokens * price.output_per_million
    ) / _MILLION
