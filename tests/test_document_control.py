"""Isolated in-memory checks: no production sessions or files."""
import asyncio
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.enums import ReceiptKind, ReceiptStatus, Role
from app.db.models import Base, DailyIncome, Personnel, Receipt, AuditLog
from app.services import document_control, expense, income
from app.vision.base import ExtractionResult


async def database():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


async def person(session, role=Role.admin):
    row = Personnel(telegram_user_id=123, name="Local QA", role=role, is_active=True)
    session.add(row)
    await session.commit()
    return row


def test_duplicate_isolation_and_terminal_states():
    async def check():
        a, sessions_a = await database()
        b, sessions_b = await database()
        try:
            async with sessions_a() as sa, sessions_b() as sb:
                owner_a, owner_b = await person(sa), await person(sb)
                first = Receipt(uploader_id=owner_a.id, file_sha256="same-file", status=ReceiptStatus.approved)
                sa.add(first)
                await sa.commit()
                assert (await expense.find_duplicate(sa, "same-file", None)).id == first.id
                assert await expense.find_duplicate(sb, "same-file", None) is None
                second = Receipt(uploader_id=owner_b.id, file_sha256="same-file", status=ReceiptStatus.pending_approval)
                sb.add(second)
                await sb.commit()
                assert await expense.find_duplicate(sb, "same-file", None) is second
                for status in (ReceiptStatus.cancelled, ReceiptStatus.rejected, ReceiptStatus.processing_failed,
                               ReceiptStatus.quality_check_failed):
                    first.status = status
                    await sa.commit()
                    assert await expense.find_duplicate(sa, "same-file", None) is None
                    assert await expense.find_duplicate(sb, "same-file", None) is second
        finally:
            await a.dispose()
            await b.dispose()
    asyncio.run(check())


def test_cancel_preserves_record_and_prevents_late_extraction():
    async def check():
        engine, sessions = await database()
        try:
            async with sessions() as s:
                owner = await person(s)
                r = Receipt(uploader_id=owner.id, kind=ReceiptKind.income, status=ReceiptStatus.approved,
                            file_path="retained-document.pdf")
                s.add(r)
                await s.flush()
                record = DailyIncome(receipt_id=r.id, gross_total=Decimal("120"), approved_identity="claimed")
                s.add(record)
                await s.commit()
                await document_control.cancel(s, r.id, owner, reason="Yanlış belge")
                assert r.status == ReceiptStatus.cancelled
                assert r.file_path == "retained-document.pdf"
                assert record.gross_total == Decimal("120")
                assert record.approved_identity is None
                log = await s.scalar(select(AuditLog).where(AuditLog.action == "cancel_receipt"))
                assert log.new_value["reason"] == "Yanlış belge"
                assert log.old_value["status"] == "approved"
                for apply in (expense.apply_extraction, income.apply_extraction):
                    try:
                        await apply(s, r, ExtractionResult(data={}, model_used="unused"))
                    except (expense.EditError, income.ReclassifyError):
                        pass
                    else:
                        raise AssertionError("Cancelled receipt was processed")
                assert r.status == ReceiptStatus.cancelled
                owner.role = Role.staff
                try:
                    await document_control.cancel(s, r.id, owner, reason="Forbidden")
                except PermissionError:
                    pass
                else:
                    raise AssertionError("Staff cancelled a receipt")
        finally:
            await engine.dispose()
    asyncio.run(check())


def test_income_financial_edit_requires_reapproval():
    async def check():
        engine, sessions = await database()
        try:
            async with sessions() as s:
                owner = await person(s, Role.manager)
                r = Receipt(uploader_id=owner.id, kind=ReceiptKind.income, status=ReceiptStatus.approved,
                            raw_extraction={"is_z_report": True, "document_label": "Z RAPORU"})
                s.add(r)
                await s.flush()
                record = DailyIncome(receipt_id=r.id, gross_total=Decimal("120"), register_id="001",
                    z_number="2", report_date=datetime(2026, 9, 17, tzinfo=timezone.utc),
                    approved_identity="claimed", approved_by_id=owner.id)
                s.add(record)
                await s.commit()
                changes, warnings = await income.apply_identity_edits(s, r, owner,
                    {"gross_total": "150,00", "cash_total": "0,00", "card_total": "150,00", "ticket_count": "0"})
                assert record.gross_total == Decimal("150")
                assert record.cash_total == Decimal("0")
                assert record.ticket_count == 0
                assert record.approved_identity is None
                assert record.approved_by_id is None
                assert r.status == ReceiptStatus.pending_approval
                assert changes["status"] == "pending_approval" and warnings
                _, _ = await income.apply_identity_edits(s, r, owner, {"gross_total": ""})
                assert record.gross_total is None
                assert r.status == ReceiptStatus.needs_information
        finally:
            await engine.dispose()
    asyncio.run(check())


def test_wrong_company_database_is_fatal():
    from app.config import Settings
    from app.core.preflight import problems
    settings = Settings(_env_file=None, telegram_bot_token="local-qa",
        expected_database_name="company_b", database_url="sqlite+aiosqlite:///company_a")
    assert any(p.key == "EXPECTED_DATABASE_NAME" and p.fatal for p in problems(settings))


def test_cancel_http_requires_login_and_manager_and_keeps_audit():
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from unittest.mock import AsyncMock, patch
    from app.db.session import get_session
    from app.web import auth, routes

    async def check():
        engine, sessions = await database()
        try:
            async with sessions() as s:
                owner = await person(s, Role.manager)
                r = Receipt(uploader_id=owner.id, status=ReceiptStatus.processing_failed)
                s.add(r)
                await s.commit()
                app = FastAPI()
                app.include_router(routes.router)
                async def session_override():
                    yield s
                app.dependency_overrides[get_session] = session_override
                async with AsyncClient(transport=ASGITransport(app=app), base_url="http://qa") as client:
                    url = f"/panel/api/fis/{r.id}/iptal"
                    assert (await client.post(url, json={"reason": "Invalid upload"})).status_code == 401
                    user = auth.PanelUser(id=owner.id, telegram_user_id=owner.telegram_user_id,
                                          name=owner.name, role=owner.role)
                    client.cookies.set(auth.COOKIE_NAME, auth.sign_session(user))
                    assert (await client.post(url, json={"reason": ""})).status_code == 400
                    assert (await client.post('/panel/api/fis/999999/iptal', json={"reason": "Wrong company id"})).status_code == 404
                    with patch.object(routes, '_sync_sheets', new=AsyncMock(return_value="")):
                        response = await client.post(url, json={"reason": "Invalid upload"})
                    assert response.status_code == 200, response.text
                    detail = response.json()["detail"]
                    assert detail["status"] == "cancelled" and not detail["cancellable"]
                    assert detail["history"][0]["detail"] == "Invalid upload"
                    owner.role = Role.staff
                    await s.commit()
                    assert (await client.post(url, json={"reason": "No longer manager"})).status_code in (401,403)
        finally:
            await engine.dispose()
    asyncio.run(check())


def test_cancel_removes_purchase_from_report_and_ledger_without_deleting_payment():
    from app.core.enums import PaymentMethod
    from app.db.models import ExpenseRecord, Payment, Supplier
    from app.services import report, ledger

    async def check():
        engine, sessions = await database()
        try:
            async with sessions() as s:
                owner = await person(s)
                supplier = Supplier(name="Local supplier")
                s.add(supplier)
                await s.flush()
                r = Receipt(uploader_id=owner.id, status=ReceiptStatus.approved)
                s.add(r)
                await s.flush()
                exp = ExpenseRecord(receipt_id=r.id, supplier_id=supplier.id, supplier_name=supplier.name,
                    grand_total=Decimal('120'), payment_method=PaymentMethod.credit)
                payment = Payment(supplier_id=supplier.id, amount=Decimal('20'),
                    entered_by_id=owner.id, paid_on=datetime.now(timezone.utc), method=PaymentMethod.cash)
                s.add_all([exp, payment])
                await s.commit()
                assert len(await report.fetch_rows(s)) == 1
                before = await ledger.summary(s)
                await document_control.cancel(s, r.id, owner, reason="Wrong purchase")
                assert await report.fetch_rows(s) == []
                assert await s.get(ExpenseRecord, exp.id) is not None
                assert await s.get(Payment, payment.id) is not None
                after = await ledger.summary(s)
                assert before.rows[0].balance == Decimal('100')
                assert after.rows[0].balance == Decimal('-20')
        finally:
            await engine.dispose()
    asyncio.run(check())
