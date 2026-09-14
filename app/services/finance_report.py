"""Independent statement analytics. Never reads or mutates expenses/payments.

Totals use Decimal, rules require user confirmation, and ambiguous names remain
unclassified. Each report is scoped to one account, month and currency.
"""
from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import re
from fastapi import HTTPException
from sqlalchemy import select, func
from app.db.models import BankStatement, BankMovement, BankReportRule, AuditLog
from app.services.statements import authorize, folded

CATEGORIES = {
    'supplier':'Tedarikçi ödemesi', 'rent':'Kira', 'staff':'Personel ödemesi',
    'utilities':'Elektrik / su / iletişim', 'fees':'Banka masrafı / faiz',
    'tax':'Vergi / kamu ödemesi', 'purchase':'Kart alışverişi',
    'sales_receipt':'Satış / POS tahsilatı', 'refund':'İade',
    'transfer':'Hesaplar arası transfer', 'card_payment':'Kart borcu ödemesi',
    'financing':'Kredi / sermaye hareketi', 'other':'Diğer', 'unclassified':'Sınıflandırılmamış',
}
OUT_ONLY = {'supplier','rent','staff','utilities','fees','tax','purchase'}


async def pending_reconciliation_count(session):
    """Raw imported rows awaiting a legacy decision; not missing documents.

    All accounts, all time, no monetary aggregation or cross-file dedup claim.
    Independent of monthly classification (which requires an account scope).
    """
    return int(await session.scalar(
        select(func.count()).select_from(BankMovement).where(BankMovement.decision == 'pending')
    ) or 0)


def normalized(text):
    # Date/reference/IBAN tokens vary between exports; do not use them as names.
    return ' '.join(t for t in re.findall(r'[a-z0-9]+',folded(text)) if not any(c.isdigit() for c in t))


def contains(description, pattern):
    return ' '+pattern+' ' in ' '+normalized(description)+' '


def money(value):
    return format(Decimal(value), '.2f')


def period(month):
    if not re.fullmatch(r'20\d{2}-(0[1-9]|1[0-2])',month):
        raise ValueError('Geçerli bir ay seçin.')
    start=datetime.strptime(month,'%Y-%m').replace(tzinfo=timezone.utc)
    end=datetime(start.year+(start.month==12),start.month%12+1,1,tzinfo=timezone.utc)
    return start,end


def rule_data(rule):
    return dict(id=rule.id,pattern=rule.pattern,counterparty=rule.counterparty,
                category=rule.category,kind=rule.kind,direction=rule.direction)


async def options(session, actor_id):
    await authorize(session,actor_id)
    data=(await session.execute(select(BankStatement.id,BankStatement.kind,BankStatement.account_label,
        BankMovement.transacted_on,BankMovement.currency).join(BankMovement).distinct())).all()
    accounts={}
    for sid,kind,label,moment,currency in data:
        key=(kind,folded(label.strip()))
        item=accounts.setdefault(key,dict(id=sid,kind=kind,label=label,months=set(),currencies=set()))
        item['id']=min(item['id'],sid)
        item['months'].add(moment.strftime('%Y-%m'));item['currencies'].add(currency)
    return dict(accounts=[dict(**{k:v for k,v in item.items() if k not in {'months','currencies'}},
        months=sorted(item['months'],reverse=True),currencies=sorted(item['currencies']))
        for item in sorted(accounts.values(),key=lambda x:(x['kind'],x['label']))],categories=CATEGORIES)


async def save_rule(session, actor_id, movement_id, pattern, counterparty, category):
    await authorize(session,actor_id)
    source=(await session.execute(select(BankMovement,BankStatement.kind).join(BankStatement)
        .where(BankMovement.id==movement_id))).first()
    if not source: raise HTTPException(404,'Hareket bulunamadı.')
    movement,kind=source
    pattern=normalized(pattern);counterparty=counterparty.strip()
    generic={'odeme','islem','havale','eft','fast','pos','banka','kart','giden','gelen'}
    if not 3<=len(pattern)<=120 or not 2<=len(counterparty)<=120 or set(pattern.split())<=generic:
        raise ValueError('Ayırt edici bir karşı taraf adı yazın; yalnızca işlem türü veya numarası kullanmayın.')
    if not contains(movement.description,pattern):
        raise ValueError('Tanıma metni bu hareketin açıklamasında bulunmalı.')
    if category not in CATEGORIES or category=='unclassified' or (movement.direction=='incoming' and category in OUT_ONLY):
        raise ValueError('Hareket yönüne uygun bir kategori seçin.')
    key=hashlib.sha256(f'{kind}|{movement.direction}|{pattern}'.encode()).hexdigest()
    # Atomic upsert makes concurrent first-time learning create exactly one rule.
    if session.bind.dialect.name=='postgresql':
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    values=dict(id=key,kind=kind,direction=movement.direction,pattern=pattern,
                counterparty=counterparty,category=category,updated_by_id=actor_id)
    inserted=await session.execute(insert(BankReportRule).values(**values).on_conflict_do_nothing(index_elements=['id']))
    rule=await session.scalar(select(BankReportRule).where(BankReportRule.id==key).with_for_update()
        .execution_options(populate_existing=True))
    old=None if inserted.rowcount==1 else rule_data(rule)
    rule.counterparty=counterparty;rule.category=category;rule.updated_by_id=actor_id
    rule.updated_at=func.now()
    session.add(AuditLog(actor_id=actor_id,action='finance_rule_save',source='web',old_value=old,
        new_value=dict(**rule_data(rule),movement_id=movement_id)))
    await session.commit()
    return rule_data(rule)


async def delete_rule(session, actor_id, rule_id):
    await authorize(session,actor_id)
    rule=await session.scalar(select(BankReportRule).where(BankReportRule.id==rule_id).with_for_update())
    if not rule: raise HTTPException(404,'Kural bulunamadı.')
    session.add(AuditLog(actor_id=actor_id,action='finance_rule_delete',source='web',old_value=rule_data(rule)))
    await session.delete(rule);await session.commit()


async def monthly(session, actor_id, month, statement_id, currency):
    await authorize(session,actor_id)
    start,end=period(month)
    if currency not in {'TRY','USD','EUR','GBP'}: raise ValueError('Desteklenen bir para birimi seçin.')
    selected=await session.get(BankStatement,statement_id)
    if not selected: raise HTTPException(404,'Hesap bulunamadı.')
    statements=(await session.scalars(select(BankStatement).where(BankStatement.kind==selected.kind))).all()
    statements=[s for s in statements if folded(s.account_label.strip())==folded(selected.account_label.strip())]
    statement_map={s.id:s for s in statements}
    raw=(await session.scalars(select(BankMovement).where(BankMovement.statement_id.in_(statement_map),
        BankMovement.transacted_on>=start,BankMovement.transacted_on<end,BankMovement.currency==currency)
        .order_by(BankMovement.statement_id,BankMovement.id).limit(10001))).all()
    if len(raw)>10000: raise ValueError('Bu ayın hareket sayısı rapor sınırını aşıyor; hesabı ayrı ekstrelerle inceleyin.')
    rules=(await session.scalars(select(BankReportRule).where(BankReportRule.kind==selected.kind))).all()
    rows=[];seen=set();occurrences=Counter();excluded=[]
    for movement in raw:
        # Preserve repeated identical transactions WITHIN one statement, take the
        # maximum occurrence count across overlapping statements of this account.
        key=(movement.transacted_on.isoformat(),movement.description.strip(),money(movement.amount),
             movement.currency,movement.direction,movement.reference or '')
        occurrence_key=(movement.statement_id,key)
        occurrences[occurrence_key]+=1
        identity=(key,occurrences[occurrence_key])
        if identity in seen:
            excluded.append(dict(id=movement.id,statement_id=movement.statement_id,date=movement.transacted_on.strftime('%d.%m.%Y'),
                description=movement.description,amount=money(movement.amount)))
            continue
        seen.add(identity)
        matches=[r for r in rules if r.direction==movement.direction and contains(movement.description,r.pattern)]
        rule=matches[0] if len(matches)==1 else None
        rows.append(dict(id=movement.id,statement_id=movement.statement_id,date=movement.transacted_on.strftime('%d.%m.%Y'),
            iso_date=movement.transacted_on.date().isoformat(),description=movement.description,amount=money(movement.amount),
            direction=movement.direction,category=rule.category if rule else 'unclassified',
            counterparty=rule.counterparty if rule else None,rule_id=rule.id if rule else None,
            classification='learned' if rule else ('ambiguous' if matches else 'unknown')))
    rows.sort(key=lambda r:(r['iso_date'],r['id']),reverse=True)
    totals={direction:sum((Decimal(r['amount']) for r in rows if r['direction']==direction),Decimal('0'))
            for direction in ('incoming','outgoing')}
    categories={};payees={}
    for row in rows:
        category=categories.setdefault(row['category'],dict(code=row['category'],label=CATEGORIES[row['category']],
            incoming=Decimal('0'),outgoing=Decimal('0'),count=0))
        category[row['direction']]+=Decimal(row['amount']);category['count']+=1
        if row['direction']=='outgoing':
            label=row['counterparty'] or row['description']
            payee=payees.setdefault(label,dict(label=label,amount=Decimal('0'),count=0,identified=bool(row['counterparty'])))
            payee['amount']+=Decimal(row['amount']);payee['count']+=1
    unknown=[r for r in rows if r['category']=='unclassified']
    overview=[f"{len(rows)} hareketin {len(rows)-len(unknown)} tanesi kayıtlı kurallarla sınıflandırıldı."]
    if unknown: overview.append(f'{len(unknown)} hareket henüz sınıflandırılmadı; kategori dağılımı tamamlanmış değildir.')
    if payees:
        largest=max(payees.values(),key=lambda p:p['amount'])
        overview.append(f"En yüksek toplam çıkış: {largest['label']} ({money(largest['amount'])} {currency}).")
    if excluded: overview.append(f'{len(excluded)} aynı bilgili hareket örtüşen yüklemelerden rapora bir kez alındı.')
    used_ids={r['statement_id'] for r in rows}|{r['statement_id'] for r in excluded}
    return dict(month=month,account=selected.account_label,kind=selected.kind,currency=currency,
        totals={**{k:money(v) for k,v in totals.items()},'net':money(totals['incoming']-totals['outgoing'])},
        unknown_count=len(unknown),unknown_outgoing=money(sum((Decimal(r['amount']) for r in unknown if r['direction']=='outgoing'),Decimal('0'))),
        rows=rows,categories=[{**c,'incoming':money(c['incoming']),'outgoing':money(c['outgoing'])} for c in sorted(categories.values(),key=lambda c:-c['outgoing'])],
        payees=[{**p,'amount':money(p['amount'])} for p in sorted(payees.values(),key=lambda p:-p['amount'])[:10]],
        repeated=[{**p,'amount':money(p['amount'])} for p in payees.values() if p['identified'] and p['count']>1],
        largest=sorted((r for r in rows if r['direction']=='outgoing'),key=lambda r:-Decimal(r['amount']))[:5],
        overview=overview,rules=[rule_data(r) for r in rules],duplicates_excluded=len(excluded),excluded=excluded,
        sources=[dict(id=sid,date=statement_map[sid].created_at.strftime('%d.%m.%Y')) for sid in sorted(used_ids)],
        date_from=min((r['iso_date'] for r in rows),default=None),date_to=max((r['iso_date'] for r in rows),default=None))
