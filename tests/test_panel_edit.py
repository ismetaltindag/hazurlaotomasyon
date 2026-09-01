"""Panelden alan düzeltme ve onay/ret testleri.

Buradaki üç davranış sessizce bozulabilir ve bozulduğunda para yanlış görünür:

- **Tutar ayrıştırma.** "1.234,56" ile "1234.56" aynı sayı olmalı; "1.234" ise
  TR yazımında bin iki yüz otuz dört. Bir kez yanlış yorumlanırsa kayıt bin kat
  sapar ve makul görünür (bkz. `parse_money` KDV hatası, README).
- **Yalnızca değişeni yazmak.** Her kaydetmede tüm alanları audit'e basmak
  denetim kaydını okunmaz yapar; "kim neyi değiştirdi" sorusu cevapsız kalır.
- **Toplam tutarsızlığında sessiz düzeltme yapmamak.** Ara toplam + KDV ≠ genel
  toplam olduğunda sayıyı biz düzeltirsek, belgede yazanla kayıt ayrışır.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.enums import DocumentType, PaymentMethod, ReceiptStatus, Role
from app.db.models import AuditLog, Base, Category, ExpenseRecord, Personnel, Receipt
from app.services import expense as svc
from app.web import api


@pytest_asyncio.fixture
async def session(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path/'edit.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        yield s
    await engine.dispose()


@pytest_asyncio.fixture
async def fixture_set(session):
    """Bir yönetici, bir kategori, onay bekleyen bir fiş ve gider kaydı."""
    manager = Personnel(
        telegram_user_id=1, name="İsmet", role=Role.admin, is_active=True
    )
    category = Category(code="market", label_tr="Market", is_active=True)
    session.add_all([manager, category])
    await session.flush()

    receipt = Receipt(
        uploader_id=manager.id,
        status=ReceiptStatus.pending_approval,
        mime_type="image/jpeg",
        file_path="./storage/receipt_1.jpg",
        field_confidence={"grand_total": 0.55, "supplier_name": 0.95},
    )
    session.add(receipt)
    await session.flush()

    session.add(
        ExpenseRecord(
            receipt_id=receipt.id,
            supplier_name="MIGROS TICARET A.S.",
            document_date=datetime(2026, 7, 20, tzinfo=timezone.utc),
            subtotal=Decimal("90.91"),
            vat_total=Decimal("9.09"),
            grand_total=Decimal("100.00"),
            payment_method=PaymentMethod.cash,
        )
    )
    await session.commit()
    return session, receipt, manager, category


# --------------------------------------------------------------------------- #
# Tutar ayrıştırma
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "text,expected",
    [
        ("1.234,56", "1234.56"),   # TR: nokta binlik, virgül ondalık
        ("1234,56", "1234.56"),
        ("1234.56", "1234.56"),    # tek nokta + 2 hane -> ondalık
        ("1.234", "1234.00"),      # tek nokta + 3 hane -> binlik
        ("1.234.567,89", "1234567.89"),
        ("100 TL", "100.00"),
        ("₺450,00", "450.00"),
        ("12,5", "12.50"),
        ("0", "0.00"),
    ],
)
def test_parse_form_money(text, expected):
    assert svc.parse_form_money(text) == Decimal(expected)


@pytest.mark.parametrize("text", ["", None, "   "])
def test_parse_form_money_empty_is_none(text):
    assert svc.parse_form_money(text) is None


@pytest.mark.parametrize("text", ["abc", "-5", "12,3,4", "9" * 12])
def test_parse_form_money_rejects_garbage(text):
    with pytest.raises(svc.EditError):
        svc.parse_form_money(text)


# --------------------------------------------------------------------------- #
# Alan düzeltme
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_edit_writes_only_changed_fields(fixture_set):
    session, receipt, manager, category = fixture_set

    changed, warnings = await svc.apply_edits(
        session,
        receipt,
        manager,
        {
            "supplier_name": "Migros",
            "category_id": category.id,
            # Değişmeyen alan: gönderiliyor ama audit'e girmemeli.
            "grand_total": "100,00",
        },
    )

    assert set(changed) == {"supplier_name", "category_id"}
    assert warnings == []

    entry = await session.scalar(
        select(AuditLog).where(AuditLog.action == "edit_fields")
    )
    assert entry.source == "panel"
    assert "grand_total" not in entry.new_value
    assert entry.old_value["supplier_name"] == "MIGROS TICARET A.S."


@pytest.mark.asyncio
async def test_edit_without_changes_writes_no_audit(fixture_set):
    session, receipt, manager, _ = fixture_set
    changed, _ = await svc.apply_edits(
        session, receipt, manager, {"supplier_name": "MIGROS TICARET A.S."}
    )
    assert changed == {}
    assert await session.scalar(select(AuditLog)) is None


@pytest.mark.asyncio
async def test_edit_warns_but_keeps_inconsistent_totals(fixture_set):
    """Belgede yazan sayı bizim aritmetiğimizden yetkilidir — uyar, düzeltme."""
    session, receipt, manager, _ = fixture_set

    changed, warnings = await svc.apply_edits(
        session, receipt, manager, {"grand_total": "150,00"}
    )

    assert changed == {"grand_total": "150.00"}
    assert len(warnings) == 1
    assert "50,00 TL fark" in warnings[0]

    expense = await session.scalar(select(ExpenseRecord))
    assert expense.grand_total == Decimal("150.00")  # sessizce düzeltilmedi


@pytest.mark.asyncio
async def test_edit_accepts_tr_and_iso_dates(fixture_set):
    session, receipt, manager, _ = fixture_set
    await svc.apply_edits(session, receipt, manager, {"document_date": "05.03.2026"})
    expense = await session.scalar(select(ExpenseRecord))
    assert expense.document_date.date().isoformat() == "2026-03-05"

    await svc.apply_edits(session, receipt, manager, {"document_date": "2026-04-01"})
    await session.refresh(expense)
    assert expense.document_date.date().isoformat() == "2026-04-01"


@pytest.mark.asyncio
async def test_edit_can_clear_optional_fields(fixture_set):
    session, receipt, manager, _ = fixture_set
    await svc.apply_edits(
        session, receipt, manager, {"payment_method": "", "document_number": ""}
    )
    expense = await session.scalar(select(ExpenseRecord))
    assert expense.payment_method is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        {"category_id": 9999},
        {"payment_method": "bitcoin"},
        {"document_type": "hayali"},
        {"grand_total": "abc"},
        {"document_date": "32.13.2026"},
    ],
)
async def test_edit_rejects_invalid_values(fixture_set, changes):
    session, receipt, manager, _ = fixture_set
    with pytest.raises(svc.EditError):
        await svc.apply_edits(session, receipt, manager, changes)


@pytest.mark.asyncio
async def test_edit_document_type_roundtrip(fixture_set):
    session, receipt, manager, _ = fixture_set
    await svc.apply_edits(session, receipt, manager, {"document_type": "invoice"})
    expense = await session.scalar(select(ExpenseRecord))
    assert expense.document_type is DocumentType.invoice


# --------------------------------------------------------------------------- #
# Kuyruk ve detay
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_inbox_lists_pending_and_drops_approved(fixture_set):
    session, receipt, manager, _ = fixture_set

    inbox = await api.build_inbox(session)
    assert inbox["count"] == 1
    assert inbox["items"][0]["receipt_id"] == receipt.id
    assert inbox["items"][0]["ready"] is True
    assert inbox["items"][0]["low_confidence"] == 1  # grand_total 0.55

    await svc.approve(session, receipt, manager)
    assert (await api.build_inbox(session))["count"] == 0


@pytest.mark.asyncio
async def test_inbox_flags_missing_payment_method(fixture_set):
    session, receipt, manager, _ = fixture_set
    await svc.apply_edits(session, receipt, manager, {"payment_method": ""})
    assert (await api.build_inbox(session))["items"][0]["ready"] is False


@pytest.mark.asyncio
async def test_detail_marks_low_confidence_fields(fixture_set):
    session, receipt, _, _ = fixture_set
    detail = await api.build_detail(session, receipt.id)
    assert detail["low_confidence"] == ["grand_total"]
    assert detail["decidable"] is True
    assert detail["image_url"] == f"/panel/fis/{receipt.id}/gorsel"
    # Form değeri TR biçiminde döner; gösterim metniyle karışmasın.
    assert detail["fields"]["grand_total"] == {"text": "100,00 TL", "input": "100,00"}


@pytest.mark.asyncio
async def test_detail_history_uses_readable_labels(fixture_set):
    session, receipt, manager, category = fixture_set
    await svc.apply_edits(
        session, receipt, manager, {"category_id": category.id, "grand_total": "250,00"}
    )
    detail = await api.build_detail(session, receipt.id)
    line = detail["history"][0]["detail"]
    assert "Kategori: — → Market" in line
    assert "Genel toplam: 100,00 TL → 250,00 TL" in line


@pytest.mark.asyncio
async def test_rejected_receipt_is_not_editable(fixture_set):
    session, receipt, manager, _ = fixture_set
    await svc.reject(session, receipt, manager)
    detail = await api.build_detail(session, receipt.id)
    assert detail["editable"] is False
    assert detail["decidable"] is False


@pytest.mark.asyncio
async def test_detail_returns_none_for_unknown_receipt(session):
    assert await api.build_detail(session, 404) is None
