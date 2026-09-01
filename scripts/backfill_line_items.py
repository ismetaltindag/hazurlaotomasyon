"""Mevcut fişlerin ürün satırlarını `line_items` tablosuna aktarır.

Satırlar baştan beri okunuyordu ama yalnızca `receipts.raw_extraction` JSON'ı
içinde duruyordu — sorgulanamaz hâldeydi. Bu betik onları tabloya taşır ve
ürün kartlarını açar.

    python scripts/backfill_line_items.py            # ne olacağını göster
    python scripts/backfill_line_items.py --uygula   # uygula

Kuru çalıştırmada işlem yapılır ve sonunda rollback edilir.
"""
from __future__ import annotations

import asyncio
import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import func, select  # noqa: E402

from app.db.models import ExpenseRecord, LineItem, Product, Receipt  # noqa: E402
from app.db.session import SessionLocal  # noqa: E402
from app.services import line_items  # noqa: E402
from app.services.units import format_quantity  # noqa: E402


async def main() -> None:
    apply = "--uygula" in sys.argv

    async with SessionLocal() as session:
        receipts = (
            await session.scalars(
                select(Receipt)
                .where(Receipt.raw_extraction.is_not(None))
                .order_by(Receipt.id)
            )
        ).all()

        print(f"\n{len(receipts)} fiş taranıyor{'' if apply else ' (KURU ÇALIŞTIRMA)'}\n")

        total_lines = 0
        no_lines: list[int] = []
        for receipt in receipts:
            expense = await session.scalar(
                select(ExpenseRecord).where(ExpenseRecord.receipt_id == receipt.id)
            )
            stored = await line_items.store(
                session,
                receipt_id=receipt.id,
                raw_extraction=receipt.raw_extraction,
                supplier_id=expense.supplier_id if expense else None,
                document_date=expense.document_date if expense else None,
                subtotal=expense.subtotal if expense else None,
                vat_total=expense.vat_total if expense else None,
                grand_total=expense.grand_total if expense else None,
            )
            if not stored:
                no_lines.append(receipt.id)
                continue
            total_lines += len(stored)
            vat_note = {
                True: "satırlar KDV DAHİL",
                False: "satırlar KDV HARİÇ",
                None: "KDV durumu belirlenemedi",
            }[stored[0].vat_included]
            print(f"Fiş #{receipt.id} — {len(stored)} satır · {vat_note}")
            for item in stored:
                price = (
                    f"{item.unit_price:,.2f} TL/{item.unit}"
                    if item.unit_price is not None
                    else "birim fiyat yok"
                )
                amount = f"{item.amount:,.2f} TL" if item.amount is not None else "—"
                print(
                    f"    {item.raw_name[:38]:<38} "
                    f"{format_quantity(item.quantity, item.unit):>12}  "
                    f"{amount:>12}  {price}"
                )

        await session.flush()

        products = (await session.scalars(select(Product))).all()
        priced = await session.scalar(
            select(func.count()).select_from(LineItem).where(
                LineItem.unit_price.is_not(None)
            )
        )

        print(f"\nToplam {total_lines} satır, {len(products)} ürün kartı açıldı.")
        print(f"Birim fiyatı hesaplanabilen satır: {priced}/{total_lines}")
        if no_lines:
            print(f"Ürün satırı okunamamış fişler: {', '.join(f'#{i}' for i in no_lines)}")

        if apply:
            await session.commit()
            print("\nUygulandı.\n")
        else:
            await session.rollback()
            print("\nHiçbir şey yazılmadı. Uygulamak için: --uygula\n")


asyncio.run(main())
