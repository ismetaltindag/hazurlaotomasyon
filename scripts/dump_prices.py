"""Ürün fiyat listesini terminale basar — reçete maliyetinin gireceği veri.

    python scripts/dump_prices.py [donem]
Dönemler: today | week | this_month | last_month | all  (varsayılan: all)
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.db.session import SessionLocal  # noqa: E402
from app.services import pricing  # noqa: E402
from app.services.report import money, period_range  # noqa: E402
from app.services.units import format_quantity  # noqa: E402

SOURCE_LABEL = {
    "donem": "",
    "donem_disi": "  ⚠ dönem dışı fiyat",
    "yok": "  ⚠ fiyat yok",
}


async def main() -> None:
    period = sys.argv[1] if len(sys.argv) > 1 else "all"
    start, end, label = period_range(period)

    async with SessionLocal() as session:
        prices = await pricing.price_list(session, start=start, end=end)

    print(f"\nDönem: {label}   ({len(prices)} ürün kartı)\n")
    print(f"{'Ürün':<40} {'Birim fiyat':>16} {'Alış':>5} {'Toplam':>14}  {'Miktar':>12}")
    print("-" * 100)
    for p in prices:
        price = money(p.price) if p.price is not None else "—"
        print(
            f"{p.name[:40]:<40} {price:>16} {p.purchases:>5} "
            f"{money(p.total_amount):>14}  "
            f"{format_quantity(p.total_quantity, p.unit):>12}"
            f"{SOURCE_LABEL.get(p.source, '')}"
        )

    outside = [p for p in prices if p.source == "donem_disi"]
    if outside:
        print(
            f"\n{len(outside)} üründe bu dönemde alış yok; fiyat dönem dışındaki "
            "en son alıştan alındı."
        )
        for p in outside[:5]:
            when = p.last.document_date.date() if p.last and p.last.document_date else "?"
            print(f"  {p.name[:44]:<44} son alış: {when}")
    print()


asyncio.run(main())
