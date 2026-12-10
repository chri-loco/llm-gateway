"""Virtual keys and tenants in Postgres (SQLite in unit tests): ``KeyStore`` implementation.

Only the SHA-256 hash of a key is stored (``api_keys.key_hash``, unique), so a database leak does
not leak usable keys. Upserts use ``INSERT ... ON CONFLICT``, available on both dialects.
"""

from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.domain.access import ApiKey, Tenant
from app.infra.db import api_keys, tenants


def _upsert(conn: AsyncConnection) -> Any:
    """Dialect-specific ``insert`` that supports ``on_conflict_*``.

    Args:
        conn: Open connection.

    Returns:
        ``insert`` of the Postgres or the SQLite dialect.
    """
    return sqlite.insert if conn.dialect.name == "sqlite" else postgresql.insert


def _key(row: Mapping[Any, Any]) -> ApiKey:
    """Map an ``api_keys`` row.

    Args:
        row: Row mapping.

    Returns:
        The key, without its hash.
    """
    return ApiKey(
        id=row["id"],
        tenant=row["tenant"],
        name=row["name"],
        prefix=row["prefix"],
        rpm_limit=row["rpm_limit"],
        created_at=row["created_at"],
        revoked_at=row["revoked_at"],
    )


def _tenant(row: Mapping[Any, Any]) -> Tenant:
    """Map a ``tenants`` row.

    Args:
        row: Row mapping with ``name`` and ``monthly_budget_usd``.

    Returns:
        The tenant.
    """
    budget = row["monthly_budget_usd"]
    return Tenant(name=row["name"], monthly_budget_usd=None if budget is None else Decimal(budget))


_KEY_COLUMNS = [c for c in api_keys.c if c.name != "key_hash"]


class SqlKeyStore:
    """``KeyStore`` on the ``tenants`` and ``api_keys`` tables."""

    def __init__(self, engine: AsyncEngine) -> None:
        """Bind the store to an engine.

        Args:
            engine: Async SQLAlchemy engine.
        """
        self._engine = engine

    async def find_key(self, key_hash: str) -> tuple[ApiKey, Tenant] | None:
        """Look a key and its tenant up by hash (one indexed join).

        Args:
            key_hash: Hash of the presented key.

        Returns:
            Key and tenant, or None.
        """
        query = (
            select(*_KEY_COLUMNS, tenants.c.monthly_budget_usd)
            .join(tenants, tenants.c.name == api_keys.c.tenant)
            .where(api_keys.c.key_hash == key_hash)
        )
        async with self._engine.connect() as conn:
            row = (await conn.execute(query)).mappings().first()
        if row is None:
            return None
        tenant = {"name": row["tenant"], "monthly_budget_usd": row["monthly_budget_usd"]}
        return _key(row), _tenant(tenant)

    async def create_key(
        self,
        tenant: str,
        name: str,
        prefix: str,
        key_hash: str,
        rpm_limit: int | None,
        created_at: datetime,
    ) -> ApiKey:
        """Insert a key, and its tenant if new, in one transaction.

        Args:
            tenant: Tenant billed.
            name: Human label.
            prefix: Display prefix.
            key_hash: Hash of the key.
            rpm_limit: Per-key requests per minute, or None.
            created_at: Creation time.

        Returns:
            The stored key.
        """
        async with self._engine.begin() as conn:
            await conn.execute(_upsert(conn)(tenants).values(name=tenant).on_conflict_do_nothing())
            values = {
                "tenant": tenant,
                "name": name,
                "prefix": prefix,
                "key_hash": key_hash,
                "rpm_limit": rpm_limit,
                "created_at": created_at,
            }
            result = await conn.execute(api_keys.insert().values(**values).returning(api_keys.c.id))
            key_id = result.scalar_one()
        return ApiKey(id=key_id, **{k: v for k, v in values.items() if k != "key_hash"})

    async def list_keys(self, tenant: str | None) -> list[ApiKey]:
        """List keys, newest first.

        Args:
            tenant: Only this tenant's keys; None for all.

        Returns:
            The keys.
        """
        query = select(*_KEY_COLUMNS).order_by(api_keys.c.id.desc())
        if tenant is not None:
            query = query.where(api_keys.c.tenant == tenant)
        async with self._engine.connect() as conn:
            rows = (await conn.execute(query)).mappings().all()
        return [_key(row) for row in rows]

    async def revoke_key(self, key_id: int, revoked_at: datetime) -> ApiKey | None:
        """Set ``revoked_at`` if not set yet.

        Args:
            key_id: Key to revoke.
            revoked_at: Revocation time.

        Returns:
            The key as stored afterwards, or None if it does not exist.
        """
        async with self._engine.begin() as conn:
            await conn.execute(
                update(api_keys)
                .where(api_keys.c.id == key_id, api_keys.c.revoked_at.is_(None))
                .values(revoked_at=revoked_at)
            )
            query = select(*_KEY_COLUMNS).where(api_keys.c.id == key_id)
            row = (await conn.execute(query)).mappings().first()
        return None if row is None else _key(row)

    async def get_tenant(self, name: str) -> Tenant | None:
        """Return a tenant.

        Args:
            name: Tenant name.

        Returns:
            The tenant, or None.
        """
        query = select(tenants.c.name, tenants.c.monthly_budget_usd).where(tenants.c.name == name)
        async with self._engine.connect() as conn:
            row = (await conn.execute(query)).mappings().first()
        return None if row is None else _tenant(row)

    async def set_budget(self, tenant: str, monthly_budget_usd: Decimal | None) -> Tenant:
        """Create the tenant or update its budget.

        Args:
            tenant: Tenant name.
            monthly_budget_usd: Budget, or None for unlimited.

        Returns:
            The tenant as stored.
        """
        async with self._engine.begin() as conn:
            statement = _upsert(conn)(tenants).values(
                name=tenant, monthly_budget_usd=monthly_budget_usd
            )
            await conn.execute(
                statement.on_conflict_do_update(
                    index_elements=[tenants.c.name],
                    set_={"monthly_budget_usd": statement.excluded.monthly_budget_usd},
                )
            )
        return Tenant(name=tenant, monthly_budget_usd=monthly_budget_usd)
