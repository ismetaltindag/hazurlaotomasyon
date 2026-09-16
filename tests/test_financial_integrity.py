"""Financial conservation and approval invariants for the lineage fixes."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import event, select, func
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.enums import MergeStatus, PaymentMethod, ReceiptKind, ReceiptStatus, Role
from app.db.models import (Base, Personnel, Supplier, SupplierAlias, SupplierMergeSuggestion,
    Receipt, ExpenseRecord, LineItem, Product, Payment, SupplierDebt, AuditLog, DailyIncome)
from app.services import expense, income, ledger, pricing, supplier_registry, management_report
from app.services import report
from app.vision.base import ExtractionResult


def day(n=1, month=9):
    return datetime(2026, month, n, tzinfo=timezone.utc)


@pytest_asyncio.fixture
async def session(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path/'integrity.db'}")
    @event.listens_for(engine.sync_engine, "connect")
    def foreign_keys(connection, _):
        connection.execute("PRAGMA foreign_keys=ON")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        session.add(Personnel(id=1, name="Manager", telegram_user_id=1, role=Role.admin))
        await session.commit()
        yield session
    await engine.dispose()


async def suppliers(session, opening=True):
    a = Supplier(name="Source", normalized_name="SOURCE", sort_key="SOURCE",
                 opening_balance=Decimal("100") if opening else None,
                 opening_balance_date=day() if opening else None)
    b = Supplier(name="Target", normalized_name="TARGET", sort_key="TARGET",
                 opening_balance=Decimal("200") if opening else None,
                 opening_balance_date=day() if opening else None)
    session.add_all([a, b])
    await session.flush()
    suggestion = SupplierMergeSuggestion(source_supplier_id=a.id, candidate_supplier_id=b.id,
                                         score=Decimal(".9"))
    session.add(suggestion)
    await session.commit()
    return a, b, suggestion


async def purchase(session, supplier_id, *, amount="50", when=None, method=PaymentMethod.credit,
                   created=None):
    receipt = Receipt(uploader_id=1, status=ReceiptStatus.approved)
    session.add(receipt)
    await session.flush()
    record = ExpenseRecord(receipt_id=receipt.id, supplier_id=supplier_id,
        document_date=when, grand_total=Decimal(amount), subtotal=Decimal(amount),
        vat_total=Decimal(0), payment_method=method)
    if created:
        record.created_at = created
    session.add(record)
    product = await session.scalar(select(Product))
    if not product:
        product = Product(name="Oil", normalized_name="OIL", base_unit="lt")
        session.add(product)
        await session.flush()
    item = LineItem(receipt_id=receipt.id, supplier_id=supplier_id,
        product_id=product.id, raw_name="Oil", normalized_name="OIL", document_date=when,
        amount=Decimal(amount), quantity=Decimal(1), unit_price=Decimal(amount),
        unit="lt", vat_included=True, vat_rate=Decimal(0))
    session.add(item)
    await session.commit()
    return receipt, record, item, product


@pytest.mark.asyncio
async def test_merge_conserves_debt_and_moves_every_fact(session):
    a, b, suggestion = await suppliers(session)
    manager = await session.get(Personnel, 1)
    for supplier in (a, b):
        await purchase(session, supplier.id, amount="50", when=day(2))
        await purchase(session, supplier.id, amount="999", when=day(1, 8))
        await purchase(session, supplier.id, amount="20", when=day(3), method=PaymentMethod.cash)
        session.add_all([
            Payment(supplier_id=supplier.id, amount=Decimal("15"), paid_on=day(2)),
            Payment(supplier_id=supplier.id, amount=Decimal("900"), paid_on=day(1, 8)),
            SupplierDebt(supplier_id=supplier.id, amount=Decimal("5"), incurred_on=day(2)),
        ])
    session.add(SupplierAlias(supplier_id=a.id, raw_name="Src", normalized_name="SRC", sort_key="SRC"))
    await session.commit()
    before = await ledger.summary(session)
    expected = sum((row.balance for row in before.rows), Decimal(0))
    target, _ = await supplier_registry.accept_merge(session, suggestion, manager)
    after = await ledger.summary(session)
    assert len(after.rows) == 1
    assert after.rows[0].balance == expected == Decimal("380")
    assert target.opening_balance == Decimal("300")
    assert a.opening_balance is None
    for model in (Payment, SupplierDebt, ExpenseRecord, LineItem, SupplierAlias):
        assert await session.scalar(select(func.count()).select_from(model).where(model.supplier_id == a.id)) == 0
    assert await session.scalar(select(func.count()).select_from(Payment).where(Payment.supplier_id == b.id)) == 4
    entry = await session.scalar(select(AuditLog).where(AuditLog.action == "supplier_merge"))
    assert len(entry.new_value["moved_ids"]["payments"]) == 2
    assert entry.old_value["openings"]["source"]["opening_balance"] == "100.00"
    # Expense/product price sources still contain every approved purchase.
    assert len(await report.fetch_rows(session)) == 6
    prices = await pricing.price_list(session)
    assert prices[0].purchases == 6


@pytest.mark.asyncio
@pytest.mark.parametrize("unknown", [False, True])
async def test_merge_requires_reconciled_openings(session, unknown):
    a, b, suggestion = await suppliers(session)
    if unknown:
        a.opening_balance = None
    else:
        a.opening_balance_date = day(2)
    await session.commit()
    a_id, suggestion_id = a.id, suggestion.id
    with pytest.raises(ValueError, match="uzlaştır"):
        await supplier_registry.accept_merge(session, suggestion, await session.get(Personnel, 1))
    assert (await session.get(Supplier, a_id)).merged_into_id is None
    assert (await session.get(SupplierMergeSuggestion, suggestion_id)).status == MergeStatus.pending


@pytest.mark.asyncio
async def test_merge_failure_rolls_back_openings_and_all_moves(session, monkeypatch):
    a, b, suggestion = await suppliers(session)
    receipt, record, item, _ = await purchase(session, a.id, when=day(2))
    a_id, b_id, record_id, item_id, suggestion_id = a.id, b.id, record.id, item.id, suggestion.id
    monkeypatch.setattr(supplier_registry, "_ensure_alias", AsyncMock(side_effect=RuntimeError("injected")))
    with pytest.raises(RuntimeError, match="injected"):
        await supplier_registry.accept_merge(session, suggestion, await session.get(Personnel, 1))
    assert (await session.get(ExpenseRecord, record_id)).supplier_id == a_id
    assert (await session.get(LineItem, item_id)).supplier_id == a_id
    assert (await session.get(Supplier, b_id)).opening_balance == Decimal("200")
    assert (await session.get(SupplierMergeSuggestion, suggestion_id)).status == MergeStatus.pending
    assert await session.scalar(select(AuditLog)) is None


@pytest.mark.asyncio
async def test_stale_merge_cannot_be_applied_twice(session):
    a, b, suggestion = await suppliers(session)
    manager = await session.get(Personnel, 1)
    b_id = b.id
    await supplier_registry.accept_merge(session, suggestion, manager)
    with pytest.raises(ValueError):
        await supplier_registry.accept_merge(session, suggestion, manager)
    assert (await session.get(Supplier, b_id)).opening_balance == Decimal("300")


@pytest.mark.asyncio
async def test_correction_synchronizes_date_supplier_and_preserves_amounts(session):
    a, b, _ = await suppliers(session, opening=False)
    receipt, record, item, product = await purchase(session, a.id, when=day(31, 8))
    changed, _ = await expense.apply_edits(session, receipt, await session.get(Personnel, 1),
        {"document_date": "2026-09-01", "supplier_id": str(b.id)})
    await session.refresh(item)
    assert item.document_date == record.document_date.replace(tzinfo=None)
    assert item.supplier_id == record.supplier_id == b.id
    assert item.amount == Decimal("50")
    august = report.month_range(2026, 8)
    september = report.month_range(2026, 9)
    assert not await report.fetch_rows(session, start=august[0], end=august[1])
    assert len(await report.fetch_rows(session, start=september[0], end=september[1])) == 1
    assert (await pricing.product_price(session, product, start=september[0], end=september[1])).purchases == 1
    assert (await pricing.product_price(session, product, start=august[0], end=august[1])).purchases == 0
    assert "supplier_id" in changed


@pytest.mark.asyncio
async def test_invalid_correction_rolls_back_earlier_field_changes(session):
    a, _, _ = await suppliers(session, opening=False)
    receipt, record, item, _ = await purchase(session, a.id, when=day())
    record_id, item_id = record.id, item.id
    with pytest.raises(expense.EditError):
        await expense.apply_edits(session, receipt, await session.get(Personnel, 1),
            {"document_date": "2026-08-01", "supplier_id": "99999", "grand_total": "900"})
    assert (await session.get(ExpenseRecord, record_id)).grand_total == Decimal("50")
    assert (await session.get(LineItem, item_id)).document_date.date() == day().date()
    assert await session.scalar(select(AuditLog)) is None


@pytest.mark.asyncio
async def test_cleared_payment_leaves_approved_pools_until_reapproved(session):
    a, _, _ = await suppliers(session, opening=False)
    receipt, record, item, product = await purchase(session, a.id, when=day())
    manager = await session.get(Personnel, 1)
    await expense.apply_edits(session, receipt, manager, {"payment_method": ""})
    assert receipt.status == ReceiptStatus.needs_information
    assert record.approved_at is None
    assert await report.fetch_rows(session) == []
    assert (await pricing.product_price(session, product)).source == "yok"
    with pytest.raises(expense.EditError):
        await expense.approve(session, receipt, manager)
    await expense.apply_edits(session, receipt, manager, {"payment_method": "credit"})
    assert receipt.status == ReceiptStatus.pending_approval
    assert not await report.fetch_rows(session)
    await expense.approve(session, receipt, manager)
    assert len(await report.fetch_rows(session)) == 1


@pytest.mark.asyncio
async def test_total_correction_does_not_invent_product_prices(session):
    a, _, _ = await suppliers(session, opening=False)
    receipt, record, item, _ = await purchase(session, a.id, when=day())
    _, warnings = await expense.apply_edits(session, receipt, await session.get(Personnel, 1),
        {"subtotal": "100", "grand_total": "120", "vat_total": "20"})
    assert item.amount == item.unit_price == Decimal("50")
    assert item.vat_included is None
    assert any("ürün" in warning for warning in warnings)


@pytest.mark.asyncio
async def test_missing_date_uses_expense_created_at_in_report_and_prices(session):
    a, _, _ = await suppliers(session, opening=False)
    # 21:00 UTC is September 1 in Istanbul; the old product timestamp is unrelated.
    effective = datetime(2026, 8, 31, 21, tzinfo=timezone.utc)
    receipt, record, item, product = await purchase(session, a.id, created=effective)
    item.created_at = day(10, 8)
    await session.commit()
    start, end, _ = report.month_range(2026, 9)
    assert len(await report.fetch_rows(session, start=start, end=end)) == 1
    price = await pricing.product_price(session, product, start=start, end=end)
    assert price.purchases == 1
    assert report.as_local(price.last.document_date).date() == day().date()
    # Correct then clear the date: product facts return to the same fallback.
    manager = await session.get(Personnel, 1)
    await expense.apply_edits(session, receipt, manager, {"document_date": "2026-08-02"})
    await expense.apply_edits(session, receipt, manager, {"document_date": ""})
    await session.refresh(item)
    assert report.as_local(item.document_date) == report.as_local(effective)


async def z_report(session, *, register="KASA-1", number="0042", n=1,
                   approved=False, month=9, when=None):
    receipt = Receipt(uploader_id=1, kind=ReceiptKind.income,
        status=ReceiptStatus.approved if approved else ReceiptStatus.pending_approval,
        raw_extraction={"is_z_report": True})
    session.add(receipt)
    await session.flush()
    record = DailyIncome(receipt_id=receipt.id, report_date=when or day(n, month),
        register_id=register, z_number=number, gross_total=Decimal("100"))
    session.add(record)
    await session.commit()
    return receipt, record


@pytest.mark.asyncio
async def test_z_duplicates_block_but_multiple_registers_and_numbers_are_allowed(session):
    manager = await session.get(Personnel, 1)
    first, _ = await z_report(session)
    await income.approve(session, first, manager)
    duplicate, _ = await z_report(session, register=" kasa-1 ", number="42")
    with pytest.raises(income.ReclassifyError, match="zaten|onaylı"):
        await income.approve(session, duplicate, manager)
    other, _ = await z_report(session, register="KASA-2")
    await income.approve(session, other, manager)
    later, _ = await z_report(session, number="43")
    await income.approve(session, later, manager)
    assert len(await income.fetch_rows(session)) == 3


@pytest.mark.asyncio
async def test_database_unique_claim_catches_duplicate_after_precheck(session, monkeypatch):
    first, _ = await z_report(session)
    second, record = await z_report(session)
    second_id = second.id
    manager = await session.get(Personnel, 1)
    await income.approve(session, first, manager)
    # Simulate both requests passing a precheck before either commits.
    monkeypatch.setattr(income, "validate_identity", AsyncMock())
    with pytest.raises(income.ReclassifyError):
        await income.approve(session, second, manager)
    assert (await session.get(Receipt, second_id)).status == ReceiptStatus.pending_approval
    assert len(await income.fetch_rows(session)) == 1


@pytest.mark.asyncio
async def test_missing_identity_can_be_completed_and_approved(session):
    receipt = Receipt(uploader_id=1, kind=ReceiptKind.income, status=ReceiptStatus.processing)
    session.add(receipt)
    await session.flush()
    await income.apply_extraction(session, receipt, ExtractionResult(data={
        "is_z_report": True, "report_date": "2026-09-01", "gross_total_raw": "100",
        "z_number": "1"}, model_used="test", confidence={}))
    assert receipt.status == ReceiptStatus.needs_information
    manager = await session.get(Personnel, 1)
    await income.apply_identity_edits(session, receipt, manager, {"register_id": "KASA-1"})
    assert receipt.status == ReceiptStatus.pending_approval
    await income.approve(session, receipt, manager)
    assert len(await income.fetch_rows(session)) == 1


@pytest.mark.asyncio
async def test_approved_identity_correction_cannot_create_duplicate(session):
    manager = await session.get(Personnel, 1)
    first, _ = await z_report(session, number="1")
    second, record = await z_report(session, number="2")
    record_id = record.id
    await income.approve(session, first, manager)
    await income.approve(session, second, manager)
    with pytest.raises(income.ReclassifyError):
        await income.apply_identity_edits(session, second, manager, {"z_number": "1"})
    assert (await session.get(DailyIncome, record_id)).z_number == "2"


@pytest.mark.asyncio
async def test_reject_releases_approved_identity(session):
    manager = await session.get(Personnel, 1)
    first, _ = await z_report(session)
    await income.approve(session, first, manager)
    await expense.reject(session, first, manager)
    replacement, _ = await z_report(session)
    await income.approve(session, replacement, manager)
    assert len(await income.fetch_rows(session)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("missing,identity,expected", [(None, True, "complete"), (15, True, "partial"), (None, False, "partial")])
async def test_management_quality_for_closed_month(session, missing, identity, expected):
    for n in range(1, 31):
        if n != missing:
            await z_report(session, n=n, number=str(n), register="KASA-1" if identity else None, approved=True)
    data = await management_report.build_summary(session, month="2026-09", now=day(2, 10))
    assert data["kpis"]["revenue"]["quality_status"] == expected
    assert data["kpis"]["revenue"]["missing_days"] == (["2026-09-15"] if missing else [])
    assert data["kpis"]["revenue"]["amount"] == ("2900.00" if missing else "3000.00")
    if missing:
        assert any(a["type"] == "missing_income_days" for a in data["alerts"])


@pytest.mark.asyncio
async def test_management_blocks_legacy_duplicates_and_marks_empty_unavailable(session):
    empty = await management_report.build_summary(session, now=day(3))
    assert empty["kpis"]["revenue"]["quality_status"] == "unavailable"
    await z_report(session, approved=True)
    await z_report(session, approved=True, number="42")
    data = await management_report.build_summary(session, now=day(3))
    assert data["kpis"]["revenue"]["amount"] is None
    assert data["kpis"]["revenue"]["quality_status"] == "unavailable"
    assert "duplicate_z_reports" in data["kpis"]["revenue"]["reason_codes"]


@pytest.mark.asyncio
async def test_today_is_not_a_missing_closed_day(session):
    await z_report(session, n=1, approved=True)
    data = await management_report.build_summary(session, now=day(2))
    assert data["kpis"]["revenue"]["missing_days"] == []
    assert data["kpis"]["revenue"]["quality_status"] == "partial"
    assert "current_day_open" in data["kpis"]["revenue"]["reason_codes"]


@pytest.mark.asyncio
async def test_panel_identity_completion_and_supplier_correction(session, monkeypatch):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from app.web import routes, auth
    from app.db.session import get_session
    a, b, _ = await suppliers(session, opening=False)
    expense_receipt, record, item, _ = await purchase(session, a.id, when=day())
    income_receipt, income_record = await z_report(session, register=None)
    income_receipt.status = ReceiptStatus.needs_information
    await session.commit()
    app = FastAPI()
    app.include_router(routes.router)
    async def db():
        yield session
    app.dependency_overrides[get_session] = db
    monkeypatch.setattr(routes, "_notify", AsyncMock())
    monkeypatch.setattr(routes, "_sync_sheets", AsyncMock(return_value=""))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        client.cookies.set(auth.COOKIE_NAME, auth.sign_session(auth.PanelUser(1, 1, "Manager", Role.admin)))
        response = await client.patch(f"/panel/api/fis/{income_receipt.id}", json={"register_id": "KASA-1"})
        assert response.status_code == 200, response.text
        assert response.json()["detail"]["status"] == "pending_approval"
        assert response.json()["detail"]["fields"]["register_id"] == "KASA-1"
        response = await client.patch(f"/panel/api/fis/{expense_receipt.id}",
            json={"supplier_id": b.id, "document_date": "2026-09-03"})
        assert response.status_code == 200, response.text
        assert response.json()["detail"]["fields"]["supplier_id"] == b.id
        await session.refresh(item)
        assert item.supplier_id == b.id
        response = await client.patch(f"/panel/api/fis/{expense_receipt.id}", json={"payment_method": ""})
        assert response.status_code == 200
        assert response.json()["detail"]["status"] == "needs_information"
        routes._sync_sheets.assert_awaited_with(session, expense_receipt.id)
