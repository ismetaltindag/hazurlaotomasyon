"""Panel API'sinin döndürdüğü özeti terminale basar — grafik çizmeden veri kontrolü.

Çalıştırma:  python scripts/dump_summary.py [donem]
Dönemler: today | week | this_month | last_month | all  (varsayılan: all)
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.db.session import SessionLocal  # noqa: E402
from app.web.api import build_summary  # noqa: E402


async def main() -> None:
    period = sys.argv[1] if len(sys.argv) > 1 else "all"
    async with SessionLocal() as session:
        data = await build_summary(session, period)

    totals = data["totals"]
    print(f"\nDönem: {data['period']['label']}")
    print(f"Kayıt: {totals['count']}   Toplam: {totals['total']['text']}")
    print(f"Ara toplam: {totals['subtotal']['text']}   KDV: {totals['vat']['text']}")
    print(f"Ortalama: {totals['average']['text']}   Tedarikçi: {totals['supplier_count']}")

    def show(title: str, items: list[dict], with_slot: bool = False) -> None:
        print(f"\n{title} ({len(items)})")
        if not items:
            print("  (boş)")
        for item in items:
            slot = f"  [renk {item['slot']}]" if with_slot else ""
            print(
                f"  {item['label'][:44]:<44} {item['amount']['text']:>16}"
                f"  {item['count']:>3} kayıt  %{item['share']:.1f}{slot}"
            )

    show("Aya göre", data["by_month"])
    show("Tedarikçiye göre", data["by_supplier"]["items"])
    show("Ödeme şekline göre", data["by_payment"], with_slot=True)
    show("Kategoriye göre", data["by_category"])
    print(f"\nSatır: {len(data['rows'])} (gösterilmeyen: {data['rows_truncated']})\n")


asyncio.run(main())
