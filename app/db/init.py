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
from alembic.script import ScriptDirectory
from sqlalchemy import select, text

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


async def schema_state() -> tuple[set[str], set[str]]:
    """(veritabanındaki revizyonlar, kodun beklediği head'ler).

    `/ready` bunu kullanıyor. "Süreç ayakta" ile "iş yapabilir" aynı şey değil:
    migration yarıda kalmış bir konteyner HTTP'ye 200 döner ama fiş kaydetmeye
    çalıştığı anda eksik kolonla patlar. O farkı dışarıdan görülebilir yapmak
    için şemanın hangi revizyonda olduğunu söylemek gerekiyor.
    """
    heads = await asyncio.to_thread(
        lambda: set(ScriptDirectory.from_config(_alembic_config()).get_heads())
    )
    async with SessionLocal() as s:
        rows = await s.execute(text("SELECT version_num FROM alembic_version"))
        current = {row[0] for row in rows}
    return current, heads


async def readiness() -> tuple[bool, dict]:
    """(hazır mı, ayrıntı) — `/ready` bunu HTTP durumuna çeviriyor.

    Karar burada, uç noktada değil: HTTP katmanına gömülmüş bir mantık test
    edilebilmek için tüm uygulamanın (bot dahil) ayağa kalkmasını gerektirirdi.
    """
    try:
        current, heads = await schema_state()
    except Exception as exc:
        # Değer değil **tür** yazılıyor: bağlantı hatalarının metni bağlantı
        # dizesini, dolayısıyla veritabanı şifresini içerebiliyor.
        logger.exception("Hazırlık kontrolü: veritabanına ulaşılamadı")
        return False, {
            "status": "not_ready",
            "database": f"hata: {exc.__class__.__name__}",
            "schema": "bilinmiyor",
        }

    if current != heads:
        return False, {
            "status": "not_ready",
            "database": "ok",
            "schema": "uyumsuz",
            "schema_current": sorted(current),
            "schema_expected": sorted(heads),
        }

    return True, {
        "status": "ready",
        "database": "ok",
        "schema": "ok",
        "schema_revision": sorted(heads),
    }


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
