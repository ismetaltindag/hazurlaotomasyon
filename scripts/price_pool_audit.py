"""Fiyat havuzunun denetimi — filtre ne aldı, ne bıraktı.

    python scripts/price_pool_audit.py

Üç soruyu cevaplar:

1. **Onay filtresi ne çıkardı?** Fiyat satırlarının kaç tanesi onaylanmamış
   bir belgeden geliyordu, kaç ürün bu yüzden "yeterli veri yok"a düştü.
2. **Mükerrer kopyaların etkisi ne?** Aynı belge (tedarikçi + tarih + tutar)
   birden çok kez kayıtlıysa, o satırlar fiyat havuzunu nasıl bozuyor.
3. **Hangi ürünlerin ortalaması mükerrer temizliğinde değişir?**

Betik **hiçbir şey yazmaz**, yalnızca okur ve rapor eder.

Mükerrer tespiti burada geçici ve kaba: `supplier_id + belge tarihi + genel
toplam`. Asıl semantik mükerrer kontrolü ayrı bir adım (belge no da devreye
girecek); bu betik o adım gelene kadar hasarı **ölçmeye** yarıyor.
"""
from __future__ import annotations

import asyncio
import sys
from collections import defaultdict
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import func, select  # noqa: E402

from app.core.enums import ReceiptStatus  # noqa: E402
from app.db.models import LineItem, Product, Receipt  # noqa: E402
from app.db.session import SessionLocal  # noqa: E402
from app.services import health  # noqa: E402
from app.services import pricing  # noqa: E402
from app.services.report import money  # noqa: E402

# Onay filtresi HARİÇ, eski tanımdaki koşullar. "Filtre ne çıkardı" sorusunu
# ancak eski tanımı da hesaplayarak cevaplayabiliyoruz.
LEGACY_FILTERS = [
    LineItem.product_id.is_not(None),
    LineItem.unit_price.is_not(None),
    LineItem.quantity.is_not(None),
    LineItem.quantity > 0,
    LineItem.amount.is_not(None),
]


def _weighted(rows: list[tuple[Decimal, Decimal]]) -> Decimal | None:
    """Miktar ağırlıklı ortalama: toplam tutar / toplam miktar."""
    amount = sum((a for a, _ in rows), Decimal("0"))
    quantity = sum((q for _, q in rows), Decimal("0"))
    if quantity <= 0:
        return None
    return (amount / quantity).quantize(Decimal("0.0001"))


async def _duplicate_receipt_ids(session) -> tuple[set[int], Decimal, Decimal]:
    """Mükerrer grupların 'fazlalık' fişleri + toplam ve fazlalık tutarı.

    Tanım `services/health.py`'den geliyor — panelin "veri sağlığı" kartıyla
    aynı ölçüm. İki yerde iki farklı "mükerrer" tanımı, iki farklı sayı demek.
    """
    result = await health.data_health(session)
    extra = {
        receipt_id for group in result.duplicate_groups for receipt_id in group.extra_ids
    }
    return extra, result.total_amount, result.duplicate_amount


async def main() -> None:
    async with SessionLocal() as session:
        # ---------------- 1. Onay filtresinin etkisi ---------------------- #
        legacy = (
            await session.execute(
                select(
                    LineItem.id,
                    LineItem.product_id,
                    LineItem.amount,
                    LineItem.quantity,
                    LineItem.receipt_id,
                    Receipt.status,
                )
                .join(Receipt, Receipt.id == LineItem.receipt_id)
                .where(*LEGACY_FILTERS)
            )
        ).all()

        by_status: dict[str, int] = defaultdict(int)
        for _, _, _, _, _, status in legacy:
            by_status[status.value] += 1

        kept = [row for row in legacy if row[5] == ReceiptStatus.approved]
        dropped = [row for row in legacy if row[5] != ReceiptStatus.approved]

        products_legacy = {row[1] for row in legacy}
        products_now = {row[1] for row in kept}
        lost_products = products_legacy - products_now

        print()
        print("=" * 74)
        print("1. ONAY FİLTRESİNİN ETKİSİ")
        print("=" * 74)
        print(f"Eski tanımdaki fiyat satırı        : {len(legacy)}")
        print(f"Yeni tanımda kalan (approved)      : {len(kept)}")
        print(f"Havuzdan çıkan                     : {len(dropped)}")
        print()
        print("Satırların geldiği belge durumları:")
        for status, count in sorted(by_status.items(), key=lambda x: -x[1]):
            mark = "  (havuzda)" if status == "approved" else "  (ÇIKTI)"
            print(f"  {status:<24} {count:>4}{mark}")
        print()
        print(f"Fiyatı olan ürün: {len(products_legacy)} -> {len(products_now)}")
        if lost_products:
            names = (
                await session.execute(
                    select(Product.name).where(Product.id.in_(lost_products))
                )
            ).scalars().all()
            print(f"'Yeterli veri yok'a düşen {len(lost_products)} ürün:")
            for name in sorted(names):
                print(f"  - {name}")
        else:
            print("'Yeterli veri yok'a düşen ürün: yok")

        # ---------------- 2. Mükerrer kopyaların etkisi -------------------- #
        extra, total, extra_total = await _duplicate_receipt_ids(session)

        print()
        print("=" * 74)
        print("2. MÜKERRER KOPYALARIN ETKİSİ (onay filtresi bunu ÇÖZMEZ)")
        print("=" * 74)
        print(f"Fazlalık fiş sayısı                : {len(extra)}  {sorted(extra)}")
        print(f"Kayıtlı gider toplamı              : {money(total)}")
        share = (extra_total / total * 100) if total else Decimal("0")
        print(f"Fazlalıktan gelen                  : {money(extra_total)}  (%{share:.1f})")

        dup_rows = [row for row in kept if row[4] in extra]
        print(f"Fiyat havuzundaki fazlalık satır   : {len(dup_rows)} / {len(kept)}")

        # ---------------- 3. Ortalamalara etkisi --------------------------- #
        per_product: dict[int, list] = defaultdict(list)
        per_product_dedup: dict[int, list] = defaultdict(list)
        for _, product_id, amount, quantity, receipt_id, _ in kept:
            pair = (Decimal(str(amount)), Decimal(str(quantity)))
            per_product[product_id].append(pair)
            if receipt_id not in extra:
                per_product_dedup[product_id].append(pair)

        names = dict(
            (
                await session.execute(
                    select(Product.id, Product.name).where(
                        Product.id.in_(per_product or {-1})
                    )
                )
            ).all()
        )

        changed, vanished = [], []
        for product_id, rows in per_product.items():
            now = _weighted(rows)
            dedup = _weighted(per_product_dedup.get(product_id, []))
            if dedup is None:
                vanished.append((names.get(product_id, "?"), now, len(rows)))
            elif now is not None and abs(now - dedup) > Decimal("0.005"):
                changed.append((names.get(product_id, "?"), now, dedup))

        print()
        print("=" * 74)
        print("3. MÜKERRER TEMİZLİĞİ ORTALAMALARI NASIL DEĞİŞTİRİRDİ")
        print("=" * 74)
        print(f"Havuzdaki ürün                     : {len(per_product)}")
        print(f"Ortalaması değişen                 : {len(changed)}")
        for name, now, dedup in sorted(changed):
            delta = (dedup - now) / now * 100 if now else Decimal("0")
            print(f"  {name[:44]:<44} {now:>12} -> {dedup:>12}  (%{delta:+.1f})")
        if not changed:
            print("  (birebir kopya miktar ağırlıklı ortalamayı kaydırmıyor:")
            print("   pay ve payda aynı oranda büyüyor. Bozduğu şey ortalama")
            print("   değil, harcama toplamı ve alış sayısı.)")

        print()
        print(f"Fiyatı TAMAMEN kaybolacak ürün     : {len(vanished)}")
        for name, now, count in sorted(vanished):
            print(f"  {name[:44]:<44} {now:>12}  ({count} satır, hepsi fazlalıkta)")
        if vanished:
            print()
            print("  UYARI: bu ürünlerin satırları yalnızca 'fazlalık' sayılan")
            print("  kopyalarda okunmuş. Mükerrer temizliğinde hangi kopyanın")
            print("  korunacağı, satır kalemi en zengin okunan kopya olmalı —")
            print("  'en küçük id kalsın' kuralı bu fiyatları çöpe atardı.")
        print()


if __name__ == "__main__":
    asyncio.run(main())
