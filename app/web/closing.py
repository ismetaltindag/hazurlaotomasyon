"""Authenticated browser workflow for daily Z documents."""
import asyncio
from datetime import datetime
from io import BytesIO

from fastapi import APIRouter, Depends, HTTPException, UploadFile, File
from fastapi.responses import JSONResponse, Response, FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.core.enums import ReceiptStatus
from app.db.models import AuditLog, Receipt, DailyIncome
from app.db.session import get_session
from app.services import closing, expense, income, duplicate, report
from app.vision.schema_income import INCOME_PROFILE
from app.web import auth

router = APIRouter()
from app.web.z_review import router as review_router
router.include_router(review_router)


@router.get('/api/gunsonu/{receipt_id}/indir')
async def download(receipt_id: int, session=Depends(get_session), user=Depends(auth.require_api_user)):
    from app.core.enums import ReceiptKind
    receipt = await session.get(Receipt, receipt_id)
    if receipt is None or receipt.kind != ReceiptKind.income:
        raise HTTPException(404, 'Z raporu bulunamadı.')
    path = closing.document_path(receipt)
    if path is None:
        raise HTTPException(404, 'Z raporunun dosyası bulunamadı.')
    record = await session.scalar(select(DailyIncome).where(DailyIncome.receipt_id == receipt_id))
    day = report.as_local(record.report_date).date().isoformat() if record and record.report_date else 'tarihsiz'
    suffix = {'image/jpeg': 'jpg', 'image/png': 'png', 'image/webp': 'webp', 'application/pdf': 'pdf'}.get(receipt.mime_type, 'bin')
    return FileResponse(path, media_type=receipt.mime_type or 'application/octet-stream',
        filename=f'Z-raporu-{day}-{receipt.id}.{suffix}',
        headers={'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'})


class DayChange(BaseModel):
    day: str
    state: str
    reason: str = Field(default='', max_length=500)
    fingerprint: str | None = None


class PackageRequest(BaseModel):
    month: str
    snapshot: str
    incomplete: bool = False
    format: str = 'zip'


class SentRequest(BaseModel):
    month: str
    package_id: int
    recipient: str = Field(min_length=2, max_length=120)


class CancelRequest(BaseModel):
    reason: str = Field(min_length=3, max_length=500)


@router.post('/api/gunsonu/{receipt_id}/iptal')
async def cancel(receipt_id: int, body: CancelRequest, session=Depends(get_session), user=Depends(auth.require_api_user)):
    from app.core.enums import ReceiptKind
    actor = await auth.require_personnel(session, user)
    if len(body.reason.strip()) < 3:
        raise HTTPException(422, 'İptal gerekçesini yazın.')
    receipt = await session.scalar(select(Receipt).where(Receipt.id == receipt_id).with_for_update())
    if not receipt or receipt.kind != ReceiptKind.income:
        raise HTTPException(404, 'Gün sonu belgesi bulunamadı.')
    if receipt.status == ReceiptStatus.cancelled:
        return {'ok': True}
    previous = receipt.status.value
    receipt.status = ReceiptStatus.cancelled
    record = await session.scalar(select(DailyIncome).where(DailyIncome.receipt_id == receipt_id).with_for_update())
    if record:
        record.approved_identity = None
    await expense.audit(session, actor_id=actor.id, action='cancel_receipt', receipt_id=receipt_id,
        old={'status': previous}, new={'status': 'cancelled', 'reason': body.reason.strip()}, source='panel')
    await session.commit()
    return {'ok': True}


@router.get('/api/gunsonu/ay')
async def month(month: str, session=Depends(get_session), user=Depends(auth.require_api_user)):
    try:
        return JSONResponse(await closing.month_view(session, month), headers={'Cache-Control': 'no-store'})
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post('/api/gunsonu/gun')
async def day(body: DayChange, session=Depends(get_session), user=Depends(auth.require_api_user)):
    actor = await auth.require_personnel(session, user)
    try:
        await closing.set_day(session, actor, body.day, body.state, body.reason, body.fingerprint)
        return {'ok': True}
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post('/api/gunsonu/paket')
async def package(body: PackageRequest, session=Depends(get_session), user=Depends(auth.require_api_user)):
    actor = await auth.require_personnel(session, user)
    if body.format not in ('pdf', 'zip'):
        raise HTTPException(422, 'PDF veya ZIP seçin.')
    try:
        data, name = await closing.make_package(session, actor, body.month, body.snapshot, body.incomplete, body.format)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return Response(data, media_type='application/pdf' if body.format == 'pdf' else 'application/zip',
                    headers={'Content-Disposition': f'attachment; filename="{name}"', 'Cache-Control': 'no-store'})


@router.post('/api/gunsonu/gonderildi')
async def sent(body: SentRequest, session=Depends(get_session), user=Depends(auth.require_api_user)):
    actor = await auth.require_personnel(session, user)
    try:
        view = await closing.month_view(session, body.month)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    if not view['package_current'] or view['package']['id'] != body.package_id:
        raise HTTPException(409, 'Paket güncel değil. Önce yeni paket hazırlayın.')
    await expense.audit(session, actor_id=actor.id, action='closing_sent', source='panel',
        new={'month': body.month, 'package_id': body.package_id, 'recipient': body.recipient.strip(),
             'at': datetime.now(report.TZ).isoformat()})
    await session.commit()
    return {'ok': True, 'message': 'Gönderim beyanınız kaydedildi. Sistem mesaj göndermedi.'}


def validate_image(content):
    from PIL import Image
    try:
        with Image.open(BytesIO(content)) as image:
            if image.format not in ('JPEG', 'PNG', 'WEBP') or image.width * image.height > 40_000_000:
                raise ValueError
            mime = {'JPEG': 'image/jpeg', 'PNG': 'image/png', 'WEBP': 'image/webp'}[image.format]
            image.verify()
        return mime
    except Exception:
        raise HTTPException(422, 'Geçerli bir JPG, PNG veya WebP fotoğrafı seçin (en fazla 40 megapiksel).') from None


@router.post('/api/gunsonu/yukle')
async def upload(dosya: UploadFile = File(...), session=Depends(get_session), user=Depends(auth.require_api_user)):
    actor = await auth.require_personnel(session, user)
    content = await dosya.read(15 * 1024 * 1024 + 1)
    await dosya.close()
    if len(content) > 15 * 1024 * 1024:
        raise HTTPException(413, 'Fotoğraf 15 MB sınırını aşıyor.')
    mime = await asyncio.to_thread(validate_image, content)
    # Exact duplicates return the existing document; visual similarity is advisory.
    exact = await expense.find_duplicate(session, duplicate.sha256(content), None)
    if exact:
        return {'receipt_id': exact.id, 'duplicate': True, 'message': 'Bu fotoğraf zaten kayıtlı; mevcut belge açıldı.'}
    similar = await expense.find_duplicate(session, '', duplicate.perceptual_hash(content))
    receipt = await income.create_receipt(session, actor, content, mime)
    receipt.status = ReceiptStatus.processing
    await session.commit()
    return await extract_uploaded(session, actor.id, user, receipt, content, mime, similar.id if similar else None)


@router.post('/api/gunsonu/{receipt_id}/yeniden-oku')
async def retry(receipt_id: int, session=Depends(get_session), user=Depends(auth.require_api_user)):
    from app.core.enums import ReceiptKind
    actor = await auth.require_personnel(session, user)
    receipt = await session.scalar(select(Receipt).where(Receipt.id == receipt_id).with_for_update())
    if not receipt or receipt.kind != ReceiptKind.income:
        raise HTTPException(404, 'Gün sonu belgesi bulunamadı.')
    if receipt.status not in (ReceiptStatus.processing_failed, ReceiptStatus.quality_check_failed):
        raise HTTPException(409, 'Bu belge zaten işlenmiş veya işleniyor. Ekranı yenileyin.')
    stored = expense.stored_file(receipt)
    if not stored:
        raise HTTPException(409, 'Fotoğraf bulunamadı; yeniden yükleyin.')
    receipt.status = ReceiptStatus.processing
    await session.commit()
    return await extract_uploaded(session, actor.id, user, receipt, *stored)


async def extract_uploaded(session, actor_id, user, receipt, content, mime, similar_id=None):
    rid = receipt.id
    try:
        from app.web.routes import _vision_provider
        result = await asyncio.wait_for(_vision_provider().extract(content=content, mime_type=mime,
                                        profile=INCOME_PROFILE), timeout=150)
        await auth.require_personnel(session, user)
        draft = await income.apply_extraction(session, receipt, result)
        return {'receipt_id': rid, 'message': income.draft_text(draft),
                'similar_receipt_id': similar_id}
    except Exception:
        await session.rollback()
        current = await session.scalar(select(Receipt).where(Receipt.id == rid).with_for_update())
        if current and current.status == ReceiptStatus.processing:
            current.status = ReceiptStatus.processing_failed
            await expense.audit(session, actor_id=actor_id, action='closing_upload_failed', receipt_id=rid,
                                source='panel', new={'message': 'Otomatik okuma tamamlanamadı.'})
            await session.commit()
        return JSONResponse({'receipt_id': rid, 'message': 'Fotoğraf saklandı; otomatik okuma tamamlanamadı. Tarihi belirsiz belgeler alanından yeniden okumayı deneyin.'}, status_code=202)
