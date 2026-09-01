"""Tümünü silme testleri — geçici DB ve geçici dosyalarla, haz.db'ye dokunmaz.

Kritik davranışlar:
- Fiş/gider gider, personel ve kategori kalır.
- Denetim kaydı (audit_log) SİLİNMEZ; yalnızca receipt_id'si NULL'lanır ve
  silme işleminin kendisi audit'e yazılır.
- Diskteki görüntüler silinir; eksik dosya hata değildir.
"""
from __future__ import annotations

import os
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.enums import ReceiptStatus, Role
from app.db.models import AuditLog, Base, Category, ExpenseRecord, Personnel, Receipt
from app.services import purge


@pytest_asyncio.fixture
async def session(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path/'test.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        yield s
    await engine.dispose()


@pytest_asyncio.fixture
async def seeded(session, tmp_path):
    """1 admin, 1 kategori, 3 fiş + gider, 3 gerçek dosya."""
    admin = Personnel(telegram_user_id=1, name="Ismet", role=Role.admin)
    session.add_all([admin, Category(code="market", label_tr="Market")])
    await session.flush()

    for i in (1, 2, 3):
        path = tmp_path / f"receipt_{i}.jpg"
        path.write_bytes(b"jpegdata")
        r = Receipt(
            uploader_id=admin.id,
            status=ReceiptStatus.approved,
            file_path=str(path),
            file_sha256=f"sha{i}",
        )
        session.add(r)
        await session.flush()
        session.add(ExpenseRecord(receipt_id=r.id, grand_total=Decimal("100.00")))
        session.add(AuditLog(actor_id=admin.id, action="upload", receipt_id=r.id))
    await session.commit()
    return admin


async def _count(session, model) -> int:
    return await session.scalar(select(func.count()).select_from(model))


# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_counts_reports_what_will_be_deleted(session, seeded):
    c = await purge.counts(session)
    assert c.receipts == 3 and c.expenses == 3
    assert c.is_empty is False


@pytest.mark.asyncio
async def test_empty_db_is_detected(session):
    assert (await purge.counts(session)).is_empty is True


@pytest.mark.asyncio
async def test_purge_removes_receipts_and_expenses(session, seeded):
    result = await purge.purge_all(session, seeded)
    assert result.receipts == 3 and result.expenses == 3
    assert await _count(session, Receipt) == 0
    assert await _count(session, ExpenseRecord) == 0


@pytest.mark.asyncio
async def test_personnel_and_categories_survive(session, seeded):
    await purge.purge_all(session, seeded)
    assert await _count(session, Personnel) == 1
    assert await _count(session, Category) == 1


@pytest.mark.asyncio
async def test_audit_log_is_preserved_not_deleted(session, seeded):
    await purge.purge_all(session, seeded)
    # 3 upload + 1 purge_all
    assert await _count(session, AuditLog) == 4


@pytest.mark.asyncio
async def test_audit_receipt_ids_are_nulled(session, seeded):
    """Silinen fişe FK kalmamalı — Postgres'te bu hata verirdi."""
    await purge.purge_all(session, seeded)
    dangling = await session.scalar(
        select(func.count()).select_from(AuditLog).where(AuditLog.receipt_id.is_not(None))
    )
    assert dangling == 0


@pytest.mark.asyncio
async def test_purge_itself_is_audited_with_counts(session, seeded):
    await purge.purge_all(session, seeded)
    entry = await session.scalar(select(AuditLog).where(AuditLog.action == "purge_all"))
    assert entry is not None
    assert entry.actor_id == seeded.id
    assert entry.old_value == {"receipts": 3, "expenses": 3}


@pytest.mark.asyncio
async def test_receipt_images_are_deleted(session, seeded, tmp_path):
    paths = [tmp_path / f"receipt_{i}.jpg" for i in (1, 2, 3)]
    assert all(p.exists() for p in paths)
    result = await purge.purge_all(session, seeded)
    assert result.files_deleted == 3
    assert not any(p.exists() for p in paths)


@pytest.mark.asyncio
async def test_already_missing_file_is_not_an_error(session, seeded, tmp_path):
    (tmp_path / "receipt_2.jpg").unlink()
    result = await purge.purge_all(session, seeded)
    assert result.files_failed == 0
    assert result.files_deleted == 2


@pytest.mark.asyncio
async def test_purge_on_empty_db_is_harmless(session):
    admin = Personnel(telegram_user_id=1, name="Ismet", role=Role.admin)
    session.add(admin)
    await session.commit()
    result = await purge.purge_all(session, admin)
    assert result.receipts == 0 and result.files_deleted == 0


@pytest.mark.asyncio
async def test_sheets_untouched_when_disabled(session, seeded):
    result = await purge.purge_all(session, seeded)
    assert result.sheets_cleared is False
    assert result.sheets_error is None
