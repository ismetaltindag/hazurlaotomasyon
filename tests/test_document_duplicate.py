"""Belge kimliğine göre mükerrer kontrolü (duplicate.py katman 3).

Dosya hash'i aynı fişin yeniden çekilmiş fotoğrafını yakalayamıyordu: gerçek
veride aynı META faturası üç, aynı Migros fişi iki kez girmişti. Bu testler
okunan alanlara (tedarikçi + belge no / gün + tutar) dayanan kontrolü korur.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from app.core.enums import PaymentMethod, ReceiptStatus
from app.db.models import ExpenseRecord, Receipt, Supplier
from app.services import duplicate, expense as svc
from app.vision.base import ExtractionResult
from tests.test_document_control import database, person


# --------------------------------------------------------------------------- #
# Saf fonksiyonlar
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("FİŞ NO: 0045", "45"),
        ("fis no 45", "45"),
        ("0045", "45"),
        ("Belge No: ABC-2026/000123", "ABC2026000123"),
        ("ABC2026000000123", "ABC2026000000123"),  # harfli numarada sıfırlar korunur
        ("", None),
        (None, None),
        ("  -  ", None),
    ],
)
def test_normalize_document_number(raw, expected):
    assert duplicate.normalize_document_number(raw) == expected


def test_day_total_key_is_shared_definition():
    when = datetime(2026, 9, 14, 15, 30, tzinfo=timezone.utc)
    assert duplicate.day_total_key(3, when, Decimal("4250.00")) == (3, "2026-09-14", Decimal("4250.00"))
    assert duplicate.day_total_key(3, None, None) == (3, None, None)


# --------------------------------------------------------------------------- #
# Veritabanı ile
# --------------------------------------------------------------------------- #
DAY = datetime(2026, 9, 14, tzinfo=timezone.utc)


async def _existing(s, owner, supplier, *, number=None, total="4250.00", day=DAY,
                    status=ReceiptStatus.approved, tax=None):
    receipt = Receipt(uploader_id=owner.id, status=status)
    s.add(receipt)
    await s.flush()
    s.add(ExpenseRecord(
        receipt_id=receipt.id, supplier_id=supplier.id if supplier else None,
        supplier_name=supplier.name if supplier else "?", tax_number=tax,
        document_number=number, document_date=day, grand_total=Decimal(total),
        payment_method=PaymentMethod.cash,
    ))
    await s.flush()
    return receipt


async def _incoming(s, owner, supplier, *, number=None, total="4250.00", day=DAY, tax=None):
    receipt = Receipt(uploader_id=owner.id, status=ReceiptStatus.pending_approval)
    s.add(receipt)
    await s.flush()
    record = ExpenseRecord(
        receipt_id=receipt.id, supplier_id=supplier.id if supplier else None,
        supplier_name=supplier.name if supplier else "?", tax_number=tax,
        document_number=number, document_date=day, grand_total=Decimal(total),
        payment_method=PaymentMethod.cash,
    )
    s.add(record)
    await s.flush()
    return receipt, record


async def _supplier(s, name="META GIDA"):
    row = Supplier(name=name, normalized_name=name)
    s.add(row)
    await s.flush()
    return row


def _run(body):
    async def check():
        engine, sessions = await database()
        try:
            async with sessions() as s:
                owner = await person(s)
                await body(s, owner)
        finally:
            await engine.dispose()
    asyncio.run(check())


def test_same_document_number_is_found_even_with_different_total():
    """Yeniden çekilen fotoğrafta tutar yanlış okunsa da belge no yakalar."""
    async def body(s, owner):
        meta = await _supplier(s)
        first = await _existing(s, owner, meta, number="FİŞ NO 0045")
        _, record = await _incoming(s, owner, meta, number="45", total="4205.00")
        dup = await svc.find_document_duplicate(s, record)
        assert dup is not None
        assert (dup.receipt_id, dup.reason, dup.approved) == (first.id, "document_number", True)
    _run(body)


def test_same_supplier_day_total_is_suspected_when_number_unread():
    async def body(s, owner):
        meta = await _supplier(s)
        first = await _existing(s, owner, meta, number=None)
        _, record = await _incoming(s, owner, meta, number=None,
                                    day=datetime(2026, 9, 14, 18, 0, tzinfo=timezone.utc))
        dup = await svc.find_document_duplicate(s, record)
        assert dup is not None and dup.receipt_id == first.id and dup.reason == "day_total"
    _run(body)


def test_different_numbers_same_day_and_total_are_separate_documents():
    """Aynı gün aynı tutarda iki gerçek fatura olabiliyor; numaralar farklıysa ayrı."""
    async def body(s, owner):
        meta = await _supplier(s)
        await _existing(s, owner, meta, number="A-100")
        _, record = await _incoming(s, owner, meta, number="A-101")
        assert await svc.find_document_duplicate(s, record) is None
    _run(body)


def test_other_supplier_cancelled_and_unknown_supplier_are_ignored():
    async def body(s, owner):
        meta, migros = await _supplier(s), await _supplier(s, "MIGROS")
        await _existing(s, owner, migros, number="45")                 # başka tedarikçi
        await _existing(s, owner, meta, number="45", status=ReceiptStatus.cancelled)
        await _existing(s, owner, meta, number="45", status=ReceiptStatus.rejected)
        _, record = await _incoming(s, owner, meta, number="45")
        assert await svc.find_document_duplicate(s, record) is None

        # Tedarikçi kimliği yoksa "aynı tutar" kanıt değil.
        await _existing(s, owner, None, number=None)
        _, anonymous = await _incoming(s, owner, None, number=None)
        assert await svc.find_document_duplicate(s, anonymous) is None
    _run(body)


def test_tax_number_is_used_when_supplier_unresolved():
    async def body(s, owner):
        first = await _existing(s, owner, None, number="9", tax="1234567890")
        _, record = await _incoming(s, owner, None, number="0009", tax="1234567890")
        dup = await svc.find_document_duplicate(s, record)
        assert dup is not None and dup.receipt_id == first.id
    _run(body)


def test_approve_blocks_copy_of_already_approved_document_number():
    async def body(s, owner):
        meta = await _supplier(s)
        first = await _existing(s, owner, meta, number="45")
        receipt, _ = await _incoming(s, owner, meta, number="45")
        await s.commit()
        with pytest.raises(svc.EditError, match=f"#{first.id}"):
            await svc.approve(s, receipt, owner)
        await s.refresh(receipt)
        assert receipt.status == ReceiptStatus.pending_approval
    _run(body)


def test_approve_allows_day_total_suspicion_and_pending_original():
    """Yalnızca şüphe (gün+tutar) ya da diğer kopya henüz onaylanmamışsa karar yöneticinin."""
    async def body(s, owner):
        meta = await _supplier(s)
        await _existing(s, owner, meta, number=None)
        receipt, _ = await _incoming(s, owner, meta, number=None)
        await s.commit()
        await svc.approve(s, receipt, owner)
        assert receipt.status == ReceiptStatus.approved

        other = await _supplier(s, "GURMAR")
        await _existing(s, owner, other, number="77", status=ReceiptStatus.pending_approval)
        second, _ = await _incoming(s, owner, other, number="77")
        await s.commit()
        await svc.approve(s, second, owner)
        assert second.status == ReceiptStatus.approved
    _run(body)


def test_apply_extraction_records_duplicate_and_notice():
    """Okuma anında şüphe kaydedilir; Telegram metni aynı kayıttan üretilir."""
    async def body(s, owner):
        data = {
            "is_supported_document": True, "document_type": "receipt", "readability": "good",
            "supplier_name": "THE KASAP", "tax_number": "1111111111",
            "document_number": "0045", "document_date": "2026-08-20",
            "grand_total_raw": "500,00", "payment_method": "cash",
            "line_items": [], "field_confidence": {}, "warnings": [],
        }
        first = Receipt(uploader_id=owner.id, status=ReceiptStatus.processing)
        s.add(first)
        await s.flush()
        await svc.apply_extraction(s, first, ExtractionResult(data=dict(data), model_used="test"))
        assert "duplicate_of" not in (first.raw_extraction or {})
        assert svc.duplicate_notice(first.raw_extraction) == ""

        again = Receipt(uploader_id=owner.id, status=ReceiptStatus.processing)
        s.add(again)
        await s.flush()
        await svc.apply_extraction(s, again, ExtractionResult(
            data={**data, "document_number": "FİŞ NO: 45"}, model_used="test"))
        info = again.raw_extraction["duplicate_of"]
        assert info["receipt_id"] == first.id and info["reason"] == "document_number"
        notice = svc.duplicate_notice(again.raw_extraction)
        assert f"#{first.id}" in notice and "MÜKERRER" in notice and "20.08.2026" in notice
    _run(body)
