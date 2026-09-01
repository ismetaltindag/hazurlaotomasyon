"""Tüm gider kayıtlarını silme — geri dönüşü yok, iki adımlı onayla çağrılır.

Kapsam kararları:

- **Silinen:** gider kayıtları, fişler, diskteki fiş görüntüleri, Sheets satırları.
- **Korunan:** personel, kategoriler, tedarikçiler ve **denetim kaydı**
  (`audit_log`). Audit log'un varlık sebebi değiştirilemez geçmiş tutmak; onu
  da silen bir "temizle" komutu kendi izini yok ederdi. Bunun yerine satırların
  `receipt_id` alanı NULL'lanır (artık olmayan fişe FK kalmasın diye) ve
  silme işleminin kendisi audit'e yazılır.
- Dosyalar **DB commit'inden sonra** silinir: veritabanı işlemi patlarsa
  görüntüler yerinde kalır, tersi telafi edilemez.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    AuditLog,
    DailyIncome,
    ExpenseRecord,
    LineItem,
    Personnel,
    Receipt,
    SupplierMergeSuggestion,
)
from app.services import sheets

logger = logging.getLogger(__name__)


@dataclass
class PurgeCounts:
    receipts: int
    expenses: int

    @property
    def is_empty(self) -> bool:
        return self.receipts == 0 and self.expenses == 0


@dataclass
class PurgeResult:
    receipts: int
    expenses: int
    files_deleted: int
    files_failed: int
    sheets_cleared: bool
    sheets_error: str | None


async def counts(session: AsyncSession) -> PurgeCounts:
    """Silinecek kayıt sayıları — onay ekranında gösterilir."""
    return PurgeCounts(
        receipts=await session.scalar(select(func.count()).select_from(Receipt)) or 0,
        expenses=await session.scalar(select(func.count()).select_from(ExpenseRecord)) or 0,
    )


async def purge_all(session: AsyncSession, actor: Personnel) -> PurgeResult:
    """Tüm fiş ve gider kayıtlarını siler. Geri alınamaz."""
    before = await counts(session)

    paths = [
        p
        for p in (await session.scalars(select(Receipt.file_path))).all()
        if p
    ]

    # Denetim izini koru, ama silinen fişlere işaret etmesin
    await session.execute(
        update(AuditLog).where(AuditLog.receipt_id.is_not(None)).values(receipt_id=None)
    )
    await session.execute(delete(ExpenseRecord))
    await session.execute(delete(Receipt))
    session.add(
        AuditLog(
            actor_id=actor.id,
            action="purge_all",
            receipt_id=None,
            old_value={"receipts": before.receipts, "expenses": before.expenses},
            new_value={"receipts": 0, "expenses": 0},
        )
    )
    await session.commit()

    # DB temizlendikten sonra diskteki görüntüler
    deleted = failed = 0
    for path in paths:
        try:
            os.remove(path)
            deleted += 1
        except FileNotFoundError:
            pass  # zaten yok — hata değil
        except OSError:
            logger.warning("Fiş görüntüsü silinemedi: %s", path)
            failed += 1

    # Sheets yansımasını da boşalt (başlık satırı kalır)
    sheets_cleared = False
    sheets_error = None
    if sheets.is_enabled():
        try:
            await sheets.resync_all(session)  # DB boş -> tablo boşalır
            sheets_cleared = True
        except sheets.SheetsError as exc:
            sheets_error = str(exc)

    return PurgeResult(
        receipts=before.receipts,
        expenses=before.expenses,
        files_deleted=deleted,
        files_failed=failed,
        sheets_cleared=sheets_cleared,
        sheets_error=sheets_error,
    )


# --------------------------------------------------------------------------- #
# Tarih kapsamlı silme (arşivle ve temizle)
# --------------------------------------------------------------------------- #
@dataclass
class ScopedPurgeResult:
    receipts: int
    files_deleted: int
    files_failed: int
    sheets_error: str | None = None


async def purge_receipts(
    session: AsyncSession,
    receipt_ids: list[int],
    actor: Personnel,
    *,
    reason: str,
) -> ScopedPurgeResult:
    """Verilen fişleri ve bağlı her şeyi siler. Geri alınamaz.

    `purge_all` ile aynı kurallar: personel/kategori/tedarikçi ve denetim kaydı
    korunuyor, audit satırlarının `receipt_id`'si NULL'lanıyor, dosyalar DB
    commit'inden **sonra** siliniyor (DB patlarsa görüntüler yerinde kalır;
    tersi telafi edilemez).

    Silme sırası FK zincirine göre: satır kalemleri → gider/gelir kayıtları →
    fişler. `line_items` şemada CASCADE ama açıkça siliyoruz: SQLite'ta
    `PRAGMA foreign_keys` kapalıysa cascade hiç çalışmıyor ve satırlar öksüz
    kalıyor.
    """
    if not receipt_ids:
        return ScopedPurgeResult(receipts=0, files_deleted=0, files_failed=0)

    ids = list(receipt_ids)
    paths = [
        p
        for p in (
            await session.scalars(
                select(Receipt.file_path).where(Receipt.id.in_(ids))
            )
        ).all()
        if p
    ]

    # Denetim izi ve birleştirme kararları duruyor, ama olmayan fişe işaret
    # etmiyor.
    await session.execute(
        update(AuditLog).where(AuditLog.receipt_id.in_(ids)).values(receipt_id=None)
    )
    await session.execute(
        update(SupplierMergeSuggestion)
        .where(SupplierMergeSuggestion.receipt_id.in_(ids))
        .values(receipt_id=None)
    )
    await session.execute(delete(LineItem).where(LineItem.receipt_id.in_(ids)))
    await session.execute(delete(ExpenseRecord).where(ExpenseRecord.receipt_id.in_(ids)))
    await session.execute(delete(DailyIncome).where(DailyIncome.receipt_id.in_(ids)))
    await session.execute(delete(Receipt).where(Receipt.id.in_(ids)))

    session.add(
        AuditLog(
            actor_id=actor.id,
            action="purge_scoped",
            receipt_id=None,
            old_value={"receipt_ids": ids, "count": len(ids)},
            new_value={"reason": reason},
        )
    )
    await session.commit()

    deleted = failed = 0
    for path in paths:
        try:
            os.remove(path)
            deleted += 1
        except FileNotFoundError:
            pass
        except OSError:
            logger.warning("Fiş görüntüsü silinemedi: %s", path)
            failed += 1

    sheets_error = None
    if sheets.is_enabled():
        try:
            await sheets.resync_all(session)
        except sheets.SheetsError as exc:
            sheets_error = str(exc)

    return ScopedPurgeResult(
        receipts=len(ids),
        files_deleted=deleted,
        files_failed=failed,
        sheets_error=sheets_error,
    )
