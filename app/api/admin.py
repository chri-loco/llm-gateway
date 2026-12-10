"""``/admin``: virtual keys, tenant budgets, circuit breakers and chaos (token-protected).

Every route requires ``X-LLMGW-Admin-Token`` equal to ``LLMGW_ADMIN_TOKEN``; with no token
configured the whole admin API answers 404, as if it did not exist.
"""

from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import BaseModel, Field

from app.api.deps import get_access_service, get_chaos_control, get_router, require_admin
from app.domain.access import ApiKey
from app.domain.chaos import ChaosControl, ChaosSetting
from app.services.access import AccessService
from app.services.router import ProviderRouter

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin)])

ChaosDep = Annotated[ChaosControl | None, Depends(get_chaos_control)]
AccessDep = Annotated[AccessService | None, Depends(get_access_service)]
TenantName = Annotated[str, Field(min_length=1, max_length=128)]


class CreateKeyRequest(BaseModel):
    """Body of ``POST /admin/keys``.

    Attributes:
        tenant: Tenant billed for the key (created if new).
        name: Human label, e.g. ``search-backend``.
        rpm_limit: Requests per minute; omitted for the gateway default.
    """

    tenant: TenantName
    name: str = Field(min_length=1, max_length=128)
    rpm_limit: int | None = Field(default=None, ge=1)


class CreatedKey(ApiKey):
    """Response of ``POST /admin/keys``: the stored key plus its plaintext, shown only here.

    Attributes:
        key: The plaintext key; store it now, the gateway cannot show it again.
    """

    key: str


class BudgetRequest(BaseModel):
    """Body of ``PUT /admin/tenants/{tenant}/budget``.

    Attributes:
        monthly_budget_usd: Spending cap per calendar month (UTC) at list price; null removes it.
    """

    monthly_budget_usd: Decimal | None = Field(ge=0)


class TenantView(BaseModel):
    """A tenant with its spending this month.

    Attributes:
        name: Tenant name.
        monthly_budget_usd: Budget, or null for unlimited.
        period: Current budget period, ``YYYY-MM``.
        spent_usd: Spending this period; null when budgets are off or the store failed.
    """

    name: str
    monthly_budget_usd: Decimal | None
    period: str
    spent_usd: Decimal | None


def _require_access(access: AccessService | None) -> AccessService:
    """Return the governance service or refuse the request.

    Args:
        access: Access service, or None when authentication is disabled.

    Returns:
        The access service.

    Raises:
        HTTPException: 409 when authentication is disabled (``LLMGW_AUTH_ENABLED=false``).
    """
    if access is None:
        raise HTTPException(
            status_code=409, detail="authentication is disabled (LLMGW_AUTH_ENABLED)"
        )
    return access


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


@router.post("/keys", status_code=201)
async def create_key(body: CreateKeyRequest, access: AccessDep) -> CreatedKey:
    """Create a virtual key; the plaintext is in the response and nowhere else.

    Args:
        body: Tenant, name and optional rate limit.
        access: Access service.

    Returns:
        The key with its plaintext.
    """
    issued = await _require_access(access).create_key(body.tenant, body.name, body.rpm_limit)
    return CreatedKey(key=issued.key, **issued.api_key.model_dump())


@router.get("/keys")
async def list_keys(
    access: AccessDep, tenant: Annotated[str | None, Query(max_length=128)] = None
) -> list[ApiKey]:
    """List keys, newest first (prefixes only, never plaintext or hashes).

    Args:
        access: Access service.
        tenant: Only this tenant's keys.

    Returns:
        The keys.
    """
    return await _require_access(access).list_keys(tenant)


@router.delete("/keys/{key_id}")
async def revoke_key(key_id: int, access: AccessDep) -> ApiKey:
    """Revoke a key: refused at once by this instance, by others within ``key_cache_ttl_s``.

    Args:
        key_id: Key to revoke.
        access: Access service.

    Returns:
        The revoked key.

    Raises:
        HTTPException: 404 for an unknown key.
    """
    revoked = await _require_access(access).revoke_key(key_id)
    if revoked is None:
        raise HTTPException(status_code=404, detail=f"unknown key {key_id}")
    return revoked


@router.put("/tenants/{tenant}/budget")
async def set_budget(
    tenant: Annotated[str, Path(min_length=1, max_length=128)],
    body: BudgetRequest,
    access: AccessDep,
) -> TenantView:
    """Set or remove a tenant's monthly budget (creates the tenant if new).

    Args:
        tenant: Tenant name.
        body: New budget.
        access: Access service.

    Returns:
        The tenant and its spending this month.

    Raises:
        HTTPException: 404 if the tenant vanished right after the update (concurrent delete).
    """
    service = _require_access(access)
    await service.set_budget(tenant, body.monthly_budget_usd)
    view = await _tenant_view(service, tenant)
    if view is None:
        raise HTTPException(status_code=404, detail=f"unknown tenant {tenant!r}")
    return view


@router.get("/tenants/{tenant}")
async def get_tenant(tenant: str, access: AccessDep) -> TenantView:
    """Budget and spending of a tenant this month.

    Args:
        tenant: Tenant name.
        access: Access service.

    Returns:
        The tenant and its spending.

    Raises:
        HTTPException: 404 for an unknown tenant.
    """
    view = await _tenant_view(_require_access(access), tenant)
    if view is None:
        raise HTTPException(status_code=404, detail=f"unknown tenant {tenant!r}")
    return view


async def _tenant_view(service: AccessService, tenant: str) -> TenantView | None:
    """Build the tenant view.

    Args:
        service: Access service.
        tenant: Tenant name.

    Returns:
        The view, or None if the tenant does not exist.
    """
    status = await service.tenant_status(tenant)
    if status is None:
        return None
    return TenantView(
        name=status.tenant.name,
        monthly_budget_usd=status.tenant.monthly_budget_usd,
        period=status.period,
        spent_usd=status.spent_usd,
    )
