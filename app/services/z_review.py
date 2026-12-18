"""Explicit preview and atomic approval of eligible daily reports."""
from collections import Counter
from datetime import datetime
from decimal import Decimal

from sqlalchemy import select

from app.core.enums import ReceiptKind, ReceiptStatus, Role
from app.db.models import Receipt, DailyIncome
from app.services import closing, income, expense, report

FIELD_LABELS={'report_date':'rapor tarihi','register_id':'kasa kimliği','z_number':'Z numarası','gross_total':'ciro'}


async def preview(session):
    rows=(await session.execute(select(Receipt,DailyIncome).outerjoin(DailyIncome,DailyIncome.receipt_id==Receipt.id)
        .where(Receipt.kind==ReceiptKind.income,Receipt.status.not_in([ReceiptStatus.cancelled,ReceiptStatus.rejected]))
        .order_by(Receipt.id).execution_options(populate_existing=True))).all()
    identities={}
    for r,d in rows:
        try:identities[r.id]=income.identity_key(d) if d else None
        except income.ReclassifyError:identities[r.id]=None
    counts=Counter(k for k in identities.values() if k)
    items=[]
    for r,d in rows:
        if r.status==ReceiptStatus.approved:continue
        reasons=[]
        if r.status!=ReceiptStatus.pending_approval:reasons.append('Henüz onaya hazır değil.')
        if not d:reasons.append('Rapor bilgileri okunamadı.')
        else:
            missing=income.missing_required_fields(r,d)
            if missing:reasons.append('Eksik / şüpheli alan: '+', '.join(FIELD_LABELS.get(f,f) for f in missing))
            reasons.extend(income.check_consistency(d))
            if d.gross_total is not None and d.gross_total<0:reasons.append('Ciro negatif olamaz.')
            if d.report_date and report.as_local(d.report_date).date()>datetime.now(report.TZ).date():
                reasons.append('Rapor tarihi gelecekte.')
        if not income.is_daily_report(r.raw_extraction or {}):reasons.append('Belgenin Z raporu olduğu doğrulanmalı.')
        key=identities[r.id]
        if not key:reasons.append('Tarih, kasa veya Z kimliği tamamlanmalı.')
        elif counts[key]>1:reasons.append('Aynı tarih, kasa ve Z numarasıyla başka kayıt var.')
        if any(income._low_confidence(r,key) for key in (r.field_confidence or {})):
            reasons.append('Şüpheli okunan alanları tek tek kontrol edin.')
        path=closing.document_path(r)
        if not path:reasons.append('Kaynak dosya bulunamadı.')
        fields={key:str(getattr(d,key)) for key in ['report_date','register_id','z_number','gross_total','subtotal','vat_total',
            'cash_total','card_total','meal_card_total','other_total','ticket_count']} if d else {}
        fingerprint=closing.digest({'id':r.id,'status':r.status.value,'fields':fields,'confidence':r.field_confidence,
            'raw':r.raw_extraction,'file_sha':r.file_sha256,'file': [path.stat().st_size,path.stat().st_mtime_ns] if path else None})
        items.append({'id':r.id,'date':report.as_local(d.report_date).date().isoformat() if d and d.report_date else None,
            'register':d.register_id if d else None,'z_number':d.z_number if d else None,
            'gross':str(d.gross_total) if d and d.gross_total is not None else None,'status':r.status.value,
            'eligible':not reasons,'reasons':list(dict.fromkeys(reasons)),'fingerprint':fingerprint})
    eligible=[i for i in items if i['eligible']]
    return {'items':items,'count':len(items),'eligible_count':len(eligible),
            'eligible_gross':str(sum((Decimal(i['gross']) for i in eligible),Decimal(0)))}


async def approve_batch(session, actor, selected):
    if not actor.is_active or actor.role not in (Role.admin,Role.manager):
        raise PermissionError('Yönetici yetkisi gerekiyor.')
    ids=[item['id'] for item in selected]
    if not ids or len(ids)!=len(set(ids)) or len(ids)>500:
        raise ValueError('1–500 farklı Z raporu seçin.')
    try:
        locked=(await session.scalars(select(Receipt).where(Receipt.id.in_(ids)).order_by(Receipt.id)
            .with_for_update().execution_options(populate_existing=True))).all()
        await session.execute(select(DailyIncome).where(DailyIncome.receipt_id.in_(ids)).order_by(DailyIncome.receipt_id).with_for_update())
        current={r['id']:r for r in (await preview(session))['items']}
        for item in selected:
            row=current.get(item['id'])
            if not row or not row['eligible'] or row['fingerprint']!=item['fingerprint']:
                raise ValueError('Raporlar değişti veya onaya uygun değil. Hiçbiri onaylanmadı; listeyi yenileyin.')
        total=sum((Decimal(current[i]['gross']) for i in ids),Decimal(0))
        for receipt in locked:
            await income.approve(session,receipt,actor,commit=False)
        await expense.audit(session,actor_id=actor.id,action='bulk_approve_income',source='panel',
            new={'receipt_ids':sorted(ids),'count':len(ids),'gross_total':str(total)})
        await session.commit()
        return {'approved_ids':sorted(ids),'count':len(ids),'gross_total':str(total)}
    except Exception:
        await session.rollback()
        raise
