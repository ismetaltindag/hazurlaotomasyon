"""Akşam gün sonu hatırlatması — bağımlılıksız zamanlayıcı.

Neden APScheduler ya da PTB JobQueue değil: ikisi de yeni bir bağımlılık ve
tek bir günlük tetik için taşıdıkları makine fazla. Bu kod tabanı oturum
imzasını bile stdlib ile yapıyor; günde bir kere uyanan bir `asyncio` görevi
aynı işi yapıyor ve nasıl çalıştığı okunarak anlaşılıyor.

Davranış kuralları:

- **Önce veriye bakar.** O gün için gelir kaydı varsa hiç mesaj atmaz. Girdiği
  hâlde hatırlatma alan kullanıcı bildirimleri kapatır, sonra gerçekten
  gerekli olanı da görmez.
- **Geçmiş günü kovalamaz.** Yalnızca içinde bulunulan günü sorar. "3 gün önce
  girmediniz" mesajı hatırlatma değil suçlama; eksik günler panelde veri
  sağlığı kartında duruyor.
- **Hata döngüyü öldürmez.** Telegram'a ulaşılamazsa loglanır, görev yaşamaya
  devam eder; yoksa tek bir ağ hatası hatırlatmayı kalıcı olarak susturur.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, time, timedelta, timezone

from app.config import settings
from app.core.enums import Role
from app.db.models import Personnel
from app.db.session import SessionLocal
from app.services import income
from app.services import report as rpt
from sqlalchemy import select

logger = logging.getLogger(__name__)

TZ = rpt.TZ

MESSAGE = (
    "🌙 Bugünün gün sonu (Z) raporu henüz girilmedi.\n\n"
    "Kasayı kapatınca /gunsonu yazıp raporun fotoğrafını gönderin."
)


def parse_hour(value: str) -> time | None:
    """"23:30" → time(23, 30). Boş ya da bozuksa None (hatırlatma kapalı).

    Bozuk bir değerde varsayılana düşmüyoruz: kullanıcı 23:30 yazmak isteyip
    yanlış yazdıysa, sessizce başka bir saatte mesaj atmak yanlış saatte
    hatırlatmak demek. Kapalı olduğu loglanıyor.
    """
    if not value or not value.strip():
        return None
    try:
        hour, minute = value.strip().split(":")
        return time(int(hour), int(minute))
    except (ValueError, TypeError):
        logger.warning(
            "INCOME_REMINDER_HOUR okunamadı (%r) — hatırlatma kapalı.", value
        )
        return None


def seconds_until(target: time, now: datetime | None = None) -> float:
    """Bir sonraki tetiklemeye kalan saniye (yerel saatte)."""
    current = (now or datetime.now(timezone.utc)).astimezone(TZ)
    when = current.replace(
        hour=target.hour, minute=target.minute, second=0, microsecond=0
    )
    if when <= current:
        when += timedelta(days=1)
    return (when - current).total_seconds()


async def needs_reminder(session, day) -> bool:
    """O gün için gelir kaydı yoksa True.

    Reddedilmiş/iptal edilmiş kayıtlar sayılmıyor (`incomes_on` onları zaten
    dışarıda bırakıyor): reddedilen bir Z raporu girilmiş sayılmaz.
    """
    return not await income.incomes_on(session, day)


async def run(bot) -> None:
    """Sonsuz döngü — `lifespan` bunu arka plan görevi olarak başlatıyor."""
    target = parse_hour(settings.income_reminder_hour)
    if target is None:
        logger.info("Gün sonu hatırlatması kapalı.")
        return

    logger.info("Gün sonu hatırlatması açık: her gün %02d:%02d", target.hour, target.minute)
    while True:
        try:
            await asyncio.sleep(seconds_until(target))
            await send_if_needed(bot)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - döngü tek hatayla ölmemeli
            logger.exception("Gün sonu hatırlatması başarısız")
            # Aynı dakikada tekrar tetiklenip mesaj yağdırmasın.
            await asyncio.sleep(60)


async def send_if_needed(bot) -> int:
    """Gerekiyorsa hatırlatmayı gönderir; kaç kişiye gittiğini döner."""
    today = datetime.now(timezone.utc).astimezone(TZ).date()

    async with SessionLocal() as session:
        if not await needs_reminder(session, today):
            logger.info("Bugünün gün sonu girilmiş — hatırlatma atlanıyor.")
            return 0
        people = list(
            await session.scalars(
                select(Personnel).where(
                    Personnel.is_active.is_(True),
                    Personnel.role.in_([Role.admin, Role.manager]),
                )
            )
        )

    sent = 0
    for person in people:
        try:
            await bot.send_message(chat_id=person.telegram_user_id, text=MESSAGE)
            sent += 1
        except Exception:  # noqa: BLE001
            logger.warning("Hatırlatma gönderilemedi: %s", person.telegram_user_id)
    return sent
