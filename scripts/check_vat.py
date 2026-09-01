"""Onaylı kayıtlarda "ara toplam + KDV = genel toplam" dengesini denetler.

Panel KDV toplamını gösterince dengesi tutmayan kayıtlar ortaya çıktı. Betik
önce sadece rapor verir; yazma yapmaz.

    python scripts/check_vat.py            # denetle (salt okuma)
    python scripts/check_vat.py --onar     # bozuk KDV'yi aritmetikle düzelt

--onar yalnızca **üç alanı da dolu** ve dengesi tutmayan kayıtlara dokunur ve
KDV'yi `genel toplam - ara toplam` yapar (tahmin değil, aritmetik). Ara toplamı
boş olan kayıtlar zaten okuma anında `reconcile_totals` ile tamamlanıyor;
onlara dokunulmaz. Her düzeltme `audit_log`'a yazılır.

Not: Google Sheets açıksa düzeltmeden sonra Telegram'dan /senkronize çalıştır —
tablo DB'nin yansıması, kendi kendine güncellenmez.
"""
from __future__ import annotations

import asyncio
import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import select  # noqa: E402

from app.core.enums import ReceiptStatus  # noqa: E402
from app.db.models import AuditLog, ExpenseRecord, Receipt  # noqa: E402
from app.db.session import SessionLocal  # noqa: E402

TOLERANCE = Decimal("0.05")


def _fmt(value: Decimal | None) -> str:
    return "—" if value is None else f"{value:,.2f}"


async def main() -> None:
    repair = "--onar" in sys.argv

    async with SessionLocal() as session:
        rows = (
            await session.execute(
                select(ExpenseRecord, Receipt)
                .join(Receipt, ExpenseRecord.receipt_id == Receipt.id)
                .where(Receipt.status == ReceiptStatus.approved)
                .order_by(ExpenseRecord.receipt_id)
            )
        ).all()

        print(f"\n{len(rows)} onaylı kayıt denetleniyor (tolerans {TOLERANCE} TL)\n")
        print(
            f"{'Fiş':>4} {'Tedarikçi':<32} {'Ara toplam':>13} "
            f"{'KDV':>18} {'Toplam':>13}  Denge"
        )
        print("-" * 104)

        broken: list[tuple[ExpenseRecord, Receipt, Decimal]] = []
        for expense, receipt in rows:
            sub, vat, grand = expense.subtotal, expense.vat_total, expense.grand_total
            if sub is None or vat is None or grand is None:
                verdict = "eksik alan (okumada tamamlanır)"
            else:
                diff = (sub + vat) - grand
                if abs(diff) <= TOLERANCE:
                    verdict = "tutuyor"
                else:
                    verdict = f"SAPMA {diff:,.2f}"
                    broken.append((expense, receipt, diff))
            print(
                f"{expense.receipt_id:>4} {(expense.supplier_name or '?')[:32]:<32} "
                f"{_fmt(sub):>13} {_fmt(vat):>18} {_fmt(grand):>13}  {verdict}"
            )

        if not broken:
            print("\nDengesi tutmayan kayıt yok.\n")
            return

        print(f"\n{len(broken)} bozuk kayıt — AI'ın ham okuduğu değerler:\n")
        for expense, receipt, _ in broken:
            raw = receipt.raw_extraction or {}
            print(f"Fiş #{expense.receipt_id} — {expense.supplier_name}")
            print(f"  model           : {receipt.model_used}")
            print(f"  subtotal_raw    : {raw.get('subtotal_raw')!r}")
            print(f"  vat_total_raw   : {raw.get('vat_total_raw')!r}")
            print(f"  grand_total_raw : {raw.get('grand_total_raw')!r}")
            print(f"  DB'deki KDV     : {_fmt(expense.vat_total)}")
            print(f"  önerilen KDV    : {_fmt(expense.grand_total - expense.subtotal)}")
            print()

        if not repair:
            print("Düzeltmek için: python scripts/check_vat.py --onar\n")
            return

        print("Düzeltiliyor…\n")
        fixed = 0
        for expense, receipt, _ in broken:
            corrected = expense.grand_total - expense.subtotal
            if corrected < 0 or corrected > expense.grand_total:
                print(
                    f"  Fiş #{expense.receipt_id}: atlandı — türetilen KDV "
                    f"({_fmt(corrected)}) mantıklı aralıkta değil, elle bakılmalı."
                )
                continue
            old = expense.vat_total
            expense.vat_total = corrected
            session.add(
                AuditLog(
                    actor_id=None,
                    action="repair_vat",
                    receipt_id=expense.receipt_id,
                    old_value={"vat_total": str(old)},
                    new_value={"vat_total": str(corrected), "reason": "grand_total - subtotal"},
                    source="script",
                )
            )
            print(f"  Fiş #{expense.receipt_id}: {_fmt(old)} -> {_fmt(corrected)}")
            fixed += 1

        await session.commit()
        print(f"\n{fixed} kayıt düzeltildi ve audit'e yazıldı.")
        print("Google Sheets açıksa Telegram'dan /senkronize çalıştır.\n")


asyncio.run(main())
