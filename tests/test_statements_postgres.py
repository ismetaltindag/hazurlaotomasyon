"""Opt-in PostgreSQL locks against a disposable test database, never production."""
import asyncio
import os
from uuid import uuid4
from datetime import datetime, timezone
import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import text, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from app.core.enums import Role, ReceiptStatus
from app.db.models import Base, Personnel, Receipt, ExpenseRecord, BankMovement
from app.services import statements as svc
from tests.test_statements import excel

URL=os.getenv('STATEMENT_TEST_DATABASE_URL')
pytestmark=pytest.mark.skipif(not URL,reason='Set STATEMENT_TEST_DATABASE_URL to a disposable PostgreSQL database')


@pytest_asyncio.fixture
async def pg(tmp_path,monkeypatch):
    url=make_url(URL)
    assert url.database=='haz_statement_test' and url.host in {'127.0.0.1','localhost'}
    schema='statement_'+uuid4().hex
    owner=create_async_engine(URL)
    async with owner.begin() as connection: await connection.execute(text('CREATE SCHEMA '+schema))
    engine=create_async_engine(URL,connect_args={'server_settings':{'search_path':schema}})
    try:
        async with engine.begin() as connection: await connection.run_sync(Base.metadata.create_all)
        factory=async_sessionmaker(engine,expire_on_commit=False)
        monkeypatch.setattr(svc.settings,'storage_dir',str(tmp_path))
        async with factory() as session:
            session.add(Personnel(id=1,name='Owner',telegram_user_id=1,role=Role.admin));await session.flush()
            session.add(Receipt(id=1,uploader_id=1,status=ReceiptStatus.approved));await session.flush()
            session.add(ExpenseRecord(receipt_id=1,supplier_name='Test market',grand_total=1000,currency='TRY',document_date=datetime(2026,9,1,tzinfo=timezone.utc)));await session.commit()
        yield factory
    finally:
        await engine.dispose()
        async with owner.begin() as connection: await connection.execute(text('DROP SCHEMA '+schema+' CASCADE'))
        await owner.dispose()


@pytest.mark.asyncio
async def test_pg_same_movement_only_one_decision(pg):
    async with pg() as session:
        sid=await svc.import_file(session,1,'card','Business','test.xlsx',excel())
        mid=(await svc.detail(session,1,sid))['rows'][0]['id']
    async def attempt(choice):
        async with pg() as session:
            try:
                await svc.decide(session,1,mid,choice,1 if choice=='matched' else None)
                return 'ok'
            except HTTPException as error:
                await session.rollback();return error.status_code
    outcomes=await asyncio.gather(attempt('matched'),attempt('other'))
    assert outcomes.count('ok')==1 and outcomes.count(409)==1


@pytest.mark.asyncio
async def test_pg_different_movements_cannot_overallocate_invoice(pg):
    ids=[]
    async with pg() as session:
        for amount in (600,500):
            sid=await svc.import_file(session,1,'card','Business','test.xlsx',excel(amount))
            ids.append((await svc.detail(session,1,sid))['rows'][0]['id'])
    async def attempt(mid):
        async with pg() as session:
            try: await svc.decide(session,1,mid,'matched',1);return 'ok'
            except ValueError: await session.rollback();return 'blocked'
    outcomes=await asyncio.gather(*(attempt(mid) for mid in ids))
    assert outcomes.count('ok')==1 and outcomes.count('blocked')==1


@pytest.mark.asyncio
async def test_pg_concurrent_identical_import(pg):
    content=excel()
    async def upload():
        async with pg() as session: return await svc.import_file(session,1,'card','Business','test.xlsx',content)
    first,second=await asyncio.gather(upload(),upload())
    assert first==second
    async with pg() as session:
        rows=(await session.scalars(select(BankMovement))).all()
        assert len(rows)==1
