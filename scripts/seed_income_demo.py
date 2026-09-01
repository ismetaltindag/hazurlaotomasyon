"""Gelir tarafını gerçek veritabanında görebilmek için örnek Z raporu ekler.

Panelin gelir kartlarını ve Gelirler sekmesini gözle doğrulamak için gerekli:
`daily_incomes` boşken kartlar (doğru biçimde) "gün sonu girilmemiş" diyor ve
sayı yolları hiç çalışmıyor.

    python scripts/seed_income_demo.py          # ekle
    python scripts/seed_income_demo.py --sil    # geri al

Eklenen kayıtların `z_number`'ı "DEMO-" ile başlıyor; silme yalnızca onları
hedefliyor, gerçek kayda dokunmuyor.
"""
from __future__ import annotations

import asyncio
import sys
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from sqlalchemy import select  # noqa: E402

from app.core.enums import ReceiptKind, ReceiptStatus, Role  # noqa: E402
from app.db.models import DailyIncome, Personnel, Receipt  # noqa: E402
from app.db.session import SessionLocal  # noqa: E402

PREFIX = "DEMO-"

# Gerçek verideki gider ayı Temmuz–Ağustos 2026; ciroyu oraya koyuyoruz ki
# gider/ciro oranı ve brüt kâr anlamlı çıksın. Bir gün bilerek atlanıyor
# (eksik gün uyarısı görünsün) ve bir günün kırılımı bilerek tutmuyor.
ROWS: list[tuple[date, str, str, str | None, str | None, str | None, int | None]] = [
    (date(2026, 8, 24), "18450.75", "1677.34", "6200.00", "11050.75", "1200.00", 143),
    (date(2026, 8, 25), "12300.00", "1118.18", "4100.00", "8200.00", None, 98),
    (date(2026, 8, 26), "21870.40", "1988.22", "7300.40", "13070.00", "1500.00", 167),
    # 27 Ağustos bilerek YOK — "gelir girilmemiş gün" uyarısı için
    (date(2026, 8, 28), "9800.00", "890.91", "3000.00", None, None, 71),
    (date(2026, 8, 29), "24500.00", "2227.27", "8000.00", "15000.00", "1500.00", 189),
]


async def add() -> None:
    async with SessionLocal() as session:
        person = await session.scalar(
            select(Personnel).where(Personnel.role.in_([Role.admin, Role.manager]))
        )
        if person is None:
            print("Yönetici/admin personel yok; önce botu bir kez çalıştırın.")
            return

        for day, gross, vat, cash, card, meal, tickets in ROWS:
            receipt = Receipt(
                uploader_id=person.id,
                status=ReceiptStatus.approved,
                kind=ReceiptKind.income,
                mime_type="image/jpeg",
            )
            session.add(receipt)
            await session.flush()
            session.add(
                DailyIncome(
                    receipt_id=receipt.id,
                    report_date=datetime.combine(day, time.min, tzinfo=timezone.utc),
                    z_number=f"{PREFIX}{day:%d%m}",
                    gross_total=Decimal(gross),
                    vat_total=Decimal(vat),
                    subtotal=Decimal(gross) - Decimal(vat),
                    cash_total=Decimal(cash) if cash else None,
                    card_total=Decimal(card) if card else None,
                    meal_card_total=Decimal(meal) if meal else None,
                    ticket_count=tickets,
                    approved_by_id=person.id,
                    approved_at=datetime.now(timezone.utc),
                )
            )
            print(f"  + {day:%d.%m.%Y}  {gross} TL")
        await session.commit()
    print(f"{len(ROWS)} gün sonu raporu eklendi (27 Ağustos bilerek eksik).")


async def remove() -> None:
    async with SessionLocal() as session:
        rows = list(
            await session.scalars(
                select(DailyIncome).where(DailyIncome.z_number.like(f"{PREFIX}%"))
            )
        )
        for record in rows:
            receipt = await session.get(Receipt, record.receipt_id)
            await session.delete(record)
            if receipt is not None:
                await session.delete(receipt)
        await session.commit()
    print(f"{len(rows)} demo kaydı silindi.")


if __name__ == "__main__":
    asyncio.run(remove() if "--sil" in sys.argv else add())
