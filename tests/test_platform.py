"""Real HTTP/DB checks for the independent control plane and tenant boundaries."""
from __future__ import annotations

import hashlib
import hmac
import time
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.platform.app import COOKIE, create_app, now
from app.platform.config import PlatformSettings
from app.platform.database import initialize
from app.platform.models import Audit, Business, Invitation, Operator, OperatorSession
from app.platform.security import digest, hash_password
from app.platform.tenant import TenantControl, TenantGate, onboarding_router

PASSWORD = "example-password-for-tests-123"
HEADERS = {"X-Isletiyo-Request": "1", "Origin": "http://testserver"}


@pytest.fixture
def platform(tmp_path):
    cfg = PlatformSettings(_env_file=None, database_url="sqlite+aiosqlite:///" + str(tmp_path / "platform.db"),
                           base_url="http://localhost:8010")
    application = create_app(cfg)
    with TestClient(application, base_url="http://localhost:8010") as client:
        async def seed():
            async with application.state.sessions() as session:
                session.add(Operator(email="owner@example.com", name="Platform sahibi", password_hash=hash_password(PASSWORD)))
                await session.commit()
        client.portal.call(seed)
        yield client


def login(client):
    response = client.post("/platform/api/login", headers={"X-Isletiyo-Request":"1"},
                           json={"email":"owner@example.com", "password":PASSWORD})
    assert response.status_code == 200, response.text
    client.headers.update({"X-Isletiyo-Request":"1", "X-CSRF-Token":response.json()["csrf"]})


def create_business(client, slug="test-haz", **extra):
    payload = {"slug":slug,"name":slug,"owner_name":"İşletme Sahibi","owner_email":slug+"@example.com",
               "plan_code":"starter","status":"trial","subscription_end":"2099-12-31",
               "panel_url":"https://"+slug+".example.com",**extra}
    result = client.post("/platform/api/businesses", json=payload)
    assert result.status_code == 201, result.text
    return result.json()


def edit(client, business, **changes):
    payload={key:business[key] for key in ("name","owner_name","owner_email","plan_code","status","subscription_end","panel_url","version")}
    return client.put(f'/platform/api/businesses/{business["id"]}',json=payload|changes)


def connect_business(client, business, identity="a"*64):
    result=client.post(f'/platform/api/businesses/{business["id"]}/connection')
    assert result.status_code == 200
    key=result.json()["key"]
    headers={"Authorization":"Bearer "+key}
    result=client.post("/internal/heartbeat",headers=headers,json={"slug":business["slug"],"panel_url":business["panel_url"],"database_identity":identity})
    assert result.status_code == 200, result.text
    return key


def test_platform_separate_auth_csrf_and_logout(platform):
    platform.cookies.set("haz_panel","pretend-admin-cookie")
    assert platform.get("/platform/api/businesses").status_code==401
    assert platform.post("/platform/api/login",json={"email":"owner@example.com","password":PASSWORD}).status_code==403
    login(platform)
    assert platform.get("/platform/api/me").json()["name"]=="Platform sahibi"
    token=platform.cookies.get(COOKIE)
    assert platform.post("/platform/api/logout",headers={"X-CSRF-Token":"bad"}).status_code==403
    assert platform.post("/platform/api/logout",headers={"Origin":"https://other.example.com"}).status_code==403
    assert platform.post("/platform/api/logout").status_code==200
    platform.cookies.set(COOKIE,token)
    assert platform.get("/platform/api/me").status_code==401


def test_login_lockout_is_persistent(platform):
    for _ in range(5):
        response=platform.post("/platform/api/login",headers={"X-Isletiyo-Request":"1"},json={"email":"owner@example.com","password":"wrong"})
        assert response.status_code==401
    assert platform.post("/platform/api/login",headers={"X-Isletiyo-Request":"1"},json={"email":"owner@example.com","password":PASSWORD}).status_code==401


def test_expired_and_disabled_operator_sessions(platform):
    login(platform)
    async def expire():
        async with platform.app.state.sessions() as session:
            await session.execute(update(OperatorSession).values(expires_at=now()-1))
            await session.commit()
    platform.portal.call(expire)
    assert platform.get("/platform/api/me").status_code==401
    login(platform)
    async def disable():
        async with platform.app.state.sessions() as session:
            await session.execute(update(Operator).values(active=False))
            await session.commit()
    platform.portal.call(disable)
    assert platform.get("/platform/api/businesses").status_code==401


def test_business_lifecycle_and_optimistic_edit(platform):
    login(platform)
    business=create_business(platform)
    assert not business["connected"] and not business["online"]
    updated=edit(platform,business,status="suspended")
    assert updated.status_code==200 and updated.json()["access_allowed"] is False
    assert edit(platform,business,name="Stale write").status_code==409
    assert edit(platform,updated.json(),status="active",subscription_end="2000-01-01").json()["access_allowed"] is False
    actions=[e["action"] for e in platform.get("/platform/api/audit").json()["events"]]
    assert "business_created" in actions and "business_updated" in actions


def test_no_duplicate_business_or_cross_business_database(platform):
    login(platform)
    a=create_business(platform)
    b=create_business(platform,"test-pietra")
    key=connect_business(platform,a)
    wrong=platform.post("/internal/heartbeat",headers={"Authorization":"Bearer "+key},json={"slug":b["slug"],"panel_url":b["panel_url"],"database_identity":"b"*64})
    assert wrong.status_code==403
    key_b=platform.post(f'/platform/api/businesses/{b["id"]}/connection').json()["key"]
    duplicate=platform.post("/internal/heartbeat",headers={"Authorization":"Bearer "+key_b},json={"slug":b["slug"],"panel_url":b["panel_url"],"database_identity":"a"*64})
    assert duplicate.status_code==409
    listed=platform.get("/platform/api/businesses").json()["businesses"]
    assert not next(row for row in listed if row["id"]==b["id"])["connected"]
    assert "integration_hash" not in str(listed)


def test_invite_bound_to_tenant_one_time_and_rotated(platform):
    login(platform)
    a=create_business(platform)
    assert platform.post(f'/platform/api/businesses/{a["id"]}/invitation').status_code==409
    key_a=connect_business(platform,a)
    b=create_business(platform,"test-pietra")
    key_b=connect_business(platform,b,"b"*64)
    invite=platform.post(f'/platform/api/businesses/{a["id"]}/invitation').json()
    token=invite["url"].split("#token=")[1]
    payload={"token":token,"telegram_user_id":12345}
    assert platform.post("/internal/invitations/redeem",headers={"Authorization":"Bearer "+key_b},json=payload).status_code==410
    result=platform.post("/internal/invitations/redeem",headers={"Authorization":"Bearer "+key_a},json=payload)
    assert result.status_code==200
    assert platform.post("/internal/invitations/redeem",headers={"Authorization":"Bearer "+key_a},json=payload).status_code==410
    next_token=platform.post(f'/platform/api/businesses/{a["id"]}/invitation').json()["url"].split("#token=")[1]
    platform.post(f'/platform/api/businesses/{a["id"]}/invitation')
    assert platform.post("/internal/invitations/redeem",headers={"Authorization":"Bearer "+key_a},json={"token":next_token,"telegram_user_id":12345}).status_code==410
    assert token not in platform.get("/platform/api/audit").text


def test_expired_invitation_and_suspended_business(platform):
    login(platform)
    a=create_business(platform)
    key=connect_business(platform,a)
    invite=platform.post(f'/platform/api/businesses/{a["id"]}/invitation').json()["url"].split("#token=")[1]
    async def expire():
        async with platform.app.state.sessions() as session:
            await session.execute(update(Invitation).values(expires_at=now()-1))
            await session.commit()
    platform.portal.call(expire)
    assert platform.post("/internal/invitations/redeem",headers={"Authorization":"Bearer "+key},json={"token":invite,"telegram_user_id":1}).status_code==410
    a=platform.get("/platform/api/businesses").json()["businesses"][0]
    edit(platform,a,status="suspended")
    result=platform.post("/internal/heartbeat",headers={"Authorization":"Bearer "+key},json={"slug":a["slug"],"panel_url":a["panel_url"],"database_identity":"a"*64})
    assert result.json()["allowed"] is False
    assert platform.post("/internal/invitations/redeem",headers={"Authorization":"Bearer "+key},json={"token":invite,"telegram_user_id":1}).status_code==403


def test_connection_rotation_revokes_old_key(platform):
    login(platform)
    a=create_business(platform)
    key=connect_business(platform,a)
    platform.post(f'/platform/api/businesses/{a["id"]}/connection')
    result=platform.post("/internal/heartbeat",headers={"Authorization":"Bearer "+key},json={"slug":a["slug"],"panel_url":a["panel_url"],"database_identity":"a"*64})
    assert result.status_code==401


def test_plans_persist_and_no_customer_financial_tables(platform):
    login(platform)
    result=platform.put("/platform/api/plans/starter",json={"name":"Başlangıç","description":"Yeni açıklama","monthly_price":99000})
    assert result.status_code==200
    assert next(p for p in platform.get("/platform/api/plans").json()["plans"] if p["code"]=="starter")["monthly_price"]==99000
    async def tables():
        async with platform.app.state.sessions() as session:
            return (await session.execute(text("SELECT name FROM sqlite_master WHERE type='table'"))).scalars().all()
    assert all(t.startswith("platform_") for t in platform.portal.call(tables))


@pytest.mark.asyncio
async def test_refuses_customer_database(tmp_path):
    engine=create_async_engine("sqlite+aiosqlite:///"+str(tmp_path/"customer.db"))
    try:
        async with engine.begin() as conn:
            await conn.execute(text("CREATE TABLE personnel (id INTEGER PRIMARY KEY)"))
            await conn.execute(text("INSERT INTO personnel (id) VALUES (1)"))
        with pytest.raises(RuntimeError,match="own database"):
            await initialize(engine,async_sessionmaker(engine))
        async with engine.connect() as conn:
            assert (await conn.execute(text("SELECT count(*) FROM personnel"))).scalar()==1
            assert (await conn.execute(text("SELECT count(*) FROM sqlite_master WHERE name LIKE 'platform_%'"))).scalar()==0
    finally:
        await engine.dispose()


def tenant_settings(**changes):
    return SimpleNamespace(platform_control_url="https://platform.example.com",platform_tenant_slug="test-haz",
        platform_tenant_key="s"*40,panel_base_url="https://test-haz.example.com",
        expected_database_name="haz",database_url="postgresql+asyncpg://user:password@db/haz",**changes)


def test_incomplete_tenant_settings_fail_closed():
    cfg=tenant_settings();cfg.platform_tenant_key=""
    with pytest.raises(RuntimeError):TenantControl(cfg)
    cfg=tenant_settings();cfg.expected_database_name="pietra"
    with pytest.raises(RuntimeError):TenantControl(cfg)


@pytest.mark.asyncio
async def test_tenant_cache_expiry_failure_and_reenable(monkeypatch):
    cfg=tenant_settings();control=TenantControl(cfg);calls=[]
    async def ok(path,payload):calls.append(payload);return {"allowed":True}
    monkeypatch.setattr(control,"call",ok)
    await control.check();await control.check()
    assert len(calls)==1 and "password" not in str(calls)
    control.checked=0
    async def unavailable(*args):raise HTTPException(503,"Unavailable")
    monkeypatch.setattr(control,"call",unavailable)
    with pytest.raises(HTTPException) as exc:await control.check()
    assert exc.value.status_code==503 and control.result is None
    async def suspended(*args):return {"allowed":False}
    monkeypatch.setattr(control,"call",suspended)
    with pytest.raises(HTTPException) as exc:await control.check()
    assert exc.value.status_code==403
    control.checked=0;monkeypatch.setattr(control,"call",ok);await control.check()


def test_tenant_gate_covers_downloads_and_apis(monkeypatch):
    control=TenantControl(tenant_settings())
    async def denied():raise HTTPException(403,"Askıda")
    monkeypatch.setattr(control,"check",denied)
    app=FastAPI();app.add_middleware(TenantGate,control=control)
    @app.get("/{path:path}")
    async def endpoint(path):return {"ok":True}
    with TestClient(app) as client:
        for path in ("/panel","/panel/api/gosterge","/panel/fis/1/gorsel","/panel/rapor/excel"):
            assert client.get(path).status_code==403
        assert client.get("/health").status_code==200
        assert client.get("/panel/static/panel.css").status_code==200


@pytest.mark.asyncio
async def test_suspended_telegram_update_stops_before_handlers(monkeypatch):
    from telegram.ext import ApplicationHandlerStop
    control=TenantControl(tenant_settings())
    async def denied():raise HTTPException(403,"Askıda")
    monkeypatch.setattr(control,"check",denied)
    with pytest.raises(ApplicationHandlerStop):await control.guard_update(None,None)


def test_invitation_onboarding_creates_only_local_owner(tmp_path, monkeypatch):
    from app.config import settings
    from app.core.enums import Role
    from app.db.models import Base, Personnel
    from app.db.session import get_session
    from app.web import auth
    monkeypatch.setattr(settings,"panel_base_url","http://testserver")
    monkeypatch.setattr(settings,"telegram_bot_username","test_bot")
    monkeypatch.setattr(settings,"telegram_bot_token","123:test-token")
    monkeypatch.setattr(settings,"business_name","Test İşletme")
    control=TenantControl(tenant_settings())
    calls=[]
    async def redeem(path,payload):calls.append(payload);return {"name":"Yeni Sahip"}
    monkeypatch.setattr(control,"call",redeem)
    app=FastAPI();app.include_router(onboarding_router(control))
    engine=create_async_engine("sqlite+aiosqlite:///"+str(tmp_path/"tenant.db"))
    factory=async_sessionmaker(engine,expire_on_commit=False)
    async def db():
        async with factory() as session:yield session
    app.dependency_overrides[get_session]=db
    with TestClient(app) as client:
        async def setup():
            async with engine.begin() as connection:await connection.run_sync(Base.metadata.create_all)
        client.portal.call(setup)
        assert client.get("/panel/onboarding").status_code==200
        assert client.post("/panel/onboarding/prepare",json={"token":"a"*40}).status_code==403
        response=client.post("/panel/onboarding/prepare",headers=HEADERS,json={"token":"a"*40})
        assert response.status_code==200,response.text
        assert client.get("/panel/onboarding/telegram",params={"id":"123"}).status_code==401
        payload={"id":"12345","auth_date":str(int(time.time())),"first_name":"Test"}
        check="\n".join(f"{k}={payload[k]}" for k in sorted(payload))
        payload["hash"]=hmac.new(hashlib.sha256(settings.telegram_bot_token.encode()).digest(),check.encode(),hashlib.sha256).hexdigest()
        response=client.get("/panel/onboarding/telegram",params=payload,follow_redirects=False)
        assert response.status_code==303,response.text
        assert auth.read_session(client.cookies.get(auth.COOKIE_NAME)).telegram_user_id==12345
        async def owner():
            async with factory() as session:
                people=(await session.scalars(select(Personnel))).all()
                return [(p.telegram_user_id,p.role,p.name) for p in people]
        assert client.portal.call(owner)==[(12345,Role.admin,"Yeni Sahip")]
        client.post("/panel/onboarding/prepare",headers=HEADERS,json={"token":"b"*40})
        assert client.get("/panel/onboarding/telegram",params=payload).status_code==409
        assert len(calls)==1  # no second redemption or silent owner replacement
        client.portal.call(engine.dispose)


@pytest.mark.asyncio
async def test_standalone_installation_does_not_contact_platform(monkeypatch):
    cfg=tenant_settings()
    cfg.platform_control_url=cfg.platform_tenant_slug=cfg.platform_tenant_key=""
    cfg.expected_database_name=""
    control=TenantControl(cfg)
    async def forbidden(*args):raise AssertionError("Standalone installation contacted platform")
    monkeypatch.setattr(control,"call",forbidden)
    await control.check()
    assert not control.enabled


def test_bundle_uses_distinct_database_credentials_and_preserves_existing(platform, tmp_path, monkeypatch):
    from app.platform import cli
    login(platform)
    a=create_business(platform)
    b=create_business(platform,"test-pietra")
    monkeypatch.setattr(cli,"PlatformSettings",lambda:platform.app.state.config)
    outputs=[]
    for business in (a,b):
        target=tmp_path/business["slug"]
        args=SimpleNamespace(command="tenant-bundle",slug=business["slug"],output=str(target),port=8020+business["id"])
        platform.portal.call(cli.run,args)
        original=(target/".env").read_text(encoding="utf-8")
        outputs.append(original)
        assert f'isletiyo_{business["slug"].replace("-","_")}' in original
        assert 'BOOTSTRAP_ADMIN_IDS=""' in original
        with pytest.raises(ValueError,match="zaten var"):
            platform.portal.call(cli.run,args)
        assert (target/".env").read_text(encoding="utf-8")==original
    def value(body,key):return next(line for line in body.splitlines() if line.startswith(key+"="))
    for key in ("POSTGRES_PASSWORD","DATABASE_URL","PANEL_SESSION_SECRET","PLATFORM_TENANT_KEY"):
        assert value(outputs[0],key)!=value(outputs[1],key)


def test_password_reset_invalidates_existing_session(platform, monkeypatch):
    from app.platform import cli
    login(platform)
    monkeypatch.setattr(cli,"PlatformSettings",lambda:platform.app.state.config)
    monkeypatch.setattr(cli.getpass,"getpass",lambda *args:"changed-password-12345")
    platform.portal.call(cli.run,SimpleNamespace(command="reset-password",email="owner@example.com"))
    assert platform.get("/platform/api/me").status_code==401


@pytest.mark.parametrize("field,value",[("panel_url","javascript:alert(1)"),("panel_url","https://example.com/path"),("owner_email","invalid"),("slug","../haz"),("status","deleted"),("plan_code","nonexistent")])
def test_business_input_rejected_without_partial_record(platform,field,value):
    login(platform)
    payload={"slug":"safe-business","name":"İşletme","owner_name":"Sahip","owner_email":"owner@example.com",
             "plan_code":"starter","status":"trial","subscription_end":"2099-01-01","panel_url":None,field:value}
    assert platform.post("/platform/api/businesses",json=payload).status_code==422
    assert platform.get("/platform/api/businesses").json()["businesses"]==[]


def test_customization_is_per_business_and_profile_conflicts(platform):
    from app.platform.policy import Profile
    login(platform)
    a=create_business(platform);b=create_business(platform,"test-pietra")
    key_a=connect_business(platform,a);key_b=connect_business(platform,b,"b"*64)
    profile=Profile(display_name="Markam",accent="#70432b",modules=["documents"],cards=["today","kpis"],default_page="finance").model_dump()
    response=platform.put(f'/platform/api/businesses/{a["id"]}/profile',json={**profile,"revision":1})
    assert response.status_code==200,response.text
    assert platform.put(f'/platform/api/businesses/{a["id"]}/profile',json={**profile,"revision":1}).status_code==409
    def config(row,key,identity):
        return platform.post('/internal/heartbeat',headers={'Authorization':'Bearer '+key},json={
            'slug':row['slug'],'panel_url':row['panel_url'],'database_identity':identity}).json()['settings']
    ca,cb=config(a,key_a,'a'*64),config(b,key_b,'b'*64)
    assert ca['display_name']=='Markam' and ca['cards']==['today','kpis']
    assert ca['modules']==['documents'] and ca['default_page']=='dashboard'
    assert cb['display_name']==b['name'] and 'finance' in cb['modules']


def test_logo_is_reencoded_and_scoped_to_business(platform):
    import io
    from PIL import Image
    login(platform)
    a=create_business(platform);b=create_business(platform,'test-pietra')
    key_a=connect_business(platform,a);key_b=connect_business(platform,b,'b'*64)
    url=f'/platform/api/businesses/{a["id"]}/logo'
    assert platform.post(url,files={'file':('x.svg',b'<svg onload="alert(1)"/>','image/svg+xml')}).status_code==422
    assert platform.post(url,files={'file':('large.png',b'x'*(2*1024*1024+1),'image/png')}).status_code==413
    raw=io.BytesIO();Image.new('RGB',(1200,100),(20,40,60)).save(raw,format='JPEG')
    assert platform.post(url,files={'file':('image.jpg',raw.getvalue(),'image/jpeg')}).status_code==200
    image=platform.post('/internal/logo',headers={'Authorization':'Bearer '+key_a})
    assert image.headers['content-type']=='image/png'
    decoded=Image.open(io.BytesIO(image.content));assert max(decoded.size)<=768
    assert platform.post('/internal/logo',headers={'Authorization':'Bearer '+key_b}).status_code==404
    assert platform.delete(url).status_code==200
    assert platform.get(url).status_code==404


def test_plan_rules_inherit_unless_business_overrides(platform):
    from app.platform.policy import Profile
    login(platform);a=create_business(platform)
    assert platform.put('/platform/api/plans/starter/policy',json={'modules':['documents','incomes'],'user_limit':3}).status_code==200
    detail=platform.get(f'/platform/api/businesses/{a["id"]}/detail').json()
    assert detail['effective']['user_limit']==3 and detail['effective']['modules']==['documents','incomes']
    profile=Profile(user_limit=5,modules=['products']).model_dump()
    platform.put(f'/platform/api/businesses/{a["id"]}/profile',json={**profile,'revision':1})
    detail=platform.get(f'/platform/api/businesses/{a["id"]}/detail').json()
    assert detail['effective']['user_limit']==5 and detail['effective']['modules']==['products']
    assert platform.put('/platform/api/plans/starter/policy',json={'modules':['unknown'],'user_limit':0}).status_code==422


def test_support_grants_single_use_scoped_read_checks_and_revoke(platform):
    login(platform);a=create_business(platform);b=create_business(platform,'test-pietra')
    key_a=connect_business(platform,a);key_b=connect_business(platform,b,'b'*64)
    response=platform.post(f'/platform/api/businesses/{a["id"]}/support-access',json={'reason':'Müşteri talebini inceleme','minutes':10})
    assert response.status_code==200,response.text
    grant=response.json();token=grant['url'].split('#token=')[1]
    assert platform.post('/internal/support/redeem',headers={'Authorization':'Bearer '+key_b},json={'token':token}).status_code==403
    response=platform.post('/internal/support/redeem',headers={'Authorization':'Bearer '+key_a},json={'token':token})
    assert response.status_code==200
    support_token=response.json()['token']
    assert platform.post('/internal/support/redeem',headers={'Authorization':'Bearer '+key_a},json={'token':token}).status_code==410
    check={'token':support_token,'path':'/panel/api/gosterge'}
    assert platform.post('/internal/support/check',headers={'Authorization':'Bearer '+key_b},json=check).status_code==403
    assert platform.post('/internal/support/check',headers={'Authorization':'Bearer '+key_a},json=check).status_code==200
    audit=platform.get('/platform/api/audit').text
    assert 'support_view' in audit and token not in audit and support_token not in audit
    platform.delete(f'/platform/api/businesses/{a["id"]}/support-access/{grant["id"]}')
    assert platform.post('/internal/support/check',headers={'Authorization':'Bearer '+key_a},json=check).status_code==403


def test_support_grant_expires_and_disabled_operator_cannot_use(platform):
    from app.platform.models import SupportGrant
    login(platform);a=create_business(platform);key=connect_business(platform,a)
    def grant():
        data=platform.post(f'/platform/api/businesses/{a["id"]}/support-access',json={'reason':'Erişim denetimi testi','minutes':1}).json()
        return data['url'].split('#token=')[1]
    token=grant()
    async def expire():
        async with platform.app.state.sessions() as session:
            await session.execute(update(SupportGrant).values(expires_at=now()-1));await session.commit()
    platform.portal.call(expire)
    assert platform.post('/internal/support/redeem',headers={'Authorization':'Bearer '+key},json={'token':token}).status_code==403
    token=grant()
    async def disable():
        async with platform.app.state.sessions() as session:
            await session.execute(update(Operator).values(active=False));await session.commit()
    platform.portal.call(disable)
    assert platform.post('/internal/support/redeem',headers={'Authorization':'Bearer '+key},json={'token':token}).status_code==403


def test_customer_notes_and_commands_never_cross_businesses(platform):
    login(platform);a=create_business(platform);b=create_business(platform,'test-pietra')
    key_a=connect_business(platform,a);key_b=connect_business(platform,b,'b'*64)
    for kind in ('note','announcement','ticket'):
        assert platform.post(f'/platform/api/businesses/{a["id"]}/entries',json={'kind':kind,'title':kind+' test','body':'İşletmeye özel içerik'}).status_code==201
    a_headers={'Authorization':'Bearer '+key_a};b_headers={'Authorization':'Bearer '+key_b}
    tickets=platform.post('/internal/tickets/list',headers=a_headers).json()['tickets']
    assert len(tickets)==1 and tickets[0]['kind']=='ticket'
    assert platform.post('/internal/tickets/list',headers=b_headers).json()['tickets']==[]
    assert platform.patch(f'/platform/api/businesses/{b["id"]}/entries/{tickets[0]["id"]}',json={'status':'resolved'}).status_code==404
    command=platform.post(f'/platform/api/businesses/{a["id"]}/users',json={'telegram_user_id':12345,'name':'Test kişi','role':'manager','is_active':True})
    assert command.status_code==202
    command_id=command.json()['id']
    assert len(platform.post('/internal/commands',headers=a_headers).json()['commands'])==1
    assert platform.post('/internal/commands',headers=b_headers).json()['commands']==[]
    assert platform.post(f'/internal/commands/{command_id}/result',headers=b_headers,json={'status':'completed','message':'ok'}).status_code==404
    assert platform.post(f'/internal/commands/{command_id}/result',headers=a_headers,json={'status':'completed','message':'Uygulandı'}).status_code==200
    assert platform.post('/internal/commands',headers=a_headers).json()['commands']==[]


def test_module_gate_and_support_write_protection(monkeypatch):
    from app.platform.policy import Profile,PackagePolicy,effective
    control=TenantControl(tenant_settings())
    control.result={'allowed':True,'settings':effective(Profile(modules=['documents']),PackagePolicy())}
    async def check():return None
    calls=[]
    async def call(path,payload):calls.append((path,payload));return {'operator':'Destek','expires_at':now()+60,'grant_id':'test'}
    monkeypatch.setattr(control,'check',check);monkeypatch.setattr(control,'call',call)
    app=FastAPI();app.add_middleware(TenantGate,control=control)
    @app.api_route('/{path:path}',methods=['GET','POST'])
    async def endpoint(path):return {'ok':True}
    with TestClient(app) as client:
        assert client.get('/panel/api/finans/rapor').status_code==403
        assert client.get('/panel/api/receteler').status_code==403
        assert client.post('/panel/api/fis/1/gun-sonu').status_code==403
        client.cookies.set('isletiyo_support','a'*40)
        assert client.post('/panel/api/fatura-ice-aktar').status_code==403
        assert client.get('/panel/api/gosterge').status_code==200
        assert calls[0][0]=='/internal/support/check'


@pytest.mark.asyncio
async def test_staff_quota_and_remote_command_idempotence(tmp_path,monkeypatch):
    from app.core.enums import Role
    from app.db.models import Base,Personnel
    from app.platform import runtime
    from app.platform.agent import apply_command
    from app.services import staff
    control=TenantControl(tenant_settings());control.result={'allowed':True,'settings':{'user_limit':1,'modules':['documents']}}
    async def check():return None
    monkeypatch.setattr(control,'check',check);monkeypatch.setattr(runtime,'_control',control)
    engine=create_async_engine('sqlite+aiosqlite:///'+str(tmp_path/'quota.db'))
    factory=async_sessionmaker(engine,expire_on_commit=False)
    try:
        async with engine.begin() as conn:await conn.run_sync(Base.metadata.create_all)
        async with factory() as session:
            actor=Personnel(telegram_user_id=1,name='Sahip',role=Role.admin,is_active=True)
            session.add(actor);await session.commit()
            with pytest.raises(ValueError,match='sınırına'):
                await staff.add(session,telegram_id=2,name='Yönetici',role='manager',actor=actor)
            await session.rollback()
        command={'id':'test-command','actor':'platform@example.com','payload':{'telegram_user_id':2,'name':'Yönetici','role':'manager','is_active':True}}
        control.result['settings']['user_limit']=2
        assert (await apply_command(control,factory,command))['status']=='completed'
        assert (await apply_command(control,factory,command))['status']=='completed'
        async with factory() as session:
            people=(await session.scalars(select(Personnel))).all()
            assert len(people)==2
        bad={'id':'test-remove','actor':'platform@example.com','payload':{'telegram_user_id':1,'name':'Sahip','role':'staff','is_active':False}}
        with pytest.raises(ValueError,match='son aktif'):
            await apply_command(control,factory,bad)
    finally:await engine.dispose()


@pytest.mark.asyncio
async def test_schema_upgrade_keeps_existing_operators_and_businesses(tmp_path):
    from app.platform.database import connect
    engine,sessions=connect('sqlite+aiosqlite:///'+str(tmp_path/'migration.db'))
    try:
        await initialize(engine,sessions)
        async with sessions() as session:
            session.add(Operator(email='keep@example.com',name='Korunan',password_hash=hash_password(PASSWORD)))
            await session.execute(text('UPDATE platform_schema SET version=1'));await session.commit()
        await initialize(engine,sessions)
        async with sessions() as session:
            assert await session.scalar(select(Operator.name))=='Korunan'
            assert await session.scalar(text('SELECT version FROM platform_schema'))==2
    finally:await engine.dispose()
