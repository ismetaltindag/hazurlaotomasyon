"""Standalone control plane: uvicorn app.platform.app:app --port 8010."""
from __future__ import annotations

import hmac
import json
import re
import secrets
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from starlette.concurrency import run_in_threadpool

from .config import PlatformSettings
from .database import connect, initialize
from .models import Audit, Business, Invitation, Operator, OperatorSession, Plan
from .security import digest, hash_password, verify_password

COOKIE = "isletiyo_platform"
ROOT = Path(__file__).parent


def now() -> int:
    return int(time.time())


def clean_email(value: str) -> str:
    value = value.strip().lower()
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", value) or len(value) > 254:
        raise ValueError("Geçerli bir e-posta adresi girin.")
    return value


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Login(Input):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)
    email: str = Field(max_length=254)
    password: str = Field(min_length=1, max_length=256)


class BusinessInput(Input):
    name: str = Field(min_length=2, max_length=128)
    owner_name: str = Field(min_length=2, max_length=128)
    owner_email: str = Field(max_length=254)
    plan_code: str = Field(max_length=32)
    status: str = Field(pattern=r"^(trial|active|suspended)$")
    subscription_end: date
    panel_url: str | None = Field(default=None, max_length=255)

    @field_validator("owner_email")
    @classmethod
    def email_valid(cls, value):
        return clean_email(value)

    @field_validator("panel_url")
    @classmethod
    def url_valid(cls, value):
        if not value:
            return None
        p = urlsplit(value)
        if (p.scheme not in {"https", "http"} or not p.hostname or p.username or p.password
                or p.query or p.fragment or p.path not in {"", "/"}):
            raise ValueError("Panel adresi yalnızca alan adı ve protokol içermeli.")
        if p.scheme == "http" and p.hostname not in {"localhost", "127.0.0.1", "::1"}:
            raise ValueError("Canlı işletme adresi HTTPS olmalı.")
        return value.rstrip("/").lower()


class BusinessCreate(BusinessInput):
    slug: str = Field(pattern=r"^[a-z][a-z0-9-]{1,46}[a-z0-9]$")


class BusinessEdit(BusinessInput):
    version: int = Field(ge=1)


class PlanEdit(Input):
    name: str = Field(min_length=2, max_length=80)
    description: str = Field(max_length=400)
    monthly_price: int = Field(ge=0, le=100_000_000)


class Heartbeat(Input):
    slug: str = Field(max_length=48)
    panel_url: str = Field(max_length=255)
    database_identity: str = Field(pattern=r"^[a-f0-9]{64}$")


class Redeem(Input):
    token: str = Field(min_length=30, max_length=128)
    telegram_user_id: int = Field(gt=0, le=9_223_372_036_854_775_807)


def access_allowed(business: Business) -> bool:
    today = datetime.now(timezone.utc).date().isoformat()
    return business.status in {"trial", "active"} and business.subscription_end >= today


def serialize(business: Business) -> dict:
    return {
        key: getattr(business, key) for key in (
            "id", "slug", "name", "owner_name", "owner_email", "plan_code", "status",
            "subscription_end", "panel_url", "last_seen", "created_at", "version"
        )
    } | {"connected": business.database_identity is not None,
         "online": business.last_seen is not None and business.last_seen >= now() - 180,
         "access_allowed": access_allowed(business)}


def record(session, actor: str, action: str, business_id=None, detail=""):
    session.add(Audit(actor=actor, action=action, business_id=business_id,
                      detail=detail, created_at=now()))


def create_app(config: PlatformSettings | None = None) -> FastAPI:
    cfg = config or PlatformSettings()

    @asynccontextmanager
    async def lifespan(application):
        engine, factory = connect(cfg.database_url)
        application.state.sessions = factory
        try:
            await initialize(engine, factory)
            yield
        finally:
            await engine.dispose()

    application = FastAPI(title="İşletiyo Platform", lifespan=lifespan,
                          docs_url=None, redoc_url=None, openapi_url=None)
    application.state.config = cfg
    attempts: dict[str, deque] = defaultdict(deque)
    dummy_hash = hash_password(secrets.token_urlsafe(24))

    @application.middleware("http")
    async def headers(request: Request, call_next):
        if request.method not in {"GET", "HEAD", "OPTIONS"} and not request.url.path.startswith("/internal/"):
            origin = request.headers.get("origin")
            if (origin and origin != cfg.base_url) or request.headers.get("X-Isletiyo-Request") != "1":
                return JSONResponse({"detail": "İstek kaynağı doğrulanamadı."}, status_code=403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        )
        return response

    @application.exception_handler(RequestValidationError)
    async def invalid_input(request, exc):
        return JSONResponse({"detail": "Alanları kontrol edin.", "fields": [
            {"field": str(e["loc"][-1]), "message": e["msg"]} for e in exc.errors()
        ]}, status_code=422)

    @application.exception_handler(IntegrityError)
    async def duplicate(request, exc):
        return JSONResponse({"detail": "Bu işletme kodu, panel adresi veya veritabanı zaten kayıtlı."}, status_code=409)

    async def db(request: Request):
        async with request.app.state.sessions() as session:
            yield session

    async def operator(request: Request, session=Depends(db)):
        token = request.cookies.get(COOKIE, "")
        current = await session.get(OperatorSession, digest(token)) if token else None
        person = await session.get(Operator, current.operator_id) if current else None
        if not current or current.expires_at <= now() or not person or not person.active:
            raise HTTPException(401, "Platform oturumu gerekli.")
        if request.method not in {"GET", "HEAD"} and not hmac.compare_digest(
            request.headers.get("X-CSRF-Token", ""), current.csrf
        ):
            raise HTTPException(403, "Oturum doğrulaması başarısız. Sayfayı yenileyin.")
        request.state.platform_session = current
        return person

    async def integration(request: Request, session=Depends(db)):
        authorization = request.headers.get("Authorization", "")
        if not authorization.startswith("Bearer ") or len(authorization) > 200:
            raise HTTPException(401, "İşletme bağlantısı gerekli.")
        business = await session.scalar(select(Business).where(
            Business.integration_hash == digest(authorization[7:])
        ))
        if business is None:
            raise HTTPException(401, "İşletme bağlantısı doğrulanamadı.")
        return business

    async def get_business(session, business_id):
        business = await session.get(Business, business_id)
        if business is None:
            raise HTTPException(404, "İşletme bulunamadı.")
        return business

    application.mount("/platform/static", StaticFiles(directory=ROOT / "static"), name="platform-static")

    @application.get("/")
    async def root():
        return RedirectResponse("/platform")

    @application.get("/platform")
    @application.get("/platform/login")
    async def page():
        return FileResponse(ROOT / "static" / "index.html")

    @application.get("/health")
    async def health():
        return {"status": "ok", "service": "isletiyo-platform"}

    @application.post("/platform/api/login")
    async def login(payload: Login, request: Request, session=Depends(db)):
        ip = request.client.host if request.client else "unknown"
        # Bounded, per-process IP limit plus persistent per-account lockout.
        if len(attempts) > 4096:
            expired = [key for key, values in attempts.items() if not values or values[-1] < now() - 900]
            for key in expired:
                del attempts[key]
            if len(attempts) > 4096 and ip not in attempts:
                raise HTTPException(429, "Biraz sonra yeniden deneyin.")
        history = attempts[ip]
        while history and history[0] < now() - 900:
            history.popleft()
        if len(history) >= 20:
            raise HTTPException(429, "Çok fazla giriş denemesi. 15 dakika sonra deneyin.")
        history.append(now())
        person = await session.scalar(select(Operator).where(Operator.email == payload.email.strip().lower()))
        valid = await run_in_threadpool(verify_password, payload.password,
                                       person.password_hash if person else dummy_hash)
        if not person or not person.active or not valid or person.locked_until > now():
            if person:
                # Atomic increment, so concurrent attempts cannot overwrite each other.
                await session.execute(update(Operator).where(Operator.id == person.id).values(
                    failed_attempts=Operator.failed_attempts + 1))
                await session.refresh(person)
                if person.failed_attempts >= 5:
                    person.locked_until = now() + 900
                record(session, person.email, "login_failed")
                await session.commit()
            raise HTTPException(401, "E-posta veya şifre hatalı; hesabınız geçici olarak kilitli olabilir.")
        person.failed_attempts = 0
        person.locked_until = 0
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        await session.execute(delete(OperatorSession).where(OperatorSession.expires_at <= now()))
        session.add(OperatorSession(token_hash=digest(token), operator_id=person.id,
                                    csrf=csrf, expires_at=now() + cfg.session_hours * 3600))
        record(session, person.email, "login")
        await session.commit()
        response = JSONResponse({"name": person.name, "email": person.email, "csrf": csrf})
        response.set_cookie(COOKIE, token, httponly=True, secure=cfg.base_url.startswith("https:"),
                            samesite="strict", path="/platform", max_age=cfg.session_hours * 3600)
        return response

    @application.get("/platform/api/me")
    async def me(request: Request, person=Depends(operator)):
        return {"name": person.name, "email": person.email, "csrf": request.state.platform_session.csrf}

    @application.post("/platform/api/logout")
    async def logout(request: Request, person=Depends(operator), session=Depends(db)):
        await session.delete(request.state.platform_session)
        record(session, person.email, "logout")
        await session.commit()
        response = JSONResponse({"ok": True})
        response.delete_cookie(COOKIE, path="/platform")
        return response

    @application.get("/platform/api/businesses")
    async def businesses(person=Depends(operator), session=Depends(db)):
        rows = (await session.scalars(select(Business).order_by(Business.created_at.desc(), Business.id.desc()))).all()
        return {"businesses": [serialize(row) for row in rows]}

    @application.post("/platform/api/businesses", status_code=201)
    async def create_business(payload: BusinessCreate, person=Depends(operator), session=Depends(db)):
        if not await session.get(Plan, payload.plan_code):
            raise HTTPException(422, "Paket bulunamadı.")
        business = Business(**payload.model_dump(exclude={"subscription_end"}),
                            subscription_end=payload.subscription_end.isoformat(), created_at=now())
        session.add(business)
        await session.flush()
        record(session, person.email, "business_created", business.id, json.dumps(serialize(business), ensure_ascii=False))
        await session.commit()
        return serialize(business)

    @application.put("/platform/api/businesses/{business_id}")
    async def edit_business(business_id: int, payload: BusinessEdit, person=Depends(operator), session=Depends(db)):
        business = await get_business(session, business_id)
        if not await session.get(Plan, payload.plan_code):
            raise HTTPException(422, "Paket bulunamadı.")
        old = serialize(business)
        values = payload.model_dump(exclude={"version", "subscription_end"})
        values.update(subscription_end=payload.subscription_end.isoformat(), version=payload.version + 1)
        result = await session.execute(update(Business).where(
            Business.id == business_id, Business.version == payload.version
        ).values(**values).execution_options(synchronize_session=False))
        if not result.rowcount:
            raise HTTPException(409, "İşletme başka bir oturumda değiştirildi. Listeyi yenileyin.")
        await session.refresh(business)
        if old["owner_email"] != business.owner_email or old["panel_url"] != business.panel_url or not access_allowed(business):
            await session.execute(delete(Invitation).where(Invitation.business_id == business_id))
            from .models import SupportGrant
            await session.execute(update(SupportGrant).where(SupportGrant.business_id==business_id,SupportGrant.revoked_at.is_(None)).values(revoked_at=now()))
        record(session, person.email, "business_updated", business_id,
               json.dumps({"before": old, "after": serialize(business)}, ensure_ascii=False))
        await session.commit()
        return serialize(business)

    @application.get("/platform/api/plans")
    async def plans(person=Depends(operator), session=Depends(db)):
        rows = (await session.scalars(select(Plan).order_by(Plan.code))).all()
        return {"plans": [{"code": p.code, "name": p.name, "description": p.description,
                           "monthly_price": p.monthly_price} for p in rows]}

    @application.put("/platform/api/plans/{code}")
    async def edit_plan(code: str, payload: PlanEdit, person=Depends(operator), session=Depends(db)):
        plan = await session.get(Plan, code)
        if not plan:
            raise HTTPException(404, "Paket bulunamadı.")
        before = {key: getattr(plan, key) for key in payload.model_dump()}
        for key, value in payload.model_dump().items():
            setattr(plan, key, value)
        record(session, person.email, "plan_updated", detail=json.dumps(
            {"code": code, "before": before, "after": payload.model_dump()}, ensure_ascii=False))
        await session.commit()
        return {"ok": True}

    @application.post("/platform/api/businesses/{business_id}/connection")
    async def connection_key(business_id: int, person=Depends(operator), session=Depends(db)):
        business = await get_business(session, business_id)
        token = secrets.token_urlsafe(40)
        business.integration_hash = digest(token)
        # Reconnection requires the configured origin and the same isolated database.
        business.last_seen = None
        business.version += 1
        await session.execute(delete(Invitation).where(Invitation.business_id == business_id))
        record(session, person.email, "connection_key_rotated", business_id)
        await session.commit()
        return {"key": token, "slug": business.slug, "platform_url": cfg.base_url}

    @application.post("/platform/api/businesses/{business_id}/invitation")
    async def invite(business_id: int, person=Depends(operator), session=Depends(db)):
        business = await get_business(session, business_id)
        if not business.panel_url or not business.database_identity or not access_allowed(business):
            raise HTTPException(409, "Davet için işletme bağlantısı ve geçerli abonelik gerekli.")
        await session.execute(delete(Invitation).where(Invitation.business_id == business_id))
        token = secrets.token_urlsafe(32)
        expires = now() + 48 * 3600
        session.add(Invitation(token_hash=digest(token), business_id=business_id, expires_at=expires))
        record(session, person.email, "invitation_created", business_id)
        await session.commit()
        return {"url": f"{business.panel_url}/panel/onboarding#token={token}", "expires_at": expires,
                "email": business.owner_email}

    @application.get("/platform/api/audit")
    async def audit(business_id: int | None = None, person=Depends(operator), session=Depends(db)):
        query = select(Audit).order_by(Audit.id.desc()).limit(200)
        if business_id is not None:
            query = query.where(Audit.business_id == business_id)
        rows = (await session.scalars(query)).all()
        return {"events": [{"id": e.id, "actor": e.actor, "action": e.action,
                            "business_id": e.business_id, "detail": e.detail,
                            "created_at": e.created_at} for e in rows]}

    @application.post("/internal/heartbeat")
    async def heartbeat(payload: Heartbeat, business=Depends(integration), session=Depends(db)):
        if business.slug != payload.slug or business.panel_url != payload.panel_url.rstrip("/"):
            raise HTTPException(403, "İşletme kimliği veya adresi eşleşmiyor.")
        if business.database_identity and business.database_identity != payload.database_identity:
            raise HTTPException(403, "Bağlı veritabanı kimliği değiştirilemez.")
        business.database_identity = payload.database_identity
        business.last_seen = now()
        await session.commit()
        from .extensions import settings_for
        return {"allowed": access_allowed(business), "status": business.status,
                "subscription_end": business.subscription_end, "business": business.name,
                "settings": await settings_for(session,business)}

    @application.post("/internal/invitations/redeem")
    async def redeem(payload: Redeem, business=Depends(integration), session=Depends(db)):
        if not business.database_identity or not access_allowed(business):
            raise HTTPException(403, "İşletme erişimi açık değil.")
        result = await session.execute(update(Invitation).where(
            Invitation.token_hash == digest(payload.token), Invitation.business_id == business.id,
            Invitation.used_at.is_(None), Invitation.expires_at > now()
        ).values(used_at=now()))
        if result.rowcount != 1:
            raise HTTPException(410, "Davet geçersiz, kullanılmış veya süresi dolmuş.")
        record(session, "business:" + business.slug, "invitation_accepted", business.id,
               json.dumps({"telegram_user_id": payload.telegram_user_id}))
        await session.commit()
        return {"name": business.owner_name, "business": business.name}

    from .extensions import register
    register(application,db=db,operator=operator,integration=integration,
             get_business=get_business,record=record,allowed=access_allowed)
    return application


app = create_app()
