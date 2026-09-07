from io import BytesIO
from datetime import datetime, timezone
from decimal import Decimal
import pytest
import pytest_asyncio
from sqlalchemy import select, func, event
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from openpyxl import Workbook
from fastapi import HTTPException
from app.core.enums import Role, ReceiptStatus, PaymentMethod
from app.db.models import Base, Personnel, Receipt, ExpenseRecord, BankMovement, BankStatement
from app.services import statements as svc


def excel(amount=600, direction='Çıkış'):
    book=Workbook(); sheet=book.active
    sheet.append(svc.HEADERS)
    sheet.append(['2026-09-01','Test market',amount,'TRY',direction,'ABC123'])
    stream=BytesIO(); book.save(stream); return stream.getvalue()


@pytest_asyncio.fixture
async def db(tmp_path,monkeypatch):
    engine=create_async_engine('sqlite+aiosqlite:///:memory:')
    @event.listens_for(engine.sync_engine,'connect')
    def fk(conn,_): conn.execute('PRAGMA foreign_keys=ON')
    async with engine.begin() as conn: await conn.run_sync(Base.metadata.create_all)
    monkeypatch.setattr(svc.settings,'storage_dir',str(tmp_path))
    factory=async_sessionmaker(engine,expire_on_commit=False)
    async with factory() as session:
        session.add_all([Personnel(id=1,name='Owner',telegram_user_id=123,role=Role.admin),Personnel(id=2,name='Staff',telegram_user_id=234,role=Role.staff)])
        await session.flush()
        session.add(Receipt(id=1,uploader_id=1,status=ReceiptStatus.approved))
        await session.flush()
        session.add(ExpenseRecord(receipt_id=1,supplier_name='Test market',grand_total=1000,currency='TRY',payment_method=PaymentMethod.credit,document_date=datetime(2026,9,1,tzinfo=timezone.utc)))
        await session.commit()
        yield session
    await engine.dispose()


@pytest.mark.parametrize('amount',[0,-1,'NaN','Infinity','1.001','1.000','1e3'])
def test_reject_invalid_amount(amount):
    with pytest.raises(ValueError): svc.read_excel(excel(amount))


def test_reject_unknown_direction_and_formula():
    with pytest.raises(ValueError): svc.read_excel(excel(direction='?'))
    with pytest.raises(ValueError): svc.read_excel(excel('=1+2'))


@pytest.mark.asyncio
async def test_import_retry_is_same_statement_and_no_expense(db):
    content=excel()
    a=await svc.import_file(db,1,'card','Business 1234','test.xlsx',content)
    b=await svc.import_file(db,1,'card','Another name','test.xlsx',content)
    assert a==b
    assert await db.scalar(select(func.count()).select_from(BankMovement))==1
    assert await db.scalar(select(func.count()).select_from(ExpenseRecord))==1


@pytest.mark.asyncio
async def test_partial_match_only_links_evidence(db):
    sid=await svc.import_file(db,1,'card','Business','test.xlsx',excel())
    details=await svc.detail(db,1,sid)
    assert details['rows'][0]['candidates'][0]['receipt_id']==1
    mid=details['rows'][0]['id']
    await svc.decide(db,1,mid,'matched',1)
    expense=await db.scalar(select(ExpenseRecord))
    assert expense.grand_total==1000
    assert expense.payment_method==PaymentMethod.credit
    with pytest.raises(HTTPException) as exc: await svc.decide(db,1,mid,'matched',1)
    assert exc.value.status_code==409


@pytest.mark.asyncio
async def test_incoming_cannot_be_expense_match(db):
    sid=await svc.import_file(db,1,'bank','Business','test.xlsx',excel(direction='Giriş'))
    data=await svc.detail(db,1,sid); mid=data['rows'][0]['id']
    assert data['rows'][0]['candidates']==[]
    with pytest.raises(ValueError): await svc.decide(db,1,mid,'matched',1)
    await svc.decide(db,1,mid,'card_payment')
    assert await db.scalar(select(func.count()).select_from(ExpenseRecord))==1


@pytest.mark.asyncio
async def test_total_links_cannot_exceed_invoice(db):
    a=await svc.import_file(db,1,'card','Business','test.xlsx',excel(600))
    b=await svc.import_file(db,1,'bank','Business','test.xlsx',excel(500))
    first=(await svc.detail(db,1,a))['rows'][0]['id']
    second=(await svc.detail(db,1,b))['rows'][0]['id']
    await svc.decide(db,1,first,'matched',1)
    with pytest.raises(ValueError): await svc.decide(db,1,second,'matched',1)


@pytest.mark.asyncio
async def test_service_rechecks_personnel(db):
    with pytest.raises(HTTPException): await svc.import_file(db,2,'card','Business','test.xlsx',excel())
    actor=await db.get(Personnel,1); actor.is_active=False; await db.commit()
    with pytest.raises(HTTPException): await svc.import_file(db,1,'card','Business','test.xlsx',excel())

@pytest.mark.asyncio
async def test_pdf_is_read_page_by_page_and_never_creates_expenses(db):
    from pypdf import PdfWriter
    from app.vision.base import ExtractionResult
    class Provider:
        calls=0
        async def extract(self,**kwargs):
            assert kwargs['profile'].name=='statement'
            self.calls+=1
            return ExtractionResult(data={'complete':True,'rows':[{'date':'2026-09-01','description':'Test market','amount':'600.00','currency':'TRY','direction':'outgoing','reference':None}]},model_used='test')
    writer=PdfWriter(); writer.add_blank_page(width=600,height=800); writer.add_blank_page(width=600,height=800)
    content=BytesIO(); writer.write(content); provider=Provider()
    sid=await svc.import_file(db,1,'card','Business','test.pdf',content.getvalue(),provider)
    assert provider.calls==2
    assert len((await svc.detail(db,1,sid))['rows'])==2
    assert await db.scalar(select(func.count()).select_from(ExpenseRecord))==1


@pytest.mark.asyncio
async def test_incomplete_pdf_is_not_imported(db):
    from pypdf import PdfWriter
    from app.vision.base import ExtractionResult
    class Provider:
        async def extract(self,**kwargs): return ExtractionResult(data={'complete':False,'rows':[]},model_used='test')
    writer=PdfWriter(); writer.add_blank_page(width=600,height=800); buf=BytesIO(); writer.write(buf)
    with pytest.raises(ValueError): await svc.import_file(db,1,'card','Business','test.pdf',buf.getvalue(),Provider())
    assert await db.scalar(select(func.count()).select_from(BankStatement))==0


def test_excel_row_limit_cannot_silently_truncate():
    book=Workbook(); sheet=book.active; sheet.append(svc.HEADERS)
    sheet.append(['2026-09-01','Market',100,'TRY','Çıkış',''])
    sheet.cell(500,1,'2026-09-01')
    content=BytesIO(); book.save(content)
    with pytest.raises(ValueError): svc.read_excel(content.getvalue())


def test_excel_zip_bomb_rejected():
    import zipfile
    content=BytesIO()
    with zipfile.ZipFile(content,'w',zipfile.ZIP_DEFLATED) as z:
        z.writestr('xl/worksheets/sheet1.xml',b'0'*(9*1024*1024))
    with pytest.raises(ValueError): svc.read_excel(content.getvalue())


@pytest.mark.asyncio
async def test_foreign_key_receipt_delete_keeps_statement(db):
    from sqlalchemy import delete
    sid=await svc.import_file(db,1,'card','Business','test.xlsx',excel())
    row=(await svc.detail(db,1,sid))['rows'][0]
    await svc.decide(db,1,row['id'],'matched',1)
    from app.db.models import AuditLog
    await db.execute(delete(AuditLog)); await db.execute(delete(ExpenseRecord)); await db.execute(delete(Receipt)); await db.commit()
    db.expire_all()
    movement=await db.get(BankMovement,row['id'])
    assert movement.receipt_id is None
    assert await db.get(BankStatement,sid)

@pytest.mark.asyncio
async def test_undo_preserves_audit_and_allows_correction(db):
    from app.db.models import AuditLog
    sid=await svc.import_file(db,1,'card','Business','test.xlsx',excel())
    mid=(await svc.detail(db,1,sid))['rows'][0]['id']
    await svc.decide(db,1,mid,'matched',1)
    await svc.undo(db,1,mid)
    assert (await svc.detail(db,1,sid))['rows'][0]['decision']=='pending'
    await svc.decide(db,1,mid,'missing_document')
    assert await db.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action=='statement_undo'))==1
    assert (await db.scalar(select(ExpenseRecord))).grand_total==1000
