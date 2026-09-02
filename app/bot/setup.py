"""python-telegram-bot Application kurulumu."""
from __future__ import annotations

from telegram.ext import Application, ApplicationBuilder

from app.bot import handlers
from app.config import settings

# python-telegram-bot varsayılanları 5 saniye (okuma/yazma/bağlantı). Fiş
# fotoğrafı indirmek ve 50 MB'a varan muhasebe paketi yüklemek için bu çok
# kısa: 2 Eylül 2026'da `get_file` 5 saniyeyi aşıp iki fişi kaybettirdi
# (bkz. app/bot/net.py). Makine 1 vCPU / 1914 MB ve Helsinki'de; Telegram'a
# gidiş normalde 40 ms, ama geçici yavaşlamalarda saniyeleri buluyor.
#
# Değerler cömert ama sınırsız değil: bir istek sonsuza kadar beklerse
# webhook isteği açık kalır ve arkasındaki güncellemeler birikir.
CONNECT_TIMEOUT = 15.0
READ_TIMEOUT = 30.0
WRITE_TIMEOUT = 60.0   # yükleme: muhasebe paketi 50 MB'a kadar çıkabiliyor
POOL_TIMEOUT = 10.0


def build_application() -> Application:
    # Yalnızca uzun süredir kararlı olan builder metodları kullanılıyor.
    # Sebep somut: üretim konteynerinde PTB 21.9, geliştirme makinesinde 22.8
    # kurulu. Yeni sürümde eklenmiş bir parametre burada testleri geçer ama
    # üretimde `TypeError` verir — `anthropic` pininde tam olarak bu oldu.
    application = (
        ApplicationBuilder()
        .token(settings.telegram_bot_token)
        .connect_timeout(CONNECT_TIMEOUT)
        .read_timeout(READ_TIMEOUT)
        .write_timeout(WRITE_TIMEOUT)
        .pool_timeout(POOL_TIMEOUT)
        .build()
    )
    handlers.register(application)
    return application
