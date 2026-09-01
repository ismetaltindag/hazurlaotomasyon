"""Türkçe para ve tarih normalizasyonu — PRD §10.

LLM çıktısına asla güvenmeyiz; para/tarih ayrıştırmasını deterministik yaparız.
"""
from __future__ import annotations

import re
from datetime import date
from decimal import Decimal, InvalidOperation

_CURRENCY_NOISE = re.compile(r"[^\d.,\-]")

# Metindeki tutar öbekleri. Tek bir tutar beklerken iki tutar gelirse rakamları
# yapıştırıp uydurma bir sayı üretmemek için önce token'lara ayırıyoruz.
_AMOUNT_TOKEN = re.compile(r"-?\d[\d.,]*")

# İki tutar arasında yalnızca bunlar varsa ifade bir toplamdır ("966,20 TL + 289,00 TL").
_SUM_RESIDUE = re.compile(r"[\s+]|TL|TRY|₺|KDV|%\s*\d+", re.IGNORECASE)


def parse_money(raw: str | None) -> Decimal | None:
    """'2.840,50 TL' / '₺2.840,50' / '2840.50' -> Decimal('2840.50').

    Kural: son ayraç (',' ya da '.') ondalık ayracıdır; diğerleri binlik.

    Metinde birden fazla tutar varsa:
    - Yalnızca '+' ile bağlıysa toplanır ("966,20 TL + 289,00 TL" -> 1255.20).
      Bu tahmin değil, belgede yazan aritmetik; birden fazla KDV oranı olan
      faturalarda model tam böyle döndürüyor.
    - Başka türlü bağlıysa **None** döner. Yorumlamak yerine alanı boş
      bırakıyoruz; `reconcile_totals` diğer iki alandan kesin değeri türetir.
      (Eskiden rakamlar yapışıp 96.620.289,00 gibi sessiz bir uydurma çıkıyordu.)
    """
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None

    tokens = _AMOUNT_TOKEN.findall(text)
    if not tokens:
        return None
    if len(tokens) > 1:
        if not _is_sum_expression(text, tokens):
            return None
        parts = [_parse_single(token) for token in tokens]
        if any(part is None for part in parts):
            return None
        return sum(parts, Decimal("0"))
    return _parse_single(tokens[0])


def _separators(text: str, tokens: list[str]) -> list[str]:
    """Tutar token'ları *arasındaki* metin parçaları (baş/son kırpıntı hariç)."""
    gaps: list[str] = []
    position = 0
    for token in tokens:
        index = text.index(token, position)
        gaps.append(text[position:index])
        position = index + len(token)
    gaps.append(text[position:])
    return gaps[1:-1]


def _is_sum_expression(text: str, tokens: list[str]) -> bool:
    """Tutarlar yalnızca '+' (ve para birimi gürültüsü) ile mi bağlanmış?"""
    separators = _separators(text, tokens)
    if not separators:
        return False
    for gap in separators:
        if "+" not in gap:
            return False
        if _SUM_RESIDUE.sub("", gap):
            return False
    return True


def _parse_single(raw: str) -> Decimal | None:
    s = _CURRENCY_NOISE.sub("", raw).strip()
    if not s:
        return None

    neg = s.startswith("-")
    # Baştaki/sondaki başıboş ayraç ("1.234,50." gibi) ondalık sanılmasın.
    s = s.strip(".,")
    if not s:
        return None
    s = s.lstrip("-")

    last_comma = s.rfind(",")
    last_dot = s.rfind(".")
    dec_pos = max(last_comma, last_dot)

    if dec_pos == -1:
        int_part, frac_part = s, ""
    else:
        sep = s[dec_pos]
        int_part = s[:dec_pos]
        frac_part = s[dec_pos + 1 :]
        # Son ayraçtan sonra 3 hane varsa ve o ayraç binlik gibi görünüyorsa
        # (ör. "2.840") ondalık değildir.
        if len(frac_part) == 3 and sep in {".", ","}:
            int_part, frac_part = s.replace(".", "").replace(",", ""), ""

    int_part = int_part.replace(".", "").replace(",", "")
    if not int_part and not frac_part:
        return None

    normalized = f"{int_part or '0'}.{frac_part or '0'}"
    try:
        value = Decimal(normalized)
    except InvalidOperation:
        return None
    return -value if neg else value


_DATE_PATTERNS = [
    (re.compile(r"^(\d{4})-(\d{2})-(\d{2})$"), ("y", "m", "d")),   # 2026-07-30
    (re.compile(r"^(\d{1,2})[./-](\d{1,2})[./-](\d{4})$"), ("d", "m", "y")),  # 30.07.2026
    (re.compile(r"^(\d{1,2})[./-](\d{1,2})[./-](\d{2})$"), ("d", "m", "y2")),  # 30.07.26
]


def parse_date(raw: str | None) -> date | None:
    """Türk tarih formatlarını ISO date'e çevirir. UTC saklama çağıran katmanda."""
    if not raw:
        return None
    s = str(raw).strip()
    for pattern, order in _DATE_PATTERNS:
        m = pattern.match(s)
        if not m:
            continue
        parts = dict(zip(order, m.groups()))
        year = parts.get("y")
        if year is None and "y2" in parts:
            year = "20" + parts["y2"]
        try:
            return date(int(year), int(parts["m"]), int(parts["d"]))
        except (ValueError, TypeError):
            return None
    return None


def reconcile_totals(
    subtotal: Decimal | None,
    vat_total: Decimal | None,
    grand_total: Decimal | None,
) -> tuple[Decimal | None, Decimal | None, Decimal | None]:
    """Eksik para alanını diğer ikisinden türetir (ara toplam + KDV = genel toplam).

    LLM bazı fişlerde ara toplamı hiç yazmıyor (yalnızca KDV ve genel toplam
    basılıysa). Üç alandan ikisi biliniyorsa üçüncüsü aritmetikle **kesin**
    belirlenir — tahmin değil. İkiden azı varsa hiçbir şey türetilmez.
    """
    known = sum(v is not None for v in (subtotal, vat_total, grand_total))
    if known != 2:
        return subtotal, vat_total, grand_total

    if subtotal is None:
        subtotal = grand_total - vat_total
    elif vat_total is None:
        vat_total = grand_total - subtotal
    else:
        grand_total = subtotal + vat_total
    return subtotal, vat_total, grand_total


def vat_math_ok(
    subtotal: Decimal | None,
    vat_total: Decimal | None,
    grand_total: Decimal | None,
    tolerance: Decimal = Decimal("0.02"),
) -> bool | None:
    """ara_toplam + KDV ≈ genel_toplam kontrolü (PRD §27 risk azaltma).

    Alanlar eksikse None (kontrol edilemedi) döner.
    """
    if subtotal is None or vat_total is None or grand_total is None:
        return None
    return abs((subtotal + vat_total) - grand_total) <= tolerance
