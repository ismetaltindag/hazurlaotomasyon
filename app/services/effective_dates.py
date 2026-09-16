"""One date policy for expenses and their product facts.

A missing document date uses ExpenseRecord.created_at. Historical source dates
are not rewritten; product queries also use this policy when reading old rows.
"""
from sqlalchemy import func, select
from app.db.models import ExpenseRecord, LineItem


def expense_date(record):
    return record.document_date or record.created_at


def expense_date_sql():
    return func.coalesce(ExpenseRecord.document_date, ExpenseRecord.created_at)


def line_date_sql():
    effective = (select(expense_date_sql())
                 .where(ExpenseRecord.receipt_id == LineItem.receipt_id)
                 .correlate(LineItem).scalar_subquery())
    return func.coalesce(effective, LineItem.document_date)
