import uuid
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import delete
from sqlalchemy.exc import IntegrityError

from app.config import Settings
from app.infra.db import api_keys, create_engine, metadata, tenants
from app.infra.key_repository import SqlKeyStore

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)


@pytest.fixture
async def store(tmp_path):
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path / 'keys.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(metadata.create_all)
    yield SqlKeyStore(engine)
    await engine.dispose()


async def _create(store, tenant="team-a", key_hash="h1", rpm=None):
    return await store.create_key(tenant, "search", "llmgw_abcdef", key_hash, rpm, NOW)


async def test_create_and_find_key_with_tenant(store):
    key = await _create(store, rpm=10)

    found_key, tenant = await store.find_key("h1")

    assert found_key.id == key.id
    assert (found_key.tenant, found_key.name, found_key.rpm_limit) == ("team-a", "search", 10)
    assert found_key.active
    assert tenant.name == "team-a" and tenant.monthly_budget_usd is None
    assert await store.find_key("unknown") is None


async def test_second_key_reuses_tenant_and_hash_is_unique(store):
    await _create(store, key_hash="h1")
    await _create(store, key_hash="h2")

    assert [k.id for k in await store.list_keys("team-a")] == [2, 1]
    with pytest.raises(IntegrityError):
        await _create(store, key_hash="h1")


async def test_list_filters_by_tenant(store):
    await _create(store, "a", "h1")
    await _create(store, "b", "h2")

    assert [k.tenant for k in await store.list_keys(None)] == ["b", "a"]
    assert [k.tenant for k in await store.list_keys("a")] == ["a"]


async def test_revoke_is_idempotent(store):
    key = await _create(store)
    later = NOW.replace(hour=13)

    first = await store.revoke_key(key.id, NOW)
    again = await store.revoke_key(key.id, later)

    assert first.revoked_at.replace(tzinfo=UTC) == NOW
    assert again.revoked_at == first.revoked_at
    assert not (await store.find_key("h1"))[0].active
    assert await store.revoke_key(999, NOW) is None


async def test_budget_upsert(store):
    created = await store.set_budget("new", Decimal("5.5"))
    assert created.monthly_budget_usd == Decimal("5.5")

    await _create(store, "new", "h9")
    await store.set_budget("new", Decimal("7"))
    assert (await store.get_tenant("new")).monthly_budget_usd == Decimal("7")
    assert (await store.find_key("h9"))[1].monthly_budget_usd == Decimal("7")

    await store.set_budget("new", None)
    assert (await store.get_tenant("new")).monthly_budget_usd is None
    assert await store.get_tenant("missing") is None


@pytest.mark.integration
async def test_roundtrip_on_real_postgres():
    engine = create_engine(Settings().database_url)
    tenant = f"it-{uuid.uuid4().hex[:8]}"
    key_hash = uuid.uuid4().hex * 2
    store = SqlKeyStore(engine)
    try:
        key = await store.create_key(tenant, "it", "llmgw_x", key_hash, 3, NOW)
        await store.set_budget(tenant, Decimal("1.25"))
        found_key, found_tenant = await store.find_key(key_hash)
        revoked = await store.revoke_key(key.id, NOW)

        assert found_key.created_at == NOW
        assert found_tenant.monthly_budget_usd == Decimal("1.25")
        assert revoked.revoked_at == NOW
        assert key.id in [k.id for k in await store.list_keys(tenant)]
    finally:
        async with engine.begin() as conn:
            await conn.execute(delete(api_keys).where(api_keys.c.tenant == tenant))
            await conn.execute(delete(tenants).where(tenants.c.name == tenant))
        await engine.dispose()
