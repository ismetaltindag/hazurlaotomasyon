"""python-telegram-bot Application kurulumu."""
from __future__ import annotations

from telegram.ext import Application, ApplicationBuilder

from app.bot import handlers
from app.config import settings


def build_application() -> Application:
    application = (
        ApplicationBuilder().token(settings.telegram_bot_token).build()
    )
    handlers.register(application)
    return application
