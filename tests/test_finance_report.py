from datetime import datetime, timezone
from decimal import Decimal
import pytest
from sqlalchemy import select, func
from fastapi import HTTPException
from app.db.models import BankMovement, ExpenseRecord, Personnel
from tests.test_statements import db, excel
from tests.test_panel_authorization import panel
from app.services import statements

async def upload(db, description='Yeni Erdem işlem 123', amount=600, account='Ziraat', kind='bank', date='2026-09-01', currency='TRY'):
    from openpyxl import Workbook
    from io import BytesIO
    book=Workbook(); sheet=book.active; sheet.append(statements.HEADERS)
    sheet.append([date,description,amount,currency,'Çıkış',''])
    output=BytesIO(); book.save(output)
    sid=await statements.import_file(db,1,kind,account,'test.xlsx',output.getvalue())
    mid=await db.scalar(select(BankMovement.id).where(BankMovement.statement_id==sid))
    return sid,mid

@pytest.mark.asyncio
async def test_rule_remembers_counterparty_across_uploads_and_restart(db):
    from app.services import finance_report as svc
    sid,mid=await upload(db)
    await svc.save_rule(db,1,mid,'Yeni Erdem','Yeni Erdem','supplier')
    await upload(db,'YENİ ERDEM işlem 999 07.09.2026',300)
    db.expire_all()
    report=await svc.monthly(db,1,'2026-09',sid,'TRY')
    assert len(report['rows'])==2
    assert all(r['category']=='supplier' and r['counterparty']=='Yeni Erdem' for r in report['rows'])
    assert report['totals']['outgoing']=='900.00'
    assert await db.scalar(select(func.count()).select_from(ExpenseRecord))==1
    assert (await db.scalar(select(ExpenseRecord))).grand_total==Decimal('1000')

@pytest.mark.asyncio
async def test_rule_word_boundaries_and_ambiguous_matches(db):
    from app.services import finance_report as svc
    sid,mid=await upload(db)
    await svc.save_rule(db,1,mid,'Yeni Erdem','Yeni Erdem','supplier')
    await upload(db,'Yeni Erdemli',100)
    await svc.save_rule(db,1,mid,'Erdem','Erdem','rent')
    report=await svc.monthly(db,1,'2026-09',sid,'TRY')
    assert all(r['category']=='unclassified' for r in report['rows'])
    assert next(r for r in report['rows'] if r['id']==mid)['classification']=='ambiguous'

@pytest.mark.asyncio
async def test_edit_and_delete_learned_rule(db):
    from app.services import finance_report as svc
    sid,mid=await upload(db)
    rule=await svc.save_rule(db,1,mid,'Yeni Erdem','Yeni Erdem','supplier')
    await svc.save_rule(db,1,mid,'YENİ ERDEM','Yeni Erdem','rent')
    assert (await svc.monthly(db,1,'2026-09',sid,'TRY'))['rows'][0]['category']=='rent'
    await svc.delete_rule(db,1,rule['id'])
    assert (await svc.monthly(db,1,'2026-09',sid,'TRY'))['rows'][0]['category']=='unclassified'

@pytest.mark.asyncio
async def test_report_scopes_account_kind_month_and_currency(db):
    from app.services import finance_report as svc
    sid,mid=await upload(db)
    await upload(db,account='Other',amount=200)
    await upload(db,kind='card',amount=300)
    await upload(db,date='2026-08-31',amount=400)
    await upload(db,currency='USD',amount=500)
    report=await svc.monthly(db,1,'2026-09',sid,'TRY')
    assert report['totals']['outgoing']=='600.00'
    assert len(report['rows'])==1

@pytest.mark.asyncio
async def test_partial_file_overlap_preserves_same_file_multiplicity(db):
    from app.services import finance_report as svc
    from openpyxl import Workbook
    from io import BytesIO
    async def make(n,extra):
        book=Workbook(); sheet=book.active; sheet.append(statements.HEADERS)
        for _ in range(n): sheet.append(['2026-09-01','Market',100,'TRY','Çıkış',''])
        if extra: sheet.append(['2026-09-02','Other',20,'TRY','Çıkış',''])
        out=BytesIO(); book.save(out)
        return await statements.import_file(db,1,'bank','Ziraat','test.xlsx',out.getvalue())
    sid=await make(2,False); await make(1,True)
    report=await svc.monthly(db,1,'2026-09',sid,'TRY')
    assert report['totals']['outgoing']=='220.00'
    assert len(report['rows'])==3 and report['duplicates_excluded']==1

@pytest.mark.asyncio
async def test_rules_require_current_authorization_and_matching_specific_pattern(db):
    from app.services import finance_report as svc
    sid,mid=await upload(db)
    for pattern in ['a','123','Unrelated']:
        with pytest.raises(ValueError): await svc.save_rule(db,1,mid,pattern,'Test','supplier')
    actor=await db.get(Personnel,1); actor.is_active=False; await db.commit()
    with pytest.raises(HTTPException): await svc.monthly(db,1,'2026-09',sid,'TRY')
    with pytest.raises(HTTPException): await svc.save_rule(db,1,mid,'Yeni Erdem','Test','supplier')

@pytest.mark.asyncio
async def test_finance_http_is_independent_and_safe(panel):
    client,_=panel
    response=await client.get('/panel/api/finans/secenekler')
    assert response.status_code==200
    assert response.json()['accounts']==[]
    assert (await client.get('/panel/api/finans/rapor',params={'month':'bad','statement_id':1,'currency':'TRY'})).status_code==422

@pytest.mark.asyncio
async def test_incoming_cash_flow_and_no_currency_conversion(db):
    from app.services import finance_report as svc
    sid,mid=await upload(db,amount=Decimal('100.10'))
    _,incoming_id=await upload(db,'Tahsilat',Decimal('250.20'))
    incoming=await db.get(BankMovement,incoming_id);incoming.direction='incoming';await db.commit()
    await svc.save_rule(db,1,incoming_id,'Tahsilat','Tahsilat','sales_receipt')
    report=await svc.monthly(db,1,'2026-09',sid,'TRY')
    assert report['totals']=={'incoming':'250.20','outgoing':'100.10','net':'150.10'}
    with pytest.raises(ValueError): await svc.save_rule(db,1,incoming_id,'Tahsilat','Tahsilat','rent')

@pytest.mark.asyncio
async def test_rule_is_direction_and_statement_kind_specific(db):
    from app.services import finance_report as svc
    sid,mid=await upload(db)
    await svc.save_rule(db,1,mid,'Yeni Erdem','Yeni Erdem','supplier')
    _,incoming_id=await upload(db,'Yeni Erdem iade',200)
    incoming=await db.get(BankMovement,incoming_id);incoming.direction='incoming';await db.commit()
    card_sid,_=await upload(db,kind='card')
    bank=await svc.monthly(db,1,'2026-09',sid,'TRY')
    assert next(r for r in bank['rows'] if r['id']==incoming_id)['category']=='unclassified'
    assert (await svc.monthly(db,1,'2026-09',card_sid,'TRY'))['rows'][0]['category']=='unclassified'

@pytest.mark.asyncio
async def test_http_rule_persistence_csv_injection_and_revoked_session(panel):
    from app.db.models import Payment
    client,factory=panel
    async with factory() as session:
        sid,mid=await upload(session,'HYPERLINK evil',100)
        movement=await session.get(BankMovement,mid)
        movement.description='=HYPERLINK evil'
        await session.commit()
    response=await client.post('/panel/api/finans/kurallar',json={'movement_id':mid,'pattern':'HYPERLINK evil','counterparty':'=unsafe','category':'other'})
    assert response.status_code==200
    rule_id=response.json()['id']
    query={'month':'2026-09','statement_id':sid,'currency':'TRY'}
    report=await client.get('/panel/api/finans/rapor',params=query)
    assert report.status_code==200 and report.headers['cache-control']=='no-store'
    assert 'candidates' not in report.json()['rows'][0]
    csv=await client.get('/panel/api/finans/export.csv',params=query)
    assert csv.status_code==200 and csv.content.startswith(b'\xef\xbb\xbf')
    assert chr(39)+'=HYPERLINK evil' in csv.text and chr(39)+'=unsafe' in csv.text
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(ExpenseRecord))==0
        assert await session.scalar(select(func.count()).select_from(Payment))==0
        actor=await session.get(Personnel,1);actor.is_active=False;await session.commit()
    assert (await client.get('/panel/api/finans/rapor',params=query)).status_code==401
    assert (await client.get('/panel/api/finans/export.csv',params=query)).status_code==401
    assert (await client.delete('/panel/api/finans/kurallar/'+rule_id)).status_code==401

@pytest.mark.asyncio
async def test_learned_rules_are_isolated_between_business_databases(db):
    from app.services import finance_report as svc
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
    from app.db.models import Base, BankReportRule
    _,mid=await upload(db)
    await svc.save_rule(db,1,mid,'Yeni Erdem','Yeni Erdem','supplier')
    other=create_async_engine('sqlite+aiosqlite:///:memory:')
    try:
        async with other.begin() as connection: await connection.run_sync(Base.metadata.create_all)
        async with async_sessionmaker(other)() as session:
            assert await session.scalar(select(func.count()).select_from(BankReportRule))==0
    finally: await other.dispose()
