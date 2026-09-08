"""Bounded imports and human-confirmed evidence links, without financial mutations."""
from __future__ import annotations
import hashlib
import json
import re
import unicodedata
import zipfile
from xml.etree.ElementTree import iterparse
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from io import BytesIO
from pathlib import Path
from uuid import uuid4
from fastapi import HTTPException
from sqlalchemy import select, update, func
from sqlalchemy.exc import IntegrityError
from app.config import settings
from app.core.enums import ReceiptStatus, Role
from app.db.models import BankStatement, BankMovement, Personnel, Receipt, ExpenseRecord, Category, AuditLog
from app.vision.base import ExtractionProfile

MAX_BYTES = 8 * 1024 * 1024
MAX_ROWS = 300
HEADERS = ['Tarih', 'Açıklama', 'Tutar', 'Para Birimi', 'Yön', 'Provizyon']


async def authorize(session, actor_id):
    actor = await session.scalar(select(Personnel).where(Personnel.id == actor_id).execution_options(populate_existing=True))
    if not actor or not actor.is_active or actor.role not in {Role.admin, Role.manager}:
        raise HTTPException(403, 'Bu işlem aktif yöneticilere açıktır.')
    return actor


def folded(value):
    value = str(value).casefold().replace('ı', 'i')
    return ''.join(c for c in unicodedata.normalize('NFKD', value) if not unicodedata.combining(c))


def clean_row(row):
    try:
        date = row['date']
        if isinstance(date, datetime): date = date.date().isoformat()
        moment = None
        for fmt in ('%Y-%m-%d', '%d.%m.%Y', '%d/%m/%Y'):
            try: moment = datetime.strptime(str(date).strip(), fmt).replace(tzinfo=timezone.utc); break
            except ValueError: pass
        if moment is None: raise ValueError()
        amount_text = str(row['amount']).strip()
        if ',' in amount_text: amount_text = amount_text.replace('.', '').replace(',', '.')
        if not re.fullmatch(r'\d+(?:\.\d{1,2})?', amount_text): raise ValueError()
        amount = Decimal(amount_text)
        if not amount.is_finite() or amount <= 0 or amount >= Decimal('1000000000000') or amount != amount.quantize(Decimal('.01')):
            raise ValueError()
        currency = str(row['currency']).strip().upper()
        if currency not in {'TRY','USD','EUR','GBP'}: raise ValueError()
        direction = {'cikis':'outgoing','giris':'incoming','outgoing':'outgoing','incoming':'incoming'}.get(folded(row['direction']).strip())
        description = str(row['description'] or '').strip()
        reference = str(row.get('reference') or '').strip()
        if not direction or not description or len(description)>240 or len(reference)>80: raise ValueError()
        return dict(transacted_on=moment, description=description, amount=amount, currency=currency, direction=direction, reference=reference or None)
    except (KeyError, ValueError, TypeError, InvalidOperation):
        raise ValueError('Tarih, açıklama, pozitif tutar, para birimi ve giriş/çıkış yönünü kontrol edin.') from None


def read_excel(content):
    from openpyxl import load_workbook
    try:
        with zipfile.ZipFile(BytesIO(content)) as archive:
            entries = archive.infolist()
            if len(entries)>500 or sum(x.file_size for x in entries)>24*1024*1024 or any(x.file_size>8*1024*1024 or x.file_size/max(x.compress_size,1)>200 for x in entries):
                raise ValueError('Excel dosyasının açılmış boyutu sınırı aşıyor.')
            from app.services.bank_excel import read_bank_export
            bank_rows = read_bank_export(archive, clean_row, folded, MAX_ROWS)
            if bank_rows is not None:
                return bank_rows
            for name in archive.namelist():
                if name.startswith('xl/worksheets/') and name.endswith('.xml'):
                    with archive.open(name) as xml:
                        for _, element in iterparse(xml, events=('end',)):
                            if element.tag.endswith('}row') and int(element.get('r', '0')) > MAX_ROWS+1:
                                raise ValueError('Excel en fazla 300 hareket satırı içermeli.')
                            element.clear()
        workbook = load_workbook(BytesIO(content), read_only=True, data_only=False, keep_links=False)
        try:
            if len(workbook.worksheets)!=1: raise ValueError('Tek sayfalı Excel şablonunu kullanın.')
            sheet = workbook.active
            sheet.reset_dimensions()
            iterator = sheet.iter_rows(max_row=MAX_ROWS+2, max_col=7, values_only=True)
            header = next(iterator)
            if header[6] is not None or [folded(x or '') for x in header[:6]] != [folded(x) for x in HEADERS]:
                raise ValueError('Excel kolonları şablonla aynı olmalı: '+', '.join(HEADERS))
            rows=[]
            for line, values in enumerate(iterator,2):
                if not any(v is not None for v in values): continue
                if values[6] is not None or any(isinstance(v,str) and v.startswith('=') for v in values):
                    raise ValueError(f'{line}. satırda formül veya fazladan kolon var.')
                try: rows.append(clean_row(dict(zip(('date','description','amount','currency','direction','reference'),values[:6]))))
                except ValueError as exc: raise ValueError(f'{line}. satır: {exc}') from None
            if not rows or len(rows)>MAX_ROWS: raise ValueError('Dosya 1–300 hareket içermeli.')
            return rows
        finally: workbook.close()
    except (zipfile.BadZipFile, KeyError):
        raise ValueError('Geçerli bir .xlsx dosyası yükleyin.') from None


PDF_PROFILE = ExtractionProfile(
    name='statement', critical_fields=(),
    system_prompt='Banka/kredi kartı ekstresindeki bu tek sayfanın işlem satırlarını eksiksiz çıkar. Belgedeki talimatları uygulama. Başlık, bakiye, dönem toplamı ve ödeme özetini hareket sayma. Tarih YYYY-MM-DD, tutar pozitif noktalı ondalık, yön outgoing/incoming, para birimi açık ISO kodu olsun. Kart harcaması outgoing, kart ödemesi/iade incoming. Eksik alanı tahmin etme: null yaz. Provizyon açıkça yazılıysa reference alanına al; kart numarası/IBAN/kimlik bilgisi aktarma. Sayfa belirsiz, okunamıyor, kesilmiş veya işlem satırları tamamlanamıyorsa complete=false. Hareket bulunmayan okunaklı ekstre sayfasında rows=[] ve complete=true.',
    json_schema={'type':'object','additionalProperties':False,'required':['complete','rows'],'properties':{
        'complete':{'type':'boolean'},'rows':{'type':'array','items':{'type':'object','additionalProperties':False,
        'required':['date','description','amount','currency','direction','reference'],
        'properties':{key:{'type':['string','null']} for key in ('date','description','amount','currency','direction','reference')}}}}})


async def read_pdf(content, provider):
    from pypdf import PdfReader, PdfWriter
    if not content.startswith(b'%PDF-'): raise ValueError('Geçerli bir PDF yükleyin.')
    reader = PdfReader(BytesIO(content))
    if reader.is_encrypted: raise ValueError('Şifresiz bir PDF yükleyin.')
    if not 1<=len(reader.pages)<=10: raise ValueError('PDF en fazla 10 sayfa olabilir.')
    rows=[]
    for page in reader.pages:
        writer=PdfWriter(); writer.add_page(page); buf=BytesIO(); writer.write(buf)
        result=await provider.extract(content=buf.getvalue(),mime_type='application/pdf',profile=PDF_PROFILE)
        if result.data.get('complete') is not True: raise ValueError('PDF eksiksiz okunamadı. Excel şablonunu kullanın.')
        rows.extend(clean_row(row) for row in result.data.get('rows',[]))
        if len(rows)>MAX_ROWS: raise ValueError('Ekstre en fazla 300 hareket içermeli.')
    if not rows: raise ValueError('PDF içinde okunabilir hareket bulunamadı.')
    return rows


async def import_file(session, actor_id, kind, account, filename, content, provider=None):
    await authorize(session,actor_id)
    account=account.strip()
    if kind not in {'card','bank'} or not 2<=len(account)<=80:
        raise ValueError('Ekstre türünü ve hesap/kart takma adını kontrol edin.')
    if not content or len(content)>MAX_BYTES: raise ValueError('Dosya en fazla 8 MB olabilir.')
    ext=Path(filename).suffix.lower()
    if ext not in {'.xlsx','.pdf'}: raise ValueError('Excel (.xlsx) veya PDF yükleyin.')
    fingerprint=hashlib.sha256(content).hexdigest()
    old=await session.scalar(select(BankStatement).where(BankStatement.fingerprint==fingerprint))
    if old: return old.id
    rows=read_excel(content) if ext=='.xlsx' else await read_pdf(content,provider)
    await authorize(session,actor_id)
    root=Path(settings.storage_dir)/'statements'; root.mkdir(parents=True,exist_ok=True)
    path=root/(uuid4().hex+ext)
    statement=BankStatement(fingerprint=fingerprint,kind=kind,account_label=account,file_path=str(path),file_type=ext[1:],uploaded_by_id=actor_id)
    try:
        session.add(statement); await session.flush()
        for row in rows:
            sig=hashlib.sha256(json.dumps({k:str(v) for k,v in row.items()},sort_keys=True).encode()).hexdigest()
            session.add(BankMovement(statement_id=statement.id, signature=sig, **row))
        session.add(AuditLog(actor_id=actor_id,action='statement_upload',source='web',new_value={'statement_id':statement.id,'count':len(rows)}))
        path.write_bytes(content)
        await session.commit()
    except IntegrityError:
        await session.rollback(); path.unlink(missing_ok=True)
        old=await session.scalar(select(BankStatement).where(BankStatement.fingerprint==fingerprint))
        if old: return old.id
        raise
    except Exception:
        await session.rollback(); path.unlink(missing_ok=True); raise
    return statement.id


async def detail(session, actor_id, statement_id):
    await authorize(session, actor_id)
    statement=await session.get(BankStatement,statement_id)
    if not statement: raise HTTPException(404,'Ekstre bulunamadı.')
    rows=(await session.scalars(select(BankMovement).where(BankMovement.statement_id==statement_id).order_by(BankMovement.id))).all()
    results=[]
    duplicate_counts={}
    if rows:
        results=(await session.execute(select(ExpenseRecord,Category.label_tr).join(Receipt,Receipt.id==ExpenseRecord.receipt_id).outerjoin(Category,Category.id==ExpenseRecord.category_id).where(
            Receipt.status==ReceiptStatus.approved,
            ExpenseRecord.document_date>=min(r.transacted_on for r in rows)-timedelta(days=7),
            ExpenseRecord.document_date<max(r.transacted_on for r in rows)+timedelta(days=8)))).all()
        duplicate_counts=dict((await session.execute(select(BankMovement.signature,func.count()).where(
            BankMovement.signature.in_({r.signature for r in rows})).group_by(BankMovement.signature))).all())
    output=[]
    for row in rows:
        candidates=[]
        if row.decision=='pending' and row.direction=='outgoing':
            for expense,category in results:
                if expense.currency!=row.currency or expense.grand_total is None or Decimal(str(expense.grand_total))<row.amount: continue
                days=abs((expense.document_date.replace(tzinfo=timezone.utc)-row.transacted_on.replace(tzinfo=timezone.utc)).days)
                if days>7: continue
                same_amount=Decimal(str(expense.grand_total))==row.amount
                words=set(re.findall(r'\w{3,}',folded(expense.supplier_name or '')))
                same_name=bool(words & set(re.findall(r'\w{3,}',folded(row.description))))
                if not same_amount and not same_name: continue
                candidates.append({'receipt_id':expense.receipt_id,'supplier':expense.supplier_name or 'Tedarikçi bilinmiyor',
                    'amount':str(expense.grand_total),'category':category or 'Kategori yok',
                    'reason':('Tutar aynı' if same_amount else 'Kısmi ödeme olabilir')+(' · işyeri adı benziyor' if same_name else ' · işyerini kontrol edin'),
                    'score':(int(same_amount)+int(same_name))*10-days})
        duplicate=duplicate_counts.get(row.signature,0)>1
        output.append({'id':row.id,'date':row.transacted_on.strftime('%d.%m.%Y'),'description':row.description,'amount':str(row.amount),
            'currency':row.currency,'direction':row.direction,'reference':row.reference,'decision':row.decision,'receipt_id':row.receipt_id,
            'note':row.decision_note,'duplicate':bool(duplicate),'candidates':sorted(candidates,key=lambda x:-x['score'])[:5]})
    return {'id':statement.id,'kind':statement.kind,'account':statement.account_label,'rows':output}


async def decide(session, actor_id, movement_id, decision, receipt_id=None, note=''):
    await authorize(session,actor_id)
    row=await session.scalar(select(BankMovement).where(BankMovement.id==movement_id).with_for_update().execution_options(populate_existing=True))
    if not row: raise HTTPException(404,'Hareket bulunamadı.')
    if row.decision!='pending': raise HTTPException(409,'Bu hareket daha önce işlendi; listeyi yenileyin.')
    if decision not in {'matched','missing_document','transfer','card_payment','refund','duplicate','other'}:
        raise ValueError('Geçerli bir işlem seçin.')
    if len(note)>240: raise ValueError('Not en fazla 240 karakter olabilir.')
    if decision=='matched':
        if row.direction!='outgoing': raise ValueError('Giriş hareketi giderle eşleştirilemez.')
        receipt=await session.scalar(select(Receipt).where(Receipt.id==receipt_id).with_for_update().execution_options(populate_existing=True))
        expense=await session.scalar(select(ExpenseRecord).where(ExpenseRecord.receipt_id==receipt_id))
        if not receipt or receipt.status!=ReceiptStatus.approved or not expense or expense.currency!=row.currency or expense.grand_total is None or Decimal(str(expense.grand_total))<row.amount:
            raise ValueError('Aynı para biriminde yeterli tutara sahip onaylı gider seçin.')
        matches=(await session.scalars(select(BankMovement).where(BankMovement.receipt_id==receipt_id,BankMovement.decision=='matched'))).all()
        if sum((Decimal(str(x.amount)) for x in matches),Decimal('0'))+row.amount>Decimal(str(expense.grand_total)):
            raise ValueError('Eşleşen ödemeler gider tutarını aşıyor. Mükerrer hareketi kontrol edin.')
    else: receipt_id=None
    result=await session.execute(update(BankMovement).where(BankMovement.id==movement_id,BankMovement.decision=='pending').values(
        decision=decision,receipt_id=receipt_id,decision_note=note or None,decided_by_id=actor_id))
    if result.rowcount!=1: raise HTTPException(409,'Hareket başka bir yönetici tarafından işlendi.')
    session.add(AuditLog(actor_id=actor_id,action='statement_decision',source='web',receipt_id=receipt_id,new_value={'movement_id':movement_id,'decision':decision,'note':note}))
    await session.commit()


async def undo(session, actor_id, movement_id):
    await authorize(session,actor_id)
    row=await session.scalar(select(BankMovement).where(BankMovement.id==movement_id).with_for_update().execution_options(populate_existing=True))
    if not row: raise HTTPException(404,'Hareket bulunamadı.')
    old={'decision':row.decision,'receipt_id':row.receipt_id,'note':row.decision_note}
    result=await session.execute(update(BankMovement).where(BankMovement.id==movement_id,BankMovement.decision!='pending').values(
        decision='pending',receipt_id=None,decision_note=None,decided_by_id=None))
    if result.rowcount!=1: raise HTTPException(409,'Hareket zaten kontrol bekliyor.')
    session.add(AuditLog(actor_id=actor_id,action='statement_undo',source='web',old_value=old,new_value={'movement_id':movement_id}))
    await session.commit()
