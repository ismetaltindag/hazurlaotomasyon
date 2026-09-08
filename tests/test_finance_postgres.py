import asyncio
import pytest
from sqlalchemy import select, func
from tests.test_statements_postgres import pg, URL
from tests.test_finance_report import upload
from app.db.models import BankReportRule, ExpenseRecord
from app.services import finance_report as svc

pytestmark=pytest.mark.skipif(not URL,reason='Requires isolated PostgreSQL test database')

@pytest.mark.asyncio
async def test_pg_concurrent_learning_keeps_one_rule_and_no_expense_changes(pg):
    async with pg() as s:
        sid,mid=await upload(s)
    async def learn(category):
        async with pg() as s:
            return await svc.save_rule(s,1,mid,'Yeni Erdem','Yeni Erdem',category)
    first,second=await asyncio.gather(learn('supplier'),learn('rent'))
    assert first['id']==second['id']
    async with pg() as s:
        assert await s.scalar(select(func.count()).select_from(BankReportRule))==1
        await upload(s,'YENİ ERDEM işlem 999',300)
    async with pg() as s:
        report=await svc.monthly(s,1,'2026-09',sid,'TRY')
        assert len(report['rows'])==2
        assert all(r['classification']=='learned' for r in report['rows'])
        assert report['totals']['outgoing']=='900.00'
        assert await s.scalar(select(func.count()).select_from(ExpenseRecord))==1

@pytest.mark.asyncio
async def test_pg_finance_migration_roundtrip_preserves_existing_data(pg):
    import importlib.util
    from pathlib import Path
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import inspect
    path=Path(__file__).resolve().parents[1]/'migrations/versions/20260907_d6529a704e18_finance_rules.py'
    spec=importlib.util.spec_from_file_location('finance_migration',path)
    migration=importlib.util.module_from_spec(spec);spec.loader.exec_module(migration)
    async with pg() as s:
        engine=s.bind
        async with engine.begin() as connection:
            def migrate(sync):
                migration.op=Operations(MigrationContext.configure(sync))
                migration.downgrade()
                assert 'bank_report_rules' not in inspect(sync).get_table_names()
                migration.upgrade()
                assert 'bank_report_rules' in inspect(sync).get_table_names()
            await connection.run_sync(migrate)
        assert await s.scalar(select(func.count()).select_from(ExpenseRecord))==1
        _,mid=await upload(s)
        await svc.save_rule(s,1,mid,'Yeni Erdem','Yeni Erdem','supplier')
