"""Miktar ve birim normalizasyonu — reçete maliyetinin temeli.

Fiş satırında miktar "3,00 KG", "2 ST", "500 GR", "1,5 LT" gibi geliyor.
Reçetede ise "200 ml süt" yazacak. İkisini çarpabilmek için her şeyi **üç
temel birime** indiriyoruz: `kg`, `lt`, `adet`.

LLM'e bırakılmaz: para normalizasyonunda olduğu gibi burada da deterministik
olmak şart. Bir birim hatası tabak maliyetini 1000 katına çıkarır.

Bilinmeyen birimde **None** döner — uydurmak yerine boş bırakıyoruz; boş
miktar raporda görünür, yanlış miktar sessizce yanlış maliyet üretir.
"""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

from app.services.supplier import fold

# Temel birimler
KG = "kg"
LT = "lt"
ADET = "adet"
BASE_UNITS = (KG, LT, ADET)

# Yazım -> (temel birim, çarpan). Çarpan Decimal: float yuvarlaması maliyete
# sızmasın.
_UNIT_MAP: dict[str, tuple[str, Decimal]] = {
    # Ağırlık
    "KG": (KG, Decimal(1)),
    "KILO": (KG, Decimal(1)),
    "KILOGRAM": (KG, Decimal(1)),
    "KGM": (KG, Decimal(1)),
    "GR": (KG, Decimal("0.001")),
    "G": (KG, Decimal("0.001")),
    "GRAM": (KG, Decimal("0.001")),
    "MG": (KG, Decimal("0.000001")),
    # Hacim
    "LT": (LT, Decimal(1)),
    "L": (LT, Decimal(1)),
    "LITRE": (LT, Decimal(1)),
    "ML": (LT, Decimal("0.001")),
    "MILILITRE": (LT, Decimal("0.001")),
    "CL": (LT, Decimal("0.01")),
    "CC": (LT, Decimal("0.001")),
    # Sayı
    "ADET": (ADET, Decimal(1)),
    "AD": (ADET, Decimal(1)),
    "AD.": (ADET, Decimal(1)),
    "ADT": (ADET, Decimal(1)),   # mutfak reçetelerinde yaygın kısaltma
    "ST": (ADET, Decimal(1)),      # ÖKC fişlerinde yaygın
    "STK": (ADET, Decimal(1)),
    "PK": (ADET, Decimal(1)),
    "PKT": (ADET, Decimal(1)),
    "PAKET": (ADET, Decimal(1)),
    "KUTU": (ADET, Decimal(1)),
    "KOLI": (ADET, Decimal(1)),
    "CUVAL": (ADET, Decimal(1)),
    "SISE": (ADET, Decimal(1)),
    "TANE": (ADET, Decimal(1)),
    "DESTE": (ADET, Decimal(1)),
    "DEMET": (ADET, Decimal(1)),
    "ROLE": (ADET, Decimal(1)),
    "TEPSI": (ADET, Decimal(1)),
    "PORSIYON": (ADET, Decimal(1)),
}

# UYARI — ambalaj birimleri: "koli", "paket", "kutu" burada 1 adet sayılıyor,
# yani birim fiyat *ambalaj başına* çıkıyor (4 koli / 1.396 TL -> 349 TL/koli,
# tek havlu başına değil). Gider takibi için doğru; reçetede ambalajın İÇİNDEKİ
# miktar kullanılacaksa ürün kartına ambalaj büyüklüğü eklenmeli. Bu bilinçli
# bir eksik: fişte kaç adet içerdiği yazmıyor, uydurmak yerine boş bırakıyoruz.

# "3,00 KG" / "2ST" / "0.5 lt" / "12" — sayı sonra (isteğe bağlı) birim
_QUANTITY = re.compile(r"^\s*(-?[\d.,]+)\s*([A-Z.]*)\s*$")


def parse_quantity(raw: str | None) -> tuple[Decimal | None, str | None]:
    """'3,00 KG' -> (Decimal('3.000'), 'kg'); '500 GR' -> (Decimal('0.500'), 'kg').

    Birim yazılmamışsa `adet` varsayılır — fişte çıplak sayı neredeyse her
    zaman adettir. Birim tanınmazsa (None, None) döner.
    """
    if raw is None:
        return None, None
    text = fold(str(raw)).strip()
    if not text:
        return None, None

    match = _QUANTITY.match(text)
    if not match:
        return None, None

    number_raw, unit_raw = match.group(1), match.group(2).strip(".")
    amount = _parse_number(number_raw)
    if amount is None:
        return None, None

    if not unit_raw:
        return amount, ADET

    mapped = _UNIT_MAP.get(unit_raw)
    if mapped is None:
        return None, None
    base, factor = mapped
    return amount * factor, base


def _parse_number(raw: str) -> Decimal | None:
    """TR/EN ondalık ayracını çözer. '3,00' ve '3.00' aynı sayı.

    Miktarlarda binlik ayracı pratikte görülmüyor (kimse 1.234 kg almıyor),
    bu yüzden tek ayraç her zaman ondalıktır — para ayrıştırmasından farkı bu.
    """
    text = raw.strip()
    if not text:
        return None
    if "," in text and "." in text:
        # "1.234,5" -> binlik nokta + ondalık virgül
        text = text.replace(".", "").replace(",", ".")
    else:
        text = text.replace(",", ".")
    if text.count(".") > 1:
        return None
    try:
        value = Decimal(text)
    except InvalidOperation:
        return None
    return value if value >= 0 else None


def unit_price(amount: Decimal | None, quantity: Decimal | None) -> Decimal | None:
    """Birim fiyat = satır tutarı / miktar.

    Fişlerin çoğunda birim fiyat basılı değil; tutar ve miktar var. Sıfır ya da
    eksik miktarda bölme yapılmaz.
    """
    if amount is None or quantity is None or quantity <= 0:
        return None
    return (amount / quantity).quantize(Decimal("0.0001"))


def format_quantity(quantity: Decimal | None, unit: str | None) -> str:
    """Ekranda gösterim: 0.500 kg -> '0,5 kg', 2 adet -> '2 adet'."""
    if quantity is None or unit is None:
        return "—"
    normalized = quantity.normalize()
    text = format(normalized, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return f"{text.replace('.', ',')} {unit}"
