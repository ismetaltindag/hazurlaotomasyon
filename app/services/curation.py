"""Panelden yapılan toplu düzeltmeler — kategori, tedarikçi, reçete malzemesi.

Bu modül tek bir soruyu cevaplıyor: *panelde oturan yönetici, veriyi
düzeltmek için kaç tıklamaya ihtiyaç duyuyor?* Her işlem tek tek değil
**gruba** uygulanıyor, çünkü ölçüm gruplamanın büyük fark yarattığını
gösterdi:

- 15 kategorisiz kayıt ama yalnızca **9 tedarikçi** → tedarikçi başına bir
  seçim, 15 değil. Üstelik seçim tedarikçinin varsayılanı olarak da
  yazılabiliyor; o zaman gelecek fişler kendiliğinden kategorileniyor.
- 56 bağlanmamış reçete malzemesi ama yalnızca **32 ayrı isim** ("DOMATES" 6
  satırda geçiyor) → isim başına bir eşleştirme, satır başına değil.

Bu modülde yapılmayan bir şey de var: **ürün kartı birleştirme**. Ölçüm
gerekçeyi çürüttü — 155 kartın yalnızca 4 grubu benzer isimli, yani 135
kartın fiyatsız olması mükerrerlikten değil o üründen bir kez alınıp birim
fiyatının okunamamasından. Birleştirme ekranı kullanıcıyı tıklatır, hiçbir
sayıyı değiştirmezdi.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.enums import ReceiptStatus
from app.db.models import (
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
from app.services import expense as expense_svc
from app.services import pricing
from app.services import report as rpt
from app.services.product import normalize_product_name
from app.services.supplier import similarity

logger = logging.getLogger(__name__)

# Öneri eşiği. Altındaki adaylar hiç gösterilmiyor: zayıf bir öneri
# kullanıcıyı yanlış eşleştirmeye davet ediyor ve yanlış eşleşen malzeme,
# eşleşmemiş malzemeden kötü — biri maliyeti eksik bırakır, öbürü YANLIŞ
# hesaplar ve hiçbir uyarı çıkmaz.
SUGGEST_THRESHOLD = 0.55
SUGGEST_LIMIT = 4


# --------------------------------------------------------------------------- #
# Kategori
# --------------------------------------------------------------------------- #
@dataclass
class SupplierGroup:
    """Bir tedarikçinin kategorisiz kayıtları."""

    supplier_id: int | None
    supplier_name: str
    receipt_ids: list[int] = field(default_factory=list)
    total: Decimal = rpt.ZERO
    default_category_id: int | None = None
    has_default: bool = False

    @property
    def count(self) -> int:
        return len(self.receipt_ids)


async def uncategorized_groups(session: AsyncSession) -> list[SupplierGroup]:
    """Kategorisiz **onaylı** kayıtlar, tedarikçiye göre gruplanmış.

    Yalnızca onaylılar: bekleyen fiş zaten kuyrukta ve orada atanacak.
    Gruplama tedarikçi **kimliği** üzerinden — aynı firmanın iki yazımı tek
    satırda görünsün.
    """
    rows = (
        await session.execute(
            select(ExpenseRecord, Supplier)
            .join(Receipt, Receipt.id == ExpenseRecord.receipt_id)
            .outerjoin(Supplier, Supplier.id == ExpenseRecord.supplier_id)
            .where(
                ExpenseRecord.category_id.is_(None),
                Receipt.status == ReceiptStatus.approved,
            )
            .order_by(ExpenseRecord.receipt_id)
        )
    ).all()

    groups: dict[int | None, SupplierGroup] = {}
    for expense, supplier in rows:
        key = expense.supplier_id
        group = groups.get(key)
        if group is None:
            group = groups[key] = SupplierGroup(
                supplier_id=key,
                supplier_name=(
                    supplier.name
                    if supplier is not None
                    else (expense.supplier_name or "(tedarikçi okunamadı)")
                ),
                default_category_id=(
                    supplier.default_category_id if supplier is not None else None
                ),
                has_default=(
                    supplier is not None and supplier.default_category_id is not None
                ),
            )
        group.receipt_ids.append(expense.receipt_id)
        if expense.grand_total is not None:
            group.total += Decimal(str(expense.grand_total))

    return sorted(groups.values(), key=lambda g: g.total, reverse=True)


@dataclass
class AssignResult:
    updated: int
    supplier_default_set: bool
    category_label: str


async def assign_category(
    session: AsyncSession,
    *,
    receipt_ids: list[int],
    category_id: int,
    actor: Personnel,
    set_supplier_default: bool = False,
) -> AssignResult:
    """Verilen kayıtlara kategori atar; istenirse tedarikçi varsayılanı yazar.

    Varsayılan yazmak bu ekranın asıl değeri: tek seçim hem geçmişi düzeltiyor
    hem gelecek fişleri kendiliğinden kategoriliyor (bkz.
    `expense.apply_extraction`).

    Audit'e **yalnızca gerçekten değişen** kayıt yazılıyor — panel düzeltme
    akışındaki aynı kural.
    """
    category = await session.get(Category, category_id)
    if category is None or not category.is_active:
        raise ValueError("Kategori bulunamadı.")
    if not receipt_ids:
        raise ValueError("Kayıt seçilmedi.")

    records = list(
        await session.scalars(
            select(ExpenseRecord).where(ExpenseRecord.receipt_id.in_(receipt_ids))
        )
    )
    updated = 0
    supplier_ids: set[int] = set()
    for record in records:
        if record.category_id == category_id:
            continue
        old = record.category_id
        record.category_id = category_id
        updated += 1
        if record.supplier_id:
            supplier_ids.add(record.supplier_id)
        await expense_svc.audit(
            session,
            actor_id=actor.id,
            action="edit",
            receipt_id=record.receipt_id,
            old={"category_id": old},
            new={"category_id": category_id},
            source="panel",
        )

    default_set = False
    if set_supplier_default:
        for supplier_id in supplier_ids:
            supplier = await session.get(Supplier, supplier_id)
            if supplier is not None and supplier.default_category_id != category_id:
                supplier.default_category_id = category_id
                default_set = True
                await expense_svc.audit(
                    session,
                    actor_id=actor.id,
                    action="supplier_default_category",
                    receipt_id=None,
                    old={"supplier_id": supplier_id},
                    new={"category_id": category_id},
                    source="panel",
                )

    await session.commit()
    return AssignResult(
        updated=updated,
        supplier_default_set=default_set,
        category_label=category.label_tr,
    )


# --------------------------------------------------------------------------- #
# Reçete malzemesi
# --------------------------------------------------------------------------- #
@dataclass
class Candidate:
    product_id: int
    name: str
    score: float
    has_price: bool


@dataclass
class UnmatchedIngredient:
    """Ürün kartına bağlanmamış bir malzeme adı (kaç satırda geçiyorsa)."""

    raw_name: str
    rows: int
    recipes: list[str] = field(default_factory=list)
    candidates: list[Candidate] = field(default_factory=list)


async def unmatched_ingredients(session: AsyncSession) -> list[UnmatchedIngredient]:
    """Bağlanmamış malzemeler — **isme göre** gruplanmış, adaylarıyla.

    Satır bazlı listelemek 56 karar demekti; isim bazlı 32. "DOMATES" altı
    reçetede geçiyor ve bir kez eşleştirilince altısı da bağlanıyor.
    """
    rows = (
        await session.execute(
            select(RecipeItem.raw_name, Recipe.name)
            .join(Recipe, Recipe.id == RecipeItem.recipe_id)
            .where(
                RecipeItem.product_id.is_(None),
                RecipeItem.sub_recipe_id.is_(None),
            )
            .order_by(RecipeItem.raw_name)
        )
    ).all()
    if not rows:
        return []

    grouped: dict[str, UnmatchedIngredient] = {}
    for raw_name, recipe_name in rows:
        item = grouped.get(raw_name)
        if item is None:
            item = grouped[raw_name] = UnmatchedIngredient(raw_name=raw_name, rows=0)
        item.rows += 1
        if recipe_name not in item.recipes:
            item.recipes.append(recipe_name)

    # Aday havuzu: tüm aktif ürün kartları + fiyatı olup olmadığı.
    products = list(
        await session.execute(
            select(Product.id, Product.name, Product.normalized_name).where(
                Product.merged_into_id.is_(None)
            )
        )
    )
    # Fiyatı olan kartlar. Havuz tanımı `pricing.priced_filters()` — ürün
    # ekranıyla, reçete maliyetiyle ve fiyat alarmıyla aynı kapı. İkinci bir
    # tanım çıkarsa aynı ürün bir ekranda "fiyatlı", öbüründe değil görünür.
    priced = set(
        await session.scalars(
            select(func.distinct(LineItem.product_id)).where(*pricing.priced_filters())
        )
    )

    for item in grouped.values():
        normalized = normalize_product_name(item.raw_name)
        scored = [
            Candidate(
                product_id=pid,
                name=name,
                score=round(similarity(normalized, product_normalized), 3),
                has_price=pid in priced,
            )
            for pid, name, product_normalized in products
        ]
        scored = [c for c in scored if c.score >= SUGGEST_THRESHOLD]
        scored.sort(key=lambda c: (c.score, c.has_price), reverse=True)
        item.candidates = scored[:SUGGEST_LIMIT]

    return sorted(grouped.values(), key=lambda i: i.rows, reverse=True)


@dataclass
class LinkResult:
    raw_name: str
    product_name: str
    rows_linked: int
    alias_created: bool


async def link_ingredient(
    session: AsyncSession, *, raw_name: str, product_id: int, actor: Personnel
) -> LinkResult:
    """Bir malzeme adını ürün kartına bağlar — **aynı adı taşıyan her satırı**.

    Ayrıca ürün kartına takma ad yazılıyor: bir daha aynı yazım geldiğinde
    (Excel'den yeniden içe aktarma, yeni reçete) kendiliğinden eşleşiyor.
    Öğrenme mekanizması tedarikçi tarafındaki `supplier_aliases` ile aynı.
    """
    product = await session.get(Product, product_id)
    if product is None or product.merged_into_id is not None:
        raise ValueError("Ürün kartı bulunamadı.")

    items = list(
        await session.scalars(
            select(RecipeItem).where(
                RecipeItem.raw_name == raw_name,
                RecipeItem.product_id.is_(None),
                RecipeItem.sub_recipe_id.is_(None),
            )
        )
    )
    if not items:
        raise ValueError("Bu adla bağlanmamış malzeme kalmamış.")

    normalized = normalize_product_name(raw_name)
    existing_alias = await session.scalar(select(ProductAlias).where(ProductAlias.normalized_name == normalized))
    if existing_alias is not None and existing_alias.product_id != product_id:
        raise ValueError("Bu ad başka bir ürün kartına bağlı; kalıcı eşleştirme değiştirilemez.")
    for item in items:
        item.product_id = product_id

    normalized = normalize_product_name(raw_name)
    alias_created = False
    if normalized and normalized != product.normalized_name:
        existing = await session.scalar(
            select(ProductAlias).where(ProductAlias.normalized_name == normalized)
        )
        if existing is None:
            session.add(
                ProductAlias(
                    product_id=product_id,
                    raw_name=raw_name,
                    normalized_name=normalized,
                )
            )
            alias_created = True

    await expense_svc.audit(
        session,
        actor_id=actor.id,
        action="link_ingredient",
        receipt_id=None,
        old={"raw_name": raw_name, "rows": len(items)},
        new={"product_id": product_id, "product": product.name},
        source="panel",
    )
    await session.commit()
    return LinkResult(
        raw_name=raw_name,
        product_name=product.name,
        rows_linked=len(items),
        alias_created=alias_created,
    )


# --------------------------------------------------------------------------- #
# Reçete başlığı (menü fiyatı)
# --------------------------------------------------------------------------- #
def parse_price(text: str | None) -> Decimal | None:
    """Formdan gelen fiyat — TR ya da nokta ondalık. Boş ise None (temizleme).

    Tahmin yok: ayrıştırılamayan metin hata veriyor, sessizce sıfır olmuyor.
    Menü fiyatı sıfıra düşerse food cost sonsuza gider ve kimse fark etmez.
    """
    if text is None:
        return None
    raw = str(text).strip()
    if not raw:
        return None
    cleaned = raw.replace(" ", "").replace("TL", "").replace("₺", "")
    if "," in cleaned and "." in cleaned:
        cleaned = cleaned.replace(".", "").replace(",", ".")
    else:
        cleaned = cleaned.replace(",", ".")
    try:
        value = Decimal(cleaned)
    except (InvalidOperation, ValueError):
        raise ValueError(f"Fiyat okunamadı: {raw!r}")
    if value <= 0:
        raise ValueError("Menü fiyatı sıfır ya da negatif olamaz.")
    return value.quantize(Decimal("0.01"))


@dataclass
class RecipeUpdate:
    recipe_name: str
    menu_price: Decimal | None
    menu_vat_percent: Decimal | None
    changed: list[str] = field(default_factory=list)


async def update_recipe(
    session: AsyncSession,
    recipe_id: int,
    *,
    actor: Personnel,
    menu_price: str | None = None,
    menu_vat_percent: str | None = None,
) -> RecipeUpdate:
    """Menü fiyatı ve satış KDV oranını günceller.

    Menü fiyatı **KDV dahil** (müşterinin gördüğü fiyat) — food cost aynı
    tabanda karşılaştırılıyor. KDV oranı boş bırakılırsa reçete türünün
    `.env` varsayılanı kullanılıyor.
    """
    recipe = await session.get(Recipe, recipe_id)
    if recipe is None:
        raise ValueError("Reçete bulunamadı.")

    changed: list[str] = []

    if menu_price is not None:
        new_price = parse_price(menu_price)
        if recipe.menu_price != new_price:
            old = recipe.menu_price
            recipe.menu_price = new_price
            changed.append("menu_price")
            await expense_svc.audit(
                session,
                actor_id=actor.id,
                action="edit_recipe",
                receipt_id=None,
                old={"recipe_id": recipe_id, "menu_price": str(old) if old else None},
                new={"menu_price": str(new_price) if new_price else None},
                source="panel",
            )

    if menu_vat_percent is not None:
        text = str(menu_vat_percent).strip().replace("%", "").replace(",", ".")
        if not text:
            new_rate = None
        else:
            try:
                percent = Decimal(text)
            except (InvalidOperation, ValueError):
                raise ValueError(f"KDV oranı okunamadı: {menu_vat_percent!r}")
            if not (0 <= percent <= 100):
                raise ValueError("KDV oranı 0–100 arasında olmalı.")
            new_rate = (percent / Decimal("100")).quantize(Decimal("0.0001"))
        if recipe.menu_vat_rate != new_rate:
            old = recipe.menu_vat_rate
            recipe.menu_vat_rate = new_rate
            changed.append("menu_vat_rate")
            await expense_svc.audit(
                session,
                actor_id=actor.id,
                action="edit_recipe",
                receipt_id=None,
                old={"recipe_id": recipe_id, "menu_vat_rate": str(old) if old else None},
                new={"menu_vat_rate": str(new_rate) if new_rate else None},
                source="panel",
            )

    await session.commit()
    return RecipeUpdate(
        recipe_name=recipe.name,
        menu_price=recipe.menu_price,
        menu_vat_percent=(
            (Decimal(str(recipe.menu_vat_rate)) * 100).quantize(Decimal("0.1"))
            if recipe.menu_vat_rate is not None
            else None
        ),
        changed=changed,
    )


# --------------------------------------------------------------------------- #
# Ürün kartına elle fiyat
# --------------------------------------------------------------------------- #
@dataclass
class ManualPriceResult:
    product_name: str
    unit_price: Decimal | None
    unit: str | None
    vat_included: bool | None
    vat_percent: Decimal | None
    cleared: bool = False


async def set_manual_price(
    session: AsyncSession,
    product_id: int,
    *,
    actor: Personnel,
    price: str | None,
    unit: str | None = None,
    vat_included: bool = True,
    vat_percent: str | None = None,
    note: str | None = None,
) -> ManualPriceResult:
    """Ürün kartına elle referans fiyat yazar (ya da boş bırakılınca siler).

    Bu, fiyatın **son çare** kaynağı: belgeden gelen bir fiyat varsa elle
    girilen hiç kullanılmıyor (`pricing.product_price` sıralaması). Amaç
    reçete maliyetini açmak — gerçek veride 32 reçetenin 31'i "TUZ/KİMYON/
    ZEYTİNYAĞI için hiç alış fiyatı yok" diye hesaplanamıyordu.

    **KDV tabanı zorunlu.** Reçete motoru tabanı satır kalemlerinden okuyor;
    elle fiyat girilen üründe satır kalemi yok, dolayısıyla taban sorulmazsa
    fiyat girilmiş olmasına rağmen maliyet yine çıkmıyor. Oranı tahmin etmek
    %20'ye varan sessiz hata demek olurdu.
    """
    product = await session.get(Product, product_id)
    if product is None or product.merged_into_id is not None:
        raise ValueError("Ürün kartı bulunamadı.")

    amount = parse_price(price)

    if amount is None:
        # Temizleme: kart belgeden fiyat bekleyen hâline dönüyor.
        product.manual_unit_price = None
        product.manual_price_unit = None
        product.manual_price_vat_included = None
        product.manual_price_vat_rate = None
        product.manual_price_note = None
        product.manual_price_at = None
        product.manual_price_by_id = None
        await expense_svc.audit(
            session,
            actor_id=actor.id,
            action="manual_price_cleared",
            receipt_id=None,
            old={"product_id": product_id},
            new=None,
            source="panel",
        )
        await session.commit()
        return ManualPriceResult(
            product_name=product.name,
            unit_price=None,
            unit=None,
            vat_included=None,
            vat_percent=None,
            cleared=True,
        )

    text = (vat_percent or "").strip().replace("%", "").replace(",", ".")
    if not text:
        raise ValueError("KDV oranı gerekli (ör. 1, 10 ya da 20).")
    try:
        percent = Decimal(text)
    except (InvalidOperation, ValueError):
        raise ValueError(f"KDV oranı okunamadı: {vat_percent!r}")
    if not (0 <= percent <= 100):
        raise ValueError("KDV oranı 0–100 arasında olmalı.")

    # Birim: kart zaten bir birim öğrenmişse ona dokunmuyoruz — alışlardan
    # gelen birim, elle yazılandan güvenilir.
    chosen_unit = product.base_unit or (unit or None)

    product.manual_unit_price = amount
    product.manual_price_unit = chosen_unit
    product.manual_price_vat_included = bool(vat_included)
    product.manual_price_vat_rate = (percent / Decimal("100")).quantize(
        Decimal("0.0001")
    )
    product.manual_price_note = (note or "").strip()[:160] or None
    product.manual_price_at = datetime.now(timezone.utc)
    product.manual_price_by_id = actor.id

    await expense_svc.audit(
        session,
        actor_id=actor.id,
        action="manual_price",
        receipt_id=None,
        old={"product_id": product_id, "name": product.name},
        new={
            "unit_price": str(amount),
            "unit": chosen_unit,
            "vat_included": bool(vat_included),
            "vat_percent": str(percent),
        },
        source="panel",
    )
    await session.commit()

    return ManualPriceResult(
        product_name=product.name,
        unit_price=amount,
        unit=chosen_unit,
        vat_included=bool(vat_included),
        vat_percent=percent,
    )
