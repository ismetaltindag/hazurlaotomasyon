from fastapi import APIRouter,Depends,HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel,Field

from app.db.session import get_session
from app.services import z_review,income
from app.web import auth

router=APIRouter()


class Selection(BaseModel):
    id:int=Field(gt=0)
    fingerprint:str=Field(min_length=64,max_length=64)


class Batch(BaseModel):
    items:list[Selection]=Field(min_length=1,max_length=500)


@router.get('/api/gunsonu/kontrol')
async def preview(session=Depends(get_session),user=Depends(auth.require_api_user)):
    return JSONResponse(await z_review.preview(session),headers={'Cache-Control':'no-store'})


@router.post('/api/gunsonu/toplu-onay')
async def approve(body:Batch,session=Depends(get_session),user=Depends(auth.require_api_user)):
    actor=await auth.require_personnel(session,user)
    try:
        result=await z_review.approve_batch(session,actor,[i.model_dump() for i in body.items])
    except (ValueError,income.ReclassifyError) as exc:
        raise HTTPException(409,str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(403,str(exc)) from exc
    from app.web.routes import _sync_sheets
    notes=[]
    for receipt_id in result['approved_ids']:
        try:
            note=await _sync_sheets(session,receipt_id)
            if note and note not in notes:notes.append(note)
        except Exception:
            notes.append('Onaylar kaydedildi; Google Sheets eşitlemesi tekrar denenmeli.')
            break
    return {'ok':True,**result,'notes':notes}
