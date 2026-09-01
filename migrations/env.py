"""Alembic ortamı — async engine ile çalışır.

Veritabanı adresi `app.config.settings.database_url`'den gelir; alembic.ini'de
ayrıca tanımlı değildir. Uygulamayla migration'ın farklı veritabanına bakması
bu sayede mümkün değil.

SQLite notu: `render_as_batch=True` şart. SQLite ALTER TABLE'ı çok kısıtlı
(kolon düşürme/tip değiştirme yok); batch modu tabloyu yeniden kurup veriyi
taşıyarak bunu telafi eder. Postgres'e geçildiğinde de zararsız.
"""
from __future__ import annotations

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy.ext.asyncio import async_engine_from_config
from sqlalchemy import pool

from app.config import settings
from app.db.models import Base

config = context.config
config.set_main_option("sqlalchemy.url", settings.database_url)

# `fileConfig` mevcut logger'ları kapatır ve root seviyesini alembic.ini'deki
# WARNING'e çeker. Uygulama içinden (uvicorn açılışında) çağrıldığında bu,
# migration'dan sonra bot/panel loglarını tamamen susturuyordu — hata olduğunda
# log dosyasında hiçbir iz kalmıyor. CLI'da (`alembic upgrade head`) logging
# gerekli, uygulama içinde değil: çağıran taraf `configure_logger` ile seçer.
if config.config_file_name is not None and config.attributes.get(
    "configure_logger", True
):
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _is_sqlite() -> bool:
    return settings.database_url.startswith("sqlite")


def run_migrations_offline() -> None:
    """SQL'i çalıştırmadan üretir (alembic upgrade --sql)."""
    context.configure(
        url=settings.database_url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=_is_sqlite(),
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def _do_run_migrations(connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        render_as_batch=_is_sqlite(),
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_online() -> None:
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(_do_run_migrations)
    await connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_migrations_online())
