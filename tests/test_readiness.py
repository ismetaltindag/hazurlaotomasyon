"""Hazırlık kontrolü — "süreç ayakta" ile "iş yapabilir" ayrımı.

Ayrım neden önemli: `/health` bir bağımlılığa bakarsa, veritabanının bir
saniyelik hıçkırığında Docker konteyneri öldürür; yeniden başlayan konteyner
aynı veritabanına bağlanamayacağı için döngüye girer. Yani liveness'a DB
kontrolü koymak, tek bir geçici hatayı kalıcı bir kesintiye çevirir.

Tersi de doğru: migration yarıda kalmış bir konteyner HTTP'ye cevap verir ama
ilk fiş kaydında eksik kolonla patlar. Bunu dışarıdan görülebilir yapan şey
`/ready`.

`readiness()` bilerek `db.init` içinde: HTTP handler'ına gömülü bir mantık,
test edilebilmek için bot dahil tüm uygulamanın ayağa kalkmasını gerektirirdi.
"""
from __future__ import annotations

import pytest

from app.db import init as db_init


@pytest.mark.asyncio
async def test_hazir_ayni_revizyon(monkeypatch):
    async def fake():
        return {"898985099b2e"}, {"898985099b2e"}

    monkeypatch.setattr(db_init, "schema_state", fake)
    ok, detail = await db_init.readiness()
    assert ok
    assert detail["status"] == "ready"
    assert detail["schema_revision"] == ["898985099b2e"]


@pytest.mark.asyncio
async def test_sema_geride_kalmissa_hazir_degil(monkeypatch):
    """Yarıda kalmış migration: bağlantı var, şema eski."""

    async def fake():
        return {"eski_revizyon"}, {"yeni_revizyon"}

    monkeypatch.setattr(db_init, "schema_state", fake)
    ok, detail = await db_init.readiness()
    assert not ok
    assert detail["schema"] == "uyumsuz"
    # Hangi revizyonda olduğu ve ne beklendiği yazılıyor: teşhis edilebilir olmalı.
    assert detail["schema_current"] == ["eski_revizyon"]
    assert detail["schema_expected"] == ["yeni_revizyon"]


@pytest.mark.asyncio
async def test_alembic_tablosu_bos_ise_hazir_degil(monkeypatch):
    """Veritabanı açılmış ama hiç migration çalışmamış."""

    async def fake():
        return set(), {"yeni_revizyon"}

    monkeypatch.setattr(db_init, "schema_state", fake)
    ok, _ = await db_init.readiness()
    assert not ok


@pytest.mark.asyncio
async def test_veritabani_erisilemezse_hazir_degil(monkeypatch):
    async def fake():
        raise ConnectionRefusedError("connection refused")

    monkeypatch.setattr(db_init, "schema_state", fake)
    ok, detail = await db_init.readiness()
    assert not ok
    assert detail["database"].startswith("hata: ConnectionRefusedError")


@pytest.mark.asyncio
async def test_hata_ayrintisi_baglanti_dizesini_sizdirmaz(monkeypatch):
    """asyncpg/SQLAlchemy hata metinleri bağlantı dizesini taşıyabiliyor.

    Bu uç nokta kimlik doğrulaması istemiyor (izleme sistemleri çağırıyor),
    yani cevabı gören herkes şifreyi de görürdü.
    """
    secret = "postgresql+asyncpg://haz:GERCEK_SIFRE@db:5432/haz_expense"

    async def fake():
        raise RuntimeError(f"could not connect to {secret}")

    monkeypatch.setattr(db_init, "schema_state", fake)
    _ok, detail = await db_init.readiness()
    blob = repr(detail)
    assert "GERCEK_SIFRE" not in blob
    assert "RuntimeError" in blob
