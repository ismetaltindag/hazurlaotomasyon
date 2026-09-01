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
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from telegram import Update

from app.bot.setup import build_application
from app.config import settings
from app.db.init import seed, upgrade_schema
from app.services import reminder
from app.web.routes import router as panel_router

logging.basicConfig(level=settings.log_level)
# httpx her polling isteğini INFO'da basıyor (saniyede bir satır, token'lı URL
# dahil) — log dosyası bununla dolunca gerçek hatalar görünmez oluyor.
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

application = build_application()


@asynccontextmanager
async def lifespan(app: FastAPI):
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

    if settings.panel_enabled and settings.panel_dev_password:
        logger.warning(
            "PANEL_DEV_PASSWORD dolu — panele şifreyle giriş açık. "
            "Yayına almadan önce boşaltın."
        )
    if settings.panel_enabled and not settings.telegram_bot_username:
        logger.warning(
            "TELEGRAM_BOT_USERNAME boş — Telegram ile panel girişi çalışmaz."
        )

    yield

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
    return {"status": "ok"}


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
