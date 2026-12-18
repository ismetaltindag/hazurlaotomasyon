import io
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, patch
from zipfile import ZipFile

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import AsyncClient, ASGITransport
from PIL import Image
from pypdf import PdfReader
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker

from app.config import settings
from app.core.enums import ReceiptKind, ReceiptStatus, Role, RecipeType
from app.db.models import Base, Personnel, Receipt, DailyIncome, AuditLog, ExpenseRecord, Product, Recipe, RecipeItem
from app.db.session import get_session
from app.services import closing
from app.web import auth, routes
from app.vision.base import ExtractionResult


@pytest_asyncio.fixture
async def env(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, 'storage_dir', str(tmp_path))
    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as s:
        actor = Personnel(telegram_user_id=471, name='Test manager', role=Role.manager, is_active=True)
        s.add(actor); await s.commit()
        app = FastAPI(); app.include_router(routes.router)
        async def override():
            yield s
        app.dependency_overrides[get_session] = override
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://qa') as client:
            yield s, actor, client, tmp_path
    await engine.dispose()


def login(client, actor):
    client.cookies.set(auth.COOKIE_NAME, auth.sign_session(auth.PanelUser(actor.id, actor.telegram_user_id, actor.name, actor.role)))


async def document(env, day=1, status=ReceiptStatus.approved, register='KASA1', z='1', missing=False):
    s, actor, _, root = env
    path = root / f'{day}-{register}-{z}.png'
    if not missing:
        Image.new('RGB', (400, 900), 'white').save(path)
    r = Receipt(uploader_id=actor.id, kind=ReceiptKind.income, status=status, file_path=str(path), mime_type='image/png',
                raw_extraction={'is_z_report': True, 'document_label': 'Z RAPORU'})
    s.add(r); await s.flush()
    record = DailyIncome(receipt_id=r.id, report_date=datetime(2026,9,day,tzinfo=timezone.utc) if day else None,
                         register_id=register, z_number=z, gross_total=Decimal('120'), approved_by_id=actor.id if status==ReceiptStatus.approved else None)
    s.add(record); await s.commit()
    return r, record


@pytest.mark.asyncio
async def test_day_requires_explicit_complete_and_reopens_after_document_change(env):
    s, actor, client, _ = env
    r, record = await document(env)
    view = await closing.month_view(s,'2026-09')
    day = view['days'][0]
    assert day['status']=='review' and day['can_complete']
    await closing.set_day(s,actor,'2026-09-01','ready','',day['fingerprint'])
    assert (await closing.month_view(s,'2026-09'))['days'][0]['status']=='ready'
    await document(env,register='KASA2',z='2')
    assert (await closing.month_view(s,'2026-09'))['days'][0]['status']=='review'
    with pytest.raises(ValueError):
        await closing.set_day(s,actor,'2026-09-01','ready','',day['fingerprint'])
    assert await s.scalar(select(func.count()).select_from(ExpenseRecord))==0


@pytest.mark.asyncio
async def test_missing_closed_duplicate_undated_and_missing_file(env):
    s, actor, client, _ = env
    await document(env)
    await document(env,status=ReceiptStatus.pending_approval)
    await document(env,day=2,missing=True)
    await document(env,day=0)
    view=await closing.month_view(s,'2026-09')
    assert view['days'][0]['documents'][0]['duplicate']
    assert not view['days'][0]['can_complete'] and not view['days'][1]['can_complete']
    assert len(view['undated'])==1 and not view['ready']
    with pytest.raises(ValueError): await closing.set_day(s,actor,'2026-09-01','closed','Tatil')
    with pytest.raises(ValueError): await closing.set_day(s,actor,'2026-09-03','closed','')
    await closing.set_day(s,actor,'2026-09-03','closed','Haftalık tatil')
    assert (await closing.month_view(s,'2026-09'))['days'][2]['status']=='closed'
    await closing.set_day(s,actor,'2026-09-03','reopen','')
    assert (await closing.month_view(s,'2026-09'))['days'][2]['status']=='missing'
    login(client, actor)
    duplicate_id = view['days'][0]['documents'][1]['id']
    response = await client.post(f'/panel/api/gunsonu/{duplicate_id}/iptal', json={'reason': 'Aynı Z raporunun ikinci fotoğrafı'})
    assert response.status_code == 200
    assert (await closing.month_view(s,'2026-09'))['days'][0]['can_complete']
    assert closing.document_path(await s.get(Receipt,duplicate_id)).is_file()


@pytest.mark.asyncio
async def test_package_originals_scope_staleness_and_no_accounting_mutation(env):
    s, actor, client, _ = env
    r,_=await document(env)
    pending,_=await document(env,day=2,status=ReceiptStatus.pending_approval,z='2')
    login(client,actor)
    view=await closing.month_view(s,'2026-09')
    with pytest.raises(ValueError): await closing.make_package(s,actor,'2026-09',view['snapshot'],False,'zip')
    data,name=await closing.make_package(s,actor,'2026-09',view['snapshot'],True,'zip')
    assert 'eksik' in name
    with ZipFile(io.BytesIO(data)) as z:
        assert f'orijinaller/2026-09-01_Z_{r.id}.png' in z.namelist()
        assert not any(f'_Z_{pending.id}.' in n for n in z.namelist())
        assert len(PdfReader(io.BytesIO(z.read('Z-raporlari.pdf'))).pages)>=2
        assert 'PAKET DIŞI' in z.read('kontrol-listesi.txt').decode()
    view=await closing.month_view(s,'2026-09')
    assert view['package_current'] and not view['sent']
    response=await client.post('/panel/api/gunsonu/gonderildi',json={'month':'2026-09','package_id':view['package']['id'],'recipient':'Muhasebe ofisi'})
    assert response.status_code==200
    await document(env,day=3,z='3')
    assert not (await closing.month_view(s,'2026-09'))['package_current']
    response=await client.post('/panel/api/gunsonu/gonderildi',json={'month':'2026-09','package_id':view['package']['id'],'recipient':'Muhasebe ofisi'})
    assert response.status_code==409
    assert r.status==ReceiptStatus.approved and pending.status==ReceiptStatus.pending_approval


@pytest.mark.asyncio
async def test_upload_auth_validation_success_duplicate_and_failure(env):
    s, actor, client, _ = env
    assert (await client.get('/panel/api/gunsonu/ay?month=2026-09')).status_code==401
    login(client,actor)
    assert (await client.get('/panel/api/gunsonu/ay?month=invalid')).status_code==422
    assert (await client.post('/panel/api/gunsonu/yukle',files={'dosya':('a.png',b'bad','image/png')})).status_code==422
    image=io.BytesIO();Image.new('RGB',(400,900),'white').save(image,'PNG')
    result=ExtractionResult(data={'is_z_report':True,'document_label':'Z RAPORU','report_date':'2026-09-04','register_id':'1','z_number':'4','gross_total_raw':'120,00'},model_used='test',confidence={'report_date':1,'gross_total':1})
    provider=AsyncMock();provider.extract.return_value=result
    with patch.object(routes,'_vision_provider',return_value=provider):
        response=await client.post('/panel/api/gunsonu/yukle',files={'dosya':('a.png',image.getvalue(),'image/png')})
        assert response.status_code==200,response.text
        rid=response.json()['receipt_id']
        assert (await s.get(Receipt,rid)).kind==ReceiptKind.income
        response=await client.post('/panel/api/gunsonu/yukle',files={'dosya':('a.png',image.getvalue(),'image/png')})
        assert response.json()['duplicate'] and response.json()['receipt_id']==rid
        assert provider.extract.await_count==1
    assert await s.scalar(select(func.count()).select_from(ExpenseRecord))==0
    actor.role=Role.staff;await s.commit()
    assert (await client.get('/panel/api/gunsonu/ay?month=2026-09')).status_code in (401,403)


@pytest.mark.asyncio
async def test_recipe_fix_stale_conflict_unit_guard_and_recalculation(env):
    s,actor,client,_=env;login(client,actor)
    p=Product(name='TAHİN',normalized_name='tahin',base_unit='kg')
    rec=Recipe(name='Humus',normalized_name='humus',recipe_type=RecipeType.dish,portions=1)
    s.add_all([p,rec]);await s.flush()
    item=RecipeItem(recipe_id=rec.id,raw_name='Tahin',quantity=Decimal('.1'),unit='kg',line_no=1)
    s.add(item);await s.commit()
    response=await client.get('/panel/api/receteler/calisma?period=this_month')
    assert response.status_code==200,response.text
    line=response.json()['gaps'][0]['lines'][0]
    body={'product_id':p.id,'quantity':'0.1','unit':'lt','previous_product_id':None,'previous_quantity':line['raw_quantity'],'previous_unit':'kg','reason':'Doğru malzeme'}
    assert (await client.post(f'/panel/api/receteler/malzeme/{item.id}',json=body)).status_code==422
    body['unit']='kg'
    assert (await client.post(f'/panel/api/receteler/malzeme/{item.id}',json=body)).status_code==200
    assert (await client.post(f'/panel/api/receteler/malzeme/{item.id}',json=body)).status_code==409
    response=await client.get('/panel/api/receteler/calisma?period=this_month')
    assert response.json()['gaps'][0]['can_price']
    response=await client.post(f'/panel/api/urun/{p.id}/elle-fiyat',json={'price':'356.25','unit':'kg','vat_included':False,'vat_percent':'1','note':'Fatura test'})
    assert response.status_code==200,response.text
    response=await client.get('/panel/api/receteler/calisma?period=this_month')
    assert response.json()['incomplete']==0 and not response.json()['gaps']
    assert response.json()['items'][0]['per_portion_excl']['value']==35.63


@pytest.mark.asyncio
async def test_failed_reader_preserves_photo_and_cannot_complete(env):
    s,actor,client,root=env;login(client,actor)
    image=io.BytesIO();Image.new('RGB',(400,900),'white').save(image,'PNG')
    provider=AsyncMock();provider.extract.side_effect=RuntimeError('test provider offline')
    with patch.object(routes,'_vision_provider',return_value=provider):
        response=await client.post('/panel/api/gunsonu/yukle',files={'dosya':('a.png',image.getvalue(),'image/png')})
    assert response.status_code==202,response.text
    receipt=await s.get(Receipt,response.json()['receipt_id'])
    assert receipt.status==ReceiptStatus.processing_failed
    assert closing.document_path(receipt).is_file()
    assert len((await closing.month_view(s,'2026-09'))['undated'])==1
    assert await s.scalar(select(func.count()).select_from(ExpenseRecord))==0
    provider.extract.side_effect=None
    provider.extract.return_value=ExtractionResult(data={'is_z_report':True,'report_date':'2026-09-04',
        'register_id':'1','z_number':'4','gross_total_raw':'120,00'},model_used='test',
        confidence={'report_date':1,'gross_total':1})
    with patch.object(routes,'_vision_provider',return_value=provider):
        response=await client.post(f'/panel/api/gunsonu/{receipt.id}/yeniden-oku')
    assert response.status_code==200,response.text
    assert await s.scalar(select(func.count()).select_from(Receipt))==1
    assert await s.scalar(select(func.count()).select_from(DailyIncome))==1
    assert (await client.post(f'/panel/api/gunsonu/{receipt.id}/yeniden-oku')).status_code==409


@pytest.mark.asyncio
async def test_local_date_and_changed_source_invalidate_check(env):
    s,actor,_,_=env
    receipt,record=await document(env)
    record.report_date=datetime(2026,8,31,22,tzinfo=timezone.utc);await s.commit()
    view=await closing.month_view(s,'2026-09')
    assert view['days'][0]['documents'][0]['id']==receipt.id
    await closing.set_day(s,actor,'2026-09-01','ready','',view['days'][0]['fingerprint'])
    assert (await closing.month_view(s,'2026-09'))['days'][0]['status']=='ready'
    Image.new('RGB',(600,900),'white').save(closing.document_path(receipt))
    assert (await closing.month_view(s,'2026-09'))['days'][0]['status']=='review'


@pytest.mark.asyncio
async def test_z_download_requires_login_and_returns_original_attachment(env):
    s,actor,client,_=env
    receipt,_=await document(env)
    url=f'/panel/api/gunsonu/{receipt.id}/indir'
    assert (await client.get(url)).status_code==401
    login(client,actor)
    response=await client.get(url)
    assert response.status_code==200
    assert response.content==closing.document_path(receipt).read_bytes()
    assert response.headers['content-disposition']==f'attachment; filename="Z-raporu-2026-09-01-{receipt.id}.png"'
    assert response.headers['cache-control']=='no-store'
    receipt.kind=ReceiptKind.expense;await s.commit()
    assert (await client.get(url)).status_code==404
    receipt.kind=ReceiptKind.income;receipt.file_path='/outside/storage/private.png';await s.commit()
    assert (await client.get(url)).status_code==404


async def pending_z(env, day, **kwargs):
    receipt, record = await document(env, day=day, z=str(day), status=ReceiptStatus.pending_approval, **kwargs)
    record.cash_total = record.gross_total
    await env[0].commit()
    return receipt, record


@pytest.mark.asyncio
async def test_z_bulk_approval_auth_success_repeat_and_expense_isolation(env):
    from app.services import z_review
    s, actor, client, _ = env
    assert (await client.get('/panel/api/gunsonu/kontrol')).status_code == 401
    assert (await client.post('/panel/api/gunsonu/toplu-onay', json={'items':[]})).status_code in (401,422)
    first, _ = await pending_z(env, 5)
    second, _ = await pending_z(env, 6)
    expense = Receipt(uploader_id=actor.id, kind=ReceiptKind.expense, status=ReceiptStatus.pending_approval)
    s.add(expense); await s.commit()
    first_id, second_id, expense_id = first.id, second.id, expense.id
    login(client, actor)
    view = (await client.get('/panel/api/gunsonu/kontrol')).json()
    assert view['eligible_count'] == 2, view
    body={'items':[{'id':row['id'],'fingerprint':row['fingerprint']} for row in view['items']]}
    with patch.object(routes, '_sync_sheets', new=AsyncMock(return_value=None)):
        result = await client.post('/panel/api/gunsonu/toplu-onay',json=body)
    assert result.status_code == 200, result.text
    assert result.json()['count'] == 2
    assert Decimal(result.json()['gross_total']) == 240
    assert (await s.get(Receipt,first_id)).status == ReceiptStatus.approved
    assert (await s.get(Receipt,second_id)).status == ReceiptStatus.approved
    assert (await s.get(Receipt,expense_id)).status == ReceiptStatus.pending_approval
    assert await s.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action=='bulk_approve_income')) == 1
    assert (await client.post('/panel/api/gunsonu/toplu-onay',json=body)).status_code == 409
    assert await s.scalar(select(func.count()).select_from(ExpenseRecord)) == 0


@pytest.mark.asyncio
async def test_z_bulk_approval_stale_preview_and_atomic_rollback(env, monkeypatch):
    from app.services import z_review, income
    s, actor, client, _ = env
    first, first_record = await pending_z(env, 5)
    second, second_record = await pending_z(env, 6)
    actor_id, ids = actor.id, [first.id, second.id]
    view = await z_review.preview(s)
    selected=[{'id':row['id'],'fingerprint':row['fingerprint']} for row in view['items']]
    second_record.cash_total = second_record.gross_total = Decimal('130'); await s.commit()
    with pytest.raises(ValueError): await z_review.approve_batch(s, actor, selected)
    assert list(await s.scalars(select(Receipt.status).where(Receipt.id.in_(ids)))) == [ReceiptStatus.pending_approval]*2
    actor = await s.get(Personnel, actor_id)
    view = await z_review.preview(s)
    selected=[{'id':row['id'],'fingerprint':row['fingerprint']} for row in view['items']]
    original = income.approve
    calls = 0
    async def fail_second(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2: raise RuntimeError('injected failure')
        return await original(*args, **kwargs)
    monkeypatch.setattr(income,'approve',fail_second)
    with pytest.raises(RuntimeError): await z_review.approve_batch(s, actor, selected)
    assert list(await s.scalars(select(Receipt.status).where(Receipt.id.in_(ids)))) == [ReceiptStatus.pending_approval]*2
    assert await s.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action=='approve_income')) == 0


@pytest.mark.asyncio
async def test_z_bulk_approval_excludes_missing_duplicates_low_confidence_and_x_report(env):
    from app.services import z_review
    s, actor, client, _ = env
    good, _ = await pending_z(env, 5)
    missing, _ = await pending_z(env, 6, missing=True)
    low, _ = await pending_z(env, 7)
    low.field_confidence = {'gross_total':.3}
    x, _ = await pending_z(env, 8)
    x.raw_extraction = {'is_z_report':False,'document_label':'X RAPORU'}
    duplicate, _ = await pending_z(env, 9)
    await document(env, day=9, z='9')
    no_pay, record = await pending_z(env, 10)
    record.cash_total = None
    await s.commit()
    view = await z_review.preview(s)
    assert [row['id'] for row in view['items'] if row['eligible']] == [good.id], view
    good_id, blocked_id, actor_id = good.id, missing.id, actor.id
    selected=[{'id':row['id'],'fingerprint':row['fingerprint']} for row in view['items'] if row['id'] in (good_id,blocked_id)]
    with pytest.raises(ValueError): await z_review.approve_batch(s, actor, selected)
    assert (await s.get(Receipt, good_id)).status == ReceiptStatus.pending_approval
    actor=await s.get(Personnel,actor_id); actor.role=Role.staff;await s.commit()
    with pytest.raises(PermissionError): await z_review.approve_batch(s, actor, selected[:1])


@pytest.mark.asyncio
async def test_z_bulk_approval_rejects_repeated_ids_and_changed_source(env):
    from app.services import z_review
    s,actor,client,_=env
    receipt,_=await pending_z(env,5)
    view=await z_review.preview(s)
    selected=[{'id':row['id'],'fingerprint':row['fingerprint']} for row in view['items']]
    with pytest.raises(ValueError):await z_review.approve_batch(s,actor,selected*2)
    Image.new('RGB',(500,1000),'black').save(closing.document_path(receipt))
    with pytest.raises(ValueError):await z_review.approve_batch(s,actor,selected)
