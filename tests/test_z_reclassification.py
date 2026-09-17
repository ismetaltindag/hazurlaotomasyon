"""Z-report conversion uses isolated DB/storage and a fake vision provider."""
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker

from app.core.enums import ReceiptKind, ReceiptStatus, Role, PaymentMethod
from app.db.models import Base, Personnel, Receipt, ExpenseRecord, DailyIncome, LineItem, AuditLog
from app.db.session import get_session
from app.services import income, expense
from app.web import api, auth, routes
from app.vision.base import ExtractionResult
from app.vision.schema_income import INCOME_PROFILE
from app.vision.schema import EXPENSE_PROFILE


def result(**changes):
    data = {
        "is_z_report": True, "document_label": "YÖNETİCİ FİŞİ",
        "readability": "good", "report_date": "2026-09-13",
        "gross_total_raw": "2.400,00", "vat_total_raw": "400",
        "subtotal_raw": "2000", "z_number": "123", "register_id": "KASA-1", "ticket_count": 20,
        "payment_breakdown": {"cash_raw": "1000", "card_raw": "1400"},
        "warnings": [],
    }
    data.update(changes)
    return ExtractionResult(data=data, model_used="mock", confidence={})


@pytest_asyncio.fixture
async def env(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'z.db'}")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    storage = tmp_path / "storage"
    storage.mkdir()
    original = storage / "report.pdf"
    original.write_bytes(b"fake report for isolated testing")
    monkeypatch.setattr(expense.settings, "storage_dir", str(storage))
    async with factory() as session:
        session.add_all([
            Personnel(id=1, telegram_user_id=123, name="Owner", role=Role.admin),
            Personnel(id=2, telegram_user_id=456, name="Staff", role=Role.staff),
        ])
        receipt = Receipt(id=1, uploader_id=1, kind=ReceiptKind.expense,
                          status=ReceiptStatus.approved, file_path=str(original),
                          mime_type="application/pdf", file_sha256="same-document")
        session.add(receipt)
        await session.flush()
        session.add(ExpenseRecord(receipt_id=1, supplier_name="Own restaurant",
                                 grand_total=Decimal("2400"), payment_method=PaymentMethod.credit))
        session.add(LineItem(receipt_id=1, line_no=1, raw_name="Daily sales", normalized_name="daily sales", amount=Decimal("2400")))
        await session.commit()
    yield factory, original
    await engine.dispose()


async def convert(factory, reading=None, actor_id=1):
    async with factory() as session:
        receipt = await session.get(Receipt, 1)
        actor = await session.get(Personnel, actor_id)
        return await income.reclassify_as_income(session, receipt, actor, reading or result())


@pytest.mark.asyncio
async def test_convert_manager_slip_preserves_file_and_requires_approval(env):
    factory, original = env
    draft = await convert(factory)
    assert draft.document_label == "YÖNETİCİ FİŞİ"
    async with factory() as session:
        receipt = await session.get(Receipt, 1)
        assert receipt.kind is ReceiptKind.income
        assert receipt.status is ReceiptStatus.pending_approval
        assert await session.scalar(select(func.count()).select_from(ExpenseRecord)) == 0
        assert await session.scalar(select(func.count()).select_from(LineItem)) == 0
        record = await session.scalar(select(DailyIncome))
        assert record.gross_total == Decimal("2400")
        assert record.approved_by_id is None
        detail = await api.build_detail(session, 1)
        assert detail["income"]["gross_total"]["text"]
        assert detail["income"]["document_label"] == "YÖNETİCİ FİŞİ"
        assert detail["editable"] is True and detail["decidable"] is True
        assert detail["fields"]["register_id"] == "KASA-1"
        inbox = await api.build_inbox(session)
        assert inbox["items"][0]["total"]["value"] == 2400
        assert inbox["items"][0]["missing"] == []
        await income.approve(session, receipt, await session.get(Personnel, 1))
        assert record.approved_by_id == 1
        assert receipt.status is ReceiptStatus.approved
        assert await session.scalar(select(func.count()).select_from(AuditLog)) >= 3
    assert original.read_bytes() == b"fake report for isolated testing"


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"is_z_report": False}, {"is_z_report": "true"}, {"document_label": "X RAPORU"},
    {"gross_total_raw": None, "subtotal_raw": None, "vat_total_raw": None},
    {"report_date": None}, {"readability": "unreadable"},
])
async def test_bad_read_preserves_approved_expense(env, changes):
    factory, _ = env
    with pytest.raises(income.ReclassifyError):
        await convert(factory, result(**changes))
    async with factory() as session:
        assert (await session.get(Receipt, 1)).status is ReceiptStatus.approved
        assert await session.scalar(select(func.count()).select_from(ExpenseRecord)) == 1
        assert await session.scalar(select(func.count()).select_from(LineItem)) == 1
        assert await session.scalar(select(func.count()).select_from(DailyIncome)) == 0


@pytest.mark.asyncio
async def test_write_failure_rolls_back_removed_expense(env, monkeypatch):
    factory, _ = env
    async def fail(*args, **kwargs):
        raise RuntimeError("test write failure")
    monkeypatch.setattr(income, "apply_extraction", fail)
    with pytest.raises(RuntimeError):
        await convert(factory)
    async with factory() as session:
        assert (await session.get(Receipt, 1)).kind is ReceiptKind.expense
        assert await session.scalar(select(func.count()).select_from(ExpenseRecord)) == 1
        assert await session.scalar(select(func.count()).select_from(LineItem)) == 1


@pytest.mark.asyncio
async def test_duplicate_conversion_cannot_create_second_income(env):
    factory, _ = env
    await convert(factory)
    with pytest.raises(income.ReclassifyError):
        await convert(factory)
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(DailyIncome)) == 1


@pytest.mark.asyncio
async def test_staff_cannot_convert_approved_or_other_receipt(env):
    factory, _ = env
    with pytest.raises(income.ReclassifyError):
        await convert(factory, actor_id=2)
    async with factory() as session:
        receipt = await session.get(Receipt, 1)
        receipt.status = ReceiptStatus.pending_approval
        await session.commit()
    with pytest.raises(income.ReclassifyError):
        await convert(factory, actor_id=2)
    async with factory() as session:
        (await session.get(Receipt, 1)).uploader_id = 2
        await session.commit()
    await convert(factory, actor_id=2)


@pytest.mark.asyncio
async def test_expense_service_refuses_z_report_even_when_supported(env):
    factory, _ = env
    async with factory() as session:
        receipt = await session.get(Receipt, 1)
        with pytest.raises(expense.IncomeDocumentDetected):
            await expense.apply_extraction(session, receipt, result(document_type="z_report", is_supported_document=True))
        assert await session.scalar(select(func.count()).select_from(ExpenseRecord)) == 1


@pytest.mark.asyncio
async def test_income_inbox_without_extraction_does_not_crash(env):
    factory, _ = env
    async with factory() as session:
        receipt = await session.get(Receipt, 1)
        receipt.kind = ReceiptKind.income
        receipt.status = ReceiptStatus.processing_failed
        await session.commit()
        body = await api.build_inbox(session)
        assert body["items"][0]["missing"] == ["ciro", "rapor tarihi"]


@pytest.mark.asyncio
async def test_web_convert_and_approve_and_sanitized_error(env, monkeypatch):
    factory, _ = env
    app = FastAPI()
    app.include_router(routes.router)
    async def db():
        async with factory() as session:
            yield session
    app.dependency_overrides[get_session] = db
    provider = SimpleNamespace(extract=AsyncMock(side_effect=RuntimeError("SECRET_API_KEY")))
    monkeypatch.setattr(routes, "_vision_provider", lambda: provider)
    monkeypatch.setattr(routes, "_sync_sheets", AsyncMock(return_value=""))
    monkeypatch.setattr(routes, "_notify", AsyncMock())
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        client.cookies.set(auth.COOKIE_NAME, auth.sign_session(auth.PanelUser(1, 123, "Owner", Role.admin)))
        response = await client.post("/panel/api/fis/1/gun-sonu")
        assert response.status_code == 502
        assert "SECRET_API_KEY" not in response.text
        provider.extract.side_effect = None
        provider.extract.return_value = result()
        response = await client.post("/panel/api/fis/1/gun-sonu")
        assert response.status_code == 200
        assert response.json()["detail"]["income"]["document_label"] == "YÖNETİCİ FİŞİ"
        assert provider.extract.call_args.kwargs["profile"] is INCOME_PROFILE
        assert (await client.post("/panel/api/fis/1/gun-sonu")).status_code == 409
        response = await client.post("/panel/api/fis/1/karar", json={"action": "approve"})
        assert response.status_code == 200


@pytest.mark.asyncio
async def test_stored_file_stays_in_storage(env, tmp_path):
    _, _ = env
    outside = tmp_path / "outside.pdf"
    outside.write_bytes(b"private")
    assert expense.stored_file(Receipt(file_path=str(outside))) is None


@pytest.mark.asyncio
async def test_concurrent_conversions_create_one_income(env):
    import asyncio
    factory, _ = env
    outcomes = await asyncio.gather(convert(factory), convert(factory), return_exceptions=True)
    assert sum(isinstance(item, income.IncomeDraft) for item in outcomes) == 1
    assert sum(isinstance(item, income.ReclassifyError) for item in outcomes) == 1
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(DailyIncome)) == 1


@pytest.mark.asyncio
async def test_telegram_detects_report_without_expense(env, monkeypatch):
    from app.bot import handlers
    factory, _ = env
    monkeypatch.setattr(handlers, "SessionLocal", factory)
    async with factory() as session:
        session.add(Receipt(id=2, uploader_id=1, status=ReceiptStatus.received, kind=ReceiptKind.expense))
        await session.commit()
    msg = SimpleNamespace(reply_text=AsyncMock())
    await handlers._offer_income_conversion(msg, 2, result(document_type="z_report"), person_id=1)
    async with factory() as session:
        assert (await session.get(Receipt, 2)).status is ReceiptStatus.needs_information
        assert await session.scalar(select(ExpenseRecord).where(ExpenseRecord.receipt_id == 2)) is None
    assert msg.reply_text.call_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data == "toinc:2"


@pytest.mark.asyncio
async def test_telegram_explicit_duplicate_offers_conversion(env, monkeypatch):
    from app.bot import handlers
    from app.services import duplicate
    factory, original = env
    async with factory() as session:
        (await session.get(Receipt, 1)).file_sha256 = duplicate.sha256(original.read_bytes())
        await session.commit()
    monkeypatch.setattr(handlers, "SessionLocal", factory)
    monkeypatch.setattr(handlers, "_download", AsyncMock(return_value=(original.read_bytes(), "application/pdf")))
    provider = SimpleNamespace(extract=AsyncMock())
    monkeypatch.setattr(handlers, "_provider", provider)
    msg = SimpleNamespace(reply_text=AsyncMock(), caption=None)
    await handlers._handle_income_document(SimpleNamespace(message=msg), SimpleNamespace(), person_id=1)
    provider.extract.assert_not_called()
    assert msg.reply_text.call_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data == "toinc:1"


@pytest.mark.asyncio
async def test_telegram_staff_conversion_requires_manager_approval(env, monkeypatch):
    from app.bot import handlers
    factory, _ = env
    async with factory() as session:
        receipt = await session.get(Receipt, 1)
        receipt.uploader_id = 2
        receipt.status = ReceiptStatus.pending_approval
        await session.commit()
    monkeypatch.setattr(handlers, "SessionLocal", factory)
    monkeypatch.setattr(handlers, "_provider", SimpleNamespace(extract=AsyncMock(return_value=result())))
    monkeypatch.setattr(handlers, "_sync_sheets", AsyncMock(return_value=""))
    msg = SimpleNamespace(reply_text=AsyncMock())
    query = SimpleNamespace(edit_message_text=AsyncMock(), message=msg)
    await handlers._reclassify_to_income(SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(id=456)), 1)
    keyboard = msg.reply_text.call_args.kwargs["reply_markup"]
    actions = [button.callback_data for row in keyboard.inline_keyboard for button in row]
    assert "incsub:1" in actions
    assert "incok:1" not in actions


def cached_expense_data(**z_changes):
    z = {"document_label": "YÖNETİCİ FİŞİ", "report_date": "2026-09-13",
         "gross_total_raw": "2.400,00", "vat_total_raw": "400",
         "subtotal_raw": "2000", "z_number": "123", "register_id": "KASA-1", "ticket_count": 20,
         "payment_breakdown": {"cash_raw": "1000", "card_raw": "1400"}}
    z.update(z_changes)
    return {"document_type": "z_report", "readability": "good",
            "warnings": [], "z_report_data": z}


@pytest.mark.asyncio
async def test_panel_uses_sufficient_cached_z_data_without_provider(env, monkeypatch):
    factory, original = env
    async with factory() as session:
        receipt = await session.get(Receipt, 1)
        receipt.raw_extraction = cached_expense_data()
        receipt.model_used = "claude"
        await session.commit()
    app = FastAPI(); app.include_router(routes.router)
    async def db():
        async with factory() as session: yield session
    app.dependency_overrides[get_session] = db
    provider = SimpleNamespace(extract=AsyncMock())
    monkeypatch.setattr(routes, "_vision_provider", lambda: provider)
    monkeypatch.setattr(routes, "_sync_sheets", AsyncMock(return_value=""))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        client.cookies.set(auth.COOKIE_NAME, auth.sign_session(auth.PanelUser(1, 123, "Owner", Role.admin)))
        response = await client.post("/panel/api/fis/1/gun-sonu")
    assert response.status_code == 200
    provider.extract.assert_not_called()
    async with factory() as session:
        assert (await session.get(Receipt, 1)).kind is ReceiptKind.income
        assert (await session.get(Receipt, 1)).status is ReceiptStatus.pending_approval
        assert await session.scalar(select(func.count()).select_from(DailyIncome)) == 1
        assert await session.scalar(select(ExpenseRecord)) is None
        assert await session.scalar(select(LineItem)) is None
    assert original.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("z_changes", [{"gross_total_raw": ""}, {"report_date": ""}])
async def test_incomplete_cached_z_data_falls_back_to_vision(env, monkeypatch, z_changes):
    factory, _ = env
    async with factory() as session:
        receipt = await session.get(Receipt, 1)
        receipt.raw_extraction = cached_expense_data(**z_changes)
        await session.commit()
    provider = SimpleNamespace(extract=AsyncMock(return_value=result()))
    monkeypatch.setattr(routes, "_vision_provider", lambda: provider)
    app = FastAPI(); app.include_router(routes.router)
    async def db():
        async with factory() as session: yield session
    app.dependency_overrides[get_session] = db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        client.cookies.set(auth.COOKIE_NAME, auth.sign_session(auth.PanelUser(1, 123, "Owner", Role.admin)))
        response = await client.post("/panel/api/fis/1/gun-sonu")
    assert response.status_code == 200
    provider.extract.assert_awaited_once()
    assert provider.extract.call_args.kwargs["profile"] is INCOME_PROFILE


def count_schema_complexity(schema):
    """Count complexity by visiting only explicit JSON Schema child positions."""
    def walk(node):
        if not isinstance(node, dict):
            return 0, 0

        unions = int("anyOf" in node or isinstance(node.get("type"), list))
        optional = 0

        properties = node.get("properties")
        if isinstance(properties, dict):
            required = set(node.get("required") or [])
            optional += sum(name not in required for name in properties)
            for child in properties.values():
                child_unions, child_optional = walk(child)
                unions += child_unions
                optional += child_optional

        items = node.get("items")
        if isinstance(items, dict):
            child_unions, child_optional = walk(items)
            unions += child_unions
            optional += child_optional
        elif isinstance(items, list):
            for child in items:
                if isinstance(child, dict):
                    child_unions, child_optional = walk(child)
                    unions += child_unions
                    optional += child_optional

        for keyword in ("anyOf", "allOf"):
            branches = node.get(keyword)
            if isinstance(branches, list):
                for child in branches:
                    if isinstance(child, dict):
                        child_unions, child_optional = walk(child)
                        unions += child_unions
                        optional += child_optional

        return unions, optional

    return walk(schema)


def test_expense_profile_stays_within_anthropic_complexity_limits():
    unions, optional = count_schema_complexity(EXPENSE_PROFILE.json_schema)
    assert unions <= 16, f"Anthropic union limit exceeded: {unions}/16"
    assert optional <= 24, (
        f"Anthropic optional parameter limit exceeded: {optional}/24"
    )


def test_expense_profile_exposes_optional_z_report_data():
    schema = EXPENSE_PROFILE.json_schema
    assert "z_report_data" not in schema["required"]
    prop = schema["properties"]["z_report_data"]
    assert prop["type"] == "object"
    assert "anyOf" not in prop
    assert "required" not in prop

    fields = prop["properties"]
    for name in (
        "document_label", "report_date", "z_number", "register_id",
        "gross_total_raw", "vat_total_raw", "subtotal_raw",
    ):
        assert fields[name]["type"] == "string"
    assert fields["ticket_count"]["type"] == "integer"

    breakdown = fields["payment_breakdown"]
    assert breakdown["type"] == "object"
    assert "anyOf" not in breakdown
    assert "required" not in breakdown
    for name in ("cash_raw", "card_raw", "meal_card_raw", "other_raw"):
        assert breakdown["properties"][name]["type"] == "string"


def test_legacy_and_malformed_cache_are_unusable(env=None):
    receipt = Receipt(raw_extraction={"document_type": "z_report"})
    assert income.cached_z_result(receipt) is None
    receipt.raw_extraction = cached_expense_data(gross_total_raw="")
    assert income.cached_z_result(receipt) is None
    receipt.raw_extraction = cached_expense_data(report_date="")
    assert income.cached_z_result(receipt) is None
