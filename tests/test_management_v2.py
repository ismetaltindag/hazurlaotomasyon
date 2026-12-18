from datetime import datetime, timezone
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from app.core.enums import Role, ReceiptStatus, ReceiptKind, PaymentMethod
from app.db.models import Base, Personnel, Receipt, LineItem, Product, ProductAlias, AuditLog, ExpenseRecord
from app.services import product
from app.web import api

RAW = "SÜTAŞ 200ML%18YAĞ.KR"

@pytest_asyncio.fixture
async def db(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'management.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        yield session
    await engine.dispose()

async def seed(db):
    actor = Personnel(telegram_user_id=818, name="Yönetici", role=Role.manager, is_active=True)
    db.add(actor)
    await db.flush()
    receipt = Receipt(uploader_id=actor.id, status=ReceiptStatus.approved,
                      kind=ReceiptKind.expense, mime_type="image/jpeg")
    raw = await product.resolve(db, raw_name=RAW)
    canonical = Product(name="KREMA", normalized_name="KREMA", base_unit="lt")
    db.add_all([receipt, canonical])
    await db.flush()
    line = LineItem(receipt_id=receipt.id, line_no=1, raw_name=RAW,
                    normalized_name=product.normalize_product_name(RAW), product_id=raw.id,
                    quantity=Decimal(5), unit="adet", quantity_raw="5 x 64,50",
                    amount=Decimal("322.50"), unit_price=Decimal("64.50"))
    expense = ExpenseRecord(receipt_id=receipt.id, grand_total=Decimal("322.50"),
                            currency="TRY", payment_method=PaymentMethod.cash)
    db.add_all([line, expense])
    await db.commit()
    return actor, line, canonical, expense

@pytest.mark.asyncio
async def test_exact_mapping_audit_and_financial_invariance(db):
    actor, line, target, expense = await seed(db)
    assert (await product.unmapped(db))["count"] == 1
    result = await product.map_line_item(db, line_item_id=line.id, actor=actor, product_id=target.id)
    assert result["affected_line_item_count"] == 1
    assert result["warnings"]
    assert line.product_id == target.id
    assert (await product.resolve(db, raw_name=RAW)).id == target.id
    assert (await product.unmapped(db))["count"] == 0
    assert expense.grand_total == Decimal("322.50")
    actions = set(await db.scalars(select(AuditLog.action)))
    assert {"assign_product_alias", "change_line_item_product"} <= actions
    assert (await product.resolve(db, raw_name="SÜTAŞ 500ML%18YAĞ.KR")).id != target.id

@pytest.mark.asyncio
async def test_alias_conflict_does_not_overwrite(db):
    actor, line, target, _ = await seed(db)
    await product.map_line_item(db, line_item_id=line.id, actor=actor, product_id=target.id)
    other = Product(name="SÜT", normalized_name="SUT", base_unit="lt")
    db.add(other)
    await db.commit()
    line_id, target_id, other_id = line.id, target.id, other.id
    with pytest.raises(product.ProductMappingError):
        await product.map_line_item(db, line_item_id=line_id, actor=actor, product_id=other_id)
    assert (await db.get(LineItem, line_id)).product_id == target_id
    assert await db.scalar(select(ProductAlias.product_id)) == target_id

@pytest.mark.asyncio
async def test_staff_cannot_assign(db):
    actor, line, target, _ = await seed(db)
    actor.role = Role.staff
    await db.commit()
    with pytest.raises(product.ProductMappingError):
        await product.map_line_item(db, line_item_id=line.id, actor=actor, product_id=target.id)
    assert await db.scalar(select(func.count(ProductAlias.id))) == 0

@pytest.mark.asyncio
async def test_new_card_alias_atomic_and_rollback(db, monkeypatch):
    actor, line, _, _ = await seed(db)
    from app.services import expense
    async def fail(*args, **kwargs):
        raise RuntimeError("audit failed")
    actor_id, line_id = actor.id, line.id
    with monkeypatch.context() as patch:
        patch.setattr(expense, "audit", fail)
        with pytest.raises(RuntimeError):
            await product.map_line_item(db, line_item_id=line_id, actor=actor,
                create={"name": "Yeni krema", "base_unit": "ml"})
    assert await db.scalar(select(Product.id).where(Product.name == "Yeni krema")) is None
    assert await db.scalar(select(func.count(ProductAlias.id))) == 0
    actor = await db.get(Personnel, actor_id)
    await product.map_line_item(db, line_item_id=line_id, actor=actor,
        create={"name": "Yeni krema", "base_unit": "ml"})
    created = await db.scalar(select(Product).where(Product.name == "Yeni krema"))
    assert created.base_unit == "lt"
    assert await db.scalar(select(ProductAlias.product_id)) == created.id
    assert "create_product_from_line_item" in set(await db.scalars(select(AuditLog.action)))

@pytest.mark.asyncio
async def test_dashboard_keeps_pending_separate(db):
    actor, line, _, _ = await seed(db)
    receipt = await db.get(Receipt, line.receipt_id)
    receipt.status = ReceiptStatus.pending_approval
    await db.commit()
    data = await api.build_control_dashboard(db, now=datetime(2026, 9, 17, tzinfo=timezone.utc))
    assert Decimal(data["finance"]["pending_expenses"]["amount"]) == Decimal("322.50")
    assert Decimal(data["finance"]["approved_expenses"]["amount"] or 0) == 0
    assert data["unmapped"]["count"] == 1

@pytest.mark.asyncio
async def test_history_scope_and_unit_safe_price_pool(db):
    actor, line, target, _ = await seed(db)
    from app.services import pricing
    other = LineItem(receipt_id=line.receipt_id, line_no=2, raw_name="SÜT 500ML",
        normalized_name=product.normalize_product_name("SÜT 500ML"), product_id=None,
        quantity=1, unit="adet", amount=10, unit_price=10)
    same = LineItem(receipt_id=line.receipt_id, line_no=3, raw_name=RAW,
        normalized_name=line.normalized_name, product_id=line.product_id,
        quantity=1, unit="adet", amount=10, unit_price=10)
    db.add_all([other, same]);await db.commit()
    result = await product.map_line_item(db, line_item_id=line.id, actor=actor,
                                         product_id=target.id, include_history=True)
    assert result["affected_line_item_count"] == 2
    assert same.product_id == target.id
    assert other.product_id is None
    eligible = list(await db.scalars(select(LineItem.id).join(Receipt)
        .where(*pricing.priced_filters())))
    assert line.id not in eligible
    assert same.id not in eligible

@pytest.mark.asyncio
async def test_routes_manager_staff_and_validation(db):
    from fastapi import FastAPI
    from httpx import AsyncClient, ASGITransport
    from app.web import routes, auth
    from app.db.session import get_session
    actor, line, target, _ = await seed(db)
    app=FastAPI();app.include_router(routes.router)
    async def dependency():
        yield db
    app.dependency_overrides[get_session]=dependency
    async with AsyncClient(transport=ASGITransport(app=app),base_url="http://test") as client:
        assert (await client.post("/panel/api/urunler/alias",json={})).status_code==401
        client.cookies.set(auth.COOKIE_NAME,auth.sign_session(auth.PanelUser(actor.id,actor.telegram_user_id,actor.name,Role.manager)))
        assert (await client.post("/panel/api/urunler/alias",json={"line_item_id":-1,"product_id":target.id})).status_code==422
        response=await client.post("/panel/api/urunler/alias",json={"line_item_id":line.id,"product_id":target.id})
        assert response.status_code==200,response.text
        actor.role=Role.staff;await db.commit()
        response=await client.post("/panel/api/urunler/alias",json={"line_item_id":line.id,"product_id":target.id})
        assert response.status_code==401
        app.dependency_overrides[auth.require_api_user] = lambda: auth.PanelUser(actor.id,actor.telegram_user_id,actor.name,Role.manager)
        response=await client.post("/panel/api/urunler/alias",json={"line_item_id":line.id,"product_id":target.id})
        assert response.status_code==403

@pytest.mark.asyncio
async def test_z_date_and_bounded_inbox_queries(db):
    from sqlalchemy import event
    from app.db.models import DailyIncome
    actor, _, _, _ = await seed(db)
    receipt=Receipt(uploader_id=actor.id,kind=ReceiptKind.income,
        status=ReceiptStatus.needs_information,mime_type="image/jpeg",
        created_at=datetime(2026,9,17,tzinfo=timezone.utc))
    db.add(receipt);await db.flush()
    db.add(DailyIncome(receipt_id=receipt.id,gross_total=100))
    await db.commit()
    statements=[]
    def record(*args):
        statements.append(args[2])
    engine=db.bind.sync_engine
    event.listen(engine,"before_cursor_execute",record)
    try:
        inbox=await api.build_inbox(db,include_processing=True)
    finally:
        event.remove(engine,"before_cursor_execute",record)
    assert len(statements)==1
    row=next(r for r in inbox["items"] if r["receipt_id"]==receipt.id)
    assert row["date_text"]=="—"
    assert {"report_date","register_id","z_number"} <= set(row["required_fields"])
    assert not row["ready"]

@pytest.mark.asyncio
async def test_supplier_edit_and_statement_balance(db):
    from app.db.models import Supplier, SupplierAlias
    from app.services import supplier_registry, ledger
    actor,line,_,expense=await seed(db)
    supplier=Supplier(name="Eski Firma",normalized_name="ESKI FIRMA",sort_key="ESKI FIRMA",
                      opening_balance=Decimal(50))
    db.add(supplier);await db.flush()
    expense.supplier_id=supplier.id;expense.payment_method=PaymentMethod.credit
    await db.commit()
    await supplier_registry.edit_supplier(db,supplier_id=supplier.id,actor=actor,name="Yeni Firma")
    assert await db.scalar(select(SupplierAlias.supplier_id).where(SupplierAlias.normalized_name=="ESKI FIRMA"))==supplier.id
    data=await api.build_ledger_detail(db,supplier.id)
    assert data["statement"][-1]["balance"]==data["balance"]["balance"]
    assert data["month"]["purchases"]["value"]==322.5

def test_product_review_migration_round_trip(tmp_path):
    import importlib.util
    from pathlib import Path
    from sqlalchemy import create_engine, text, inspect
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    path=Path(__file__).parents[1]/"migrations/versions/20260916_a291c8d06f45_product_review.py"
    spec=importlib.util.spec_from_file_location("review_migration",path)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    engine=create_engine(f"sqlite:///{tmp_path/'migration.db'}")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE products (id INTEGER PRIMARY KEY, name VARCHAR(256))"))
        conn.execute(text("INSERT INTO products (name) VALUES ('legacy')"))
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
            assert conn.execute(text("SELECT reviewed_at, note FROM products")).one()==(None,None)
            module.downgrade()
        assert {c["name"] for c in inspect(conn).get_columns("products")}=={"id","name"}
        assert conn.execute(text("SELECT name FROM products")).scalar()=="legacy"
    engine.dispose()
