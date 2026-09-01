"""Reçete ayrıştırma ve maliyet hesabı testleri.

En kritik davranış: **sessiz sıfır yok.** Fiyatı bilinmeyen ya da birimi
tutmayan malzeme, maliyeti 0 TL göstermek yerine reçeteyi "eksik" yapar.
Eksik olduğu bilinen maliyet düzeltilir; bilinmeyen maliyetle menü fiyatı
belirlenir.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.enums import ReceiptStatus, RecipeType, Role
from app.db.models import (
    Base,
    LineItem,
    Personnel,
    Product,
    Receipt,
    Recipe,
    RecipeItem,
)
from app.services import recipe as costing
from app.services import recipe_input

JULY = datetime(2026, 7, 15, tzinfo=timezone.utc)


@pytest_asyncio.fixture
async def session(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path/'recipe.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        yield s
    await engine.dispose()


async def _receipt(session, status=ReceiptStatus.approved):
    """Satırların bağlanacağı belge.

    Fiyat havuzu artık **belge durumuna** bakıyor (`pricing.priced_filters`),
    bu yüzden satırın gerçek bir fişi olmak zorunda: `receipt_id=1` yazıp
    fişi hiç oluşturmamak, testi gerçekte olmayan bir veri şekliyle
    yeşil tutardı.
    """
    uploader = await session.scalar(select(Personnel).limit(1))
    if uploader is None:
        uploader = Personnel(
            telegram_user_id=1, name="İsmet", role=Role.admin, is_active=True
        )
        session.add(uploader)
        await session.flush()
    receipt = Receipt(uploader_id=uploader.id, status=status, mime_type="image/jpeg")
    session.add(receipt)
    await session.flush()
    return receipt


async def _product(
    session,
    name,
    unit,
    unit_price,
    *,
    vat_included=False,
    vat_rate="0.10",
    quantity="1",
    status=ReceiptStatus.approved,
):
    """Bir ürün kartı + tek alış satırı (fiyatın kaynağı).

    `status` ile satırın geldiği belgenin durumu değiştirilebilir: onaylı
    olmayan belgenin satırı fiyat üretmemeli.
    """
    product = Product(name=name, normalized_name=name.upper(), base_unit=unit)
    session.add(product)
    await session.flush()
    receipt = await _receipt(session, status)
    session.add(
        LineItem(
            receipt_id=receipt.id,
            line_no=1,
            raw_name=name,
            normalized_name=name.upper(),
            product_id=product.id,
            quantity=Decimal(quantity),
            unit=unit,
            amount=Decimal(unit_price) * Decimal(quantity),
            unit_price=Decimal(unit_price),
            vat_included=vat_included,
            vat_rate=Decimal(vat_rate),
            document_date=JULY,
        )
    )
    await session.flush()
    return product


async def _recipe(session, name, portions, items, recipe_type=RecipeType.dish):
    recipe = Recipe(
        name=name,
        normalized_name=name.upper(),
        recipe_type=recipe_type,
        portions=Decimal(str(portions)),
    )
    session.add(recipe)
    await session.flush()
    for line_no, (product, quantity, unit, waste) in enumerate(items, start=1):
        session.add(
            RecipeItem(
                recipe_id=recipe.id,
                line_no=line_no,
                product_id=product.id if isinstance(product, Product) else None,
                sub_recipe_id=product.id if isinstance(product, Recipe) else None,
                raw_name=product.name if product else "bilinmeyen",
                quantity=Decimal(str(quantity)),
                unit=unit,
                waste_percent=Decimal(str(waste)),
            )
        )
    await session.flush()
    return recipe


# --------------------------------------------------------------------------- #
# Ayrıştırma
# --------------------------------------------------------------------------- #
def test_parse_basic_recipe():
    parsed = recipe_input.parse(
        """
        Menemen | 4 porsiyon | menü 180
        yumurta | 6 adet
        domates | 400 gr | fire 10
        yeşil biber | 150 gr
        """
    )
    assert parsed.ok
    assert parsed.name == "Menemen"
    assert parsed.portions == Decimal("4")
    assert parsed.menu_price == Decimal("180")
    assert len(parsed.items) == 3
    assert parsed.items[1].quantity == Decimal("0.400")
    assert parsed.items[1].unit == "kg"
    assert parsed.items[1].waste_percent == Decimal("10")


def test_parse_cocktail_type_and_millilitres():
    parsed = recipe_input.parse(
        """
        Negroni | 1 porsiyon | tip: kokteyl
        cin | 30 ml
        kampari | 30 ml
        vermut | 30 ml
        """
    )
    assert parsed.recipe_type is RecipeType.cocktail
    assert all(item.unit == "lt" for item in parsed.items)
    assert parsed.items[0].quantity == Decimal("0.030")


def test_parse_prep_recipe_with_yield():
    parsed = recipe_input.parse(
        """
        Domates sosu | tip: hazırlık | 2,5 lt
        domates | 3 kg
        """
    )
    assert parsed.recipe_type is RecipeType.prep
    assert parsed.yield_quantity == Decimal("2.5")
    assert parsed.yield_unit == "lt"


def test_parse_reports_unreadable_quantity():
    parsed = recipe_input.parse(
        """
        Bozuk | 2 porsiyon
        domates | biraz
        """
    )
    assert not parsed.ok
    assert any("okunamadı" in error for error in parsed.errors)


def test_parse_reports_missing_quantity():
    parsed = recipe_input.parse("Bozuk | 2 porsiyon\ndomates")
    assert any("miktar yazılmamış" in error for error in parsed.errors)


def test_parse_empty_is_error():
    assert not recipe_input.parse("").ok
    assert not recipe_input.parse("Sadece başlık").ok


# --------------------------------------------------------------------------- #
# Maliyet
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_cost_per_portion_with_both_vat_views(session):
    """KDV hariç alış: 100 TL/kg, %10 KDV. 2 kg -> 200 hariç / 220 dahil, 4 porsiyon."""
    domates = await _product(session, "domates", "kg", "100", vat_included=False)
    recipe = await _recipe(session, "Sos", 4, [(domates, 2, "kg", 0)])

    result = await costing.cost(session, recipe)

    assert result.complete
    assert result.total_excl == Decimal("200.00")
    assert result.total_incl == Decimal("220.00")
    assert result.per_portion_excl == Decimal("50.00")
    assert result.per_portion_incl == Decimal("55.00")


@pytest.mark.asyncio
async def test_vat_inclusive_purchase_is_split_back(session):
    """KDV dahil alış: 110 TL/kg, %10 -> hariç 100 TL/kg."""
    domates = await _product(
        session, "domates", "kg", "110", vat_included=True, vat_rate="0.10"
    )
    recipe = await _recipe(session, "Sos", 1, [(domates, 1, "kg", 0)])

    result = await costing.cost(session, recipe)

    assert result.total_incl == Decimal("110.00")
    assert result.total_excl == Decimal("100.00")


@pytest.mark.asyncio
async def test_waste_percent_increases_cost(session):
    sogan = await _product(session, "sogan", "kg", "100", vat_included=False)
    recipe = await _recipe(session, "Sos", 1, [(sogan, 1, "kg", 10)])

    result = await costing.cost(session, recipe)

    assert result.total_excl == Decimal("110.00"), "fire maliyeti %10 artırmalı"


@pytest.mark.asyncio
async def test_cocktail_pour_cost_from_bottle_price(session):
    """Şişe litre fiyatından servis maliyeti — alkol maliyetinin çekirdeği."""
    # 70 cl şişe 700 TL -> 1000 TL/lt
    cin = await _product(session, "cin", "lt", "1000", vat_included=False)
    negroni = await _recipe(
        session, "Negroni", 1, [(cin, "0.030", "lt", 0)], RecipeType.cocktail
    )

    result = await costing.cost(session, negroni)

    assert result.complete
    assert result.per_portion_excl == Decimal("30.00")  # 30 ml x 1000 TL/lt


@pytest.mark.asyncio
async def test_missing_price_makes_recipe_incomplete_not_zero(session):
    """Fiyatı olmayan malzeme maliyeti 0 göstermez; reçete eksik sayılır."""
    bilinen = await _product(session, "domates", "kg", "100", vat_included=False)
    hayalet = Product(name="safran", normalized_name="SAFRAN", base_unit="kg")
    session.add(hayalet)
    await session.flush()

    recipe = await _recipe(
        session, "Sos", 1, [(bilinen, 1, "kg", 0), (hayalet, 1, "kg", 0)]
    )
    result = await costing.cost(session, recipe)

    assert not result.complete
    assert any("safran" in problem for problem in result.problems)
    # Bilinen malzeme yine de hesaplanır, ama toplam "eksik" damgalı
    assert result.total_excl == Decimal("100.00")
    assert [line.ok for line in result.lines] == [True, False]


@pytest.mark.asyncio
async def test_unit_mismatch_is_flagged_not_multiplied(session):
    """kg cinsinden miktarı adet fiyatıyla çarpmak anlamsız bir sayı üretir."""
    yumurta = await _product(session, "yumurta", "adet", "5", vat_included=False)
    recipe = await _recipe(session, "Omlet", 1, [(yumurta, 2, "kg", 0)])

    result = await costing.cost(session, recipe)

    assert not result.complete
    assert any("birim uyuşmuyor" in (line.problem or "") for line in result.lines)
    assert result.total_excl == Decimal("0.00")


@pytest.mark.asyncio
async def test_unknown_vat_basis_blocks_the_line(session):
    """Alış belgesinde KDV tabanı belirlenememişse fiyat bir tarafa yazılmaz."""
    urun = await _product(session, "domates", "kg", "100", vat_included=None)
    recipe = await _recipe(session, "Sos", 1, [(urun, 1, "kg", 0)])

    result = await costing.cost(session, recipe)

    assert not result.complete
    assert any("KDV" in problem for problem in result.problems)


@pytest.mark.asyncio
async def test_unlinked_ingredient_is_reported(session):
    recipe = Recipe(name="Sos", normalized_name="SOS", portions=Decimal("1"))
    session.add(recipe)
    await session.flush()
    session.add(
        RecipeItem(
            recipe_id=recipe.id,
            line_no=1,
            raw_name="bilinmeyen malzeme",
            quantity=Decimal("1"),
            unit="kg",
            waste_percent=Decimal("0"),
        )
    )
    await session.flush()

    result = await costing.cost(session, recipe)
    assert not result.complete
    assert any("ürün kartına bağlanmadı" in problem for problem in result.problems)


@pytest.mark.asyncio
async def test_empty_recipe_is_incomplete(session):
    recipe = Recipe(name="Boş", normalized_name="BOS", portions=Decimal("1"))
    session.add(recipe)
    await session.flush()
    result = await costing.cost(session, recipe)
    assert not result.complete
    assert any("malzeme yok" in problem for problem in result.problems)


# --------------------------------------------------------------------------- #
# Alt reçete
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_sub_recipe_cost_flows_into_parent(session):
    """Sos 3 kg domatesten 2,5 lt çıkıyor; tabakta 0,25 lt kullanılıyor."""
    domates = await _product(session, "domates", "kg", "100", vat_included=False)
    sos = await _recipe(session, "Domates sosu", 1, [(domates, 3, "kg", 0)], RecipeType.prep)
    sos.yield_quantity = Decimal("2.5")
    sos.yield_unit = "lt"
    await session.flush()

    makarna = await _recipe(session, "Makarna", 1, [(sos, "0.25", "lt", 0)])
    result = await costing.cost(session, makarna)

    assert result.complete
    # 300 TL / 2,5 lt = 120 TL/lt; 0,25 lt -> 30 TL
    assert result.per_portion_excl == Decimal("30.00")


@pytest.mark.asyncio
async def test_incomplete_sub_recipe_blocks_parent(session):
    hayalet = Product(name="safran", normalized_name="SAFRAN", base_unit="kg")
    session.add(hayalet)
    await session.flush()
    sos = await _recipe(session, "Sos", 1, [(hayalet, 1, "kg", 0)], RecipeType.prep)
    tabak = await _recipe(session, "Tabak", 1, [(sos, 1, "adet", 0)])

    result = await costing.cost(session, tabak)
    assert not result.complete


@pytest.mark.asyncio
async def test_recursive_recipe_is_caught(session):
    """Kendini içeren zincir sonsuz döngüye girmemeli."""
    a = await _recipe(session, "A", 1, [], RecipeType.prep)
    b = await _recipe(session, "B", 1, [], RecipeType.prep)
    session.add_all(
        [
            RecipeItem(
                recipe_id=a.id, line_no=1, sub_recipe_id=b.id, raw_name="B",
                quantity=Decimal("1"), unit="adet", waste_percent=Decimal("0"),
            ),
            RecipeItem(
                recipe_id=b.id, line_no=1, sub_recipe_id=a.id, raw_name="A",
                quantity=Decimal("1"), unit="adet", waste_percent=Decimal("0"),
            ),
        ]
    )
    await session.flush()

    result = await costing.cost(session, a)
    assert not result.complete
    assert any("kendini içeren" in problem for problem in result.problems)


# --------------------------------------------------------------------------- #
# Food cost
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_food_cost_percent(session):
    """Menü fiyatı KDV **dahil**; food cost aynı tabanda karşılaştırılır.

    Maliyet 30 TL (KDV hariç), menü 120 TL (KDV dahil, tabak → %10):
    hariç taban 120 / 1,10 = 109,09 TL, food cost 30 / 109,09 = %27,50.
    Eski davranış 120'yi hariç sanıp %25,00 diyordu — food cost'u satış
    KDV'si kadar iyi gösteriyordu.
    """
    domates = await _product(session, "domates", "kg", "100", vat_included=False)
    recipe = await _recipe(session, "Sos", 1, [(domates, "0.3", "kg", 0)])
    result = await costing.cost(session, recipe)

    assert result.food_cost_percent(Decimal("120")) == Decimal("27.50")
    assert result.food_cost_percent(None) is None
    assert result.food_cost_percent(Decimal("0")) is None


@pytest.mark.asyncio
async def test_food_cost_hidden_when_recipe_incomplete(session):
    """Eksik maliyetten food cost yüzdesi üretmek yanlış güven verirdi."""
    hayalet = Product(name="safran", normalized_name="SAFRAN", base_unit="kg")
    session.add(hayalet)
    await session.flush()
    recipe = await _recipe(session, "Sos", 1, [(hayalet, 1, "kg", 0)])
    result = await costing.cost(session, recipe)

    assert result.food_cost_percent(Decimal("120")) is None


# --------------------------------------------------------------------------- #
# Kaydetme
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_save_links_known_products_and_reports_unknown(session):
    await _product(session, "domates", "kg", "100", vat_included=False)
    parsed = recipe_input.parse(
        "Sos | 2 porsiyon\ndomates | 500 gr\nsafran | 2 gr"
    )
    recipe, unmatched = await recipe_input.save(session, parsed)
    await session.flush()

    assert recipe.portions == Decimal("2")
    assert unmatched == ["safran"], "bilinmeyen malzeme bildirilmeli"


@pytest.mark.asyncio
async def test_save_does_not_create_phantom_products(session):
    """Reçetedeki yazım hatası ürün kartı açmamalı."""
    parsed = recipe_input.parse("Sos | 1 porsiyon\ndomtaes | 500 gr")
    await recipe_input.save(session, parsed)
    await session.flush()

    from sqlalchemy import func, select

    count = await session.scalar(select(func.count()).select_from(Product))
    assert count == 0


@pytest.mark.asyncio
async def test_save_twice_replaces_items(session):
    await _product(session, "domates", "kg", "100", vat_included=False)
    first = recipe_input.parse("Sos | 1 porsiyon\ndomates | 1 kg")
    await recipe_input.save(session, first)
    await session.flush()

    second = recipe_input.parse("Sos | 1 porsiyon\ndomates | 2 kg")
    recipe, _ = await recipe_input.save(session, second)
    await session.flush()

    result = await costing.cost(session, recipe)
    assert len(result.lines) == 1, "aynı ad yeniden girilince malzemeler değişmeli"
    assert result.total_excl == Decimal("200.00")
