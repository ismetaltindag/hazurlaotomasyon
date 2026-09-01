"""Rapor dönem sınırları + tutar tamamlama testleri.

Dönem sınırları kritik: yerel saatte (UTC+3) hesaplanıp UTC olarak bindlenmezse
ay başı/sonu kayıtları yanlış aya düşer.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pytest

from app.services.normalize import reconcile_totals
from app.services.report import money, period_range

# 31 Temmuz 2026, 09:00 Istanbul (= 06:00 UTC)
NOW = datetime(2026, 7, 31, 6, 0, tzinfo=timezone.utc)


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


@pytest.mark.parametrize(
    "key,start,end",
    [
        # Istanbul gün başlangıcı = bir önceki gün 21:00 UTC
        ("today", "2026-07-30T21:00:00+00:00", "2026-07-31T21:00:00+00:00"),
        ("week", "2026-07-24T21:00:00+00:00", "2026-07-31T21:00:00+00:00"),
        ("this_month", "2026-06-30T21:00:00+00:00", "2026-07-31T21:00:00+00:00"),
        ("last_month", "2026-05-31T21:00:00+00:00", "2026-06-30T21:00:00+00:00"),
    ],
)
def test_period_bounds_are_utc(key, start, end):
    s, e, _ = period_range(key, NOW)
    assert _iso(s) == start
    assert _iso(e) == end


def _row(receipt_id, supplier, total, supplier_id=None):
    from app.services.report import ReportRow

    return ReportRow(
        receipt_id=receipt_id,
        doc_date=None,
        supplier=supplier,
        document_number=None,
        document_type="Fiş",
        category="(atanmadı)",
        subtotal=None,
        vat=None,
        total=Decimal(total),
        payment="Nakit",
        uploader="Ismet",
        approver=None,
        approved_at=None,
        note=None,
        supplier_id=supplier_id,
    )


def _report(rows):
    from app.services.report import Report

    return Report(period_key="all", label="Tüm zamanlar", start=None, end=None, rows=rows)


def test_by_supplier_groups_on_identity_not_spelling():
    """Aynı tedarikçi kimliği -> tek satır, yazım farkı olsa bile."""
    report = _report(
        [
            _row(1, "MACROCENTER (MIGROS TICARET A.S.)", "1000.00", supplier_id=3),
            _row(2, "MİGROS", "500.00", supplier_id=3),
        ]
    )
    groups = report.by_supplier()
    assert len(groups) == 1
    label, count, amount = groups[0]
    assert count == 2
    assert amount == Decimal("1500.00")
    assert label == "MACROCENTER (MIGROS TICARET A.S.)"


def test_by_supplier_keeps_distinct_identities_apart():
    report = _report(
        [
            _row(1, "Pietra Turizm", "100.00", supplier_id=4),
            _row(2, "Pietra Tourism", "100.00", supplier_id=5),
        ]
    )
    assert len(report.by_supplier()) == 2


def test_by_supplier_falls_back_to_name_when_unlinked():
    """Kimliğe bağlanmamış eski kayıtlar isimle gruplanmaya devam eder."""
    report = _report(
        [
            _row(1, "A101  Yeni Mağazacılık", "50.00"),
            _row(2, "a101 yeni mağazacılık", "50.00"),
        ]
    )
    assert len(report.by_supplier()) == 1


def test_all_period_has_no_bounds():
    s, e, label = period_range("all", NOW)
    assert s is None and e is None
    assert label == "Tüm zamanlar"


def test_month_labels_are_turkish():
    assert period_range("this_month", NOW)[2] == "Temmuz 2026"
    assert period_range("last_month", NOW)[2] == "Haziran 2026"


def test_last_month_crosses_year_boundary():
    jan = datetime(2026, 1, 15, 6, 0, tzinfo=timezone.utc)
    s, e, label = period_range("last_month", jan)
    assert label == "Aralık 2025"
    # Aralık 2025 başı, Istanbul saatiyle 01.12.2025 00:00 -> 30.11.2025 21:00 UTC
    assert _iso(s) == "2025-11-30T21:00:00+00:00"
    assert _iso(e) == "2025-12-31T21:00:00+00:00"


def test_this_month_in_december_rolls_to_next_year():
    dec = datetime(2026, 12, 10, 6, 0, tzinfo=timezone.utc)
    s, e, label = period_range("this_month", dec)
    assert label == "Aralık 2026"
    assert _iso(e) == "2026-12-31T21:00:00+00:00"


def test_unknown_period_raises():
    with pytest.raises(ValueError):
        period_range("gelecek_hafta", NOW)


# --------------------------------------------------------------------------- #
# Tutar tamamlama — gerçek fişlerde ara toplam sık sık boş geliyor
# --------------------------------------------------------------------------- #
D = Decimal


def test_missing_subtotal_is_derived():
    # A101 fişi: yalnızca KDV ve genel toplam okundu
    assert reconcile_totals(None, D("1.21"), D("105.85")) == (
        D("104.64"), D("1.21"), D("105.85")
    )


def test_missing_vat_is_derived():
    assert reconcile_totals(D("90.91"), None, D("100.00")) == (
        D("90.91"), D("9.09"), D("100.00")
    )


def test_missing_grand_total_is_derived():
    assert reconcile_totals(D("90.91"), D("9.09"), None) == (
        D("90.91"), D("9.09"), D("100.00")
    )


def test_complete_totals_are_untouched():
    # Tutarsız olsa bile üç alan da okunduysa dokunmayız — düzeltme değil, tamamlama
    assert reconcile_totals(D("10"), D("2"), D("99")) == (D("10"), D("2"), D("99"))


def test_too_few_known_fields_derives_nothing():
    assert reconcile_totals(None, None, D("100")) == (None, None, D("100"))
    assert reconcile_totals(None, None, None) == (None, None, None)


def test_money_uses_turkish_format():
    assert money(D("1247.52")) == "1.247,52 TL"
    assert money(D("0")) == "0,00 TL"
    assert money(None) == "—"
