"""Daily document checklist and downloadable Z packages; no accounting writes."""
from __future__ import annotations

import calendar
import hashlib
import json
from collections import Counter
from datetime import date, datetime, timezone
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

from sqlalchemy import select

from app.config import settings
from app.core.enums import ReceiptKind, ReceiptStatus
from app.db.models import AuditLog, DailyIncome, Receipt
from app.services import expense, income, report

TERMINAL = {ReceiptStatus.cancelled, ReceiptStatus.rejected}
LABELS = {'ready': 'Tamam', 'review': 'Kontrol bekliyor', 'missing': 'Eksik',
          'closed': 'İşletme kapalı', 'future': 'Henüz gelmedi'}


def month_bounds(month):
    try:
        first = date.fromisoformat(month + '-01')
        if first.strftime('%Y-%m') != month or not 2000 <= first.year <= 2100:
            raise ValueError
    except (ValueError, TypeError):
        raise ValueError('Geçerli bir ay seçin (YYYY-AA).') from None
    last = date(first.year, first.month, calendar.monthrange(first.year, first.month)[1])
    return first, last


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def document_path(receipt):
    root = Path(settings.storage_dir).resolve()
    if not receipt.file_path:
        return None
    for candidate in (Path(receipt.file_path), root / receipt.file_path, root / Path(receipt.file_path).name):
        path = candidate.resolve()
        if path.is_relative_to(root) and path.is_file():
            return path
    return None


async def month_view(session, month):
    first, last = month_bounds(month)
    today = datetime.now(report.TZ).date()
    rows = (await session.execute(select(Receipt, DailyIncome).outerjoin(
        DailyIncome, DailyIncome.receipt_id == Receipt.id).where(
        Receipt.kind == ReceiptKind.income).order_by(Receipt.id))).all()
    logs = (await session.scalars(select(AuditLog).where(AuditLog.action.in_(
        ['closing_day', 'closing_package', 'closing_sent'])).order_by(AuditLog.id))).all()
    day_notes, packages, sent = {}, [], []
    for log in logs:
        data = log.new_value or {}
        if data.get('month') != month:
            continue
        if log.action == 'closing_day':
            day_notes[data['day']] = data
        elif log.action == 'closing_package':
            packages.append({'id': log.id, **data})
        else:
            sent.append(data)
    documents, undated = [], []
    for receipt, record in rows:
        if receipt.status in TERMINAL:
            continue
        day = report.as_local(record.report_date).date().isoformat() if record and record.report_date else None
        if day and day[:7] != month:
            continue
        path = document_path(receipt)
        item = {'id': receipt.id, 'day': day, 'status': receipt.status.value,
                'register': record.register_id if record else None,
                'z_number': record.z_number if record else None,
                'gross': str(record.gross_total) if record and record.gross_total is not None else None,
                'has_file': path is not None, 'file_sha': receipt.file_sha256,
                'file_version': [path.stat().st_size, path.stat().st_mtime_ns] if path else None,
                'identity': income.identity_key(record) if record else None,
                'problems': income.missing_required_fields(receipt, record) if record else ['report_date'],
                'warnings': income.check_consistency(record) if record else [],
                'updated': str(record.updated_at) if record else str(receipt.updated_at)}
        (documents if day else undated).append(item)
    identities = Counter(d['identity'] for d in documents if d['identity'])
    for doc in documents:
        doc['duplicate'] = bool(doc['identity'] and identities[doc['identity']] > 1)
    days = []
    for n in range(1, last.day + 1):
        day = date(first.year, first.month, n)
        key = day.isoformat()
        docs = [d for d in documents if d['day'] == key]
        fingerprint = digest(docs)
        note = day_notes.get(key, {})
        valid = bool(docs) and all(d['status'] == 'approved' and d['has_file'] and
                                   not d['problems'] and not d['duplicate'] for d in docs)
        if day > today:
            status = 'future'
        elif not docs:
            status = 'closed' if note.get('state') == 'closed' else 'missing'
        elif valid and note.get('state') == 'ready' and note.get('fingerprint') == fingerprint:
            status = 'ready'
        else:
            status = 'review'
        days.append({'day': key, 'status': status, 'label': LABELS[status], 'documents': docs,
                     'fingerprint': fingerprint, 'can_complete': valid, 'note': note.get('reason', '')})
    counts = dict(Counter(d['status'] for d in days))
    snapshot = digest({'days': days, 'undated': undated})
    latest = packages[-1] if packages else None
    return {'month': month, 'days': days, 'undated': undated, 'counts': counts,
            'ready': not undated and all(d['status'] in ('ready', 'closed') for d in days),
            'snapshot': snapshot, 'package': latest,
            'package_current': bool(latest and latest['snapshot'] == snapshot),
            'sent': next((x for x in reversed(sent) if latest and x['package_id'] == latest['id']), None)}


async def set_day(session, actor, day, state, reason, fingerprint=None):
    try:
        chosen = date.fromisoformat(day)
    except (ValueError, TypeError):
        raise ValueError('Geçerli bir gün seçin.') from None
    if chosen > datetime.now(report.TZ).date():
        raise ValueError('Gelecek gün kapatılamaz.')
    view = await month_view(session, day[:7])
    entry = next(d for d in view['days'] if d['day'] == day)
    reason = str(reason or '').strip()
    if state == 'closed':
        if entry['documents']:
            raise ValueError('Bu güne ait rapor var; işletme kapalı olarak işaretlenemez.')
        if not 3 <= len(reason) <= 500:
            raise ValueError('Kapalı olma açıklamasını girin (3–500 karakter).')
    elif state == 'ready':
        if not entry['can_complete'] or fingerprint != entry['fingerprint']:
            raise ValueError('Belgeler eksik veya değişmiş. Günü yenileyip kontrol edin.')
    elif state != 'reopen':
        raise ValueError('Geçersiz gün durumu.')
    await expense.audit(session, actor_id=actor.id, action='closing_day', source='panel',
        new={'month': day[:7], 'day': day, 'state': state, 'reason': reason,
             'fingerprint': entry['fingerprint']})
    await session.commit()


def render_package(view, sources):
    """One A4 cover per checklist page, followed by originals in date order."""
    from PIL import Image, ImageDraw, ImageFont, ImageOps
    from pypdf import PdfReader, PdfWriter
    from app.services.bookkeeping import FONT_PATH
    writer = PdfWriter()
    originals, errors = [], []
    for doc, path in sources:
        try:
            content = path.read_bytes()
            if len(content) > 25 * 1024 * 1024:
                raise ValueError('Belge boyutu sınırı aşıldı')
            if content.startswith(b'%PDF'):
                pdf = PdfReader(BytesIO(content))
                if pdf.is_encrypted:
                    raise ValueError('Şifreli PDF')
                if not 1 <= len(pdf.pages) <= 100:
                    raise ValueError('Sayfa sınırı')
                document = content
                ext = 'pdf'
            else:
                with Image.open(BytesIO(content)) as image:
                    ext = {'JPEG': 'jpg', 'PNG': 'png', 'WEBP': 'webp'}.get(image.format, 'jpg')
                    if image.width * image.height > 40_000_000:
                        raise ValueError('Görsel boyutu sınırı')
                    image = ImageOps.exif_transpose(image).convert('RGB')
                    # Long thermal receipts keep their aspect ratio and readable width.
                    output = BytesIO()
                    image.save(output, 'PDF', resolution=150)
                    document = output.getvalue()
            originals.append((f"{doc['day']}_Z_{doc['id']}.{ext}", content, document, doc))
        except Exception:
            errors.append(f"Belge #{doc['id']}: dosya okunamadı; pakete alınmadı.")
    ready = view['ready'] and not errors
    lines = [f"{d['day']}: {d['label']} - {len(d['documents'])} rapor" for d in view['days']]
    included = {doc['id'] for _, _, _, doc in originals}
    for day in view['days']:
        for doc in day['documents']:
            label = 'pakette' if doc['id'] in included else 'PAKET DIŞI - kontrol gerekli'
            lines.append(f"{day['day']} / Belge #{doc['id']}: {label}")
    lines += [f"Tarihi belirsiz belge #{d['id']}: ayı belirlenmeli" for d in view['undated']]
    lines += errors
    for offset in range(0, len(lines), 30):
        page = Image.new('RGB', (1240, 1754), 'white')
        draw = ImageDraw.Draw(page)
        title = ImageFont.truetype(str(FONT_PATH), 34)
        font = ImageFont.truetype(str(FONT_PATH), 24)
        draw.text((60, 60), f"{settings.business_name} - Z raporları / {view['month']}", font=title, fill='black')
        draw.text((60, 125), 'HAZIR PAKET' if ready else 'EKSIK / KONTROL BEKLEYEN PAKET', font=font, fill='black')
        draw.text((60, 170), 'Yalnızca onaylı, kimliği tam ve mükerrer olmayan belgeler içerir.', font=font, fill='black')
        for i, line in enumerate(lines[offset:offset + 30]):
            draw.text((60, 245 + i * 43), line, font=font, fill='black')
        output = BytesIO(); page.save(output, 'PDF', resolution=150)
        writer.append(PdfReader(BytesIO(output.getvalue())))
    for name, content, document, doc in originals:
        writer.append(PdfReader(BytesIO(document)), outline_item=f"{doc['day']} - Z {doc['z_number']} - #{doc['id']}")
    output = BytesIO(); writer.write(output)
    pdf = output.getvalue()
    bundle = BytesIO()
    with ZipFile(bundle, 'w', ZIP_DEFLATED) as archive:
        archive.writestr('Z-raporlari.pdf', pdf)
        archive.writestr('kontrol-listesi.txt', '\n'.join(lines))
        for name, content, _, _ in originals:
            archive.writestr('orijinaller/' + name, content)
    return pdf, bundle.getvalue(), errors, len(originals)


async def make_package(session, actor, month, snapshot, incomplete, fmt):
    import asyncio
    view = await month_view(session, month)
    if snapshot != view['snapshot']:
        raise ValueError('Belgeler değişti. Önizlemeyi yenileyin.')
    if not view['ready'] and not incomplete:
        raise ValueError('Ay henüz tamamlanmadı. Eksik paket seçeneğini kullanın.')
    sources = []
    total_bytes = 0
    for day in view['days']:
        for doc in day['documents']:
            if doc['status'] != 'approved' or doc['duplicate'] or doc['problems'] or not doc['has_file']:
                continue
            receipt = await session.get(Receipt, doc['id'])
            path = document_path(receipt)
            if path:
                total_bytes += path.stat().st_size
                sources.append((doc, path))
    if total_bytes > 200 * 1024 * 1024:
        raise ValueError('Paket 200 MB sınırını aşıyor; belgeleri ayrı indirin.')
    pdf, zipped, errors, count = await asyncio.to_thread(render_package, view, sources)
    if errors and not incomplete:
        raise ValueError('Bazı dosyalar okunamadı. Eksik paket olarak indirin: ' + '; '.join(errors))
    current = await month_view(session, month)
    if current['snapshot'] != snapshot:
        raise ValueError('Hazırlama sırasında belgeler değişti. Önizlemeyi yenileyin.')
    data = pdf if fmt == 'pdf' else zipped
    name = f"Z-{month}-{'hazir' if view['ready'] and not errors else 'eksik'}.{fmt}"
    await expense.audit(session, actor_id=actor.id, action='closing_package', source='panel',
        new={'month': month, 'snapshot': snapshot, 'filename': name, 'sha256': hashlib.sha256(data).hexdigest(),
             'count': count, 'incomplete': not view['ready'] or bool(errors), 'errors': errors})
    await session.commit()
    return data, name
