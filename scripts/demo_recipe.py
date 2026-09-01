"""Mevcut ürün kartlarıyla örnek reçete kurar ve maliyetini gösterir.

Reçete modülünün gerçek veriyle çalıştığını görmek için. Yazma yapar;
`--temizle` ile eklediği reçeteleri geri alır.

    python scripts/demo_recipe.py
    python scripts/demo_recipe.py --temizle
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import select  # noqa: E402

from app.db.models import Product, Recipe, RecipeItem  # noqa: E402
from app.db.session import SessionLocal  # noqa: E402
from app.services import recipe as costing  # noqa: E402
from app.services import recipe_input  # noqa: E402
from app.services.report import money  # noqa: E402

DEMO_NAMES = ("Biber sote", "Acili biber mezesi")


async def main() -> None:
    if "--temizle" in sys.argv:
        async with SessionLocal() as session:
            for name in DEMO_NAMES:
                recipe = await session.scalar(
                    select(Recipe).where(Recipe.name == name)
                )
                if recipe:
                    for item in (
                        await session.scalars(
                            select(RecipeItem).where(RecipeItem.recipe_id == recipe.id)
                        )
                    ).all():
                        await session.delete(item)
                    await session.delete(recipe)
            await session.commit()
        print("\nÖrnek reçeteler silindi.\n")
        return

    async with SessionLocal() as session:
        products = (await session.scalars(select(Product))).all()
        by_name = {p.name: p for p in products}
        print(f"\n{len(products)} ürün kartı mevcut. Örnek reçete kuruluyor…\n")

        # Gerçek ürün adlarıyla: kırmızı biber ve acı biber kg fiyatı biliniyor.
        text = (
            "Biber sote | 4 porsiyon | menü 180\n"
            "BIBER KIRMIZI MCF KG | 500 gr | fire 12\n"
            "ACI BIBER SILI KIRM. | 200 gr | fire 8\n"
            "bilinmeyen zeytinyagi | 50 ml\n"
        )
        parsed = recipe_input.parse(text)
        if parsed.errors:
            print("Ayrıştırma hatası:", parsed.errors)
            return

        recipe, unmatched = await recipe_input.save(session, parsed)
        await session.commit()

        print(f"Reçete: {recipe.name} ({recipe.portions} porsiyon)")
        if unmatched:
            print(f"Eşleşmeyen malzeme: {', '.join(unmatched)}")

        result = await costing.cost(session, recipe)

        print(f"\n{'Malzeme':<32} {'Miktar':>12} {'Fire':>6} "
              f"{'Birim fiyat':>14} {'Maliyet':>14}")
        print("-" * 84)
        from app.services.units import format_quantity

        for line in result.lines:
            price = money(line.unit_price_excl) if line.unit_price_excl else "—"
            cost_text = money(line.cost_excl) if line.cost_excl else "—"
            suffix = f"   ⚠ {line.problem}" if line.problem else ""
            print(
                f"{line.name[:32]:<32} "
                f"{format_quantity(line.quantity, line.unit):>12} "
                f"{('%' + str(int(line.waste_percent))):>6} "
                f"{price:>14} {cost_text:>14}{suffix}"
            )

        # İkinci reçete: yalnızca fiyatı bilinen malzemelerden — tam hesap.
        complete_text = (
            "Acili biber mezesi | 6 porsiyon | menü 140\n"
            "ACI BIBER SILI KIRM. | 400 gr | fire 8\n"
            "BIBER KIRMIZI MCF KG | 300 gr | fire 12\n"
        )
        complete_parsed = recipe_input.parse(complete_text)
        complete_recipe, _ = await recipe_input.save(session, complete_parsed)
        await session.commit()
        complete_result = await costing.cost(session, complete_recipe)

        print()
        if result.complete:
            print(f"Porsiyon maliyeti: {money(result.per_portion_excl)} (KDV hariç)")
            print(f"                   {money(result.per_portion_incl)} (KDV dahil)")
            fc = result.food_cost_percent()
            if fc is not None:
                print(f"Food cost:         %{fc}  (menü {money(result.menu_price)})")
        else:
            print("Maliyet EKSİK — sebepler:")
            for problem in result.problems:
                print(f"  • {problem}")
            print(
                "\nBu beklenen: 'bilinmeyen zeytinyagi' hiç alınmadığı için ürün\n"
                "kartı yok. Sessiz sıfır yerine eksik olduğunu söylüyoruz."
            )

        print(f"\n--- {complete_recipe.name} ({complete_recipe.portions} porsiyon) ---")
        if complete_result.complete:
            print(
                f"Porsiyon maliyeti: {money(complete_result.per_portion_excl)} "
                f"(KDV hariç) / {money(complete_result.per_portion_incl)} (KDV dahil)"
            )
            fc = complete_result.food_cost_percent()
            if fc is not None:
                print(
                    f"Food cost:         %{fc}  "
                    f"(menü {money(complete_result.menu_price)})"
                )
        else:
            print("Beklenmedik: bu reçetenin de maliyeti eksik.")
            for problem in complete_result.problems:
                print(f"  • {problem}")
        print()


asyncio.run(main())
