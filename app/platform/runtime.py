"""Optional tenant runtime shared by HTTP, bot and staff services."""
from fastapi import HTTPException
from sqlalchemy import func, select, text

_control = None


def configure(control):
    global _control
    _control = control


def current():
    return _control if _control is not None and _control.enabled else None


async def lock_staff(session):
    if current() is None:return
    if session.bind.dialect.name == "postgresql":
        await session.execute(text("SELECT pg_advisory_xact_lock(734921802)"))
    elif session.bind.dialect.name == "sqlite":
        await session.execute(text("UPDATE personnel SET is_active=is_active WHERE id=(SELECT MIN(id) FROM personnel)"))


async def ensure_seat(session):
    control=current()
    if control is None:return
    try:await control.check()
    except HTTPException as exc:
        # Central administration may repair staff while a subscription is paused.
        if exc.status_code!=403 or not control.result:raise ValueError("Kullanıcı kotası doğrulanamadı.") from None
    limit=control.policy.get("user_limit")
    if limit is None:return
    from app.db.models import Personnel
    count=await session.scalar(select(func.count()).select_from(Personnel).where(Personnel.is_active.is_(True)))
    if count>=limit:raise ValueError(f"Aktif kullanıcı sınırına ulaşıldı ({limit}). İşletiyo paketini güncelleyin.")
