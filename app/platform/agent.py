"""Business-local agent: reports operational metadata, applies only staff commands."""
from __future__ import annotations

import asyncio
import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import func, select


def storage_size(root:Path):
    try:
        if not root.exists():return 0
        return sum(path.stat().st_size for path in root.rglob("*") if path.is_file() and not path.is_symlink())
    except OSError:return None


async def snapshot(control, sessions):
    from app.db.models import Personnel, Receipt, AuditLog
    utc=datetime.now(timezone.utc)
    month_start=utc.replace(day=1,hour=0,minute=0,second=0,microsecond=0)
    async with sessions() as session:
        documents=await session.scalar(select(func.count()).select_from(Receipt).where(Receipt.created_at>=month_start))
        active=await session.scalar(select(func.count()).select_from(Personnel).where(Personnel.is_active.is_(True)))
        used=await session.scalar(select(func.count(func.distinct(AuditLog.actor_id))).where(AuditLog.ts>=utc-timedelta(days=30)))
        rows=(await session.scalars(select(Personnel).order_by(Personnel.id).limit(2001))).all()
        logins=(await session.execute(select(AuditLog,Personnel.name).join(Personnel,Personnel.id==AuditLog.actor_id)
            .where(AuditLog.action=="panel_login").order_by(AuditLog.id.desc()).limit(30))).all()
    root=Path(control.settings.storage_dir)
    # Size is operational telemetry, never used for accounting.
    if time.monotonic()-getattr(control,"storage_checked",0)>300 or not hasattr(control,"storage_bytes"):
        control.storage_bytes=await asyncio.to_thread(storage_size,root)
        control.storage_checked=time.monotonic()
    backup=None
    try:
        marker=root/".platform-backup.json"
        if marker.exists() and marker.stat().st_size<=4096:backup=json.loads(marker.read_text(encoding="utf-8"))
    except (OSError,ValueError):pass
    return {"documents_month":documents,"month":utc.strftime("%Y-%m"),"storage_bytes":control.storage_bytes,
        "active_users":active,"active_users_30d":used,"users_truncated":len(rows)>2000,
        "users":[{"telegram_user_id":p.telegram_user_id,"name":p.name,"role":p.role.value,"is_active":p.is_active} for p in rows[:2000]],
        "logins":[{"name":name,"at":int((log.ts.replace(tzinfo=timezone.utc) if log.ts.tzinfo is None else log.ts).timestamp()),
                   "method":(log.new_value or {}).get("method","panel")} for log,name in logins],
        "bot_username":control.settings.telegram_bot_username,"panel_url":control.settings.panel_base_url,"backup":backup}


async def apply_command(control, sessions, command):
    from app.core.enums import Role
    from app.db.models import Personnel
    from app.services import staff, expense
    from .extensions import StaffChange
    from .runtime import lock_staff
    payload=StaffChange.model_validate(command["payload"])
    async with sessions() as session:
        await lock_staff(session)
        actor=await session.scalar(select(Personnel).where(Personnel.role==Role.admin,Personnel.is_active.is_(True)).order_by(Personnel.id).limit(1))
        if actor is None:raise ValueError("Önce işletme sahibi davetini tamamlayın.")
        existing=await session.scalar(select(Personnel).where(Personnel.telegram_user_id==payload.telegram_user_id))
        if existing is None:
            if not payload.is_active:raise ValueError("Yeni kullanıcı önce etkin oluşturulmalı.")
            await staff.add(session,telegram_id=payload.telegram_user_id,name=payload.name,role=payload.role,actor=actor)
        else:
            await staff.update(session,existing.id,actor=actor,name=payload.name,role=payload.role,is_active=payload.is_active)
        await expense.audit(session,actor_id=actor.id,action="platform_staff_command",new={
            "command_id":command["id"],"platform_operator":command["actor"],"telegram_user_id":payload.telegram_user_id},source="platform")
        await session.commit()
    return {"status":"completed","message":"Kullanıcı yetkileri işletmede güncellendi."}


async def synchronize(control, sessions=None):
    if sessions is None:
        from app.db.session import SessionLocal
        sessions=SessionLocal
    pending=await control.call("/internal/commands",{})
    # Each command is a desired staff state, so retry after a lost acknowledgement is safe.
    for command in pending["commands"]:
        try:result=await apply_command(control,sessions,command)
        except ValueError as exc:result={"status":"failed","message":str(exc)[:500]}
        await control.call("/internal/commands/"+command["id"]+"/result",result)
    await control.call("/internal/snapshot",await snapshot(control,sessions))
