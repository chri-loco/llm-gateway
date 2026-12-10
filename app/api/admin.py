"""``/admin``: inspect circuit breakers and drive the chaos injector (token-protected).

Every route requires ``X-LLMGW-Admin-Token`` equal to ``LLMGW_ADMIN_TOKEN``; with no token
configured the whole admin API answers 404, as if it did not exist.
"""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException

from app.api.deps import get_chaos_control, get_router, require_admin
from app.domain.chaos import ChaosControl, ChaosSetting
from app.services.router import ProviderRouter

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin)])

ChaosDep = Annotated[ChaosControl | None, Depends(get_chaos_control)]


def _require_chaos(chaos: ChaosControl | None) -> ChaosControl:
    """Return the chaos control or refuse the request.

    Args:
        chaos: Chaos settings, or None when disabled.

    Returns:
        The chaos control.

    Raises:
        HTTPException: 409 when chaos is disabled (``LLMGW_CHAOS_ENABLED=false``).
    """
    if chaos is None:
        raise HTTPException(status_code=409, detail="chaos is disabled (LLMGW_CHAOS_ENABLED)")
    return chaos


@router.get("/providers")
async def providers(
    provider_router: Annotated[ProviderRouter, Depends(get_router)], chaos: ChaosDep
) -> dict[str, Any]:
    """Circuit breaker of every target used so far, and the chaos setting of every provider.

    Args:
        provider_router: The provider router.
        chaos: Chaos settings, or None when disabled.

    Returns:
        ``breakers`` (``provider:model`` → state) and ``chaos`` (provider → setting, or null).
    """
    return {
        "breakers": {key: state.value for key, state in provider_router.breaker_states().items()},
        "chaos": None
        if chaos is None
        else {k: v.model_dump() for k, v in chaos.snapshot().items()},
    }


@router.put("/chaos/{provider}")
async def set_chaos(provider: str, setting: ChaosSetting, chaos: ChaosDep) -> ChaosSetting:
    """Inject failures into one provider, e.g. ``{"mode": "down"}``.

    Args:
        provider: Provider name.
        setting: What to inject.
        chaos: Chaos settings, or None when disabled.

    Returns:
        The setting now in force.

    Raises:
        HTTPException: 404 for an unknown provider; 409 when chaos is disabled.
    """
    control = _require_chaos(chaos)
    try:
        control.set(provider, setting)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"unknown provider {provider!r}") from None
    return setting


@router.delete("/chaos")
async def reset_chaos(chaos: ChaosDep) -> dict[str, str]:
    """Turn chaos off for every provider.

    Args:
        chaos: Chaos settings, or None when disabled.

    Returns:
        ``{"status": "reset"}``.
    """
    _require_chaos(chaos).reset()
    return {"status": "reset"}
