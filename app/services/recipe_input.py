"""Reçetenin metinden okunması.

Neden metin: 20 malzemeli bir reçeteyi Telegram butonlarıyla girmek işkence,
web paneli ise şu an salt okuma. Serbest metin, mevcut yetki akışını
değiştirmeden çalışan en kısa yol.

Biçim — ilk satır reçete başlığı, sonrakiler malzeme:

    Menemen | 4 porsiyon | menü 180
    yumurta | 6 adet
    domates | 400 gr | fire 10
    yeşil biber | 150 gr
    tereyağı | 30 gr | fire 0 | kahvaltıda 50 gr

Kurallar:
- Alanlar `|` ile ayrılır, baştaki/sondaki boşluk önemsiz.
- Miktar `services/units.py` ile çözülür ("400 gr" -> 0,4 kg).
- `fire N` isteğe bağlı zayiat yüzdesi; yazılmazsa 0.
- `menü N` isteğe bağlı satış fiyatı (food cost yüzdesi için).
- `tip: kokteyl` / `tip: hazırlık` başlıkta türü değiştirir; varsayılan tabak.
- Kalan alanlar not sayılır.

Malzemeler **yeni ürün kartı AÇMAZ**: reçetedeki yazım hatası, hiç alışı
olmayan hayalet bir ürün yaratır ve maliyet sessizce eksik kalırdı. Eşleşmeyen
malzeme kaydedilir ama `product_id` boş bırakılıp kullanıcıya bildirilir.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.enums import RecipeType
from app.db.models import Product, ProductAlias, Recipe, RecipeItem
from app.services import units
from app.services.product import normalize_product_name

_PORTIONS = re.compile(r"(\d+(?:[.,]\d+)?)\s*(?:porsiyon|porsyon|kisi|kişi|adet)?", re.I)
_WASTE = re.compile(r"fire\s*[:=]?\s*(\d+(?:[.,]\d+)?)\s*%?", re.I)
_MENU = re.compile(r"men[uü]\s*[:=]?\s*([\d.,]+)", re.I)
_TYPE = re.compile(r"tip\s*[:=]\s*(\w+)", re.I)

_TYPE_WORDS = {
    "kokteyl": RecipeType.cocktail,
    "bar": RecipeType.cocktail,
    "icecek": RecipeType.cocktail,
    "içecek": RecipeType.cocktail,
    "hazirlik": RecipeType.prep,
    "hazırlık": RecipeType.prep,
    "sos": RecipeType.prep,
    "ara": RecipeType.prep,
    "tabak": RecipeType.dish,
    "yemek": RecipeType.dish,
}


@dataclass
class ParsedItem:
    raw_name: str
    quantity: Decimal
    unit: str
    waste_percent: Decimal = Decimal("0")
    note: str | None = None


@dataclass
class ParsedRecipe:
    name: str = ""
    recipe_type: RecipeType = RecipeType.dish
    portions: Decimal = Decimal("1")
    menu_price: Decimal | None = None
    yield_quantity: Decimal | None = None
    yield_unit: str | None = None
    items: list[ParsedItem] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return bool(self.name) and bool(self.items) and not self.errors


def _decimal(text: str) -> Decimal | None:
    try:
        return Decimal(text.replace(".", "").replace(",", ".")) if "," in text else Decimal(text)
    except Exception:  # noqa: BLE001
        return None


def parse(text: str) -> ParsedRecipe:
    """Serbest metni yapılandırılmış reçeteye çevirir."""
    parsed = ParsedRecipe()
    lines = [ln.strip() for ln in (text or "").splitlines()]
    lines = [ln for ln in lines if ln and not ln.startswith("#")]

    if not lines:
        parsed.errors.append("Boş reçete.")
        return parsed

    _parse_header(lines[0], parsed)

    for line_no, line in enumerate(lines[1:], start=1):
        parts = [p.strip() for p in line.split("|")]
        name = parts[0]
        if not name:
            continue
        if len(parts) < 2:
            parsed.errors.append(f"{line_no}. malzeme (“{name}”): miktar yazılmamış.")
            continue

        quantity, unit = units.parse_quantity(parts[1])
        if quantity is None or unit is None:
            parsed.errors.append(
                f"{line_no}. malzeme (“{name}”): “{parts[1]}” miktar olarak "
                "okunamadı. Örnek: 400 gr, 1,5 lt, 2 adet."
            )
            continue

        waste = Decimal("0")
        notes: list[str] = []
        for extra in parts[2:]:
            match = _WASTE.search(extra)
            if match:
                value = _decimal(match.group(1))
                if value is not None:
                    waste = value
                continue
            if extra:
                notes.append(extra)

        parsed.items.append(
            ParsedItem(
                raw_name=name,
                quantity=quantity,
                unit=unit,
                waste_percent=waste,
                note=" · ".join(notes) or None,
            )
        )

    if not parsed.items and not parsed.errors:
        parsed.errors.append("Reçetede hiç malzeme yok.")
    return parsed


def _parse_header(header: str, parsed: ParsedRecipe) -> None:
    parts = [p.strip() for p in header.split("|")]
    parsed.name = parts[0]
    if not parsed.name:
        parsed.errors.append("Reçete adı yok (ilk satır).")

    for extra in parts[1:]:
        type_match = _TYPE.search(extra)
        if type_match:
            word = type_match.group(1).lower()
            parsed.recipe_type = _TYPE_WORDS.get(word, parsed.recipe_type)
            continue

        menu_match = _MENU.search(extra)
        if menu_match:
            value = _decimal(menu_match.group(1))
            if value is not None:
                parsed.menu_price = value
            continue

        # "2,5 lt" gibi bir çıktı miktarı (ara hazırlıklar için)
        quantity, unit = units.parse_quantity(extra)
        if quantity is not None and unit is not None and "porsiyon" not in extra.lower():
            parsed.yield_quantity, parsed.yield_unit = quantity, unit
            continue

        portion_match = _PORTIONS.search(extra)
        if portion_match:
            value = _decimal(portion_match.group(1))
            if value and value > 0:
                parsed.portions = value


# --------------------------------------------------------------------------- #
# Kaydetme
# --------------------------------------------------------------------------- #
async def _find_product(session: AsyncSession, raw_name: str) -> Product | None:
    """Yalnızca **mevcut** ürünle eşleştirir; yeni kart açmaz."""
    normalized = normalize_product_name(raw_name)
    if not normalized:
        return None
    found = await session.scalar(
        select(Product).where(
            Product.normalized_name == normalized, Product.merged_into_id.is_(None)
        )
    )
    if found is not None:
        return found
    alias = await session.scalar(
        select(ProductAlias).where(ProductAlias.normalized_name == normalized)
    )
    return await session.get(Product, alias.product_id) if alias else None


async def save(
    session: AsyncSession, parsed: ParsedRecipe
) -> tuple[Recipe, list[str]]:
    """Ayrıştırılmış reçeteyi kaydeder. Geri dönüş: (reçete, eşleşmeyen malzemeler).

    Aynı adlı reçete varsa malzemeleri değiştirilir (yeniden girme = güncelleme).
    """
    normalized = normalize_product_name(parsed.name)
    recipe = await session.scalar(
        select(Recipe).where(Recipe.normalized_name == normalized)
    )
    if recipe is None:
        recipe = Recipe(name=parsed.name, normalized_name=normalized)
        session.add(recipe)
    else:
        for existing in (
            await session.scalars(
                select(RecipeItem).where(RecipeItem.recipe_id == recipe.id)
            )
        ).all():
            await session.delete(existing)

    recipe.name = parsed.name
    recipe.recipe_type = parsed.recipe_type
    recipe.portions = parsed.portions
    recipe.menu_price = parsed.menu_price
    recipe.yield_quantity = parsed.yield_quantity
    recipe.yield_unit = parsed.yield_unit
    recipe.is_active = True
    await session.flush()

    unmatched: list[str] = []
    for line_no, item in enumerate(parsed.items, start=1):
        product = await _find_product(session, item.raw_name)
        sub_recipe = None
        if product is None:
            sub_normalized = normalize_product_name(item.raw_name)
            sub_recipe = await session.scalar(
                select(Recipe).where(
                    Recipe.normalized_name == sub_normalized, Recipe.id != recipe.id
                )
            )
            if sub_recipe is None:
                unmatched.append(item.raw_name)

        session.add(
            RecipeItem(
                recipe_id=recipe.id,
                line_no=line_no,
                product_id=product.id if product else None,
                sub_recipe_id=sub_recipe.id if sub_recipe else None,
                raw_name=item.raw_name[:256],
                quantity=item.quantity,
                unit=item.unit,
                waste_percent=item.waste_percent,
                note=item.note,
            )
        )

    return recipe, unmatched
