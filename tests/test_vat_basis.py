"""Satır tutarlarının KDV dahil mi hariç mi olduğunun tespiti.

Gerçek veride iki desen de var ve karıştırmak maliyeti doğrudan %20 kaydırır:
- ÖKC fişi (Migros): satırlar toplamı genel toplama eşit -> KDV dahil
- e-Fatura (META): satırlar toplamı ara toplama eşit -> KDV hariç
"""
from __future__ import annotations

from decimal import Decimal

import pytest

from app.services.line_items import detect_vat_basis


def D(value: str) -> Decimal:
    return Decimal(value)


def test_okc_receipt_lines_are_vat_inclusive():
    """Gerçek veri — Migros fişi #8: satırlar 1006,71 = genel toplam."""
    basis = detect_vat_basis(
        line_total=D("1006.71"),
        subtotal=D("997.93"),
        vat_total=D("8.78"),
        grand_total=D("1006.71"),
    )
    assert basis.included is True
    assert basis.rate == Decimal("0.0088")


def test_einvoice_lines_are_vat_exclusive():
    """Gerçek veri — META faturası #10: satırlar 7721,00 = ara toplam."""
    basis = detect_vat_basis(
        line_total=D("7721.00"),
        subtotal=D("7721.00"),
        vat_total=D("1255.20"),
        grand_total=D("8976.20"),
    )
    assert basis.included is False
    assert basis.rate == Decimal("0.1626")


def test_closer_total_wins_even_when_inexact():
    """Satırlar birebir tutmaz (yuvarlama, okunamayan satır); yakın olan kazanır."""
    basis = detect_vat_basis(
        line_total=D("1000.00"),
        subtotal=D("850.00"),
        vat_total=D("150.00"),
        grand_total=D("1000.00"),
    )
    assert basis.included is True


def test_equidistant_is_undetermined():
    """Eşit uzaklıkta tahmin yürütmüyoruz — yanlış taraf %20 kaydırır."""
    basis = detect_vat_basis(
        line_total=D("100.00"),
        subtotal=D("90.00"),
        vat_total=D("20.00"),
        grand_total=D("110.00"),
    )
    assert basis.included is None
    assert "eşit uzaklıkta" in basis.reason


def test_missing_totals_is_undetermined():
    basis = detect_vat_basis(D("500.00"), None, None, None)
    assert basis.included is None
    assert basis.rate is None


def test_only_subtotal_known_means_exclusive():
    basis = detect_vat_basis(D("500.00"), D("500.00"), None, None)
    assert basis.included is False


def test_only_grand_total_known_means_inclusive():
    basis = detect_vat_basis(D("500.00"), None, None, D("500.00"))
    assert basis.included is True


def test_no_line_total_is_undetermined():
    basis = detect_vat_basis(D("0"), D("100.00"), D("20.00"), D("120.00"))
    assert basis.included is None


@pytest.mark.parametrize(
    "subtotal,vat,expected_rate",
    [
        (D("100.00"), D("20.00"), Decimal("0.2000")),
        (D("100.00"), D("10.00"), Decimal("0.1000")),
        (D("100.00"), D("1.00"), Decimal("0.0100")),
        (D("0"), D("20.00"), None),        # sıfıra bölme yok
        (None, D("20.00"), None),
    ],
)
def test_effective_vat_rate(subtotal, vat, expected_rate):
    basis = detect_vat_basis(D("120.00"), subtotal, vat, D("120.00"))
    assert basis.rate == expected_rate
