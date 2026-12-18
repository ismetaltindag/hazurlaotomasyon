"""FastAPI giriş noktası.

- Webhook modu (prod): Telegram güncellemeleri /telegram/webhook'a POST edilir.
- Polling modu (lokal): TELEGRAM_WEBHOOK_URL boşsa bot polling ile çalışır.
"""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager

from pathlib import Path

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from telegram import Update

from app.bot.setup import build_application
from app.config import settings
from app.core import preflight
from app.db.init import readiness, seed, upgrade_schema
from app.services import reminder
from app.web.routes import router as panel_router
from app.platform.tenant import TenantControl, TenantGate, onboarding_router

logging.basicConfig(level=settings.log_level)
# httpx her polling isteğini INFO'da basıyor (saniyede bir satır, token'lı URL
# dahil) — log dosyası bununla dolunca gerçek hatalar görünmez oluyor.
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

application = build_application()
tenant_control = TenantControl(settings)
from app.platform.runtime import configure as configure_platform
configure_platform(tenant_control)
if tenant_control.enabled:
    from telegram.ext import TypeHandler
    application.add_handler(TypeHandler(Update, tenant_control.guard_update), group=-100)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Yapılandırma denetimi **her şeyden önce**: eksik ya da şablon değerinde
    # kalmış bir sırla açılmak, sorunu sessizce üretime taşımak olur. Prod'da
    # burada durulur (bkz. app/core/preflight.py).
    preflight.enforce(settings)

    # Şema Alembic ile en son revizyona çekilir, sonra seed.
    await upgrade_schema()
    await seed()

    await application.initialize()
    await application.start()

    if settings.use_webhook:
        url = settings.telegram_webhook_url.rstrip("/") + "/telegram/webhook"
        await application.bot.set_webhook(
            url=url,
            secret_token=settings.telegram_webhook_secret,
            allowed_updates=Update.ALL_TYPES,
        )
        logger.info("Webhook ayarlandı: %s", url)
    else:
        await application.updater.start_polling()
        logger.info("Polling modu başladı (lokal geliştirme).")

    # Gün sonu hatırlatması — yeni bağımlılık yok, tek bir asyncio görevi.
    reminder_task = asyncio.create_task(reminder.run(application.bot))
    platform_task = asyncio.create_task(tenant_control.heartbeat_loop()) if tenant_control.enabled else None

    # PANEL_DEV_PASSWORD / TELEGRAM_BOT_USERNAME uyarıları artık preflight'ta:
    # lokalde uyarı, prod'da açılışı durduran hata.

    yield

    if platform_task:
        platform_task.cancel()
        try:
            await platform_task
        except asyncio.CancelledError:
            pass
    reminder_task.cancel()
    try:
        await reminder_task
    except asyncio.CancelledError:
        pass

    if not settings.use_webhook and application.updater:
        await application.updater.stop()
    await application.stop()
    await application.shutdown()


app = FastAPI(title=f"{settings.business_name} Expense Agent", lifespan=lifespan)
if tenant_control.enabled:
    app.add_middleware(TenantGate, control=tenant_control)
    app.include_router(onboarding_router(tenant_control))
    from app.platform.tenant_routes import router_for
    app.include_router(router_for(tenant_control))

if settings.panel_enabled:
    # Statikler public: içinde veri yok, yalnızca kabuk (CSS/JS). Veri her zaman
    # oturum isteyen /panel/api altından gelir.
    app.mount(
        "/panel/static",
        StaticFiles(directory=Path(__file__).parent / "web" / "static"),
        name="panel-static",
    )
    app.include_router(panel_router)


@app.get("/", include_in_schema=False)
async def root():
    """Kök adres panele yönlendirir.

    Kök adreste bir şey olmaması "sunucu çalışmıyor" gibi görünüyordu;
    tarayıcıya port yazan herkes önce burayı deniyor.
    """
    if settings.panel_enabled:
        return RedirectResponse("/panel", status_code=307)
    return {"status": "ok", "panel": "kapalı"}


@app.get("/health")
async def health() -> dict:
    """Liveness — süreç ayakta mı.

    Bilerek **hiçbir bağımlılığa bakmıyor**. Buraya Postgres kontrolü koymak,
    veritabanının bir saniyelik hıçkırığında konteynerin öldürülüp yeniden
    başlatılmasına yol açar; yeniden başlayan konteyner de aynı veritabanına
    bağlanamayacağı için döngüye girer. Bağımlılık sorusunun yeri /ready.
    """
    return {"status": "ok", "business": settings.business_name}


@app.get("/ready")
async def ready() -> JSONResponse:
    """Readiness — iş yapabilir mi.

    İki soruya bakar: Postgres cevap veriyor mu, ve şema kodun beklediği
    revizyonda mı. İkincisi önemli: migration yarıda kalmış bir konteyner
    HTTP'ye 200 döner ama ilk fiş kaydında eksik kolonla patlar. Hazır
    değilse **503** döner — yük dengeleyici ve izleme bunu anlar.

    Karar `db.init.readiness()` içinde; burada yalnızca HTTP'ye çevriliyor.
    """
    ok, detail = await readiness()
    return JSONResponse(detail, status_code=200 if ok else 503)


@app.post("/telegram/webhook")
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
) -> dict:
    if x_telegram_bot_api_secret_token != settings.telegram_webhook_secret:
        raise HTTPException(status_code=403, detail="invalid secret token")
    data = await request.json()
    update = Update.de_json(data, application.bot)
    await application.process_update(update)
    return {"ok": True}
