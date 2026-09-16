from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.enums import ReceiptKind, ReceiptStatus, Role
from app.db.models import Base, DailyIncome, Personnel, Receipt
from app.services import income
from app.services import report as rpt
from app.vision.base import ExtractionResult
from app.vision.schema_income import INCOME_PROFILE


@pytest_asyncio.fixture
async def session(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path/'questions.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        person = Personnel(telegram_user_id=1, name="İsmet", role=Role.admin)
        s.add(person)
        await s.flush()
        yield s, person
    await engine.dispose()


def result(data):
    return ExtractionResult(
        data=data,
        model_used="test",
        confidence=data.get("field_confidence", {}),
        critical_fields=INCOME_PROFILE.critical_fields,
    )


@pytest.mark.asyncio
async def test_missing_date_is_completed_by_user_not_upload_date(session):
    s, person = session
    receipt = Receipt(uploader_id=person.id, status=ReceiptStatus.processing, kind=ReceiptKind.income)
    s.add(receipt)
    await s.flush()

    await income.apply_extraction(s, receipt, result({
        "is_z_report": True,
        "readability": "good",
        "report_date": None,
        "register_id": "KASA-1",
        "z_number": "0696",
        "gross_total_raw": "15.000,00",
        "field_confidence": {
            "report_date": 0.10, "gross_total": 0.99,
            "vat_total": 0.80, "z_number": 0.99,
        },
        "warnings": [],
    }))

    assert receipt.status is ReceiptStatus.needs_information
    record = await s.get(DailyIncome, receipt.id)
    assert record.report_date is None

    record, remaining = await income.complete_required_field(
        s, receipt, person, "report_date", "09.09.2026"
    )
    assert rpt.as_local(record.report_date).date() == date(2026, 9, 9)
    assert "report_date" not in remaining
    assert receipt.status is ReceiptStatus.pending_approval
    assert (receipt.field_confidence or {})["report_date"] == 1.0


@pytest.mark.asyncio
async def test_low_confidence_date_requires_user_confirmation(session):
    s, person = session
    receipt = Receipt(uploader_id=person.id, status=ReceiptStatus.processing, kind=ReceiptKind.income)
    s.add(receipt)
    await s.flush()

    await income.apply_extraction(s, receipt, result({
        "is_z_report": True,
        "readability": "fair",
        "report_date": "2026-09-01",
        "register_id": "KASA-1",
        "z_number": "0685",
        "gross_total_raw": "0,00",
        "field_confidence": {
            "report_date": 0.55, "gross_total": 0.99,
            "vat_total": 0.90, "z_number": 0.99,
        },
        "warnings": [],
    }))

    assert receipt.status is ReceiptStatus.needs_information
    record = await s.get(DailyIncome, receipt.id)
    assert income.missing_required_fields(receipt, record)[0] == "report_date"

    record, remaining = await income.complete_required_field(
        s, receipt, person, "report_date", "01.09.2026"
    )
    assert remaining == []
    assert receipt.status is ReceiptStatus.pending_approval
    assert record.gross_total == Decimal("0.00")


@pytest.mark.asyncio
async def test_missing_register_then_z_number_are_asked_in_order(session):
    s, person = session
    receipt = Receipt(uploader_id=person.id, status=ReceiptStatus.processing, kind=ReceiptKind.income)
    s.add(receipt)
    await s.flush()

    await income.apply_extraction(s, receipt, result({
        "is_z_report": True,
        "readability": "good",
        "report_date": "2026-09-07",
        "register_id": None,
        "z_number": None,
        "gross_total_raw": "11.410,00",
        "field_confidence": {
            "report_date": 0.99, "gross_total": 0.99,
            "vat_total": 0.90, "z_number": 0.20,
        },
        "warnings": [],
    }))

    record = await s.get(DailyIncome, receipt.id)
    assert income.missing_required_fields(receipt, record)[:2] == ["register_id", "z_number"]

    _, remaining = await income.complete_required_field(s, receipt, person, "register_id", "KASA-1")
    assert remaining[0] == "z_number"

    _, remaining = await income.complete_required_field(s, receipt, person, "z_number", "0694")
    assert remaining == []
    assert receipt.status is ReceiptStatus.pending_approval
