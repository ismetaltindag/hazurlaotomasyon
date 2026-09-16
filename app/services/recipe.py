"""Reçete maliyeti — tabak ve alkol maliyetinin hesaplandığı yer.

Tasarımın tek kuralı: **sessiz sıfır yok.** Bir malzemenin fiyatı yoksa,
birimi tutmuyorsa ya da ürün kartına bağlanmamışsa maliyet "0 TL" diye
görünmez; o satır `sorunlar` listesine düşer ve toplam "eksik" olarak
işaretlenir. Eksik olduğu bilinen bir maliyet düzeltilir; eksik olduğu
bilinmeyen bir maliyetle menü fiyatı belirlenir.

Hesap:

    satır maliyeti = miktar × birim fiyat × (1 + fire%)
    porsiyon maliyeti = Σ satır maliyetleri / porsiyon sayısı

KDV: her iki görünüm birlikte verilir (İsmet'in kararı, 2026-08-04). Satır
fiyatlarının KDV dahil mi hariç mi olduğu belge bazında ölçülüyor
(`services/line_items.detect_vat_basis`), tahmin edilmiyor.

Fiyat kaynağı: seçilen dönemin **miktar ağırlıklı** ortalaması; dönemde alış
yoksa dönem dışı son alış (işaretlenerek). Havuza yalnızca onaylanmış
belgelerin satırları girer — bkz. `pricing.priced_filters`.

**Menü fiyatı KDV dahildir** (karar: İsmet, 2026-08-28). Müşterinin gördüğü
fiyat o. Food cost bu yüzden iki tabanı karıştırmadan hesaplanır:

    food cost (hariç) = KDV hariç porsiyon maliyeti / KDV hariç menü fiyatı
    food cost (dahil) = KDV dahil porsiyon maliyeti / KDV dahil menü fiyatı

Alış KDV oranı ile satış KDV oranı aynı olmadığı için iki yüzde farklı çıkar;
ikisi de doğrudur, hangisi olduğunu **yazmak** şart. Satış oranı reçete
türünden gelir (yiyecek/alkol farkı), gerekirse reçete özelinde ezilir.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.enums import RecipeType
from app.db.models import LineItem, Product, Recipe, RecipeItem
from app.services import pricing

KURUS = Decimal("0.01")
HUNDRED = Decimal("100")

# Bir reçetenin içine kaç kat alt reçete girilebilir. Döngü zaten ayrıca
# yakalanıyor; bu, veri bozulmasına karşı ikinci bir emniyet.
MAX_DEPTH = 8


def default_menu_vat_rate(recipe_type: RecipeType) -> Decimal:
    """Reçete türünün varsayılan **satış** KDV oranı — config'ten, koddan değil.

    Ara hazırlık (prep) satılmaz; menü fiyatı da normalde yoktur. Yanlışlıkla
    girilmişse yiyecek oranı uygulanır.
    """
    if recipe_type is RecipeType.cocktail:
        return Decimal(str(settings.menu_vat_rate_cocktail))
    return Decimal(str(settings.menu_vat_rate_dish))


def menu_vat_rate(recipe: Recipe) -> Decimal:
    """Reçetenin satış KDV oranı: kendi değeri varsa o, yoksa tür varsayılanı."""
    if recipe.menu_vat_rate is not None:
        return Decimal(str(recipe.menu_vat_rate))
    return default_menu_vat_rate(recipe.recipe_type)


@dataclass
class CostLine:
    """Reçetenin tek bir satırının maliyeti."""

    line_no: int
    name: str
    quantity: Decimal
    unit: str
    waste_percent: Decimal
    is_sub_recipe: bool = False

    unit_price_excl: Decimal | None = None
    unit_price_incl: Decimal | None = None
    cost_excl: Decimal | None = None
    cost_incl: Decimal | None = None

    price_source: str = "yok"     # donem | donem_disi | elle | yok | alt_recete
    problem: str | None = None    # doluysa bu satır toplama girmedi

    @property
    def ok(self) -> bool:
        return self.problem is None


@dataclass
class RecipeCost:
    recipe_id: int
    name: str
    recipe_type: RecipeType
    portions: Decimal
    # Müşterinin gördüğü fiyat: **KDV dahil**.
    menu_price: Decimal | None = None
    # Satış KDV oranı (0.10 = %10). `menu_vat_rate()` ile çözülür.
    menu_vat_rate: Decimal = Decimal("0")
    lines: list[CostLine] = field(default_factory=list)

    total_excl: Decimal = Decimal("0.00")
    total_incl: Decimal = Decimal("0.00")
    problems: list[str] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        """Her satırın fiyatı biliniyor mu? Bilinmiyorsa toplam eksiktir."""
        return not self.problems

    @property
    def per_portion_excl(self) -> Decimal:
        return _divide(self.total_excl, self.portions)

    @property
    def per_portion_incl(self) -> Decimal:
        return _divide(self.total_incl, self.portions)

    @property
    def menu_price_incl(self) -> Decimal | None:
        """Menü fiyatı, müşterinin gördüğü hâl (KDV dahil) — saklanan değer."""
        return self.menu_price

    @property
    def menu_price_excl(self) -> Decimal | None:
        """Menü fiyatının KDV hariç hâli — food cost'un karşılaştırma tabanı."""
        return self._excl(self.menu_price)

    def _excl(self, price_incl: Decimal | None) -> Decimal | None:
        if price_incl is None:
            return None
        factor = Decimal("1") + self.menu_vat_rate
        if factor <= 0:
            return None
        return (price_incl / factor).quantize(KURUS, rounding=ROUND_HALF_UP)

    def food_cost_percent(self, menu_price: Decimal | None = None) -> Decimal | None:
        """KDV **hariç** maliyet / KDV **hariç** menü fiyatı.

        `menu_price` verilirse o da KDV **dahil** kabul edilir — menü fiyatı
        sistemde her yerde müşterinin gördüğü fiyattır.

        İki tabanı karıştırmamak kritik: KDV hariç maliyeti KDV dahil fiyata
        bölmek food cost'u satış KDV'si kadar (%10–20) olduğundan **iyi**
        gösterir ve menü fiyatı bu iyimser sayıya göre konur.

        Reçete eksikse **None** döner: eksik maliyetten yüzde üretmek,
        olduğundan iyi bir food cost göstererek yanlış güven verirdi.
        """
        price_incl = menu_price if menu_price is not None else self.menu_price
        if not price_incl or price_incl <= 0 or not self.complete:
            return None
        price_excl = self._excl(price_incl)
        if not price_excl or price_excl <= 0:
            return None
        return (self.per_portion_excl / price_excl * HUNDRED).quantize(KURUS)

    def food_cost_percent_incl(self, menu_price: Decimal | None = None) -> Decimal | None:
        """KDV **dahil** maliyet / KDV **dahil** menü fiyatı — ikinci görünüm.

        Alış KDV oranı (belgeden ölçülür) ile satış KDV oranı aynı olmadığı
        için bu yüzde hariç tabandakinden farklı çıkar. İkisi de doğru; hangi
        taban olduğu ekranda yazmak zorunda.
        """
        price_incl = menu_price if menu_price is not None else self.menu_price
        if not price_incl or price_incl <= 0 or not self.complete:
            return None
        return (self.per_portion_incl / price_incl * HUNDRED).quantize(KURUS)

    def suggested_price_incl(
        self, target_percent: Decimal | None = None
    ) -> Decimal | None:
        """Hedef food cost'u tutturan **KDV dahil** menü fiyatı.

        Hesap karşılaştırılabilir tabanda yapılır (KDV hariç maliyet / hedef),
        sonuç satış KDV'si eklenerek müşteriye gösterilecek biçime çevrilir.
        Hedef koda gömülmez: `settings.target_food_cost_percent`.

        Eksik maliyetli reçetede **None** — yarım maliyetten fiyat önerisi
        üretmek, sessiz sıfırın menü fiyatına sızması olurdu.
        """
        if not self.complete:
            return None
        target = Decimal(
            str(
                target_percent
                if target_percent is not None
                else settings.target_food_cost_percent
            )
        )
        if target <= 0:
            return None
        price_excl = self.per_portion_excl / (target / HUNDRED)
        return (price_excl * (Decimal("1") + self.menu_vat_rate)).quantize(
            KURUS, rounding=ROUND_HALF_UP
        )


def _divide(total: Decimal, portions: Decimal) -> Decimal:
    if not portions or portions <= 0:
        return Decimal("0.00")
    return (total / portions).quantize(KURUS, rounding=ROUND_HALF_UP)


# --------------------------------------------------------------------------- #
# KDV çevrimi
# --------------------------------------------------------------------------- #
async def _vat_context(session: AsyncSession, product_id: int) -> tuple[bool | None, Decimal]:
    """Bir ürünün son fiyat satırındaki KDV tabanı ve oranı.

    Ürünün fiyatı hangi belgeden geldiyse onun KDV tabanı geçerlidir; bu yüzden
    ürün bazında en son satıra bakılır.
    """
    # Filtre `pricing.priced_filters()`'tan geliyor: fiyatın kaynağı hangi
    # satır kümesiyse KDV tabanı da aynı kümeden okunmalı. Burada ayrı bir
    # koşul yazmak, fiyatı onaylı belgeden alıp KDV tabanını reddedilmiş
    # belgeden almak gibi sessiz bir tutarsızlık üretiyordu.
    row = await session.scalar(
        select(LineItem)
        .where(LineItem.product_id == product_id, *pricing.priced_filters())
        .order_by(pricing.line_date_sql().desc(), LineItem.id.desc())
        .limit(1)
    )
    if row is None:
        # Hic satir kalemi yok - fiyat elle girilmis olabilir. O zaman KDV
        # tabani da elle girilen bilgiden gelir. Bu dali eklemeden elle fiyat
        # ise yaramiyordu: fiyat vardi ama taban bilinmedigi icin `_split_vat`
        # ikisini de None dondurup satiri "eksik" birakiyordu.
        product = await session.get(Product, product_id)
        if product is not None and product.manual_unit_price is not None:
            rate = (
                Decimal(str(product.manual_price_vat_rate))
                if product.manual_price_vat_rate is not None
                else Decimal("0")
            )
            return product.manual_price_vat_included, rate
        return None, Decimal("0")
    rate = Decimal(str(row.vat_rate)) if row.vat_rate is not None else Decimal("0")
    return row.vat_included, rate


def _split_vat(
    price: Decimal, vat_included: bool | None, rate: Decimal
) -> tuple[Decimal | None, Decimal | None]:
    """Tek fiyattan (hariç, dahil) çiftini üretir.

    KDV tabanı bilinmiyorsa **ikisi de None** döner — fiyatı bir tarafa
    yazmak %20'ye varan sessiz hata olurdu.
    """
    if vat_included is None:
        return None, None
    factor = Decimal("1") + rate
    if vat_included:
        excl = (price / factor) if factor > 0 else price
        return excl, price
    return price, price * factor


# --------------------------------------------------------------------------- #
# Maliyet
# --------------------------------------------------------------------------- #
async def cost(
    session: AsyncSession,
    recipe: Recipe,
    *,
    start: datetime | None = None,
    end: datetime | None = None,
    _depth: int = 0,
    _seen: frozenset[int] | None = None,
) -> RecipeCost:
    """Bir reçetenin dönem maliyetini hesaplar.

    `_depth` ve `_seen` özyineleme içindir; dışarıdan verilmez.
    """
    seen = (_seen or frozenset()) | {recipe.id}
    result = RecipeCost(
        recipe_id=recipe.id,
        name=recipe.name,
        recipe_type=recipe.recipe_type,
        portions=Decimal(str(recipe.portions or 1)),
        menu_price=Decimal(str(recipe.menu_price)) if recipe.menu_price else None,
        menu_vat_rate=menu_vat_rate(recipe),
    )

    if _depth > MAX_DEPTH:
        result.problems.append(f"“{recipe.name}”: alt reçete derinliği aşıldı.")
        return result

    items = (
        await session.scalars(
            select(RecipeItem)
            .where(RecipeItem.recipe_id == recipe.id)
            .order_by(RecipeItem.line_no, RecipeItem.id)
        )
    ).all()

    if not items:
        result.problems.append(f"“{recipe.name}”: reçetede malzeme yok.")
        return result

    for item in items:
        line = CostLine(
            line_no=item.line_no,
            name=item.raw_name,
            quantity=Decimal(str(item.quantity)),
            unit=item.unit,
            waste_percent=Decimal(str(item.waste_percent or 0)),
            is_sub_recipe=item.sub_recipe_id is not None,
        )
        result.lines.append(line)

        if item.sub_recipe_id is not None:
            await _cost_sub_recipe(session, item, line, result, seen, _depth, start, end)
        else:
            await _cost_product(session, item, line, result, start, end)

        if line.ok and line.cost_excl is not None and line.cost_incl is not None:
            result.total_excl += line.cost_excl
            result.total_incl += line.cost_incl

    result.total_excl = result.total_excl.quantize(KURUS, rounding=ROUND_HALF_UP)
    result.total_incl = result.total_incl.quantize(KURUS, rounding=ROUND_HALF_UP)
    return result


async def _cost_product(
    session: AsyncSession,
    item: RecipeItem,
    line: CostLine,
    result: RecipeCost,
    start: datetime | None,
    end: datetime | None,
) -> None:
    if item.product_id is None:
        line.problem = "ürün kartına bağlanmadı"
        result.problems.append(f"“{item.raw_name}” ürün kartına bağlanmadı.")
        return

    product = await session.get(Product, item.product_id)
    if product is None:
        line.problem = "ürün kartı bulunamadı"
        result.problems.append(f"“{item.raw_name}” için ürün kartı yok.")
        return

    # Birim uyuşmazlığı sessizce geçilemez: kg cinsinden miktarı adet başına
    # fiyatla çarpmak anlamsız bir sayı üretir.
    if product.base_unit and product.base_unit != item.unit:
        line.problem = f"birim uyuşmuyor ({item.unit} ↔ {product.base_unit})"
        result.problems.append(
            f"“{item.raw_name}”: reçete {item.unit}, alışlar {product.base_unit} "
            "cinsinden. Biri düzeltilmeli."
        )
        return

    price = await pricing.product_price(session, product, start=start, end=end)
    line.price_source = price.source
    if price.price is None:
        line.problem = "bu ürün için hiç birim fiyat yok"
        result.problems.append(f"“{item.raw_name}” için hiç alış fiyatı bulunamadı.")
        return

    vat_included, rate = await _vat_context(session, product.id)
    excl, incl = _split_vat(price.price, vat_included, rate)
    if excl is None or incl is None:
        line.problem = "alış belgesinde KDV durumu belirlenemedi"
        result.problems.append(
            f"“{item.raw_name}”: alış belgesinde satırların KDV dahil mi hariç mi "
            "olduğu belirlenemedi."
        )
        return

    line.unit_price_excl = excl.quantize(Decimal("0.0001"))
    line.unit_price_incl = incl.quantize(Decimal("0.0001"))

    factor = line.quantity * (Decimal("1") + line.waste_percent / HUNDRED)
    line.cost_excl = (excl * factor).quantize(KURUS, rounding=ROUND_HALF_UP)
    line.cost_incl = (incl * factor).quantize(KURUS, rounding=ROUND_HALF_UP)


async def _cost_sub_recipe(
    session: AsyncSession,
    item: RecipeItem,
    line: CostLine,
    result: RecipeCost,
    seen: frozenset[int],
    depth: int,
    start: datetime | None,
    end: datetime | None,
) -> None:
    line.price_source = "alt_recete"

    if item.sub_recipe_id in seen:
        line.problem = "döngüsel alt reçete"
        result.problems.append(
            f"“{item.raw_name}” kendini içeren bir reçete zinciri oluşturuyor."
        )
        return

    sub = await session.get(Recipe, item.sub_recipe_id)
    if sub is None:
        line.problem = "alt reçete bulunamadı"
        result.problems.append(f"“{item.raw_name}” alt reçetesi bulunamadı.")
        return

    sub_cost = await cost(
        session, sub, start=start, end=end, _depth=depth + 1, _seen=seen
    )
    if not sub_cost.complete:
        line.problem = "alt reçetenin maliyeti eksik"
        result.problems.extend(sub_cost.problems)
        return

    # Alt reçete "ne kadar çıkıyor" biliniyorsa birim maliyet oradan; yoksa
    # porsiyon başına maliyet kullanılır.
    if sub.yield_quantity and Decimal(str(sub.yield_quantity)) > 0:
        yield_qty = Decimal(str(sub.yield_quantity))
        if sub.yield_unit and sub.yield_unit != item.unit:
            line.problem = f"birim uyuşmuyor ({item.unit} ↔ {sub.yield_unit})"
            result.problems.append(
                f"“{item.raw_name}”: reçete {item.unit}, alt reçete çıktısı "
                f"{sub.yield_unit} cinsinden."
            )
            return
        unit_excl = sub_cost.total_excl / yield_qty
        unit_incl = sub_cost.total_incl / yield_qty
    else:
        unit_excl = sub_cost.per_portion_excl
        unit_incl = sub_cost.per_portion_incl

    line.unit_price_excl = unit_excl.quantize(Decimal("0.0001"))
    line.unit_price_incl = unit_incl.quantize(Decimal("0.0001"))

    factor = line.quantity * (Decimal("1") + line.waste_percent / HUNDRED)
    line.cost_excl = (unit_excl * factor).quantize(KURUS, rounding=ROUND_HALF_UP)
    line.cost_incl = (unit_incl * factor).quantize(KURUS, rounding=ROUND_HALF_UP)


async def cost_all(
    session: AsyncSession,
    *,
    start: datetime | None = None,
    end: datetime | None = None,
    include_prep: bool = False,
) -> list[RecipeCost]:
    """Tüm aktif reçetelerin maliyeti — porsiyon maliyetine göre azalan."""
    stmt = select(Recipe).where(Recipe.is_active.is_(True))
    if not include_prep:
        stmt = stmt.where(Recipe.recipe_type != RecipeType.prep)
    recipes = (await session.scalars(stmt.order_by(Recipe.name))).all()

    costs = [await cost(session, r, start=start, end=end) for r in recipes]
    costs.sort(key=lambda c: (c.complete, c.per_portion_excl), reverse=True)
    return costs
