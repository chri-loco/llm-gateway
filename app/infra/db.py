"""Database schema (SQLAlchemy Core) and engine factory: usage ledger, tenants, virtual keys."""

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    Numeric,
    SmallInteger,
    String,
    Table,
    false,
    func,
)
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

metadata = MetaData()

usage_records = Table(
    "usage_records",
    metadata,
    # BIGINT on Postgres; INTEGER on SQLite so the unit tests get autoincrement.
    Column("id", BigInteger().with_variant(Integer, "sqlite"), primary_key=True),
    Column("request_id", String(64), nullable=False, unique=True),
    Column("created_at", DateTime(timezone=True), nullable=False, index=True),
    Column("tenant", String(128), nullable=False, index=True),
    Column("feature", String(128), nullable=False),
    Column("prompt_version", String(64)),
    Column("provider", String(64), nullable=False),
    Column("model", String(128), nullable=False),
    Column("status_code", SmallInteger, nullable=False),
    Column("prompt_tokens", Integer, nullable=False),
    Column("completion_tokens", Integer, nullable=False),
    Column("cost_usd", Numeric(18, 10)),
    Column("latency_ms", Float, nullable=False),
    Column("cache_status", String(16), nullable=False),
    Column("cache_kind", String(16)),
    Column("cache_similarity", Float),
    Column("tokens_saved", Integer, nullable=False, server_default="0"),
    Column("cost_saved_usd", Numeric(18, 10)),
    Column("verifier_tokens", Integer, nullable=False, server_default="0"),
    Column("verifier_cost_usd", Numeric(18, 10)),
    Column("served_model", String(128)),
    Column("attempts", SmallInteger, nullable=False, server_default="0"),
    Column("fallback", Boolean, nullable=False, server_default=false()),
    Column("key_id", BigInteger().with_variant(Integer, "sqlite")),
    Column("pii_entities", SmallInteger, nullable=False, server_default="0"),
    Column("cascade_tier", String(16)),
    Column("cascade_reason", String(32)),
    Column("escalated", Boolean, nullable=False, server_default=false()),
    Column("escalation_tokens", Integer, nullable=False, server_default="0"),
    Column("escalation_cost_usd", Numeric(18, 10)),
    # Budget reloads sum one tenant's month: (tenant, created_at) serves that range scan.
    Index("ix_usage_records_tenant_created_at", "tenant", "created_at"),
)

tenants = Table(
    "tenants",
    metadata,
    Column("name", String(128), primary_key=True),
    Column("monthly_budget_usd", Numeric(18, 6)),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)

api_keys = Table(
    "api_keys",
    metadata,
    Column("id", BigInteger().with_variant(Integer, "sqlite"), primary_key=True),
    Column("tenant", String(128), ForeignKey("tenants.name"), nullable=False, index=True),
    Column("name", String(128), nullable=False),
    Column("prefix", String(16), nullable=False),
    # SHA-256 hex of the key: the plaintext is never stored.
    Column("key_hash", String(64), nullable=False, unique=True),
    Column("rpm_limit", Integer),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("revoked_at", DateTime(timezone=True)),
)


def create_engine(url: str) -> AsyncEngine:
    """Create the async engine; no connection is opened until first use.

    Args:
        url: SQLAlchemy URL, e.g. ``postgresql+asyncpg://user:pw@host/db``.

    Returns:
        The engine, with pre-ping so stale pooled connections are replaced.
    """
    return create_async_engine(url, pool_pre_ping=True)
