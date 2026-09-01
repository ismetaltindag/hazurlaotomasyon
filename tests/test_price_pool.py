"""Fiyat havuzunun tanımı ve menü fiyatının KDV tabanı.

Buradaki iki davranış da **sessizce** bozulabilir ve bozulduğunda ekranda
makul görünen yanlış bir sayı çıkar:

- **Fiyat havuzu.** Onaylanmamış ya da reddedilmiş bir belgenin satırı fiyat
  geçmişine girerse, hiç kesinleşmemiş bir alış "bu ürüne şu parayı ödedim"
  diye raporlanır. Filtre tek yerde (`pricing.priced_filters`); ikinci bir
  kopya çıkarsa iki ekran farklı sayı gösterir.
- **Menü fiyatının KDV tabanı.** Menü fiyatı müşterinin gördüğü KDV **dahil**
  fiyat. KDV hariç maliyeti ona bölmek food cost'u satış KDV'si kadar (%10-20)
  olduğundan iyi gösterir ve menü fiyatı bu iyimser sayıya göre konur.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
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
from app.services import pricing
from app.services import recipe as costing

JULY = datetime(2026, 7, 15, tzinfo=timezone.utc)
AUGUST = datetime(2026, 8, 15, tzinfo=timezone.utc)
PERIOD_START = datetime(2026, 7, 1, tzinfo=timezone.utc)
PERIOD_END = datetime(2026, 8, 1, tzinfo=timezone.utc)

# Onaylanmamış her durum ayrı ayrı denenir: biri gözden kaçarsa havuza sızar.
UNAPPROVED = [
    ReceiptStatus.received,
    ReceiptStatus.processing,
    ReceiptStatus.needs_information,
    ReceiptStatus.duplicate_suspected,
    ReceiptStatus.pending_approval,
    ReceiptStatus.rejected,
    ReceiptStatus.quality_check_failed,
    ReceiptStatus.processing_failed,
    ReceiptStatus.cancelled,
]


@pytest_asyncio.fixture
async def session(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path/'pool.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        s.add(
            Personnel(telegram_user_id=1, name="İsmet", role=Role.admin, is_active=True)
        )
        await s.flush()
        yield s
    await engine.dispose()


async def _product(session, name="domates", unit="kg"):
    product = Product(name=name, normalized_name=name.upper(), base_unit=unit)
    session.add(product)
    await session.flush()
    return product


async def _purchase(
    session,
    product,
    *,
    status,
    unit_price,
    quantity="1",
    unit="kg",
    when=JULY,
    vat_included=False,
    vat_rate="0.10",
):
    """Bir alış satırı + onu taşıyan belge (durumu parametrik)."""
    receipt = Receipt(uploader_id=1, status=status, mime_type="image/jpeg")
    session.add(receipt)
    await session.flush()
    session.add(
        LineItem(
            receipt_id=receipt.id,
            line_no=1,
            raw_name=product.name,
            normalized_name=product.normalized_name,
            product_id=product.id,
            quantity=Decimal(quantity),
            unit=unit,
            amount=Decimal(unit_price) * Decimal(quantity),
            unit_price=Decimal(unit_price),
            vat_included=vat_included,
            vat_rate=Decimal(vat_rate),
            document_date=when,
        )
    )
    await session.flush()
    return receipt


async def _recipe(
    session,
    product,
    *,
    quantity="0.3",
    menu_price=None,
    recipe_type=RecipeType.dish,
):
    recipe = Recipe(
        name="Sos",
        normalized_name="SOS",
        recipe_type=recipe_type,
        portions=Decimal("1"),
        menu_price=Decimal(menu_price) if menu_price else None,
    )
    session.add(recipe)
    await session.flush()
    session.add(
        RecipeItem(
            recipe_id=recipe.id,
            line_no=1,
            product_id=product.id,
            raw_name=product.name,
            quantity=Decimal(quantity),
            unit="kg",
            waste_percent=Decimal("0"),
        )
    )
    await session.flush()
    return recipe


# --------------------------------------------------------------------------- #
# Fiyat havuzu: yalnızca onaylanmış belgeler
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_approved_purchase_produces_price(session):
    product = await _product(session)
    await _purchase(session, product, status=ReceiptStatus.approved, unit_price="100")

    price = await pricing.product_price(
        session, product, start=PERIOD_START, end=PERIOD_END
    )
    assert price.source == "donem"
    assert price.price == Decimal("100.0000")
    assert price.purchases == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", UNAPPROVED, ids=lambda s: s.value)
async def test_unapproved_purchase_never_produces_price(session, status):
    """Kesinleşmemiş belge fiyat üretmez; sıfır da göstermez, "yok" der."""
    product = await _product(session)
    await _purchase(session, product, status=status, unit_price="100")

    price = await pricing.product_price(
        session, product, start=PERIOD_START, end=PERIOD_END
    )
    assert price.price is None
    assert price.source == "yok"
    assert price.purchases == 0
    assert price.total_amount == Decimal("0")
    # Dönem dışı son alışa da düşülmemeli: kaynak aynı havuz.
    assert price.last is None


@pytest.mark.asyncio
async def test_weighted_average_ignores_unapproved_rows(session):
    """Karışık durum: onaylanmamış satır ağırlıklı ortalamayı kaydırmamalı.

    Onaylı: 10 kg x 100 TL. Bekleyen: 1 kg x 500 TL.
    Havuz filtresiz olsaydı 1.500 / 11 = 136,36 TL/kg çıkardı.
    """
    product = await _product(session)
    await _purchase(
        session, product, status=ReceiptStatus.approved, unit_price="100", quantity="10"
    )
    await _purchase(
        session,
        product,
        status=ReceiptStatus.pending_approval,
        unit_price="500",
        quantity="1",
    )

    price = await pricing.product_price(
        session, product, start=PERIOD_START, end=PERIOD_END
    )
    assert price.price == Decimal("100.0000")
    assert price.purchases == 1
    assert price.total_quantity == Decimal("10")


@pytest.mark.asyncio
async def test_last_purchase_skips_unapproved(session):
    """Dönem dışı fiyat da onaylı alıştan gelir; daha yenisi reddedilmişse ona düşmez."""
    product = await _product(session)
    await _purchase(
        session, product, status=ReceiptStatus.approved, unit_price="100", when=JULY
    )
    await _purchase(
        session, product, status=ReceiptStatus.rejected, unit_price="900", when=AUGUST
    )

    # Alışsız bir dönem seç: fiyat en son **onaylı** alıştan gelmeli.
    price = await pricing.product_price(
        session,
        product,
        start=datetime(2026, 9, 1, tzinfo=timezone.utc),
        end=datetime(2026, 10, 1, tzinfo=timezone.utc),
    )
    assert price.source == "donem_disi"
    assert price.price == Decimal("100.0000")
    assert price.last is not None
    # SQLite tzinfo saklamıyor; karşılaştırma gün üzerinden.
    assert price.last.document_date.date() == JULY.date()


@pytest.mark.asyncio
async def test_price_list_uses_the_same_pool(session):
    """`price_list` ile `product_price` aynı tanımdan geçer."""
    onayli = await _product(session, "domates")
    bekleyen = await _product(session, "biber")
    await _purchase(session, onayli, status=ReceiptStatus.approved, unit_price="100")
    await _purchase(
        session, bekleyen, status=ReceiptStatus.pending_approval, unit_price="100"
    )

    prices = {
        p.name: p
        for p in await pricing.price_list(session, start=PERIOD_START, end=PERIOD_END)
    }
    assert prices["domates"].source == "donem"
    assert prices["biber"].source == "yok"
    assert prices["biber"].price is None


@pytest.mark.asyncio
async def test_purchases_on_date_lists_only_approved(session):
    """"O tarihte ne aldım" da kesinleşmiş belgelerden kurulur."""
    product = await _product(session)
    await _purchase(session, product, status=ReceiptStatus.approved, unit_price="100")
    await _purchase(session, product, status=ReceiptStatus.rejected, unit_price="900")

    rows = await pricing.purchases_on_date(
        session, start=PERIOD_START, end=PERIOD_END
    )
    assert len(rows) == 1
    assert rows[0][0].unit_price == Decimal("100.0000")


# --------------------------------------------------------------------------- #
# Reçete maliyeti aynı havuzu kullanır
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_recipe_cost_incomplete_when_only_unapproved_purchases(session):
    """Sessiz sıfır yok: onaysız alış fiyat sayılmaz, reçete "eksik" olur."""
    product = await _product(session)
    await _purchase(
        session, product, status=ReceiptStatus.pending_approval, unit_price="100"
    )
    recipe = await _recipe(session, product)

    result = await costing.cost(session, recipe)
    assert not result.complete
    assert result.food_cost_percent(Decimal("120")) is None
    assert any("alış fiyatı bulunamadı" in problem for problem in result.problems)


@pytest.mark.asyncio
async def test_vat_basis_read_from_approved_row_only(session):
    """KDV tabanı da fiyatla aynı satır kümesinden okunur.

    Reddedilmiş belge daha yeni ve KDV **dahil**; onaylı olan hariç. Taban
    reddedilmişten okunursa maliyet %10 kayar ve hiçbir uyarı çıkmaz.
    """
    product = await _product(session)
    await _purchase(
        session,
        product,
        status=ReceiptStatus.approved,
        unit_price="100",
        when=JULY,
        vat_included=False,
    )
    await _purchase(
        session,
        product,
        status=ReceiptStatus.rejected,
        unit_price="100",
        when=AUGUST,
        vat_included=True,
    )
    recipe = await _recipe(session, product, quantity="1")

    result = await costing.cost(session, recipe)
    assert result.complete
    # Hariç taban: 100 TL hariç, 110 TL dahil.
    assert result.total_excl == Decimal("100.00")
    assert result.total_incl == Decimal("110.00")


# --------------------------------------------------------------------------- #
# Menü fiyatı KDV dahil - tabanlar karışmıyor
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_menu_vat_rate_defaults_per_recipe_type(session):
    """Tabak ve kokteylin satış KDV oranı aynı değil; ikisi de config'ten."""
    product = await _product(session)
    await _purchase(session, product, status=ReceiptStatus.approved, unit_price="100")

    recipe = await _recipe(session, product, quantity="1", recipe_type=RecipeType.dish)
    assert costing.menu_vat_rate(recipe) == Decimal(str(settings.menu_vat_rate_dish))

    recipe.recipe_type = RecipeType.cocktail
    assert costing.menu_vat_rate(recipe) == Decimal(
        str(settings.menu_vat_rate_cocktail)
    )
    assert settings.menu_vat_rate_cocktail != settings.menu_vat_rate_dish


@pytest.mark.asyncio
async def test_recipe_level_vat_rate_overrides_default(session):
    product = await _product(session)
    await _purchase(session, product, status=ReceiptStatus.approved, unit_price="100")
    recipe = await _recipe(session, product, quantity="1", menu_price="100")
    recipe.menu_vat_rate = Decimal("0.01")
    await session.flush()

    result = await costing.cost(session, recipe)
    assert result.menu_vat_rate == Decimal("0.01")
    # 100 / 1,01 = 99,01 TL
    assert result.menu_price_excl == Decimal("99.01")


@pytest.mark.asyncio
async def test_food_cost_compares_like_with_like(session):
    """Aynı taban karşılaştırılır; iki görünüm ayrı ayrı doğru.

    Maliyet 100 TL hariç / 110 TL dahil (alış KDV %10).
    Menü 440 TL dahil, satış KDV %10 -> 400 TL hariç.
      hariç/hariç = 100 / 400 = %25,00
      dahil/dahil = 110 / 440 = %25,00
    """
    product = await _product(session)
    await _purchase(session, product, status=ReceiptStatus.approved, unit_price="100")
    recipe = await _recipe(session, product, quantity="1", menu_price="440")

    result = await costing.cost(session, recipe)
    assert result.menu_price_incl == Decimal("440")
    assert result.menu_price_excl == Decimal("400.00")
    assert result.food_cost_percent() == Decimal("25.00")
    assert result.food_cost_percent_incl() == Decimal("25.00")


@pytest.mark.asyncio
async def test_food_cost_would_be_understated_by_mixing_bases(session):
    """Regresyon: KDV hariç maliyeti KDV dahil fiyata bölmek yanlış.

    Eski davranış (350 TL'yi hariç sanmak) %23,43 diyordu; doğrusu %25,77.
    Aradaki fark satış KDV'si kadar ve menü fiyatını olduğundan iyi gösterir.
    """
    product = await _product(session)
    await _purchase(session, product, status=ReceiptStatus.approved, unit_price="82")
    recipe = await _recipe(session, product, quantity="1", menu_price="350")

    result = await costing.cost(session, recipe)
    assert result.per_portion_excl == Decimal("82.00")
    assert result.menu_price_excl == Decimal("318.18")
    assert result.food_cost_percent() == Decimal("25.77")
    # Karıştırılmış taban bu sayıyı üretirdi:
    assert (Decimal("82") / Decimal("350") * 100).quantize(
        Decimal("0.01")
    ) == Decimal("23.43")


@pytest.mark.asyncio
async def test_suggested_price_round_trips_to_target(session):
    """Öneri KDV dahil verilir ve uygulanınca hedef food cost'u tutturur."""
    product = await _product(session)
    await _purchase(session, product, status=ReceiptStatus.approved, unit_price="30")
    recipe = await _recipe(session, product, quantity="1", recipe_type=RecipeType.dish)

    result = await costing.cost(session, recipe)
    suggested = result.suggested_price_incl(Decimal("30"))
    # 30 / 0,30 = 100 TL hariç -> %10 satış KDV -> 110 TL dahil
    assert suggested == Decimal("110.00")
    assert result.food_cost_percent(suggested) == Decimal("30.00")


@pytest.mark.asyncio
async def test_suggested_price_uses_config_target_by_default(session):
    product = await _product(session)
    await _purchase(session, product, status=ReceiptStatus.approved, unit_price="30")
    recipe = await _recipe(session, product, quantity="1")

    result = await costing.cost(session, recipe)
    assert result.suggested_price_incl() == result.suggested_price_incl(
        Decimal(str(settings.target_food_cost_percent))
    )


@pytest.mark.asyncio
async def test_no_suggested_price_for_incomplete_recipe(session):
    """Yarım maliyetten fiyat önerisi üretmek sessiz sıfırın menüye sızmasıdır."""
    product = await _product(session)  # hiç alış yok
    recipe = await _recipe(session, product, quantity="1")

    result = await costing.cost(session, recipe)
    assert not result.complete
    assert result.suggested_price_incl() is None
