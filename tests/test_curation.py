"""Panelden toplu düzeltme: kategori, malzeme eşleştirme, menü fiyatı.

Bu ekranların varlık sebebi tıklama sayısını düşürmek, o yüzden testlerin çoğu
**gruplamayı** koruyor:

- Kategori tedarikçiye göre gruplanıyor (15 kayıt → 9 karar). Gruplama kimliğe
  göre olmalı; isme göre olsa aynı firmanın iki yazımı iki satır olur ve
  kullanıcı aynı kararı iki kez verir.
- Malzeme isme göre gruplanıyor (56 satır → 32 karar). "DOMATES" altı reçetede
  geçiyor; bir kez eşleştirilince altısı da bağlanmalı.

Bir de sessiz bozulabilecek iki şey:

- **Tedarikçi varsayılanı.** Bu alan şemada aylardır vardı ama hiçbir yerde
  kullanılmıyordu; 15 kaydın 15'inin kategorisiz olmasının sebebi buydu.
  Bağlantı kopsa kimse fark etmez, yalnızca kategoriler yeniden boşalır.
- **Zayıf öneri.** Eşiğin altındaki aday gösterilmemeli: yanlış eşleşen
  malzeme, eşleşmemiş malzemeden kötü — biri maliyeti eksik bırakır, öbürü
  YANLIŞ hesaplar ve hiçbir uyarı çıkmaz.
"""
from __future__ import annotations

from datetime import datetime, time, timezone
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.enums import PaymentMethod, ReceiptStatus, RecipeType, Role
from app.db.models import (
    AuditLog,
    Base,
    Category,
    ExpenseRecord,
    LineItem,
    Personnel,
    Product,
    ProductAlias,
    Receipt,
    Recipe,
    RecipeItem,
    Supplier,
)
from app.services import curation
from app.services import report as rpt
from app.vision.base import ExtractionResult

TZ = rpt.TZ


@pytest_asyncio.fixture
async def session(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path/'cur.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        s.add(Personnel(telegram_user_id=1, name="İsmet", role=Role.admin))
        s.add(Category(code="meat_poultry", label_tr="Et ve tavuk"))
        s.add(Category(code="market", label_tr="Market"))
        s.add(Category(code="kapali", label_tr="Kapalı kategori", is_active=False))
        await s.flush()
        yield s
    await engine.dispose()


@pytest.fixture
def admin(session):
    async def get() -> Personnel:
        return await session.scalar(
            select(Personnel).where(Personnel.telegram_user_id == 1)
        )

    return get


async def _category(session, code: str) -> Category:
    return await session.scalar(select(Category).where(Category.code == code))


async def _supplier(session, name: str) -> Supplier:
    supplier = Supplier(name=name, normalized_name=name.upper(), sort_key=name.upper())
    session.add(supplier)
    await session.flush()
    return supplier


async def _expense(
    session,
    *,
    supplier: Supplier | None,
    total: str,
    status: ReceiptStatus = ReceiptStatus.approved,
    category_id: int | None = None,
    supplier_name: str | None = None,
) -> Receipt:
    receipt = Receipt(uploader_id=1, status=status)
    session.add(receipt)
    await session.flush()
    session.add(
        ExpenseRecord(
            receipt_id=receipt.id,
            supplier_id=supplier.id if supplier else None,
            supplier_name=supplier_name or (supplier.name if supplier else None),
            document_date=datetime(2026, 8, 15, 12, tzinfo=TZ).astimezone(timezone.utc),
            grand_total=Decimal(total),
            category_id=category_id,
            payment_method=PaymentMethod.cash,
        )
    )
    await session.flush()
    return receipt


# --------------------------------------------------------------------------- #
# Kategori: gruplama
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_uncategorized_groups_by_supplier_identity(session):
    """Aynı firmanın iki yazımı TEK satırda — gruplama kimliğe göre.

    İsme göre gruplamak kullanıcıya aynı kararı iki kez verdirirdi.
    """
    kasap = await _supplier(session, "THE KASAP")
    await _expense(session, supplier=kasap, total="100", supplier_name="THE KASAP")
    await _expense(session, supplier=kasap, total="200", supplier_name="The Kasap A.Ş.")
    migros = await _supplier(session, "MIGROS")
    await _expense(session, supplier=migros, total="50")

    groups = await curation.uncategorized_groups(session)

    assert len(groups) == 2
    # Tutara göre azalan: KASAP 300, MIGROS 50
    assert groups[0].supplier_name == "THE KASAP"
    assert groups[0].count == 2
    assert groups[0].total == Decimal("300")
    assert groups[1].count == 1


@pytest.mark.asyncio
async def test_only_approved_and_only_uncategorized(session):
    kasap = await _supplier(session, "THE KASAP")
    market = await _category(session, "market")
    await _expense(session, supplier=kasap, total="100")                       # sayılır
    await _expense(session, supplier=kasap, total="200", category_id=market.id)  # kategorili
    await _expense(
        session, supplier=kasap, total="300", status=ReceiptStatus.pending_approval
    )  # bekleyen: kuyrukta atanacak

    groups = await curation.uncategorized_groups(session)
    assert len(groups) == 1
    assert groups[0].count == 1
    assert groups[0].total == Decimal("100")


@pytest.mark.asyncio
async def test_supplierless_records_are_grouped_separately(session):
    """Tedarikçisi okunamamış kayıt da listelenir ama varsayılan yazılamaz."""
    await _expense(session, supplier=None, total="100", supplier_name=None)
    groups = await curation.uncategorized_groups(session)
    assert groups[0].supplier_id is None
    assert groups[0].supplier_name == "(tedarikçi okunamadı)"


# --------------------------------------------------------------------------- #
# Kategori: atama
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_assign_category_updates_group_and_audits_only_changes(session, admin):
    kasap = await _supplier(session, "THE KASAP")
    meat = await _category(session, "meat_poultry")
    r1 = await _expense(session, supplier=kasap, total="100")
    r2 = await _expense(session, supplier=kasap, total="200", category_id=meat.id)
    person = await admin()

    result = await curation.assign_category(
        session,
        receipt_ids=[r1.id, r2.id],
        category_id=meat.id,
        actor=person,
    )

    assert result.updated == 1                 # r2 zaten o kategorideydi
    assert result.category_label == "Et ve tavuk"
    edits = list(
        await session.scalars(select(AuditLog).where(AuditLog.action == "edit"))
    )
    assert len(edits) == 1                      # yalnızca gerçekten değişen
    assert edits[0].receipt_id == r1.id
    assert edits[0].source == "panel"


@pytest.mark.asyncio
async def test_assign_category_can_write_supplier_default(session, admin):
    kasap = await _supplier(session, "THE KASAP")
    meat = await _category(session, "meat_poultry")
    receipt = await _expense(session, supplier=kasap, total="100")
    person = await admin()

    result = await curation.assign_category(
        session,
        receipt_ids=[receipt.id],
        category_id=meat.id,
        actor=person,
        set_supplier_default=True,
    )

    assert result.supplier_default_set is True
    refreshed = await session.get(Supplier, kasap.id)
    assert refreshed.default_category_id == meat.id


@pytest.mark.asyncio
async def test_assign_category_rejects_inactive_or_missing_category(session, admin):
    kasap = await _supplier(session, "THE KASAP")
    receipt = await _expense(session, supplier=kasap, total="100")
    closed = await _category(session, "kapali")
    person = await admin()

    with pytest.raises(ValueError):
        await curation.assign_category(
            session, receipt_ids=[receipt.id], category_id=closed.id, actor=person
        )
    with pytest.raises(ValueError):
        await curation.assign_category(
            session, receipt_ids=[receipt.id], category_id=9999, actor=person
        )
    with pytest.raises(ValueError):
        await curation.assign_category(
            session, receipt_ids=[], category_id=1, actor=person
        )


@pytest.mark.asyncio
async def test_supplier_default_categorizes_future_receipts(session, admin):
    """Varsayılan yazıldıktan sonra gelen fiş kendiliğinden kategorileniyor.

    Kartın asıl değeri bu: tek seçim geçmişi düzeltiyor **ve** gelecek fişleri
    otomatikleştiriyor. `suppliers.default_category_id` aylardır şemada vardı
    ama hiçbir yerde okunmuyordu — 15 kaydın 15'inin kategorisiz olmasının
    sebebi buydu. Bu test o bağlantının nöbetçisi.
    """
    from app.services import expense as expense_svc

    kasap = await _supplier(session, "THE KASAP")
    meat = await _category(session, "meat_poultry")
    kasap.default_category_id = meat.id
    await session.flush()

    receipt = Receipt(uploader_id=1, status=ReceiptStatus.processing)
    session.add(receipt)
    await session.flush()

    expense = await expense_svc.apply_extraction(
        session,
        receipt,
        ExtractionResult(
            data={
                "is_supported_document": True,
                "document_type": "receipt",
                "readability": "good",
                "supplier_name": "THE KASAP",
                "document_date": "2026-08-20",
                "grand_total_raw": "500,00",
                "payment_method": "cash",
                "line_items": [],
                "field_confidence": {},
                "warnings": [],
            },
            model_used="test",
            confidence={},
        ),
    )

    assert expense.category_id == meat.id


# --------------------------------------------------------------------------- #
# Reçete malzemesi
# --------------------------------------------------------------------------- #
async def _recipe_with_item(session, recipe_name: str, raw_name: str) -> Recipe:
    recipe = Recipe(
        name=recipe_name,
        normalized_name=recipe_name.upper(),
        recipe_type=RecipeType.dish,
        portions=Decimal("1"),
    )
    session.add(recipe)
    await session.flush()
    session.add(
        RecipeItem(
            recipe_id=recipe.id,
            raw_name=raw_name,
            quantity=Decimal("1"),
            unit="kg",
        )
    )
    await session.flush()
    return recipe


async def _product(session, name: str, *, with_price: bool = False) -> Product:
    from app.services.product import normalize_product_name

    product = Product(name=name, normalized_name=normalize_product_name(name))
    session.add(product)
    await session.flush()
    if with_price:
        receipt = Receipt(uploader_id=1, status=ReceiptStatus.approved)
        session.add(receipt)
        await session.flush()
        # Yardımcı kayda kategori veriliyor: aksi hâlde ürüne fiyat vermek için
        # açılan bu fiş kategorisiz kuyruğa düşüp asıl testin saydığı sayıyı
        # bozuyor. Test kurgusu ölçtüğü şeyi kirletmemeli.
        market = await session.scalar(select(Category).where(Category.code == "market"))
        session.add(
            ExpenseRecord(
                receipt_id=receipt.id,
                document_date=datetime(2026, 8, 1, tzinfo=timezone.utc),
                grand_total=Decimal("10"),
                category_id=market.id if market else None,
            )
        )
        session.add(
            LineItem(
                receipt_id=receipt.id,
                raw_name=name,
                normalized_name=product.normalized_name,
                product_id=product.id,
                quantity=Decimal("1"),
                unit="kg",
                amount=Decimal("10"),
                unit_price=Decimal("10"),
                document_date=datetime(2026, 8, 1, tzinfo=timezone.utc),
            )
        )
        await session.flush()
    return product


@pytest.mark.asyncio
async def test_unmatched_ingredients_grouped_by_name(session):
    """Aynı malzeme adı kaç reçetede geçse de TEK karar.

    56 satır 32 isme düşüyor; satır bazlı listelemek karar sayısını ikiye
    katlardı.
    """
    await _recipe_with_item(session, "Menemen", "DOMATES")
    await _recipe_with_item(session, "Çoban salata", "DOMATES")
    await _recipe_with_item(session, "Ezme", "KIRMIZI TOZ BİBER")

    items = await curation.unmatched_ingredients(session)

    assert len(items) == 2                       # 3 satır, 2 isim
    domates = next(i for i in items if i.raw_name == "DOMATES")
    assert domates.rows == 2
    assert sorted(domates.recipes) == ["Menemen", "Çoban salata"]


@pytest.mark.asyncio
async def test_candidates_respect_threshold_and_flag_price(session):
    """Zayıf aday gösterilmiyor; fiyatlı aday işaretli.

    Fiyatsız karta bağlamak satırı bağlar ama maliyeti açmaz — kullanıcı bunu
    bilerek seçmeli.
    """
    await _recipe_with_item(session, "Menemen", "DOMATES")
    await _product(session, "Domates", with_price=True)
    await _product(session, "Antrikot")            # alakasız: eşiği geçmemeli

    items = await curation.unmatched_ingredients(session)
    candidates = items[0].candidates

    assert candidates, "benzer kart bulunmalı"
    assert candidates[0].name == "Domates"
    assert candidates[0].has_price is True
    assert all(c.score >= curation.SUGGEST_THRESHOLD for c in candidates)
    assert "Antrikot" not in [c.name for c in candidates]


@pytest.mark.asyncio
async def test_link_ingredient_links_every_row_with_that_name(session, admin):
    await _recipe_with_item(session, "Menemen", "DOMATES")
    await _recipe_with_item(session, "Çoban salata", "DOMATES")
    await _recipe_with_item(session, "Ezme", "KIRMIZI TOZ BİBER")
    product = await _product(session, "Domates")
    person = await admin()

    result = await curation.link_ingredient(
        session, raw_name="DOMATES", product_id=product.id, actor=person
    )

    assert result.rows_linked == 2
    assert result.product_name == "Domates"
    still_unmatched = await session.scalar(
        select(func.count()).select_from(RecipeItem).where(
            RecipeItem.product_id.is_(None)
        )
    )
    assert still_unmatched == 1                  # yalnızca biber kaldı


@pytest.mark.asyncio
async def test_link_ingredient_teaches_alias_for_next_time(session, admin):
    """Takma ad yazılıyor: aynı yazım bir daha sorulmuyor.

    Öğrenme mekanizması tedarikçi tarafındaki `supplier_aliases` ile aynı.
    """
    await _recipe_with_item(session, "Menemen", "ZEYTİNYAĞ")
    product = await _product(session, "Zeytinyağı")
    person = await admin()

    result = await curation.link_ingredient(
        session, raw_name="ZEYTİNYAĞ", product_id=product.id, actor=person
    )
    assert result.alias_created is True

    # Aynı yazım artık mevcut kartla eşleşiyor
    from app.services.recipe_input import _find_product

    found = await _find_product(session, "ZEYTİNYAĞ")
    assert found is not None and found.id == product.id


@pytest.mark.asyncio
async def test_link_ingredient_rejects_unknown_product_or_name(session, admin):
    await _recipe_with_item(session, "Menemen", "DOMATES")
    product = await _product(session, "Domates")
    person = await admin()

    with pytest.raises(ValueError):
        await curation.link_ingredient(
            session, raw_name="DOMATES", product_id=9999, actor=person
        )
    with pytest.raises(ValueError):
        await curation.link_ingredient(
            session, raw_name="YOK BÖYLE", product_id=product.id, actor=person
        )


# --------------------------------------------------------------------------- #
# Menü fiyatı
# --------------------------------------------------------------------------- #
def test_parse_price_accepts_tr_and_dot_decimals():
    assert curation.parse_price("240,50") == Decimal("240.50")
    assert curation.parse_price("240.50") == Decimal("240.50")
    assert curation.parse_price("1.240,50") == Decimal("1240.50")
    assert curation.parse_price("240,50 TL") == Decimal("240.50")
    assert curation.parse_price("") is None          # temizleme
    assert curation.parse_price(None) is None


def test_parse_price_refuses_garbage_and_nonpositive():
    """Ayrıştırılamayan metin sessizce sıfır olmuyor.

    Menü fiyatı sıfıra düşerse food cost sonsuza gider ve kimse fark etmez.
    """
    for bad in ("abc", "-10", "0", "12,3,4"):
        with pytest.raises(ValueError):
            curation.parse_price(bad)


@pytest.mark.asyncio
async def test_update_recipe_sets_price_and_vat(session, admin):
    recipe = await _recipe_with_item(session, "Menemen", "DOMATES")
    person = await admin()

    result = await curation.update_recipe(
        session, recipe.id, actor=person, menu_price="240,00", menu_vat_percent="10"
    )

    assert result.menu_price == Decimal("240.00")
    assert result.menu_vat_percent == Decimal("10.0")
    assert set(result.changed) == {"menu_price", "menu_vat_rate"}

    refreshed = await session.get(Recipe, recipe.id)
    assert refreshed.menu_price == Decimal("240.00")
    assert refreshed.menu_vat_rate == Decimal("0.1000")


@pytest.mark.asyncio
async def test_update_recipe_reports_no_change(session, admin):
    recipe = await _recipe_with_item(session, "Menemen", "DOMATES")
    person = await admin()
    await curation.update_recipe(session, recipe.id, actor=person, menu_price="240,00")

    again = await curation.update_recipe(
        session, recipe.id, actor=person, menu_price="240,00"
    )
    assert again.changed == []


@pytest.mark.asyncio
async def test_update_recipe_validates_vat_range(session, admin):
    recipe = await _recipe_with_item(session, "Menemen", "DOMATES")
    person = await admin()
    for bad in ("101", "-5", "yüzde on"):
        with pytest.raises(ValueError):
            await curation.update_recipe(
                session, recipe.id, actor=person, menu_vat_percent=bad
            )


@pytest.mark.asyncio
async def test_update_recipe_can_clear_vat_to_fall_back_to_default(session, admin):
    """KDV boşaltılınca reçete türünün .env varsayılanına dönüyor."""
    recipe = await _recipe_with_item(session, "Menemen", "DOMATES")
    person = await admin()
    await curation.update_recipe(session, recipe.id, actor=person, menu_vat_percent="20")
    await curation.update_recipe(session, recipe.id, actor=person, menu_vat_percent="")

    refreshed = await session.get(Recipe, recipe.id)
    assert refreshed.menu_vat_rate is None


# --------------------------------------------------------------------------- #
# Panel yükü
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_panel_payload_carries_both_queues(session):
    from app.web import api

    kasap = await _supplier(session, "THE KASAP")
    await _expense(session, supplier=kasap, total="100")
    await _recipe_with_item(session, "Menemen", "DOMATES")
    await _product(session, "Domates", with_price=True)

    payload = await api.build_curation(session)

    assert payload["uncategorized"]["count"] == 1
    assert payload["uncategorized"]["suppliers"] == 1
    assert payload["uncategorized"]["groups"][0]["can_set_default"] is True
    assert payload["ingredients"]["rows"] == 1
    assert payload["ingredients"]["names"] == 1
    assert payload["ingredients"]["items"][0]["candidates"][0]["has_price"] is True
    # Kategori listesi de geliyor; arayüz kendi listesini uydurmuyor
    assert any(c["name"] == "Et ve tavuk" for c in payload["categories"])
    assert all(c["name"] != "Kapalı kategori" for c in payload["categories"])
