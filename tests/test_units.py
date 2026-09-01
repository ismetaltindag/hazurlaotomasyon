"""Miktar/birim normalizasyonu testleri.

Bir birim hatası tabak maliyetini 1000 katına çıkarır; bu yüzden dönüşümler
ve "tanımıyorsam None dönerim" davranışı ayrı ayrı kilitleniyor.
"""
from __future__ import annotations

from decimal import Decimal

import pytest

from app.services.units import (
    ADET,
    KG,
    LT,
    format_quantity,
    parse_quantity,
    unit_price,
)


@pytest.mark.parametrize(
    "raw,amount,unit",
    [
        ("3,00 KG", Decimal("3.00"), KG),
        ("3.00 kg", Decimal("3.00"), KG),
        ("500 GR", Decimal("0.500"), KG),
        ("500g", Decimal("0.500"), KG),
        ("1,5 LT", Decimal("1.5"), LT),
        ("750 ML", Decimal("0.750"), LT),
        ("70 CL", Decimal("0.70"), LT),
        ("2 ST", Decimal("2"), ADET),
        ("2 AD.", Decimal("2"), ADET),
        ("1 ADET", Decimal("1"), ADET),
        ("3 PKT", Decimal("3"), ADET),
        # Gerçek veride görülen uzun yazımlar
        ("1 Kilogram", Decimal("1"), KG),
        ("4 Koli", Decimal("4"), ADET),
        ("1.018 KG", Decimal("1.018"), KG),
    ],
)
def test_parse_quantity_converts_to_base_units(raw, amount, unit):
    parsed_amount, parsed_unit = parse_quantity(raw)
    assert parsed_unit == unit
    assert parsed_amount == amount


def test_bare_number_is_assumed_adet():
    """Fişte çıplak sayı neredeyse her zaman adettir."""
    assert parse_quantity("12") == (Decimal("12"), ADET)


@pytest.mark.parametrize(
    "raw",
    ["", None, "saçma", "3 FUCARA", "KG", "abc 3 kg", "1.2.3 kg", "-5 kg"],
)
def test_unknown_input_returns_none(raw):
    """Uydurmak yok: tanımadığımız birim boş kalır, yanlış maliyet üretmez."""
    assert parse_quantity(raw) == (None, None)


def test_gram_and_kilo_are_comparable():
    """Reçete gramla, fiş kiloyla konuşuyor; ikisi aynı ölçeğe inmeli."""
    from_kg, _ = parse_quantity("1 KG")
    from_gr, _ = parse_quantity("1000 GR")
    assert from_kg == from_gr


def test_millilitre_and_litre_are_comparable():
    """Kokteyl 50 ml, şişe 70 cl — ikisi de litre."""
    bottle, _ = parse_quantity("70 CL")
    pour, _ = parse_quantity("50 ML")
    assert bottle == Decimal("0.70")
    assert pour == Decimal("0.050")
    assert bottle / pour == Decimal("14")  # şişeden 14 servis


@pytest.mark.parametrize(
    "amount,quantity,expected",
    [
        (Decimal("269.70"), Decimal("3"), Decimal("89.9000")),
        (Decimal("100.00"), Decimal("0.500"), Decimal("200.0000")),
        (Decimal("100.00"), None, None),
        (None, Decimal("3"), None),
        (Decimal("100.00"), Decimal("0"), None),   # sıfıra bölme yok
        (Decimal("100.00"), Decimal("-2"), None),
    ],
)
def test_unit_price(amount, quantity, expected):
    assert unit_price(amount, quantity) == expected


@pytest.mark.parametrize(
    "quantity,unit,expected",
    [
        (Decimal("0.500"), KG, "0,5 kg"),
        (Decimal("3.00"), KG, "3 kg"),
        (Decimal("2"), ADET, "2 adet"),
        (Decimal("1.250"), LT, "1,25 lt"),
        (None, None, "—"),
    ],
)
def test_format_quantity(quantity, unit, expected):
    assert format_quantity(quantity, unit) == expected
