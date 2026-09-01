from datetime import date
from decimal import Decimal

import pytest

from app.services.normalize import parse_date, parse_money, reconcile_totals, vat_math_ok


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("2.840,50 TL", Decimal("2840.50")),
        ("₺ 2.840,50", Decimal("2840.50")),
        ("2840,50", Decimal("2840.50")),
        ("2840.50", Decimal("2840.50")),
        ("2.840", Decimal("2840")),       # binlik nokta, ondalık yok
        ("1.234.567,89", Decimal("1234567.89")),
        ("4.850,00 TL", Decimal("4850.00")),
        ("-15,00", Decimal("-15.00")),
        ("", None),
        (None, None),
    ],
)
def test_parse_money(raw, expected):
    assert parse_money(raw) == expected


@pytest.mark.parametrize(
    "raw,expected",
    [
        # Birden fazla KDV oranı olan faturada model tutarları '+' ile döndürüyor.
        # Toplamak yorum değil, belgede yazan aritmetik.
        ("966,20 TL + 289,00 TL", Decimal("1255.20")),
        ("966,20+289,00", Decimal("1255.20")),
        ("100,00 TL + 20,00 TL + 5,50 TL", Decimal("125.50")),
        # '+' yoksa niyet belirsiz: rakamları yapıştırıp sayı UYDURMAYIZ.
        # Gerçek regresyon: bu girdi eskiden 96.620.289,00 üretiyordu.
        ("966,20 TL 289,00 TL", None),
        ("1.255,20 (966,20 + 289,00)", None),
        ("966,20 / 289,00", None),
        ("8,33 ve 1,21", None),
        # Başıboş ayraç ondalık sanılmamalı
        ("1.234,50.", Decimal("1234.50")),
        (",", None),
        ("TL", None),
    ],
)
def test_parse_money_multiple_amounts(raw, expected):
    assert parse_money(raw) == expected


def test_multi_vat_invoice_reconciles_exactly():
    """#11 regresyonu: KDV okunamayınca ara toplam ve genel toplamdan türetilir."""
    subtotal = parse_money("7.721,00 TL")
    vat = parse_money("966,20 TL / 289,00 TL")  # belirsiz -> None
    grand = parse_money("8.976,20 TL")
    assert vat is None

    subtotal, vat, grand = reconcile_totals(subtotal, vat, grand)
    assert vat == Decimal("1255.20")
    assert vat_math_ok(subtotal, vat, grand) is True


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("30.07.2026", date(2026, 7, 30)),
        ("30/07/2026", date(2026, 7, 30)),
        ("30-07-2026", date(2026, 7, 30)),
        ("2026-07-30", date(2026, 7, 30)),
        ("30.07.26", date(2026, 7, 30)),
        ("saçma", None),
        (None, None),
    ],
)
def test_parse_date(raw, expected):
    assert parse_date(raw) == expected


def test_vat_math():
    assert vat_math_ok(Decimal("4409.09"), Decimal("440.91"), Decimal("4850.00")) is True
    assert vat_math_ok(Decimal("100"), Decimal("20"), Decimal("200")) is False
    assert vat_math_ok(None, Decimal("20"), Decimal("120")) is None
