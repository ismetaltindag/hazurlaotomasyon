"""Read-only management aggregation. Never writes or calls extraction/AI.

Financial totals belong to report, income and ledger. This module selects
periods, checks coverage, and serializes their results; bank data is control
evidence only. All queries use the caller's company-local session.
"""
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import re

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.enums import ReceiptStatus
from app.db.models import DailyIncome, ExpenseRecord, Receipt
from app.services import finance_report, health, income, ledger, normalize, pricing
from app.services import report as rpt

ZERO = Decimal('0')
CENT = Decimal('0.01')


def _serialize(value):
    if isinstance(value, Decimal):
        return format(value, 'f')
    if isinstance(value, dict):
        return {key: _serialize(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_serialize(item) for item in value]
    return value


def _period(month, now):
    today = now.astimezone(rpt.TZ).date()
    if month is not None and not re.fullmatch(r'\d{4}-\d{2}', month):
        raise ValueError('Geçerli bir ay seçin (YYYY-MM).')
    try:
        first = date.fromisoformat((month or today.strftime('%Y-%m')) + '-01')
        # Six-month trend and previous period must be representable.
        if first.year < 2 or first > today.replace(day=1):
            raise ValueError
        start, end, label = rpt.month_range(first.year, first.month)
        prior = first - timedelta(days=1)
        previous_start, previous_end, previous_label = rpt.month_range(prior.year, prior.month)
    except (ValueError, OverflowError):
        raise ValueError('Geçerli, gelecek olmayan bir ay seçin.') from None
    compare_end, truncated = end, False
    partial = first == today.replace(day=1)
    if partial:
        comparison = rpt.month_to_date_comparison(now)
        start, end = comparison.current_start, comparison.current_end
        compare_end = comparison.compare_end
        previous_start, previous_end = comparison.previous_start, comparison.previous_end
        previous_label, truncated = comparison.previous_label, comparison.truncated
        label = f'{first.isoformat()} – {today.isoformat()}'
    def local_day(value):
        return rpt.as_local(value).date().isoformat()
    period = dict(
        timezone=str(rpt.TZ), requested_month=first.strftime('%Y-%m'),
        start_date=local_day(start), end_date=local_day(end - timedelta(microseconds=1)),
        comparison_start_date=local_day(previous_start),
        comparison_end_date=local_day(previous_end - timedelta(microseconds=1)),
        current_comparison_end_date=local_day(compare_end - timedelta(microseconds=1)),
        start=start.isoformat(), end_exclusive=end.isoformat(),
        comparison_start=previous_start.isoformat(), comparison_end_exclusive=previous_end.isoformat(),
        current_comparison_start=start.isoformat(), current_comparison_end_exclusive=compare_end.isoformat(),
        label=label, comparison_label=previous_label, is_partial=partial,
        comparison_truncated=truncated,
        comparison_days=(rpt.as_local(previous_end).date() - rpt.as_local(previous_start).date()).days,
    )
    return first, start, end, compare_end, previous_start, previous_end, period


def _status(rows, reasons=(), **extra):
    return dict(availability='unavailable' if reasons else 'ready' if rows else 'empty',
                quality_status='unavailable' if reasons or not rows else 'complete',
                reason_codes=sorted(set(reasons)), **extra)


def _issues(rows, metadata):
    reasons = set()
    for row in rows:
        info = metadata.get(row.receipt_id)
        if info is None:
            reasons.add('source_changed_during_read')
            continue
        if info['currency'] != 'TRY':
            reasons.add('unsupported_currency')
        if info['missing_total']:
            reasons.add('missing_total')
        if info.get('duplicate_identity'):
            reasons.add('duplicate_z_reports')
    return sorted(reasons)


def _amount(rows, metadata, kind):
    reasons = _issues(rows, metadata)
    if not rows or reasons:
        return None
    if kind == 'income':
        return income.IncomeSummary(rows=rows).gross
    return rpt.Report('management', '', None, None, rows=rows).total


def _kpi(current, aligned, previous, metadata, kind):
    amount = _amount(current, metadata, kind)
    compared = _amount(aligned, metadata, kind)
    old = _amount(previous, metadata, kind)
    return dict(
        amount=amount, previous_amount=old, comparison_amount=compared,
        absolute_change=compared-old if compared is not None and old is not None else None,
        percentage_change=rpt.change_percent(compared, old) if compared is not None and old is not None else None,
        currency='TRY', count=len(current), previous_count=len(previous), scope='selected_period',
        **_status(current, _issues(current, metadata)),
        comparison_status=_status(aligned, _issues(aligned, metadata) + _issues(previous, metadata)),
        previous_status=_status(previous, _issues(previous, metadata)),
    )


def _income_quality(rows, records, metadata, start, end, today):
    status = _status(rows, _issues(rows, metadata))
    dates = [rpt.as_local(record.report_date).date() for record in records if record.report_date]
    first = min(dates) if dates else None
    begin = rpt.as_local(start).date()
    last = min(rpt.as_local(end-timedelta(microseconds=1)).date(), today-timedelta(days=1))
    have = {row.report_date.date() for row in rows if row.report_date}
    missing = []
    day = max(begin, first) if first else begin
    while first and day <= last:
        if day not in have:
            missing.append(day.isoformat())
        day += timedelta(days=1)
    reasons = set(status['reason_codes'])
    if missing:
        reasons.add('missing_z_days')
    if first and first > begin:
        reasons.add('income_history_incomplete')
    row_ids = {r.receipt_id for r in rows}
    if any(record.receipt_id in row_ids and not income.identity_key(record) for record in records):
        reasons.add('missing_z_identity')
    if rpt.as_local(end-timedelta(microseconds=1)).date() >= today:
        reasons.add('current_day_open')
    if status['quality_status'] != 'unavailable' and reasons:
        status.update(availability='partial', quality_status='partial')
    return dict(status, reason_codes=sorted(reasons), missing_days=missing,
                coverage_start=first.isoformat() if first else None,
                coverage_through=last.isoformat(),
                coverage_scope='calendar_days_since_first_approved_report')


def _within(rows, start, end, field):
    return [row for row in rows if getattr(row, field) is not None
            and start <= getattr(row, field) < end]


def _categories(rows):
    grouped = {}
    for row in rows:
        slot = grouped.setdefault(row.category_id, dict(category_id=row.category_id, category=row.category, amount=ZERO))
        slot['amount'] += row.total
    return grouped


def _alert(kind, entity_type, entity_id, title, description, severity='warning', action='İncele'):
    return dict(id=f'{kind}:{entity_type}:{entity_id}', type=kind, severity=severity,
                title=title, description=description, monetary_impact=None,
                entity_type=entity_type, entity_id=entity_id, action_hint=action)


async def build_summary(session: AsyncSession, *, month: str | None = None, now: datetime | None = None):
    # Also suppress accidental autoflush when reused with a dirty caller session.
    with session.no_autoflush:
        return await _build(session, month=month, now=now or datetime.now(timezone.utc))


async def _build(session, *, month, now):
    first, start, end, compare_end, previous_start, previous_end, period = _period(month, now)
    horizon, _, _ = rpt.trailing_months_range(now=start + timedelta(hours=12))
    expenses = await rpt.fetch_rows(session, start=horizon, end=end)
    revenues = await income.fetch_rows(session, start=horizon, end=end)

    # Coverage only, never an alternative financial sum. All approved expense
    # metadata also guards the all-time ledger, not merely this month's rows.
    expense_meta = {}
    expense_records = (await session.scalars(select(ExpenseRecord).join(
        Receipt, Receipt.id == ExpenseRecord.receipt_id
    ).where(Receipt.status == ReceiptStatus.approved))).all()
    for record in expense_records:
        _, _, total = normalize.reconcile_totals(record.subtotal, record.vat_total, record.grand_total)
        expense_meta[record.receipt_id] = dict(currency=record.currency, missing_total=total is None)
    income_records = (await session.execute(select(
        DailyIncome.receipt_id, DailyIncome.currency, DailyIncome.gross_total, DailyIncome.report_date,
        DailyIncome.register_id, DailyIncome.z_number
    ).join(Receipt, Receipt.id == DailyIncome.receipt_id).where(Receipt.status == ReceiptStatus.approved))).all()
    identity_groups = defaultdict(list)
    for row in income_records:
        key = income.identity_key(row)
        if key:
            identity_groups[key].append(row.receipt_id)
    duplicate_ids = {rid for ids in identity_groups.values() if len(ids) > 1 for rid in ids}
    income_meta = {row.receipt_id: dict(currency=row.currency, missing_total=row.gross_total is None,
        duplicate_identity=row.receipt_id in duplicate_ids) for row in income_records}

    current = _within(expenses, start, end, 'doc_date')
    aligned = _within(expenses, start, compare_end, 'doc_date')
    previous = _within(expenses, previous_start, previous_end, 'doc_date')
    current_income = _within(revenues, start, end, 'report_date')
    aligned_income = _within(revenues, start, compare_end, 'report_date')
    previous_income = _within(revenues, previous_start, previous_end, 'report_date')
    today = now.astimezone(rpt.TZ).date()
    revenue_quality = _income_quality(current_income, income_records, income_meta, start, end, today)
    aligned_quality = _income_quality(aligned_income, income_records, income_meta, start, compare_end, today)
    previous_quality = _income_quality(previous_income, income_records, income_meta, previous_start, previous_end, today)
    revenue_kpi = _kpi(current_income, aligned_income, previous_income, income_meta, 'income')
    revenue_kpi.update(revenue_quality, previous_status=previous_quality, comparison_status=aligned_quality)
    if aligned_quality['quality_status'] != 'complete' or previous_quality['quality_status'] != 'complete':
        revenue_kpi.update(absolute_change=None, percentage_change=None)
    expense_reasons = _issues(current, expense_meta)
    variance_reasons = _issues(aligned, expense_meta) + _issues(previous, expense_meta)

    categories = []
    if not expense_reasons:
        total = _amount(current, expense_meta, 'expense')
        for row in sorted(_categories(current).values(), key=lambda row: -row['amount']):
            categories.append(dict(row, currency='TRY', share=(row['amount']/total*100).quantize(CENT) if total else None))

    variance = []
    if not variance_reasons:
        cur, prev = _categories(aligned), _categories(previous)
        for key in cur.keys() | prev.keys():
            a, b = cur.get(key, {}).get('amount', ZERO), prev.get(key, {}).get('amount', ZERO)
            variance.append(dict(category_id=key, category=(cur.get(key) or prev[key])['category'],
                current_amount=a, previous_amount=b, absolute_change=a-b,
                percentage_change=rpt.change_percent(a,b), currency='TRY', scope='aligned_comparison'))
        variance.sort(key=lambda row: (-abs(row['absolute_change']), row['category_id'] or 0))

    balances = await ledger.summary(session)
    payments = await ledger.period_payments(session, start=start, end=end)
    balance_by_id = {row.supplier_id: row for row in balances.rows}
    unsafe_balances = defaultdict(set)
    for record in expense_records:
        balance = balance_by_id.get(record.supplier_id)
        if balance is None or record.payment_method not in ledger.DEBT_METHODS:
            continue
        effective = rpt.as_local(record.document_date or record.created_at)
        if balance.opening_date and effective and effective < balance.opening_date:
            continue
        meta = expense_meta[record.receipt_id]
        if meta['currency'] != 'TRY':
            unsafe_balances[record.supplier_id].add('unsupported_currency')
        if meta['missing_total']:
            unsafe_balances[record.supplier_id].add('missing_total')

    alerts = []
    if revenue_quality['missing_days']:
        alerts.append(_alert('missing_income_days', 'income_report', period['requested_month'],
            'Eksik gün sonu raporları',
            f"{len(revenue_quality['missing_days'])} kapanmış günde onaylı Z raporu yok; ciro kısmi.",
            action='Gelirleri aç'))
    for record in income_records:
        if record.receipt_id in duplicate_ids:
            alerts.append(_alert('duplicate_z_report', 'receipt', record.receipt_id,
                'Mükerrer onaylı Z raporu', 'Aynı tarih, kasa ve Z numarası tekrar ediyor.', severity='critical'))
        elif not income.identity_key(record):
            alerts.append(_alert('missing_z_identity', 'receipt', record.receipt_id,
                'Z raporunun kimliği eksik', 'Kasa kimliğini ve Z numarasını belge üzerinden tamamlayın.'))
    for record in expense_records:
        reasons = []
        meta = expense_meta[record.receipt_id]
        if meta['currency'] != 'TRY':
            reasons.append('Para birimi TRY rapor kapsamıyla uyumlu değil.')
        if meta['missing_total']:
            reasons.append('Toplam tutar belirlenemiyor.')
        if record.document_date is None:
            reasons.append('Belge tarihi eksik; rapor kayıt tarihini kullanıyor.')
        if reasons:
            alerts.append(_alert('expense_data_quality', 'receipt', record.receipt_id,
                                 'Gider bilgisini kontrol edin', ' '.join(reasons)))
    for record in income_records:
        if record.currency != 'TRY' or record.gross_total is None or record.report_date is None:
            alerts.append(_alert('income_data_quality', 'receipt', record.receipt_id,
                'Gelir bilgisini kontrol edin', 'Gelirin para birimi, tutarı veya tarihi raporlama için eksik/uyumsuz.'))

    supplier_rows = []
    purchases = defaultdict(lambda: ZERO)
    purchase_reasons = defaultdict(set)
    for row in current:
        purchases[row.supplier_id] += row.total
        purchase_reasons[row.supplier_id].update(_issues([row], expense_meta))
    for balance in balances.rows:
        warnings = []
        if balance.opening_missing:
            warnings.append('missing_opening_balance')
            alerts.append(_alert('missing_supplier_opening_balance', 'supplier', balance.supplier_id,
                balance.name, 'Açılış bakiyesi girilmedi.', action='Hesabı aç'))
        if balance.is_stale(now.astimezone(rpt.TZ).date()):
            warnings.append('stale_payment_information')
            alerts.append(_alert('stale_supplier_payment', 'supplier', balance.supplier_id,
                balance.name, 'Ödeme bilgileri güncelliğini yitirmiş olabilir.', action='Hesabı aç'))
        if balance.duplicate_suspects:
            warnings.append('duplicate_suspects')
        warnings.extend(sorted(unsafe_balances[balance.supplier_id]))
        supplier_rows.append(dict(
            supplier_id=balance.supplier_id, supplier_name=balance.name,
            purchases=None if purchase_reasons[balance.supplier_id] else purchases[balance.supplier_id],
            payments=payments.get(balance.supplier_id, ZERO),
            balance=None if unsafe_balances[balance.supplier_id] else balance.balance,
            currency='TRY', status='unavailable' if unsafe_balances[balance.supplier_id] else 'warning' if warnings else 'ready',
            warnings=warnings, purchases_reason_codes=sorted(purchase_reasons[balance.supplier_id]),
            purchases_scope='selected_period_all_approved_purchases', payments_scope='selected_period_paid_on',
            balance_scope='as_of_now', opening_balance_known=not balance.opening_missing,
            last_payment_on=balance.last_payment_on.isoformat() if balance.last_payment_on else None,
        ))
    # Never sort mixed-currency numeric balances as if comparable TRY values.
    supplier_rows.sort(key=lambda row: (row['balance'] is None, -(row['balance'] or ZERO), row['supplier_id']))

    duplicates = await health.duplicate_groups(session)
    for group in duplicates:
        for receipt_id in group.extra_ids:
            alerts.append(_alert('duplicate_suspect', 'receipt', receipt_id,
                'Mükerrer kayıt olabilir', 'Aynı tedarikçi, gün ve tutarda başka kayıt var; kaynak belgeleri karşılaştırın.',
                action='Karşılaştır'))
    pending = (await session.execute(select(Receipt.id, Receipt.status, Receipt.kind).where(
        Receipt.status.notin_((ReceiptStatus.approved, ReceiptStatus.rejected, ReceiptStatus.cancelled))
    ).order_by(Receipt.id))).all()
    for row in pending:
        failed = row.status in (ReceiptStatus.processing_failed, ReceiptStatus.quality_check_failed)
        processing = row.status in (ReceiptStatus.received, ReceiptStatus.processing)
        alerts.append(_alert(
            'processing_failed' if failed else 'pending_document', 'receipt', row.id,
            'Belge işlenemedi' if failed else 'Belge işleniyor' if processing else 'Belge kontrol bekliyor',
            'Belgenin işlenme durumunu ve gerekli bilgileri kontrol edin.',
            severity='critical' if failed else 'info' if processing else 'warning',
            action='Durumu gör' if processing else 'İncele'))
    bank_pending = await finance_report.pending_reconciliation_count(session)
    if bank_pending:
        alerts.append(_alert('pending_reconciliation', 'bank_report', 'all',
            'Ekstre kararları bekliyor',
            f'{bank_pending} içe aktarılmış hareketin eşleştirme kararı bekliyor. Bu sayı belgesiz gider sayısı değildir.',
            action='Finans Raporunu aç'))

    changes = await pricing.comparable_changes(session, start=start, end=end)
    trend = []
    cursor = rpt.as_local(horizon).date()
    for _ in range(6):
        a, b, _ = rpt.month_range(cursor.year, cursor.month)
        b = min(b, end)
        e = _within(expenses, a, b, 'doc_date')
        r = _within(revenues, a, b, 'report_date')
        trend.append(dict(period=cursor.strftime('%Y-%m'), revenue=_amount(r, income_meta, 'income'),
            expenses=_amount(e, expense_meta, 'expense'), currency='TRY',
            revenue_count=len(r), expense_count=len(e),
            revenue_status=_income_quality(r, income_records, income_meta, a, b, today), expense_status=_status(e, _issues(e, expense_meta)),
            is_partial=period['is_partial'] and cursor == first, start=a.isoformat(), end_exclusive=b.isoformat()))
        cursor = (cursor.replace(day=28) + timedelta(days=4)).replace(day=1)

    alerts.sort(key=lambda row: ({'critical':0, 'warning':1, 'info':2}[row['severity']], row['id']))
    quality = dict(
        approved_documents=len(current)+len(current_income), approved_expense_documents=len(current),
        approved_income_documents=len(current_income), pending_documents=len(pending),
        duplicate_suspects=sum(len(group.extra_ids) for group in duplicates),
        unmatched_bank_movements=bank_pending, pending_reconciliation_movements=bank_pending,
        unclassified_bank_movements=None, supplier_opening_balance_warnings=balances.opening_missing_count,
        issues_total=len(alerts),
        revenue_quality=revenue_quality,
        missing_income_days=revenue_quality['missing_days'],
        duplicate_z_reports=len(duplicate_ids),
        scopes=dict(approved_documents='selected_period_source_dates', pending_documents='all_time_undecided',
            duplicate_suspects='all_time_non_rejected_non_cancelled',
            unmatched_bank_movements='all_time_raw_import_rows_pending_legacy_decision_not_deduplicated',
            supplier_opening_balance_warnings='current_ledger_accounts'),
        warnings=['currency_values_not_independently_verified', 'bank_classification_account_not_selected'],
    )
    debt_reasons = sorted({reason for reasons in unsafe_balances.values() for reason in reasons})
    debt = dict(amount=None if debt_reasons else balances.total_debt, previous_amount=None,
        absolute_change=None, percentage_change=None, currency='TRY', scope='as_of_now',
        as_of=now.isoformat(), total_credit=None if debt_reasons else balances.total_credit,
        **_status(balances.rows, debt_reasons))
    if not debt_reasons and balances.opening_missing_count:
        debt.update(availability='partial', quality_status='partial', reason_codes=['missing_opening_balance'])
    return _serialize(dict(
        schema_version=1, generated_at=now.astimezone(timezone.utc).isoformat(), business_name=settings.business_name,
        period=period,
        kpis=dict(revenue=revenue_kpi,
            expenses=_kpi(current, aligned, previous, expense_meta, 'expense'), supplier_debt=debt,
            open_issues=dict(count=len(alerts), critical_count=sum(a['severity']=='critical' for a in alerts),
                warning_count=sum(a['severity']=='warning' for a in alerts), scope='all_time_current_controls')),
        expense_categories=categories, variance=variance, supplier_summary=supplier_rows[:10],
        price_changes=changes['rows'], alerts=alerts, trend=trend,
        data_quality=quality,
        # Contract-plan alias; both refer to coverage, never an AI confidence score.
        data_confidence=quality,
        section_status=dict(
            expense_categories=_status(current, expense_reasons),
            variance=_status(aligned or previous, variance_reasons),
            supplier_summary=dict(availability='partial' if debt_reasons else 'ready' if supplier_rows else 'empty',
                total=len(supplier_rows), limit=10, scope='current_balance_with_period_turnover'),
            price_changes=dict(availability='partial' if changes['excluded_pairs'] else 'ready' if changes['rows'] else 'empty',
                excluded_pairs=changes['excluded_pairs'], total=changes['total'], limit=10,
                reason_codes=['incomparable_or_insufficient_history'] if changes['excluded_pairs'] else []),
            alerts=dict(availability='ready' if alerts else 'empty', scope='current_controls',
                reason_codes=['bank_classification_account_not_selected']),
            trend=dict(availability='ready', scope='six_months_ending_selected_period')),
    ))
