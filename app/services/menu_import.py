"""Mutfak menü/reçete Excel'inin okunması.

Kaynak: "HAZ URLA MUTFAK MENÜ RECİPE1.xlsx"

Dosyanın yapısı:
- **REÇETE** sayfası: her satır bir tabak. C sütunu menü adı ("v " önekli),
  D sütunu porsiyon gramajı, E sütunu malzemeler — satır sonlarıyla ayrılmış
  `MALZEME-100GR` biçiminde.
- **KURU GIDA / MANAV / KASAP / ŞARKUTERİ / SARF MALZEME**: satın alınan
  malzemelerin ana listesi. Ürün kartları buradan açılır; reçete malzemeleri
  bu listeye eşleştirilir.

Ayrım önemli: ana listeler "ne satın alıyoruz", reçeteler "ne kullanıyoruz".
Reçetedeki bir ad ana listede yoksa bu bir yazım farkı ya da eksik kalemdir
ve **bildirilir** — sessizce yeni ürün kartı açmak, alışı olmayan hayalet
kalemler üretirdi.

Reçetedeki miktarlar "1 PAX" yani tek porsiyon için; `portions=1`.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

from app.services import units
from app.services.product import normalize_product_name

RECIPE_SHEET = "REÇETE"
# Ürün ana listeleri -> gider kategorisi kodu (app.core.enums.DEFAULT_CATEGORIES)
INGREDIENT_SHEETS: dict[str, str] = {
    "KURU GIDA": "market",
    "MANAV": "fruit_vegetable",
    "KASAP": "meat_poultry",
    "ŞARKUTERİ": "market",
    "SARF MALZEME": "kitchen_supply",
}

# Menü bölümü başlıkları — tabak değil, ayraç satırı.
SECTION_WORDS = {
    "İKRAMLIKLAR",
    "FERMENTE ESLIKCILER",
    "BASLANGICLAR",
    "SALATALAR",
    "ARASICAKLAR",
    "ANA YEMEK",
    "TATLILAR",
    "İÇECEKLER",
}
# Tekrar eden sütun başlığı satırları.
HEADER_WORDS = {"MENU", "REÇETELER", "REÇETE/1 PAX", "GRAMAJ/1 PRS"}

# "100GR", "0,5ADT", "1 ADET", "30ML" — adın sonundaki miktar öbeği.
_TRAILING_QUANTITY = re.compile(
    r"[-–\s]\s*(\d+(?:[.,]\d+)?)\s*"
    # Sıra önemli: uzun biçimler önce, yoksa "GR" -> "G" + artık "R" olur.
    r"(GRAM|GR|KG|ML|CL|LT|ADET|ADT|AD|PORSIYON|DEMET|DAL|KILO|L|G)\s*$",
    re.IGNORECASE,
)
# "KUZU KOKOREÇ-100GR(2ADET)" -> parantezli ek bilgi ayrılır.
_PAREN = re.compile(r"\(([^)]*)\)")


@dataclass
class ImportedItem:
    raw_name: str
    quantity: Decimal
    unit: str
    note: str | None = None


@dataclass
class ImportedRecipe:
    name: str
    section: str
    portion_note: str | None = None
    items: list[ImportedItem] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class MenuFile:
    recipes: list[ImportedRecipe] = field(default_factory=list)
    # ana listelerden gelen ürünler: normalize ad -> (görünen ad, kategori kodu)
    products: dict[str, tuple[str, str]] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


def _clean(value) -> str:
    return "" if value is None else str(value).strip()


def split_ingredient(text: str) -> tuple[str, Decimal | None, str | None, str | None]:
    """'KURU NOHUT-60GR' -> ('KURU NOHUT', 0.060, 'kg', None).

    Ayraç tire olabilir de olmayabilir de ("DERİ PEYNİRİ 2 YILLIK 80GR").
    Parantez içi nota düşer, miktarı bozmaz.
    """
    raw = " ".join(text.split())
    if not raw:
        return "", None, None, None

    note = None
    paren = _PAREN.search(raw)
    if paren:
        note = paren.group(1).strip() or None
        raw = _PAREN.sub("", raw).strip()

    match = _TRAILING_QUANTITY.search(raw)
    if not match:
        return raw.rstrip("-–").strip(), None, None, note

    name = raw[: match.start()].rstrip("-– ").strip()
    quantity, unit = units.parse_quantity(f"{match.group(1)} {match.group(2)}")
    return name, quantity, unit, note


def read(path: Path) -> MenuFile:
    """Excel'i okur; hiçbir şey yazmaz."""
    from openpyxl import load_workbook

    workbook = load_workbook(path, data_only=True)
    result = MenuFile()

    # --- Ürün ana listeleri ------------------------------------------------ #
    for sheet_name, category in INGREDIENT_SHEETS.items():
        if sheet_name not in workbook.sheetnames:
            result.warnings.append(f"“{sheet_name}” sayfası dosyada yok.")
            continue
        worksheet = workbook[sheet_name]
        for row in worksheet.iter_rows(values_only=True):
            values = [_clean(cell) for cell in row]
            name = next((v for v in values if v), "")
            if not name:
                continue
            upper = name.upper()
            if upper == sheet_name or upper in {"BİRİM", "MİKTAR"}:
                continue
            normalized = normalize_product_name(name)
            if normalized and normalized not in result.products:
                result.products[normalized] = (name, category)

    # --- Reçeteler --------------------------------------------------------- #
    if RECIPE_SHEET not in workbook.sheetnames:
        result.warnings.append(f"“{RECIPE_SHEET}” sayfası dosyada yok.")
        return result

    worksheet = workbook[RECIPE_SHEET]
    section = "—"
    for row_index, row in enumerate(worksheet.iter_rows(values_only=True), start=1):
        values = [_clean(cell) for cell in row]
        menu = values[2] if len(values) > 2 else ""
        gram = values[3] if len(values) > 3 else ""
        body = values[4] if len(values) > 4 else ""

        if not menu and not body:
            continue
        upper = menu.upper()
        if upper in HEADER_WORDS or upper in {"MENU"}:
            continue
        if upper in SECTION_WORDS:
            section = menu
            continue
        if not body:
            # Gramajı ve malzemesi olmayan satır (açıklama notu) — atlanır.
            continue

        name = menu.lstrip("v ").strip() or f"(adsız satır {row_index})"
        recipe = ImportedRecipe(
            name=name, section=section, portion_note=gram or None
        )

        for piece in body.splitlines():
            piece = piece.strip()
            if not piece:
                continue
            ingredient, quantity, unit, note = split_ingredient(piece)
            if not ingredient:
                continue
            if quantity is None or unit is None:
                recipe.warnings.append(f"“{piece}” miktarı okunamadı")
                continue
            recipe.items.append(
                ImportedItem(
                    raw_name=ingredient, quantity=quantity, unit=unit, note=note
                )
            )

        if recipe.items or recipe.warnings:
            result.recipes.append(recipe)

    return result
