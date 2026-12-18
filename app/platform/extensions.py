"""Business customization, operations and strictly scoped support access."""
from __future__ import annotations

import io
import json
import secrets
import time
import uuid
import warnings
from typing import Literal

from fastapi import Depends, File, HTTPException, Response, UploadFile
from PIL import Image, UnidentifiedImageError
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update

from .models import (BusinessProfile, Plan, PlanPolicy, TenantSnapshot, TenantCommand,
                     SupportEntry, SupportGrant, Operator)
from .policy import Profile, PackagePolicy, MODULES, CARDS, PAGES, PAGE_MODULE, effective
from .security import digest


def timestamp(): return int(time.time())


class ProfileWrite(Profile):
    revision: int = Field(ge=1)


class StaffChange(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    telegram_user_id: int = Field(gt=0, le=9_223_372_036_854_775_807)
    name: str = Field(min_length=2, max_length=128)
    role: Literal["admin","manager","staff"]
    is_active: bool = True


class EntryInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    kind: Literal["note","ticket","announcement"]
    title: str = Field(min_length=2, max_length=160)
    body: str = Field(min_length=2, max_length=4000)


class EntryStatus(BaseModel):
    status: Literal["open","resolved","archived"]


class GrantInput(BaseModel):
    reason: str = Field(min_length=8, max_length=400)
    minutes: int = Field(default=10, ge=1, le=15)


class TokenInput(BaseModel):
    token: str = Field(min_length=30, max_length=128)


class SupportCheck(TokenInput):
    path: str = Field(max_length=200, pattern=r"^/panel(?:/[^?#\r\n]*)?$")


class PersonSnapshot(BaseModel):
    telegram_user_id: int
    name: str = Field(max_length=128)
    role: Literal["admin","manager","staff"]
    is_active: bool


class LoginSnapshot(BaseModel):
    name: str = Field(max_length=128)
    at: int
    method: str = Field(max_length=32)


class SnapshotInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    documents_month: int = Field(ge=0)
    month: str = Field(pattern=r"^\d{4}-\d{2}$")
    storage_bytes: int | None = Field(ge=0)
    active_users: int = Field(ge=0)
    active_users_30d: int = Field(ge=0)
    users: list[PersonSnapshot] = Field(max_length=2000)
    users_truncated: bool = False
    logins: list[LoginSnapshot] = Field(default_factory=list,max_length=30)
    bot_username: str = Field(max_length=80)
    panel_url: str = Field(max_length=255)
    backup: dict | None = None


class CommandResult(BaseModel):
    status: Literal["completed","failed"]
    message: str = Field(max_length=500)


class BackupInput(BaseModel):
    status: Literal["success","failed"]
    completed_at: int = Field(gt=0)
    label: str = Field(max_length=160)
    offsite: bool = False


class TicketInput(BaseModel):
    title: str = Field(min_length=2,max_length=160)
    body: str = Field(min_length=2,max_length=4000)
    actor: str = Field(min_length=1,max_length=128)


async def settings_for(session, business):
    row = await session.get(BusinessProfile, business.id)
    plan_row = await session.get(PlanPolicy, business.plan_code)
    profile = Profile.model_validate_json(row.settings_json) if row else Profile()
    plan = PackagePolicy.model_validate_json(plan_row.settings_json) if plan_row else PackagePolicy()
    result = effective(profile, plan)
    result["display_name"] = result["display_name"] or business.name
    result["logo_version"] = row.logo_version if row and row.logo else 0
    result["revision"] = row.revision if row else 1
    announcements = (await session.scalars(select(SupportEntry).where(
        SupportEntry.business_id==business.id, SupportEntry.kind=="announcement", SupportEntry.status=="open"
    ).order_by(SupportEntry.id.desc()).limit(10))).all()
    result["announcements"] = [{"id":e.id,"title":e.title,"body":e.body} for e in announcements]
    return result


def entry_dict(row):
    return {key:getattr(row,key) for key in ("id","kind","title","body","status","actor","created_at")}


def register(application, *, db, operator, integration, get_business, record, allowed):
    @application.get("/platform/api/catalog")
    async def catalog(person=Depends(operator)):
        return {"modules":MODULES,"cards":CARDS,"pages":PAGES,"page_modules":PAGE_MODULE}

    @application.get("/platform/api/businesses/{business_id}/detail")
    async def detail(business_id:int,person=Depends(operator),session=Depends(db)):
        business=await get_business(session,business_id)
        row=await session.get(BusinessProfile,business_id)
        snapshot=await session.get(TenantSnapshot,business_id)
        entries=(await session.scalars(select(SupportEntry).where(SupportEntry.business_id==business_id).order_by(SupportEntry.id.desc()).limit(100))).all()
        commands=(await session.scalars(select(TenantCommand).where(TenantCommand.business_id==business_id).order_by(TenantCommand.created_at.desc()).limit(30))).all()
        grants=(await session.scalars(select(SupportGrant).where(SupportGrant.business_id==business_id).order_by(SupportGrant.expires_at.desc()).limit(20))).all()
        return {"profile":Profile.model_validate_json(row.settings_json).model_dump() if row else Profile().model_dump(),
                "revision":row.revision if row else 1,"effective":await settings_for(session,business),
                "snapshot":json.loads(snapshot.payload) if snapshot else None,"snapshot_at":snapshot.received_at if snapshot else None,
                "backup":json.loads(snapshot.backup_json) if snapshot and snapshot.backup_json else None,
                "entries":[entry_dict(e) for e in entries],
                "commands":[{"id":c.id,"payload":json.loads(c.payload),"status":"expired" if c.status=="pending" and c.expires_at<=timestamp() else c.status,"result":c.result,"created_at":c.created_at} for c in commands],
                "grants":[{"id":g.id,"reason":g.reason,"expires_at":g.expires_at,"used_at":g.used_at,"revoked_at":g.revoked_at} for g in grants]}

    @application.put("/platform/api/businesses/{business_id}/profile")
    async def save_profile(business_id:int,payload:ProfileWrite,person=Depends(operator),session=Depends(db)):
        await get_business(session,business_id)
        row=await session.get(BusinessProfile,business_id)
        data=payload.model_dump(exclude={"revision"})
        if row is None:
            if payload.revision!=1: raise HTTPException(409,"Ayarlar değişti. Yenileyin.")
            row=BusinessProfile(business_id=business_id,settings_json=json.dumps(data),revision=2)
            session.add(row)
        else:
            changed=await session.execute(update(BusinessProfile).where(BusinessProfile.business_id==business_id,BusinessProfile.revision==payload.revision).values(settings_json=json.dumps(data),revision=payload.revision+1))
            if changed.rowcount!=1:raise HTTPException(409,"Ayarlar başka bir oturumda değişti. Yenileyin.")
        record(session,person.email,"profile_updated",business_id,json.dumps(data,ensure_ascii=False))
        await session.commit()
        return {"ok":True,"revision":payload.revision+1}

    @application.put("/platform/api/plans/{code}/policy")
    async def plan_policy(code:str,payload:PackagePolicy,person=Depends(operator),session=Depends(db)):
        if not await session.get(Plan,code):raise HTTPException(404,"Paket bulunamadı.")
        row=await session.get(PlanPolicy,code)
        if row is None:row=PlanPolicy(plan_code=code);session.add(row)
        row.settings_json=payload.model_dump_json()
        record(session,person.email,"plan_policy_updated",detail=code+": "+row.settings_json)
        await session.commit()
        return {"ok":True}

    @application.get("/platform/api/plans/{code}/policy")
    async def get_plan_policy(code:str,person=Depends(operator),session=Depends(db)):
        if not await session.get(Plan,code):raise HTTPException(404,"Paket bulunamadı.")
        row=await session.get(PlanPolicy,code)
        return PackagePolicy.model_validate_json(row.settings_json).model_dump() if row else PackagePolicy().model_dump()

    async def logo_row(session,business_id):
        row=await session.get(BusinessProfile,business_id)
        if row is None:
            row=BusinessProfile(business_id=business_id)
            session.add(row)
            await session.flush()
        return row

    @application.post("/platform/api/businesses/{business_id}/logo")
    async def upload_logo(business_id:int,file:UploadFile=File(...),person=Depends(operator),session=Depends(db)):
        await get_business(session,business_id)
        raw=await file.read(2*1024*1024+1)
        if len(raw)>2*1024*1024:raise HTTPException(413,"Logo en fazla 2 MB olabilir.")
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error",Image.DecompressionBombWarning)
                with Image.open(io.BytesIO(raw)) as source:
                    if source.format not in {"PNG","JPEG","WEBP"} or source.width*source.height>16_000_000:
                        raise ValueError()
                    picture=source.convert("RGBA")
                    picture.thumbnail((768,768))
                    output=io.BytesIO();picture.save(output,format="PNG")
        except (UnidentifiedImageError,ValueError,OSError,Image.DecompressionBombError,Image.DecompressionBombWarning):
            raise HTTPException(422,"Geçerli PNG, JPG veya WebP logo yükleyin (en fazla 16 megapiksel).") from None
        await logo_row(session,business_id)
        await session.execute(update(BusinessProfile).where(BusinessProfile.business_id==business_id).values(
            logo=output.getvalue(),logo_version=BusinessProfile.logo_version+1,revision=BusinessProfile.revision+1))
        record(session,person.email,"logo_uploaded",business_id)
        await session.commit()
        return {"ok":True}

    async def logo_response(session,business_id):
        row=await session.get(BusinessProfile,business_id)
        if not row or not row.logo:raise HTTPException(404,"Logo yok.")
        return Response(row.logo,media_type="image/png",headers={"Cache-Control":"no-store","X-Content-Type-Options":"nosniff"})

    @application.get("/platform/api/businesses/{business_id}/logo")
    async def read_logo(business_id:int,person=Depends(operator),session=Depends(db)):
        await get_business(session,business_id)
        return await logo_response(session,business_id)

    @application.delete("/platform/api/businesses/{business_id}/logo")
    async def delete_logo(business_id:int,person=Depends(operator),session=Depends(db)):
        await get_business(session,business_id)
        await session.execute(update(BusinessProfile).where(BusinessProfile.business_id==business_id).values(
            logo=None,logo_version=BusinessProfile.logo_version+1,revision=BusinessProfile.revision+1))
        record(session,person.email,"logo_removed",business_id);await session.commit()
        return {"ok":True}

    @application.post("/internal/logo")
    async def tenant_logo(business=Depends(integration),session=Depends(db)):
        return await logo_response(session,business.id)

    @application.post("/platform/api/businesses/{business_id}/users",status_code=202)
    async def change_user(business_id:int,payload:StaffChange,person=Depends(operator),session=Depends(db)):
        business=await get_business(session,business_id)
        if not business.database_identity:raise HTTPException(409,"Önce işletme bağlantısını kurun.")
        command=TenantCommand(id=str(uuid.uuid4()),business_id=business_id,actor=person.email,
            payload=payload.model_dump_json(),created_at=timestamp(),expires_at=timestamp()+900)
        session.add(command)
        record(session,person.email,"user_change_requested",business_id,payload.model_dump_json())
        await session.commit()
        return {"id":command.id,"status":"pending"}

    @application.post("/internal/commands")
    async def commands(business=Depends(integration),session=Depends(db)):
        rows=(await session.scalars(select(TenantCommand).where(TenantCommand.business_id==business.id,
            TenantCommand.status=="pending",TenantCommand.expires_at>timestamp()).order_by(TenantCommand.created_at).limit(20))).all()
        return {"commands":[{"id":c.id,"payload":json.loads(c.payload),"actor":c.actor} for c in rows]}

    @application.post("/internal/commands/{command_id}/result")
    async def command_result(command_id:str,payload:CommandResult,business=Depends(integration),session=Depends(db)):
        row=await session.get(TenantCommand,command_id)
        if not row or row.business_id!=business.id:raise HTTPException(404,"İşlem bulunamadı.")
        if row.status=="pending":
            row.status,row.result=payload.status,payload.message
            record(session,"business:"+business.slug,"user_change_"+payload.status,business.id,command_id+": "+payload.message)
            await session.commit()
        return {"ok":True}

    @application.post("/internal/snapshot")
    async def snapshot(payload:SnapshotInput,business=Depends(integration),session=Depends(db)):
        row=await session.get(TenantSnapshot,business.id)
        if row is None:row=TenantSnapshot(business_id=business.id);session.add(row)
        row.payload=payload.model_dump_json(exclude={"backup"});row.received_at=timestamp()
        if payload.backup is not None:
            try: backup=BackupInput.model_validate(payload.backup)
            except ValueError:raise HTTPException(422,"Yedek bildirimi geçersiz.") from None
            if backup.completed_at>timestamp()+60:raise HTTPException(422,"Yedek tarihi gelecekte olamaz.")
            row.backup_json=backup.model_dump_json()
        await session.commit();return {"ok":True}

    @application.post("/platform/api/businesses/{business_id}/entries",status_code=201)
    async def create_entry(business_id:int,payload:EntryInput,person=Depends(operator),session=Depends(db)):
        await get_business(session,business_id)
        row=SupportEntry(business_id=business_id,**payload.model_dump(),actor=person.email,created_at=timestamp())
        session.add(row);record(session,person.email,payload.kind+"_created",business_id,payload.title)
        await session.commit();return entry_dict(row)

    @application.patch("/platform/api/businesses/{business_id}/entries/{entry_id}")
    async def change_entry(business_id:int,entry_id:int,payload:EntryStatus,person=Depends(operator),session=Depends(db)):
        row=await session.get(SupportEntry,entry_id)
        if not row or row.business_id!=business_id:raise HTTPException(404,"Kayıt bulunamadı.")
        row.status=payload.status;record(session,person.email,"support_status_changed",business_id,f"{entry_id}: {payload.status}")
        await session.commit();return entry_dict(row)

    @application.post("/internal/tickets")
    async def ticket(payload:TicketInput,business=Depends(integration),session=Depends(db)):
        row=SupportEntry(business_id=business.id,kind="ticket",title=payload.title,body=payload.body,
                         actor=payload.actor,created_at=timestamp())
        session.add(row);record(session,"business:"+business.slug,"ticket_created",business.id,payload.title)
        await session.commit();return {"id":row.id}

    @application.post("/internal/tickets/list")
    async def tickets(business=Depends(integration),session=Depends(db)):
        rows=(await session.scalars(select(SupportEntry).where(SupportEntry.business_id==business.id,
            SupportEntry.kind=="ticket").order_by(SupportEntry.id.desc()).limit(50))).all()
        return {"tickets":[entry_dict(e) for e in rows]}

    @application.post("/platform/api/businesses/{business_id}/support-access")
    async def support_access(business_id:int,payload:GrantInput,person=Depends(operator),session=Depends(db)):
        business=await get_business(session,business_id)
        if not business.database_identity or not business.panel_url or not allowed(business):
            raise HTTPException(409,"İşletme bağlı ve erişime açık olmalı.")
        token=secrets.token_urlsafe(40)
        row=SupportGrant(id=str(uuid.uuid4()),business_id=business_id,operator_id=person.id,token_hash=digest(token),
                         reason=payload.reason,expires_at=timestamp()+payload.minutes*60)
        session.add(row);record(session,person.email,"support_access_issued",business_id,payload.reason)
        await session.commit()
        return {"id":row.id,"url":business.panel_url+"/panel/platform/support#token="+token,"expires_at":row.expires_at}

    @application.delete("/platform/api/businesses/{business_id}/support-access/{grant_id}")
    async def revoke_access(business_id:int,grant_id:str,person=Depends(operator),session=Depends(db)):
        row=await session.get(SupportGrant,grant_id)
        if not row or row.business_id!=business_id:raise HTTPException(404,"Oturum bulunamadı.")
        row.revoked_at=timestamp();record(session,person.email,"support_access_revoked",business_id,grant_id)
        await session.commit();return {"ok":True}

    async def valid_grant(session,business,query):
        row=await session.scalar(query)
        person=await session.get(Operator,row.operator_id) if row else None
        if not row or row.business_id!=business.id or row.expires_at<=timestamp() or row.revoked_at or not person or not person.active or not allowed(business):
            raise HTTPException(403,"Destek oturumu geçersiz veya süresi dolmuş.")
        return row,person

    @application.post("/internal/support/redeem")
    async def redeem_support(payload:TokenInput,business=Depends(integration),session=Depends(db)):
        row,person=await valid_grant(session,business,select(SupportGrant).where(SupportGrant.token_hash==digest(payload.token)))
        token=secrets.token_urlsafe(40)
        result=await session.execute(update(SupportGrant).where(SupportGrant.id==row.id,SupportGrant.used_at.is_(None),
            SupportGrant.revoked_at.is_(None)).values(used_at=timestamp(),session_hash=digest(token)))
        if result.rowcount!=1:raise HTTPException(410,"Destek bağlantısı zaten kullanılmış.")
        record(session,person.email,"support_access_started",business.id,row.reason)
        await session.commit();return {"token":token,"expires_at":row.expires_at,"operator":person.name}

    @application.post("/internal/support/check")
    async def check_support(payload:SupportCheck,business=Depends(integration),session=Depends(db)):
        row,person=await valid_grant(session,business,select(SupportGrant).where(SupportGrant.session_hash==digest(payload.token)))
        record(session,person.email,"support_view",business.id,json.dumps({"grant":row.id,"path":payload.path}))
        await session.commit();return {"grant_id":row.id,"operator":person.name,"expires_at":row.expires_at}

    @application.post("/internal/support/end")
    async def end_support(payload:TokenInput,business=Depends(integration),session=Depends(db)):
        row=await session.scalar(select(SupportGrant).where(SupportGrant.session_hash==digest(payload.token),SupportGrant.business_id==business.id))
        if row and not row.revoked_at:
            row.revoked_at=timestamp()
            record(session,"business:"+business.slug,"support_access_ended",business.id,row.id)
            await session.commit()
        return {"ok":True}
