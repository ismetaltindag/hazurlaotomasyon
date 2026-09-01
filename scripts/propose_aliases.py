"""Reçetede eşleşmeyen malzemeler için takma ad önerisi üretir ve uygular.

İki adım:

    python scripts/propose_aliases.py            # oneriler.txt dosyasını yazar
    # dosyayı aç, düzelt
    python scripts/propose_aliases.py --uygula   # dosyadaki eşlemeleri işler

Neden dosya: eşleşmeyen 30+ adı tek tek sormak işkence, otomatik birleştirmek
ise tehlikeli ("KIL BİBER" tatlı mı acı mı?). Dosya ikisinin ortası — hepsini
bir ekranda görüp düzeltirsin, karar yine senin.

Dosya biçimi:

    REÇETEDEKİ AD => ÜRÜN KARTI ADI      # eşle
    REÇETEDEKİ AD => YENİ                # yeni ürün kartı aç
    # REÇETEDEKİ AD => ...               # şimdilik atla
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import func, select  # noqa: E402

from app.db.models import Product, ProductAlias, RecipeItem  # noqa: E402
from app.db.session import SessionLocal  # noqa: E402
from app.services.product import normalize_product_name  # noqa: E402
from app.services.supplier import similarity  # noqa: E402

OUTPUT = Path(__file__).resolve().parent.parent / "malzeme_eslemeleri.txt"
ARROW = "=>"
NEW_MARKER = "YENİ"


async def _unmatched(session) -> list[tuple[str, int]]:
    rows = (
        await session.execute(
            select(RecipeItem.raw_name, func.count(RecipeItem.id))
            .where(RecipeItem.product_id.is_(None), RecipeItem.sub_recipe_id.is_(None))
            .group_by(RecipeItem.raw_name)
            .order_by(func.count(RecipeItem.id).desc(), RecipeItem.raw_name)
        )
    ).all()
    return [(name, count) for name, count in rows]


async def generate() -> None:
    async with SessionLocal() as session:
        unmatched = await _unmatched(session)
        products = (
            await session.scalars(
                select(Product).where(Product.merged_into_id.is_(None))
            )
        ).all()

    if not unmatched:
        print("\nEşleşmeyen malzeme yok. 🎉\n")
        return

    by_normalized = {p.normalized_name: p.name for p in products}
    pool = list(by_normalized)

    lines = [
        "# Reçete malzemesi -> ürün kartı eşlemeleri",
        "#",
        "# Sağ tarafı düzelt, sonra:  python scripts/propose_aliases.py --uygula",
        f"#   AD {ARROW} ÜRÜN KARTI ADI   -> bu ürüne bağla (takma ad olarak öğrenilir)",
        f"#   AD {ARROW} {NEW_MARKER}              -> yeni ürün kartı aç",
        "#   satır başına # koy      -> şimdilik atla",
        "#",
        "# Öneriler benzerliğe göre dolduruldu; DOĞRULAMADAN uygulama.",
        "",
    ]

    for name, count in unmatched:
        normalized = normalize_product_name(name)
        scored = sorted(
            ((similarity(normalized, candidate), candidate) for candidate in pool),
            reverse=True,
        )
        best = [by_normalized[c] for score, c in scored[:3] if score >= 0.55]
        suggestion = best[0] if best and scored[0][0] >= 0.75 else NEW_MARKER
        others = ", ".join(best[1:]) if len(best) > 1 else ""

        lines.append(f"# {name}  ({count} satırda kullanılıyor)")
        if others:
            lines.append(f"#   diğer adaylar: {others}")
        lines.append(f"{name} {ARROW} {suggestion}")
        lines.append("")

    OUTPUT.write_text("\n".join(lines), encoding="utf-8")
    print(f"\n{len(unmatched)} eşleşmeyen malzeme için öneri yazıldı:")
    print(f"  {OUTPUT}")
    print("\nDosyayı aç, sağ tarafları kontrol et, sonra:")
    print("  python scripts/propose_aliases.py --uygula\n")


async def apply() -> None:
    if not OUTPUT.exists():
        print(f"\n{OUTPUT.name} yok. Önce önerileri üret:")
        print("  python scripts/propose_aliases.py\n")
        return

    mapping: list[tuple[str, str]] = []
    for raw_line in OUTPUT.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or ARROW not in line:
            continue
        left, right = line.split(ARROW, 1)
        left, right = left.strip(), right.strip()
        if left and right:
            mapping.append((left, right))

    if not mapping:
        print("\nDosyada uygulanacak eşleme yok.\n")
        return

    async with SessionLocal() as session:
        products = {
            p.normalized_name: p
            for p in (
                await session.scalars(
                    select(Product).where(Product.merged_into_id.is_(None))
                )
            ).all()
        }

        linked = created = skipped = 0
        for recipe_name, target in mapping:
            normalized_recipe = normalize_product_name(recipe_name)

            if target.upper() == NEW_MARKER:
                product = products.get(normalized_recipe)
                if product is None:
                    product = Product(
                        name=recipe_name, normalized_name=normalized_recipe
                    )
                    session.add(product)
                    await session.flush()
                    products[normalized_recipe] = product
                    created += 1
            else:
                product = products.get(normalize_product_name(target))
                if product is None:
                    print(f"  ⚠ atlandı — ürün kartı bulunamadı: “{target}”")
                    skipped += 1
                    continue
                # Bu yazımı öğren ki bir daha sorulmasın
                exists = await session.scalar(
                    select(ProductAlias).where(
                        ProductAlias.normalized_name == normalized_recipe
                    )
                )
                if exists is None and normalized_recipe != product.normalized_name:
                    session.add(
                        ProductAlias(
                            product_id=product.id,
                            raw_name=recipe_name,
                            normalized_name=normalized_recipe,
                        )
                    )

            result = await session.execute(
                select(RecipeItem).where(
                    RecipeItem.raw_name == recipe_name,
                    RecipeItem.product_id.is_(None),
                )
            )
            for item in result.scalars().all():
                item.product_id = product.id
                if not product.base_unit:
                    product.base_unit = item.unit
                linked += 1

        await session.commit()

    print(f"\n{linked} reçete satırı bağlandı.")
    print(f"{created} yeni ürün kartı açıldı.")
    if skipped:
        print(f"{skipped} satır atlandı (hedef ürün bulunamadı).")
    print()


asyncio.run(apply() if "--uygula" in sys.argv else generate())
