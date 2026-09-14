"""Real panel routes with persisted personnel changes and an unchanged cookie."""
import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker

from app.core.enums import Role
from app.db.models import Base, Personnel, Receipt
from app.db.session import get_session
from app.web import auth, routes


@pytest_asyncio.fixture
async def panel(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'auth.db'}")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    storage = tmp_path / 'storage'
    storage.mkdir()
    document = storage / 'receipt.pdf'
    document.write_bytes(b'private document')
    archive = storage / 'export.zip'
    archive.write_bytes(b'private archive')
    monkeypatch.setattr(routes.settings, 'storage_dir', str(storage))
    monkeypatch.setattr(routes.archive, 'resolve_archive', lambda name: archive)
    async with factory() as session:
        session.add(Personnel(id=1, telegram_user_id=123, name='Owner', role=Role.admin))
        session.add(Personnel(id=2, telegram_user_id=789, name='Uploader', role=Role.staff))
        session.add(Receipt(id=1, uploader_id=2, file_path=str(document), mime_type='application/pdf'))
        await session.commit()
    app = FastAPI()
    app.include_router(routes.router)
    async def db():
        async with factory() as session:
            yield session
    app.dependency_overrides[get_session] = db
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
        client.cookies.set(auth.COOKIE_NAME, auth.sign_session(auth.PanelUser(1, 123, 'Owner', Role.admin)))
        yield client, factory
    await engine.dispose()


async def change(factory, **values):
    async with factory() as session:
        person = await session.get(Personnel, 1)
        for key, value in values.items():
            setattr(person, key, value)
        await session.commit()


@pytest.mark.asyncio
async def test_active_session_access(panel):
    client, _ = panel
    for path in ['/panel', '/panel/api/personel', '/panel/api/kuyruk', '/panel/fis/1/gorsel', '/panel/arsiv/export.zip']:
        assert (await client.get(path)).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize('path', ['/panel/api/kuyruk', '/panel/api/personel', '/panel/fis/1/gorsel', '/panel/arsiv/export.zip'])
@pytest.mark.parametrize('state', ['inactive', 'staff', 'deleted', 'identity_changed'])
async def test_revoked_identity_cannot_read(panel, path, state):
    client, factory = panel
    if state == 'deleted':
        async with factory() as session:
            await session.delete(await session.get(Personnel, 1))
            await session.commit()
    else:
        await change(factory, **{'inactive': {'is_active': False}, 'staff': {'role': Role.staff}, 'identity_changed': {'telegram_user_id': 456}}[state])
    assert (await client.get(path)).status_code in (401, 403)


@pytest.mark.asyncio
async def test_inactive_cannot_write(panel):
    client, factory = panel
    await change(factory, is_active=False)
    response = await client.post('/panel/api/personel', json={'telegram_user_id': 456, 'name': 'Forbidden', 'role': 'manager'})
    assert response.status_code in (401, 403)
    async with factory() as session:
        from sqlalchemy import select, func
        assert await session.scalar(select(func.count()).select_from(Personnel)) == 2


@pytest.mark.asyncio
async def test_current_manager_role_and_promotion(panel):
    client, factory = panel
    await change(factory, role=Role.manager, name='Current name')
    assert (await client.get('/panel/api/kuyruk')).status_code == 200
    page = await client.get('/panel')
    assert 'Current name' in page.text
    for path in ['/panel/api/personel', '/panel/api/temizlik', '/panel/arsiv/export.zip']:
        assert (await client.get(path)).status_code == 403
    # A cookie issued as manager must gain only the permissions now in DB.
    client.cookies.set(auth.COOKIE_NAME, auth.sign_session(auth.PanelUser(1, 123, 'Old', Role.manager)))
    await change(factory, role=Role.admin)
    assert (await client.get('/panel/arsiv/export.zip')).status_code == 200


@pytest.mark.asyncio
async def test_revoked_html_redirects_without_login_loop(panel):
    client, factory = panel
    await change(factory, is_active=False)
    assert (await client.get('/panel')).status_code == 303
    assert (await client.get('/panel/giris')).status_code == 200


@pytest.mark.asyncio
async def test_mismatched_internal_identity(panel):
    client, _ = panel
    client.cookies.set(auth.COOKIE_NAME, auth.sign_session(auth.PanelUser(999, 123, 'Owner', Role.admin)))
    assert (await client.get('/panel/api/kuyruk')).status_code in (401, 403)


@pytest.mark.asyncio
@pytest.mark.parametrize('role', [Role.staff, Role.manager])
async def test_old_admin_cookie_cannot_run_cleanup(panel, role):
    client, factory = panel
    await change(factory, role=role)
    response = await client.post('/panel/api/temizlik', json={})
    assert response.status_code in (401, 403)


@pytest.mark.asyncio
async def test_cookie_role_is_not_permission_source(panel):
    client, _ = panel
    client.cookies.set(auth.COOKIE_NAME, auth.sign_session(auth.PanelUser(1, 123, 'Old', Role.staff)))
    assert (await client.get('/panel/api/personel')).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize('token', [None, 'invalid.signature'])
async def test_missing_or_invalid_cookie(panel, token):
    client, _ = panel
    client.cookies.clear()
    if token:
        client.cookies.set(auth.COOKIE_NAME, token)
    for path in ['/panel/api/kuyruk', '/panel/fis/1/gorsel', '/panel/arsiv/export.zip']:
        assert (await client.get(path)).status_code == 401


@pytest.mark.asyncio
async def test_document_response_cannot_bypass_revocation_via_cache(panel):
    client, factory = panel
    response = await client.get('/panel/fis/1/gorsel')
    assert response.headers['cache-control'] == 'no-store'
    await change(factory, is_active=False)
    assert (await client.get('/panel/fis/1/gorsel')).status_code == 401


@pytest.mark.asyncio
async def test_manual_debt_api_without_opening(panel):
    from app.db.models import Supplier
    client, factory = panel
    async with factory() as session:
        supplier = Supplier(name="Test", normalized_name="test")
        session.add(supplier)
        await session.commit()
        supplier_id = supplier.id
    response = await client.post("/panel/api/cari/borc", json={"supplier_id": supplier_id, "amount": "750", "note": "Elle kayıt"})
    assert response.status_code == 200
    body = response.json()
    assert body["balance"]["opening"]["value"] is None
    assert body["balance"]["balance"]["value"] == 750
    debt_id = body["debts"][0]["id"]
    response = await client.post("/panel/api/cari/odeme", json={"supplier_id": supplier_id, "amount": "250"})
    assert response.status_code == 200
    assert response.json()["balance"]["balance"]["value"] == 500
    response = await client.post(f"/panel/api/cari/borc/{debt_id}/sil")
    assert response.status_code == 200
    assert response.json()["balance"]["balance"]["value"] == -250


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [Role.staff, Role.manager])
async def test_manual_debt_permissions(panel, role):
    client, factory = panel
    await change(factory, role=role)
    response = await client.post("/panel/api/cari/borc", json={"supplier_id": 999, "amount": "100"})
    assert response.status_code in ((401, 403) if role == Role.staff else (400,))
    assert (await client.post("/panel/api/cari/borc/999/sil")).status_code in (401, 403)
