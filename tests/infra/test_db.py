from sqlalchemy.ext.asyncio import AsyncEngine

from app.domain.usage import UsageRecord
from app.infra.db import create_engine, metadata, usage_records


def test_usage_table_has_a_column_for_every_record_field():
    columns = set(usage_records.columns.keys())

    assert set(UsageRecord.model_fields) <= columns
    assert "id" in columns
    assert metadata.tables["usage_records"] is usage_records


def test_attribution_columns_are_indexed():
    indexed = {col.name for idx in usage_records.indexes for col in idx.columns}

    assert {"tenant", "created_at"} <= indexed


async def test_create_engine_is_lazy_and_disposable():
    engine = create_engine("sqlite+aiosqlite:///:memory:")

    assert isinstance(engine, AsyncEngine)
    await engine.dispose()
