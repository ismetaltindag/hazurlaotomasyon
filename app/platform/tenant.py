"""Opt-in bridge for one isolated business installation; no dynamic DB routing."""
from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import re
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from starlette.middleware.base import BaseHTTPMiddleware

logger = logging.getLogger(__name__)
INVITE_COOKIE = "isletiyo_invitation"


class PrepareInvitation(BaseModel):
    token: str = Field(min_length=30, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")


class TenantControl:
    def __init__(self, settings):
        self.settings = settings
        self.enabled = bool(settings.platform_control_url or settings.platform_tenant_slug or settings.platform_tenant_key)
        self.lock = asyncio.Lock()
        self.checked = 0.0
        self.result = None
        if self.enabled:
            self.validate()

    def validate(self):
        cfg = self.settings
        origin = urlsplit(cfg.platform_control_url)
        if (not cfg.platform_tenant_key or len(cfg.platform_tenant_key) < 32
                or not re.fullmatch(r"[a-z][a-z0-9-]{1,46}[a-z0-9]", cfg.platform_tenant_slug)
                or not cfg.panel_base_url or not cfg.expected_database_name):
            raise RuntimeError("Platform connection requires URL, tenant slug, key, panel origin and EXPECTED_DATABASE_NAME")
        if (origin.scheme not in {"http", "https"} or not origin.hostname
                or origin.username or origin.password or origin.path not in {"", "/"}
                or origin.query or origin.fragment):
            raise RuntimeError("Invalid platform control origin")
        # Private Docker DNS is supported; public deployments should use HTTPS.
        if origin.scheme == "http" and origin.hostname not in {"localhost", "127.0.0.1", "::1", "platform"}:
            raise RuntimeError("Platform connection requires HTTPS or the internal platform service")
        if make_url(cfg.database_url).database != cfg.expected_database_name:
            raise RuntimeError("Tenant database does not match EXPECTED_DATABASE_NAME")

    def identity(self):
        db = make_url(self.settings.database_url)
        if db.get_backend_name() == "sqlite":
            location = str(Path(db.database).resolve())
        else:
            location = f"{db.host}:{db.port or 5432}/{db.database}"
        return hashlib.sha256(location.encode()).hexdigest()

    async def call(self, path, payload, *, binary=False):
        try:
            async with httpx.AsyncClient(timeout=5, follow_redirects=False, trust_env=False) as client:
                response = await client.post(self.settings.platform_control_url.rstrip("/") + path,
                    headers={"Authorization": "Bearer " + self.settings.platform_tenant_key}, json=payload)
            if response.status_code != 200:
                if response.status_code in {401, 403, 409, 410}:
                    raise HTTPException(response.status_code, "Platform bağlantısı veya davet doğrulanamadı.")
                raise HTTPException(503, "Platform bağlantısı şu anda kullanılamıyor.")
            return response.content if binary else response.json()
        except (httpx.HTTPError, ValueError):
            raise HTTPException(503, "Platforma ulaşılamıyor. Lütfen yeniden deneyin.") from None

    async def check(self):
        if not self.enabled:
            return
        async with self.lock:
            if time.monotonic() - self.checked >= 30 or self.result is None:
                # On errors, never extend an old approval's lifetime.
                self.result = None
                result = await self.call("/internal/heartbeat", {
                    "slug": self.settings.platform_tenant_slug,
                    "panel_url": self.settings.panel_base_url.rstrip("/"),
                    "database_identity": self.identity(),
                })
                if not isinstance(result.get("allowed"), bool):
                    raise HTTPException(503, "Platform yanıtı doğrulanamadı.")
                self.result = result
                self.checked = time.monotonic()
            if not self.result["allowed"]:
                raise HTTPException(403, "İşletme erişimi askıda veya abonelik süresi dolmuş. İşletiyo yöneticisiyle iletişime geçin.")

    @property
    def policy(self):
        from .policy import Profile, PackagePolicy, effective
        return (self.result or {}).get("settings") or effective(Profile(),PackagePolicy())

    async def heartbeat_loop(self):
        while True:
            try:
                try:await self.check()
                except HTTPException as exc:
                    if exc.status_code!=403 or not self.result:raise
                from .agent import synchronize
                await synchronize(self)
            except HTTPException as exc:
                logger.warning("Platform connection status: %s", exc.status_code)
            except Exception as exc:
                logger.warning("Platform metadata sync failed: %s",type(exc).__name__)
            await asyncio.sleep(60)

    async def guard_update(self, update, context):
        from telegram.ext import ApplicationHandlerStop
        try:
            await self.check()
            from .bot_policy import required_module
            module=await required_module(update,context)
            if module and module not in self.policy["modules"]:
                raise HTTPException(403,"Modül paketinizde kapalı.")
        except HTTPException:
            # No financial writes or document processing while suspended/unavailable.
            raise ApplicationHandlerStop


class TenantGate(BaseHTTPMiddleware):
    def __init__(self, app, control):
        super().__init__(app)
        self.control = control

    async def dispatch(self, request, call_next):
        path = request.url.path
        if path=="/panel/platform/support/end":return await call_next(request)
        if (path == "/panel" or path.startswith("/panel/")) and not path.startswith("/panel/static/"):
            try:
                await self.control.check()
                from .policy import path_module
                module=path_module(path)
                if path.endswith("/gun-sonu") and "incomes" not in self.control.policy["modules"]:
                    raise HTTPException(403,"Gün sonu modülü işletmenizin paketinde kapalı.")
                # Shared receipt endpoints also serve income documents.
                if (module=="documents" and not {"documents","incomes"}.issubset(self.control.policy["modules"])
                        and (path.startswith("/panel/api/fis/") or path.startswith("/panel/fis/"))):
                    from app.db.models import Receipt
                    from app.db.session import SessionLocal
                    parts=path.split("/")
                    index=parts.index("fis")+1
                    if len(parts)>index and parts[index].isdigit():
                        async with SessionLocal() as receipt_session:
                            receipt=await receipt_session.get(Receipt,int(parts[index]))
                            if receipt and receipt.kind.value=="income":module="incomes"
                if module and module not in self.control.policy["modules"]:
                    raise HTTPException(403,"Bu modül işletmenizin paketinde kapalı.")
                support=request.cookies.get("isletiyo_support")
                if support and not path.startswith("/panel/platform/support"):
                    if request.method not in {"GET","HEAD"}:
                        raise HTTPException(403,"Destek görünümü salt okunurdur; kayıt değiştirilemez.")
                    request.state.platform_support=await self.control.call("/internal/support/check",{"token":support,"path":path})
            except HTTPException as exc:
                if "/api/" in path or request.method != "GET":
                    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code,
                                        headers={"Cache-Control": "no-store"})
                return HTMLResponse(
                    '<!doctype html><html lang="tr"><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
                    '<title>İşletiyo · Erişim durumu</title><body><h1>İşletiyo</h1><p>'
                    + html.escape(str(exc.detail)) + '</p><a href="/panel">Yeniden dene</a></body></html>',
                    status_code=exc.status_code, headers={"Cache-Control": "no-store"})
        return await call_next(request)


def onboarding_router(control: TenantControl):
    from app.config import settings
    from app.core.enums import Role
    from app.db.models import Personnel
    from app.db.session import get_session
    from app.services.expense import audit
    from app.web import auth

    router = APIRouter(prefix="/panel/onboarding")
    onboarding_lock = asyncio.Lock()

    @router.get("")
    async def page():
        if not control.enabled or not settings.telegram_bot_username:
            raise HTTPException(404, "İşletme davet girişi yapılandırılmamış.")
        template = (Path(__file__).parent / "onboarding.html").read_text(encoding="utf-8")
        template = template.replace("{{BUSINESS}}", html.escape(settings.business_name))
        template = template.replace("{{BOT}}", html.escape(settings.telegram_bot_username, quote=True))
        template = template.replace("{{CALLBACK}}", html.escape(settings.panel_base_url.rstrip("/") + "/panel/onboarding/telegram", quote=True))
        return HTMLResponse(template, headers={"Cache-Control":"no-store", "Referrer-Policy":"no-referrer",
            "Content-Security-Policy":"default-src 'self'; script-src 'self' https://telegram.org; frame-src https://oauth.telegram.org; style-src 'self'; base-uri 'none'; frame-ancestors 'none'"})

    @router.post("/prepare")
    async def prepare(payload: PrepareInvitation, request: Request):
        if not control.enabled:
            raise HTTPException(404)
        if (request.headers.get("X-Isletiyo-Request") != "1"
                or request.headers.get("origin") != settings.panel_base_url.rstrip("/")):
            raise HTTPException(403, "Davet kaynağı doğrulanamadı.")
        response = JSONResponse({"ok": True})
        response.set_cookie(INVITE_COOKIE, payload.token, httponly=True, samesite="lax",
                            secure=settings.panel_cookie_secure, path="/panel/onboarding", max_age=600)
        return response

    @router.get("/telegram")
    async def accept(request: Request, session=Depends(get_session)):
        if not control.enabled:
            raise HTTPException(404)
        token = request.cookies.get(INVITE_COOKIE)
        if not token:
            raise HTTPException(410, "Davet bağlantısını yeniden açın.")
        try:
            params = dict(request.query_params)
            telegram_id = auth.verify_telegram_login(params)
            if abs(int(params["auth_date"]) - time.time()) > 600 or telegram_id <= 0:
                raise auth.LoginError("Giriş süresi dolmuş.")
        except (auth.LoginError, KeyError, ValueError):
            raise HTTPException(401, "Telegram girişi doğrulanamadı.") from None
        async with onboarding_lock:
            if session.bind.dialect.name == "postgresql":
                await session.execute(text("SELECT pg_advisory_xact_lock(734921801)"))
            if await session.scalar(select(Personnel.id).where(Personnel.role == Role.admin, Personnel.is_active.is_(True)).limit(1)):
                raise HTTPException(409, "Bu işletmede zaten aktif bir sahip var. Normal giriş ekranını kullanın.")
            # The token is atomically redeemed by its own business credential only.
            result = await control.call("/internal/invitations/redeem", {"token": token, "telegram_user_id": telegram_id})
            person = await session.scalar(select(Personnel).where(Personnel.telegram_user_id == telegram_id))
            if person is None:
                person = Personnel(telegram_user_id=telegram_id, name=result["name"], role=Role.admin, is_active=True)
                session.add(person)
            else:
                person.name, person.role, person.is_active = result["name"], Role.admin, True
            await session.flush()
            await audit(session, actor_id=person.id, action="platform_owner_onboarding", receipt_id=None,
                        old=None, new={"personnel_id": person.id}, source="panel")
            await session.commit()
        response = RedirectResponse("/panel", status_code=303)
        auth.attach_session(response, auth.PanelUser(person.id, person.telegram_user_id, person.name, person.role))
        response.delete_cookie(INVITE_COOKIE, path="/panel/onboarding")
        return response

    return router
