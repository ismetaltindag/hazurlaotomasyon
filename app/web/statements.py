"""Statement routes are separate from expense mutation routes."""
import asyncio
import logging
from io import BytesIO
from pathlib import Path
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, Request
from fastapi.routing import APIRoute
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from app.db.session import get_session
from app.db.models import BankStatement
from app.services import statements as svc
from app.web import auth

class BoundedUploadRoute(APIRoute):
    def get_route_handler(self):
        handler=super().get_route_handler()
        async def bounded(request):
            if request.method=='POST' and request.url.path.endswith('/api/ekstreler'):
                limit=svc.MAX_BYTES+64*1024
                length=request.headers.get('content-length')
                if length:
                    try:
                        if int(length)>limit: raise HTTPException(413,'Dosya en fazla 8 MB olabilir.')
                    except ValueError: raise HTTPException(400,'Geçersiz istek boyutu.') from None
                receive=request.receive
                consumed=0
                async def limited_receive():
                    nonlocal consumed
                    message=await receive()
                    consumed+=len(message.get('body',b''))
                    if consumed>limit: raise HTTPException(413,'Dosya en fazla 8 MB olabilir.')
                    return message
                request=Request(request.scope,limited_receive)
            return await handler(request)
        return bounded


router=APIRouter(prefix='/api/ekstreler',route_class=BoundedUploadRoute)
logger=logging.getLogger(__name__)


@router.get('')
async def index(session: AsyncSession=Depends(get_session), user=Depends(auth.require_api_user)):
    await svc.authorize(session,user.id)
    rows=(await session.scalars(select(BankStatement).order_by(BankStatement.id.desc()).limit(100))).all()
    return {'items':[{'id':r.id,'kind':r.kind,'account':r.account_label,'date':r.created_at.strftime('%d.%m.%Y')} for r in rows]}


@router.get('/sablon')
async def template(session: AsyncSession=Depends(get_session), user=Depends(auth.require_api_user)):
    from openpyxl import Workbook
    await svc.authorize(session,user.id)
    book=Workbook(); sheet=book.active; sheet.title='Hareketler'; sheet.append(svc.HEADERS)
    for column in ('A','B','C','D','E','F'): sheet.column_dimensions[column].width=24
    sheet.freeze_panes='A2'
    output=BytesIO(); book.save(output)
    return Response(output.getvalue(),media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',headers={'Content-Disposition':'attachment; filename=ekstre-sablonu.xlsx','Cache-Control':'no-store'})


@router.post('')
async def upload(dosya: UploadFile=File(...), tur: str=Form(...), hesap: str=Form(...), session: AsyncSession=Depends(get_session), user=Depends(auth.require_api_user)):
    await svc.authorize(session,user.id)
    try:
        content=bytearray()
        while chunk:=await dosya.read(64*1024):
            if len(content)+len(chunk)>svc.MAX_BYTES: raise HTTPException(413,'Dosya en fazla 8 MB olabilir.')
            content.extend(chunk)
        from app.web.routes import _vision_provider
        provider=_vision_provider() if Path(dosya.filename or '').suffix.lower()=='.pdf' else None
        sid=await asyncio.wait_for(svc.import_file(session,user.id,tur,hesap,dosya.filename or '',bytes(content),provider),timeout=180)
        return {'id':sid}
    except HTTPException: raise
    except ValueError as exc: raise HTTPException(422,str(exc)) from None
    except Exception:
        logger.warning('Ekstre okuma tamamlanamadı',exc_info=True)
        raise HTTPException(422,'Ekstre okunamadı. Dosyayı kontrol edin veya Excel şablonunu kullanın.') from None
    finally: await dosya.close()


@router.get('/{statement_id}')
async def detail(statement_id: int,session: AsyncSession=Depends(get_session),user=Depends(auth.require_api_user)):
    return await svc.detail(session,user.id,statement_id)


@router.get('/{statement_id}/dosya')
async def original(statement_id: int,session: AsyncSession=Depends(get_session),user=Depends(auth.require_api_user)):
    await svc.authorize(session,user.id)
    statement=await session.get(BankStatement,statement_id)
    if not statement: raise HTTPException(404,'Ekstre bulunamadı.')
    path=Path(statement.file_path).resolve()
    root=(Path(svc.settings.storage_dir)/'statements').resolve()
    if not path.is_relative_to(root) or not path.is_file(): raise HTTPException(404,'Dosya bulunamadı.')
    return FileResponse(path,filename=f'ekstre-{statement.id}.{statement.file_type}',headers={'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})


class Decision(BaseModel):
    decision: str
    receipt_id: int | None=None
    note: str=Field(default='',max_length=240)


@router.post('/hareket/{movement_id}/karar')
async def decide(movement_id: int,body: Decision,session: AsyncSession=Depends(get_session),user=Depends(auth.require_api_user)):
    try: await svc.decide(session,user.id,movement_id,body.decision,body.receipt_id,body.note)
    except ValueError as exc: raise HTTPException(422,str(exc)) from None
    return {'ok':True}


@router.post('/hareket/{movement_id}/geri-al')
async def undo(movement_id: int,session: AsyncSession=Depends(get_session),user=Depends(auth.require_api_user)):
    await svc.undo(session,user.id,movement_id)
    return {'ok':True}
