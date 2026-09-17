"""Failed uploads can retry without crossing company databases."""
import asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from app.core.enums import ReceiptStatus, Role
from app.db.models import Base, Personnel, Receipt
from app.services import expense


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
                    found = await expense.find_duplicate(sa, "same-file", None, include_failed=True)
                    assert (found is first) == (status in {ReceiptStatus.processing_failed, ReceiptStatus.quality_check_failed})
                    assert await expense.find_duplicate(sb, "same-file", None) is second
        finally:
            await a.dispose()
            await b.dispose()
    asyncio.run(check())
