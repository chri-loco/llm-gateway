"""Chaos settings: failures injected on purpose into a provider, to demo and test resilience.

``ChaosControl`` holds one setting per provider in memory; the chaos wrapper
(``app/infra/chaos.py``) reads it on every call and the admin API changes it at runtime.
"""

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field


class ChaosMode(StrEnum):
    """What to inject.

    - ``off``: pass through.
    - ``down``: 503, as during an outage.
    - ``rate_limit``: 429 with ``Retry-After``, as when a quota is exhausted.
    - ``timeout``: 504 after ``latency_ms``, as when the provider hangs.
    - ``latency``: pass through after ``latency_ms`` of extra delay.
    """

    OFF = "off"
    DOWN = "down"
    RATE_LIMIT = "rate_limit"
    TIMEOUT = "timeout"
    LATENCY = "latency"


class ChaosSetting(BaseModel):
    """Failure injection for one provider.

    Attributes:
        mode: What to inject.
        failure_rate: Share of calls affected, 0 to 1.
        latency_ms: Delay for ``timeout`` and ``latency``.
        retry_after_s: ``Retry-After`` sent with ``rate_limit`` replies.
        models: Only disrupt calls for these models; None disrupts every model.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    mode: ChaosMode = ChaosMode.OFF
    failure_rate: float = Field(default=1.0, ge=0, le=1)
    latency_ms: int = Field(default=0, ge=0, le=60_000)
    retry_after_s: float = Field(default=1.0, ge=0, le=600)
    models: list[str] | None = None

    def applies_to(self, model: str) -> bool:
        """Whether calls for ``model`` are disrupted (ignoring ``failure_rate``).

        Args:
            model: Model of the call.

        Returns:
            True when chaos is on and the model is targeted.
        """
        if self.mode is ChaosMode.OFF:
            return False
        return self.models is None or model in self.models


class ChaosControl:
    """In-memory chaos settings per provider (per gateway process)."""

    def __init__(self, providers: list[str]) -> None:
        """Start with chaos off for every known provider.

        Args:
            providers: Names of the providers that can be disrupted.
        """
        self._settings = {name: ChaosSetting() for name in providers}

    @property
    def providers(self) -> list[str]:
        """Providers that can be disrupted.

        Returns:
            Their names.
        """
        return list(self._settings)

    def get(self, provider: str) -> ChaosSetting:
        """Current setting of one provider.

        Args:
            provider: Provider name.

        Returns:
            Its setting (``off`` for unknown providers).
        """
        return self._settings.get(provider, ChaosSetting())

    def set(self, provider: str, setting: ChaosSetting) -> None:
        """Change one provider's setting.

        Args:
            provider: Provider name.
            setting: New setting.

        Raises:
            KeyError: If the provider is unknown.
        """
        if provider not in self._settings:
            raise KeyError(provider)
        self._settings[provider] = setting

    def reset(self) -> None:
        """Turn chaos off everywhere."""
        for name in self._settings:
            self._settings[name] = ChaosSetting()

    def snapshot(self) -> dict[str, ChaosSetting]:
        """All settings.

        Returns:
            Provider name → setting.
        """
        return dict(self._settings)
