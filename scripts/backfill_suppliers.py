"""Mevcut gider kayıtlarını tedarikçi kimliğine bağlar.

Tedarikçi çözümlemesi bu sürümde eklendi; ondan önceki kayıtlarda
`supplier_id` boş ve `tax_number` hiç saklanmamış. Bu betik ikisini de
geriye dönük doldurur.

    python scripts/backfill_suppliers.py            # ne olacağını göster (yazmaz)
    python scripts/backfill_suppliers.py --uygula   # uygula

Kuru çalıştırmada işlem gerçekten yapılır ama sonunda **rollback** edilir —
böylece rapor "olacak" değil "olan"ı gösterir, tahmin değil.

Kayıtlar belge tarihine göre işlenir: bir firmanın ilk görülen yazımı kanonik
ad olur, sonrakiler alias'a düşer.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import func, select  # noqa: E402

from app.db.models import (  # noqa: E402
    ExpenseRecord,
    Receipt,
    Supplier,
    SupplierAlias,
    SupplierMergeSuggestion,
)
from app.db.session import SessionLocal  # noqa: E402
from app.services import supplier_registry as registry  # noqa: E402
from app.services.supplier import normalize_tax_number  # noqa: E402

MATCH_LABEL = {
    "tax_number": "vergi no",
    "normalized": "normalize ad",
    "alias": "bilinen yazım",
    "sort_key": "sözcük sırası",
    "new": "YENİ tedarikçi",
    "yok": "ad okunamadı",
}


async def main() -> None:
    apply = "--uygula" in sys.argv

    async with SessionLocal() as session:
        rows = (
            await session.execute(
                select(ExpenseRecord)
                .where(ExpenseRecord.supplier_id.is_(None))
                .order_by(
                    func.coalesce(
                        ExpenseRecord.document_date, ExpenseRecord.created_at
                    ),
                    ExpenseRecord.receipt_id,
                )
            )
        ).scalars().all()

        if not rows:
            print("\nBağlanacak kayıt yok — hepsinde supplier_id dolu.\n")
            return

        print(f"\n{len(rows)} kayıt işleniyor{'' if apply else ' (KURU ÇALIŞTIRMA)'}\n")
        print(f"{'Fiş':>4}  {'Tedarikçi':<44} {'Eşleşme':<16} Vergi no")
        print("-" * 92)

        for expense in rows:
            # Vergi no o dönemde saklanmıyordu ama modelin ham çıktısında var.
            receipt = await session.get(Receipt, expense.receipt_id)
            raw = (receipt.raw_extraction or {}) if receipt else {}
            tax = normalize_tax_number(raw.get("tax_number"))
            if tax and not expense.tax_number:
                expense.tax_number = tax

            resolution = await registry.resolve(
                session,
                raw_name=expense.supplier_name,
                tax_number=tax,
                document_date=expense.document_date,
                receipt_id=expense.receipt_id,
            )
            if resolution.supplier is not None:
                expense.supplier_id = resolution.supplier.id

            print(
                f"{expense.receipt_id:>4}  {(expense.supplier_name or '?')[:44]:<44} "
                f"{MATCH_LABEL.get(resolution.matched_by, resolution.matched_by):<16} "
                f"{tax or '—'}"
            )

        await session.flush()

        suppliers = (
            await session.scalars(
                select(Supplier).where(Supplier.merged_into_id.is_(None))
            )
        ).all()
        aliases = (await session.scalars(select(SupplierAlias))).all()
        suggestions = (
            await session.scalars(
                select(SupplierMergeSuggestion).where(
                    SupplierMergeSuggestion.status == "pending"
                )
            )
        ).all()

        print(f"\nSonuç: {len(suppliers)} tedarikçi, {len(aliases)} bilinen yazım")
        for s in sorted(suppliers, key=lambda x: x.name):
            print(f"  #{s.id:<3} {s.name[:60]:<60} {s.transaction_count} kayıt")

        if suggestions:
            print(f"\n{len(suggestions)} tedarikçi sorusu yöneticiyi bekliyor:")
            for sug in suggestions:
                source = await session.get(Supplier, sug.source_supplier_id)
                candidate = await session.get(Supplier, sug.candidate_supplier_id)
                percent = round(float(sug.score) * 100)
                print(f"  %{percent}  “{source.name[:34]}”  ~  “{candidate.name[:34]}”")
            print(
                "\n  Bunlar Telegram'da sorulmaz (geçmiş kayıtlar için bildirim "
                "gönderilmiyor);\n  panelden ya da yeni bir fiş geldiğinde karara bağlanır."
            )

        if apply:
            await session.commit()
            print("\nUygulandı.\n")
        else:
            await session.rollback()
            print("\nHiçbir şey yazılmadı. Uygulamak için: --uygula\n")


asyncio.run(main())
