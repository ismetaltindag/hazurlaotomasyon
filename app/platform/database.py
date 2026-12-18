from pathlib import Path

from sqlalchemy import inspect, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from .models import Base, Plan


def connect(url: str):
    parsed = make_url(url)
    if parsed.get_backend_name() == "sqlite" and parsed.database not in {None, ":memory:"}:
        Path(parsed.database).resolve().parent.mkdir(parents=True, exist_ok=True)
    engine = create_async_engine(url, pool_pre_ping=True)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


async def initialize(engine, sessions):
    """Initial schema, explicitly versioned; refuse any financial/customer DB."""
    async with engine.begin() as connection:
        tables = await connection.run_sync(lambda conn: inspect(conn).get_table_names())
        if any(not table.startswith("platform_") for table in tables):
            raise RuntimeError("Platform requires its own database; existing non-platform tables found.")
        await connection.execute(text("CREATE TABLE IF NOT EXISTS platform_schema (version INTEGER NOT NULL)"))
        version = (await connection.execute(text("SELECT version FROM platform_schema"))).scalar()
        if version is not None and version not in {1, 2}:
            raise RuntimeError("Unsupported platform schema version")
        await connection.run_sync(Base.metadata.create_all)
        if version is None:
            await connection.execute(text("INSERT INTO platform_schema (version) VALUES (2)"))
        elif version == 1:
            # v2 is additive: existing businesses, operators and sessions are preserved.
            await connection.execute(text("UPDATE platform_schema SET version=2 WHERE version=1"))
    async with sessions() as session:
        if not await session.scalar(select(Plan.code).limit(1)):
            session.add_all([
                Plan(code="starter", name="Başlangıç", description="İlk işletmeniz için temel abonelik."),
                Plan(code="business", name="İşletme", description="Düzenli operasyonlar için abonelik."),
                Plan(code="custom", name="Özel", description="İşletmeye özel ticari anlaşma."),
            ])
            await session.commit()
