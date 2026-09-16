"""Management summary contract tests against real source-of-truth services."""
from datetime import datetime, timezone
from decimal import Decimal
import pytest
import pytest_asyncio
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from app.core.enums import ReceiptStatus, ReceiptKind, Role, PaymentMethod
from app.db.models import Base, Personnel, Supplier, Receipt, ExpenseRecord, DailyIncome, Category, Payment, Product, LineItem, BankStatement, BankMovement
from app.services import management_report as management, ledger
from app.services import report as rpt

NOW = datetime(2026, 9, 8, 12, tzinfo=timezone.utc)
def day(month, n=2):
    return datetime(2026, month, n, 12, tzinfo=timezone.utc)

@pytest_asyncio.fixture
async def session(tmp_path):
    path = tmp_path / 'management.db'
    engine = create_async_engine(f'sqlite+aiosqlite:///{path}')
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        session.add(Personnel(id=1, telegram_user_id=123, name='Owner', role=Role.admin))
        session.add(Supplier(id=1, name='Supplier', normalized_name='supplier', sort_key='supplier', opening_balance=Decimal('0')))
        session.add(Category(id=1, code='food', label_tr='Food'))
        session.add(Category(id=2, code='other', label_tr='Other'))
        await session.commit()
        yield session
    await engine.dispose()

async def expense(session, amount='100', month=9, category=1, currency='TRY', status=ReceiptStatus.approved, n=2):
    receipt = Receipt(uploader_id=1, status=status, mime_type='image/jpeg')
    session.add(receipt)
    await session.flush()
    session.add(ExpenseRecord(receipt_id=receipt.id, supplier_id=1, category_id=category,
        grand_total=Decimal(amount) if amount is not None else None, currency=currency,
        document_date=day(month, n), payment_method=PaymentMethod.credit))
    await session.commit()
    return receipt

async def revenue(session, amount='300', month=9, currency='TRY'):
    receipt = Receipt(uploader_id=1, status=ReceiptStatus.approved, kind=ReceiptKind.income, mime_type='image/jpeg')
    session.add(receipt)
    await session.flush()
    session.add(DailyIncome(receipt_id=receipt.id, gross_total=Decimal(amount), report_date=day(month), currency=currency))
    await session.commit()

async def price(session, receipt, value, month, **kwargs):
    if not await session.get(Product, 1):
        session.add(Product(id=1, name='Oil', normalized_name='oil', base_unit='lt'))
    values = dict(receipt_id=receipt.id, product_id=1, supplier_id=1, raw_name='Oil', normalized_name='oil',
        document_date=day(month), quantity=Decimal('1'), amount=Decimal(value), unit_price=Decimal(value),
        unit='lt', vat_included=True, vat_rate=Decimal('0.20'))
    values.update(kwargs)
    session.add(LineItem(**values))
    await session.commit()

async def build(session, **kwargs):
    return await management.build_summary(session, now=NOW, **kwargs)

@pytest.mark.asyncio
async def test_empty(session):
    result = await build(session)
    assert result['kpis']['revenue']['amount'] is None
    assert result['kpis']['expenses']['amount'] is None
    assert result['expense_categories'] == []
    assert result['kpis']['open_issues']['count'] == 0
    assert len(result['trend']) == 6
    assert all(row['revenue'] is None and row['expenses'] is None for row in result['trend'])

@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['revenue', 'expenses'])
async def test_one_source_only(session, kind):
    await (revenue(session) if kind == 'revenue' else expense(session))
    result = await build(session)
    assert result['kpis'][kind]['amount'] == ('300.00' if kind == 'revenue' else '100.00')
    assert result['kpis'][kind]['previous_amount'] is None

@pytest.mark.asyncio
async def test_comparison_categories_and_signed_variance(session):
    await expense(session, '100', month=8)
    await expense(session, '150')
    await expense(session, '90', month=8, category=2)
    await expense(session, '50', category=2)
    await revenue(session, '200', month=8)
    await revenue(session, '300')
    result = await build(session)
    assert result['period']['end_date'] == '2026-09-08'
    assert result['period']['comparison_end_date'] == '2026-08-08'
    # Sparse Z coverage must not present a reliable growth percentage.
    assert result['kpis']['revenue']['percentage_change'] is None
    assert result['kpis']['revenue']['quality_status'] == 'partial'
    assert result['kpis']['expenses']['absolute_change'] == '10.00'
    assert {x['category']: x['share'] for x in result['expense_categories']} == {'Food': '75.00', 'Other': '25.00'}
    assert {x['category']: x['absolute_change'] for x in result['variance']} == {'Food': '50.00', 'Other': '-40.00'}

@pytest.mark.asyncio
async def test_supplier_payment_period_does_not_redefine_balance(session):
    supplier = await session.get(Supplier, 1)
    supplier.opening_balance = Decimal('50')
    supplier.opening_balance_date = day(9, 3)
    await expense(session, '100', n=4)
    session.add_all([Payment(supplier_id=1, amount=Decimal('20'), paid_on=day(9, 2)),
        Payment(supplier_id=1, amount=Decimal('30'), paid_on=day(9, 4)),
        Payment(supplier_id=1, amount=Decimal('70'), paid_on=day(8))])
    await session.commit()
    result = await build(session)
    row = result['supplier_summary'][0]
    assert row['payments'] == '50.00'
    assert row['balance'] == '120.00'
    assert Decimal(result['kpis']['supplier_debt']['amount']) == (await ledger.summary(session)).total_debt
    assert await ledger.period_payments(session, start=rpt.month_range(2026,9)[0], end=rpt.month_range(2026,10)[0]) == {1: Decimal('50')}

@pytest.mark.asyncio
@pytest.mark.parametrize('new,expected', [('120','20.0'), ('80','-20.0')])
async def test_price_change(session, new, expected):
    old = await expense(session, month=8)
    latest = await expense(session)
    await price(session, old, '100', 8)
    await price(session, latest, new, 9)
    rows = (await build(session))['price_changes']
    assert len(rows) == 1
    assert rows[0]['percentage_change'] == expected
    assert rows[0]['previous_receipt_id'] == old.id
    assert rows[0]['current_receipt_id'] == latest.id

@pytest.mark.asyncio
@pytest.mark.parametrize('mismatch', ['unit', 'currency', 'vat', 'rate', 'same_document'])
async def test_incomparable_prices_excluded(session, mismatch):
    old = await expense(session, month=8)
    latest = old if mismatch == 'same_document' else await expense(session, currency='USD' if mismatch == 'currency' else 'TRY')
    await price(session, old, '100', 8)
    kwargs = {'unit':'kg'} if mismatch == 'unit' else {'vat_included':None} if mismatch == 'vat' else {'vat_rate':Decimal('0.10')} if mismatch == 'rate' else {}
    await price(session, latest, '120', 9, **kwargs)
    assert (await build(session))['price_changes'] == []

@pytest.mark.asyncio
async def test_alerts_and_counts(session):
    supplier = await session.get(Supplier, 1)
    supplier.opening_balance = None
    await expense(session)
    await expense(session)
    await expense(session, status=ReceiptStatus.pending_approval)
    session.add(BankStatement(id=1, fingerprint='a', kind='bank', account_label='Account', file_path='x', file_type='xlsx'))
    await session.flush()
    session.add(BankMovement(statement_id=1, transacted_on=day(9), description='Transfer', amount=Decimal('10'), currency='TRY', direction='out', signature='x'))
    await session.commit()
    result = await build(session)
    assert {'duplicate_suspect', 'missing_supplier_opening_balance', 'pending_document', 'pending_reconciliation'} <= {a['type'] for a in result['alerts']}
    assert result['data_quality']['unmatched_bank_movements'] == 1
    assert result['data_quality']['supplier_opening_balance_warnings'] == 1
    assert result['kpis']['open_issues']['count'] == len(result['alerts'])
    assert len({a['id'] for a in result['alerts']}) == len(result['alerts'])

@pytest.mark.asyncio
async def test_zero_and_decimal(session):
    await expense(session, '0', month=8)
    await expense(session, '0')
    result = await build(session)
    assert result['kpis']['expenses']['amount'] == '0.00'
    assert result['kpis']['expenses']['percentage_change'] is None
    assert result['expense_categories'][0]['share'] is None

@pytest.mark.asyncio
@pytest.mark.parametrize('currency', ['USD', 'EUR'])
async def test_currency_is_not_summed_as_try(session, currency):
    await expense(session, '100.01')
    await expense(session, '99.99', currency=currency)
    result = await build(session)
    assert result['kpis']['expenses']['amount'] is None
    assert 'unsupported_currency' in result['kpis']['expenses']['reason_codes']
    assert result['kpis']['supplier_debt']['amount'] is None
    assert result['expense_categories'] == []

@pytest.mark.asyncio
async def test_unapproved_excluded_and_missing_total_not_zero(session):
    await expense(session, '500', status=ReceiptStatus.pending_approval)
    await expense(session, None)
    result = await build(session)
    assert result['kpis']['expenses']['amount'] is None
    assert 'missing_total' in result['kpis']['expenses']['reason_codes']

@pytest.mark.asyncio
async def test_read_only_and_bounded_queries(session):
    await expense(session)
    statements = []
    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)
    event.listen(session.bind.sync_engine, 'before_cursor_execute', capture)
    try:
        await build(session)
    finally:
        event.remove(session.bind.sync_engine, 'before_cursor_execute', capture)
    assert statements and all(s.lstrip().upper().startswith('SELECT') for s in statements)
    assert len(statements) < 35

@pytest.mark.asyncio
async def test_closed_month_and_short_previous_month(session):
    result = await build(session, month='2026-08')
    assert result['period']['end_date'] == '2026-08-31'
    assert result['period']['comparison_end_date'] == '2026-07-31'
    result = await management.build_summary(session, now=datetime(2026,3,31,12,tzinfo=timezone.utc))
    assert result['period']['comparison_truncated'] is True
    assert result['period']['current_comparison_end_date'] == '2026-03-28'

@pytest.mark.asyncio
@pytest.mark.parametrize('month', ['bad', '2026-13', '2026-10', '0001-01'])
async def test_invalid_period(session, month):
    with pytest.raises(ValueError):
        await build(session, month=month)

@pytest.mark.asyncio
async def test_route_auth_and_response(session):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from app.web import routes, auth
    from app.db.session import get_session
    app = FastAPI()
    app.include_router(routes.router)
    async def db():
        yield session
    app.dependency_overrides[get_session] = db
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
        path = '/panel/api/management-summary'
        assert (await client.get(path)).status_code == 401
        client.cookies.set(auth.COOKIE_NAME, auth.sign_session(auth.PanelUser(1,123,'Owner',Role.admin)))
        response = await client.get(path)
        assert response.status_code == 200
        assert response.headers['cache-control'] == 'no-store'
        assert response.json()['schema_version'] == 1
        assert (await client.get(path, params={'month':'bad'})).status_code == 422
        person = await session.get(Personnel, 1)
        person.role = Role.manager
        await session.commit()
        assert (await client.get(path)).status_code == 403
        person.is_active = False
        await session.commit()
        assert (await client.get(path)).status_code in (401,403)

@pytest.mark.asyncio
async def test_decimal_precision_income_currency_and_month_isolation(session):
    await expense(session, '0.10')
    await expense(session, '0.20', n=3)
    await expense(session, '500', month=8, currency='USD')
    await revenue(session, '12.34', currency='EUR')
    result = await build(session)
    assert result['kpis']['expenses']['amount'] == '0.30'
    assert result['kpis']['expenses']['previous_amount'] is None
    assert result['kpis']['revenue']['amount'] is None
    assert result['trend'][-2]['expenses'] is None
    assert result['trend'][-1]['expenses'] == '0.30'

@pytest.mark.asyncio
async def test_clipped_comparison_uses_aligned_amount_not_full_kpi(session):
    await expense(session, '100', month=2)
    await expense(session, '200', month=3)
    await expense(session, '900', month=3, n=31)
    result = await management.build_summary(session, now=datetime(2026,3,31,12,tzinfo=timezone.utc))
    assert result['kpis']['expenses']['amount'] == '1100.00'
    assert result['kpis']['expenses']['comparison_amount'] == '200.00'
    assert result['kpis']['expenses']['absolute_change'] == '100.00'
    assert result['kpis']['expenses']['percentage_change'] == '100.0'

@pytest.mark.asyncio
async def test_payment_range_inclusive_start_exclusive_end(session):
    start, end, _ = rpt.month_range(2026,9)
    session.add_all([
        Payment(supplier_id=1, amount=Decimal('10.01'), paid_on=start),
        Payment(supplier_id=1, amount=Decimal('99.99'), paid_on=end),
    ])
    await session.commit()
    assert await ledger.period_payments(session, start=start, end=end) == {1: Decimal('10.01')}

@pytest.mark.asyncio
async def test_no_queries_per_supplier_and_no_autoflush(session):
    counts = []
    def capture(conn, cursor, statement, parameters, context, executemany):
        counts.append(statement)
    await expense(session)
    event.listen(session.bind.sync_engine, 'before_cursor_execute', capture)
    try:
        await build(session)
        before = len(counts)
        event.remove(session.bind.sync_engine, 'before_cursor_execute', capture)
        session.add_all([Supplier(name=f'Supplier {i}', normalized_name=f'supplier{i}',
            sort_key=f'supplier{i}', opening_balance=Decimal('1')) for i in range(15)])
        await session.commit()
        event.listen(session.bind.sync_engine, 'before_cursor_execute', capture)
        counts.clear()
        pending = Payment(supplier_id=1, amount=Decimal('999'), paid_on=day(9))
        session.add(pending)
        result = await build(session)
        assert len(counts) == before
        assert all(s.lstrip().upper().startswith('SELECT') for s in counts)
        assert pending.id is None
        assert result['section_status']['supplier_summary']['total'] == 16
        assert len(result['supplier_summary']) == 10
    finally:
        event.remove(session.bind.sync_engine, 'before_cursor_execute', capture)

@pytest.mark.asyncio
async def test_only_caller_database_is_read(session, tmp_path):
    await expense(session, '321')
    path = tmp_path / 'other-company.db'
    engine = create_async_engine(f'sqlite+aiosqlite:///{path}')
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine)() as other:
        assert (await build(other))['kpis']['expenses']['amount'] is None
    assert (await build(session))['kpis']['expenses']['amount'] == '321.00'
    await engine.dispose()

@pytest.mark.asyncio
async def test_failed_document_critical_and_bank_decided_excluded(session):
    await expense(session, status=ReceiptStatus.processing_failed)
    session.add(BankStatement(id=1, fingerprint='b', kind='bank', account_label='Account', file_path='x', file_type='xlsx'))
    await session.flush()
    session.add(BankMovement(statement_id=1, transacted_on=day(9), description='Transfer',
        amount=Decimal('10'), currency='TRY', direction='out', signature='x', decision='ignored'))
    await session.commit()
    result = await build(session)
    assert result['kpis']['open_issues']['critical_count'] == 1
    assert result['data_quality']['unmatched_bank_movements'] == 0

@pytest.mark.asyncio
async def test_do_not_skip_latest_incompatible_price(session):
    first = await expense(session, month=7)
    second = await expense(session, month=8)
    third = await expense(session)
    await price(session, first, '80', 7)
    await price(session, second, '100', 8)
    await price(session, third, '120', 9, vat_included=None)
    assert (await build(session))['price_changes'] == []

@pytest.mark.asyncio
async def test_non_debt_currency_does_not_corrupt_supplier_balance(session):
    receipt = await expense(session, currency='USD')
    from sqlalchemy import select
    record = await session.scalar(select(ExpenseRecord).where(ExpenseRecord.receipt_id == receipt.id))
    record.payment_method = PaymentMethod.business_card
    await session.commit()
    result = await build(session)
    assert Decimal(result['kpis']['supplier_debt']['amount']) == 0
    assert result['supplier_summary'][0]['purchases'] is None
