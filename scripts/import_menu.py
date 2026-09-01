"""Mutfak menü Excel'ini sisteme aktarır.

    python scripts/import_menu.py "C:\\yol\\MENU RECIPE1.xlsx"            # kuru
    python scripts/import_menu.py "C:\\yol\\MENU RECIPE1.xlsx" --uygula   # yaz

Kuru çalıştırmada hiçbir şey yazılmaz; ne olacağı ve **neyin eşleşmediği**
raporlanır. Eşleşmeyen malzeme genelde yazım farkıdır (ZEYTİNYAĞ /
ZEYTİNYAĞI); rapor en yakın adayları da gösterir ki Excel düzeltilebilsin.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import select  # noqa: E402

from app.core.enums import RecipeType  # noqa: E402
from app.db.models import Category, Product, Recipe, RecipeItem  # noqa: E402
from app.db.session import SessionLocal  # noqa: E402
from app.services import menu_import  # noqa: E402
from app.services.product import normalize_product_name  # noqa: E402
from app.services.supplier import similarity  # noqa: E402
from app.services.units import format_quantity  # noqa: E402

# Menü bölümü -> reçete türü. "İçecekler" bar tarafı sayılır.
SECTION_TYPE = {
    "İÇECEKLER": RecipeType.cocktail,
}


def _closest(name: str, pool: list[str], limit: int = 2) -> list[str]:
    normalized = normalize_product_name(name)
    scored = sorted(
        ((similarity(normalized, candidate), candidate) for candidate in pool),
        reverse=True,
    )
    return [candidate for score, candidate in scored[:limit] if score >= 0.6]


async def main() -> None:
    if len(sys.argv) < 2:
        print(__doc__)
        raise SystemExit(1)
    path = Path(sys.argv[1])
    apply = "--uygula" in sys.argv
    if not path.exists():
        print(f"Dosya bulunamadı: {path}")
        raise SystemExit(1)

    data = menu_import.read(path)
    print(f"\nDosya: {path.name}")
    print(f"Ana listelerden {len(data.products)} malzeme, "
          f"{len(data.recipes)} reçete okundu.")
    for warning in data.warnings:
        print(f"  ⚠ {warning}")

    async with SessionLocal() as session:
        categories = {
            code: cid
            for code, cid in (
                await session.execute(select(Category.code, Category.id))
            ).all()
        }

        # --- Ürün kartları ------------------------------------------------- #
        existing = {
            p.normalized_name: p
            for p in (
                await session.scalars(
                    select(Product).where(Product.merged_into_id.is_(None))
                )
            ).all()
        }
        created_products = 0
        for normalized, (display, category_code) in sorted(data.products.items()):
            if normalized in existing:
                continue
            product = Product(
                name=display,
                normalized_name=normalized,
                category_id=categories.get(category_code),
            )
            session.add(product)
            existing[normalized] = product
            created_products += 1
        await session.flush()

        print(f"\nÜrün kartı: {created_products} yeni, "
              f"{len(existing) - created_products} zaten vardı.")

        # --- Reçeteler ------------------------------------------------------ #
        pool = list(existing.keys())
        unmatched: dict[str, list[str]] = {}
        quantity_problems: list[str] = []
        created_recipes = 0
        linked = 0

        for imported in data.recipes:
            normalized_name = normalize_product_name(imported.name)
            recipe = await session.scalar(
                select(Recipe).where(Recipe.normalized_name == normalized_name)
            )
            if recipe is None:
                recipe = Recipe(name=imported.name, normalized_name=normalized_name)
                session.add(recipe)
                created_recipes += 1
            else:
                for old in (
                    await session.scalars(
                        select(RecipeItem).where(RecipeItem.recipe_id == recipe.id)
                    )
                ).all():
                    await session.delete(old)

            recipe.name = imported.name
            recipe.recipe_type = SECTION_TYPE.get(
                imported.section.upper(), RecipeType.dish
            )
            # Reçetedeki miktarlar "1 PAX" — tek porsiyon.
            recipe.portions = 1
            recipe.notes = (
                f"{imported.section}"
                + (f" · porsiyon {imported.portion_note}" if imported.portion_note else "")
            )
            recipe.is_active = True
            await session.flush()

            for warning in imported.warnings:
                quantity_problems.append(f"{imported.name}: {warning}")

            for line_no, item in enumerate(imported.items, start=1):
                normalized_item = normalize_product_name(item.raw_name)
                product = existing.get(normalized_item)
                if product is None:
                    unmatched.setdefault(item.raw_name, []).append(imported.name)
                else:
                    linked += 1
                    if not product.base_unit:
                        product.base_unit = item.unit
                session.add(
                    RecipeItem(
                        recipe_id=recipe.id,
                        line_no=line_no,
                        product_id=product.id if product else None,
                        raw_name=item.raw_name[:256],
                        quantity=item.quantity,
                        unit=item.unit,
                        waste_percent=0,
                        note=item.note,
                    )
                )

        await session.flush()

        # --- Rapor ----------------------------------------------------------- #
        print(f"Reçete: {created_recipes} yeni, "
              f"{len(data.recipes) - created_recipes} güncellendi.")
        print(f"Malzeme satırı: {linked} eşleşti, {len(unmatched)} farklı ad eşleşmedi.")

        if quantity_problems:
            print(f"\nMiktarı okunamayan {len(quantity_problems)} satır:")
            for problem in quantity_problems[:15]:
                print(f"  • {problem}")

        if unmatched:
            print(f"\nAna listede bulunamayan {len(unmatched)} malzeme "
                  "(çoğu yazım farkı — Excel'de düzeltilirse eşleşir):")
            for name in sorted(unmatched):
                suggestions = _closest(name, pool)
                used_in = unmatched[name]
                hint = f"   ≈ {', '.join(suggestions)}" if suggestions else ""
                print(f"  • {name:<32} ({len(used_in)} reçetede){hint}")

        print("\nÖrnek reçeteler:")
        for imported in data.recipes[:3]:
            print(f"\n  {imported.name}  [{imported.section}]")
            for item in imported.items:
                print(f"      {item.raw_name[:34]:<34} "
                      f"{format_quantity(item.quantity, item.unit):>10}")

        if apply:
            await session.commit()
            print("\nUygulandı.\n")
        else:
            await session.rollback()
            print("\nHiçbir şey yazılmadı. Uygulamak için: --uygula\n")


asyncio.run(main())
