"""Şema güncelleme (Alembic) + kategori/admin seed.

Şema artık `Base.metadata.create_all` ile değil, Alembic revizyonlarıyla
yönetiliyor. Fark önemli: `create_all` yalnızca **olmayan tabloyu** oluşturur,
mevcut tabloya kolon eklemez — dört yeni modül şemayı sürekli değiştireceği
için sessizce eksik kolonla çalışan bir veritabanı kaçınılmazdı.

Testler kendi izole veritabanlarını `Base.metadata.create_all` ile kurmaya
devam ediyor (bkz. tests/test_purge.py); orada migration zinciri gereksiz.
"""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import select

from app.config import settings
from app.core.enums import DEFAULT_CATEGORIES, Role
from app.db.models import Category, Personnel
from app.db.session import SessionLocal

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent


def _alembic_config() -> Config:
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    # Çalışma dizini neresi olursa olsun doğru yeri göstersin (uvicorn, docker,
    # test — hepsi farklı cwd ile başlayabiliyor).
    config.set_main_option("script_location", str(PROJECT_ROOT / "migrations"))
    config.set_main_option("sqlalchemy.url", settings.database_url)
    # Uygulama içinden çağrıldığımızda migrations/env.py logging'i yeniden
    # kurmasın; kurarsa uvicorn/bot loglarını susturuyor (bkz. env.py notu).
    config.attributes["configure_logger"] = False
    return config


async def upgrade_schema() -> None:
    """Veritabanını en son revizyona getirir (alembic upgrade head).

    Ayrı bir thread'de çalışır: `migrations/env.py` kendi event loop'unu
    `asyncio.run` ile açıyor, bu da zaten çalışan bir loop'un içinden
    çağrılamaz.
    """
    await asyncio.to_thread(command.upgrade, _alembic_config(), "head")
    logger.info("Veritabanı şeması güncel (alembic head).")


async def seed() -> None:
    async with SessionLocal() as s:
        # Kategoriler
        existing = set((await s.execute(select(Category.code))).scalars().all())
        for code, label in DEFAULT_CATEGORIES:
            if code not in existing:
                s.add(Category(code=code, label_tr=label))

        # Bootstrap admin(ler)
        for admin_id in settings.admin_ids:
            found = await s.scalar(
                select(Personnel).where(Personnel.telegram_user_id == admin_id)
            )
            if not found:
                s.add(Personnel(telegram_user_id=admin_id, name="Admin", role=Role.admin))
        await s.commit()
