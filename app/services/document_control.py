"""Manager cancellation preserves the document and its audit trail."""
from sqlalchemy import select

from app.core.enums import PANEL_ROLES, ReceiptStatus
from app.db.models import DailyIncome, Receipt
from app.services.expense import EditError, audit


async def cancel(session, receipt_id, actor, *, reason):
    if not actor.is_active or actor.role not in PANEL_ROLES:
        raise PermissionError("Bu işlem için yönetici yetkisi gerekiyor.")
    if not isinstance(reason, str) or not 3 <= len(reason.strip()) <= 500:
        raise EditError("İptal gerekçesi 3–500 karakter olmalı.")
    try:
        receipt = await session.scalar(select(Receipt).where(Receipt.id == receipt_id)
            .with_for_update().execution_options(populate_existing=True))
        if receipt is None:
            raise EditError("Belge bulunamadı.")
        if receipt.status == ReceiptStatus.cancelled:
            return receipt
        previous = receipt.status.value
        receipt.status = ReceiptStatus.cancelled
        record = await session.scalar(select(DailyIncome).where(DailyIncome.receipt_id == receipt_id)
            .with_for_update())
        if record is not None:
            record.approved_identity = None
        await audit(session, actor_id=actor.id, action="cancel_receipt", receipt_id=receipt_id,
            old={"status": previous},
            new={"status": "cancelled", "reason": reason.strip()}, source="panel")
        await session.commit()
        return receipt
    except Exception:
        await session.rollback()
        raise
