"""Veri sağlığı — "bu sayılara ne kadar güvenebilirim" sorusunun cevabı.

Panel doğru hesaplasa da altındaki veri eksikse sonuç yanlış olur ve **hiçbir
uyarı çıkmaz**. Bu modül o sessizliği bozuyor: kategorisiz kayıt, mükerrer
şüphesi ve fiyatsız ürün sayıları tek yerden ölçülüyor.

Gerekçe gerçek veriden: Ağustos'ta üç kaydın üçü de kategorisiz (raporda
"(atanmadı)" tek satır), 155 ürün kartının 135'inde hiç fiyat yok ve altı
mükerrer fiş harcama toplamını **%35** şişiriyor. Bunları görmeyen bir
kullanıcı grafiklere olduğundan fazla güvenir.

Mükerrer tespiti burada **şüphe**, karar değil: `supplier_id + belge tarihi +
genel toplam`. Asıl semantik mükerrer kontrolü (belge no da devreye girecek)
ayrı bir adım; bu modül o adım gelene kadar hasarı ölçmeye yarıyor ve
`scripts/price_pool_audit.py` ile aynı tanımı paylaşıyor — iki yerde iki farklı
"mükerrer" tanımı olmasın.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.enums import ReceiptStatus
from app.db.models import ExpenseRecord, LineItem, Product, Receipt
from app.services import pricing


@dataclass
class DuplicateGroup:
    """Aynı belgenin birden çok kez kayıtlı olduğu şüphesi."""

    supplier_id: int | None
    day: str | None
    grand_total: Decimal | None
    receipt_ids: list[int]

    @property
    def extra_ids(self) -> list[int]:
        """Gruptaki 'fazlalık' fişler — en küçük id asıl kabul edilir.

        Hangi kopyanın korunacağı asıl mükerrer adımının kararı olacak: gerçek
        veride bazı ürünlerin satırları *yalnızca* fazlalık sayılan kopyalarda
        okunmuş, yani "en küçük id kalsın" kuralı fiyat kaybettiriyor.
        """
        return sorted(self.receipt_ids)[1:]


@dataclass
class DataHealth:
    uncategorized: int = 0
    duplicate_receipts: int = 0
    unpriced_products: int = 0
    duplicate_groups: list[DuplicateGroup] = field(default_factory=list)
    duplicate_amount: Decimal = Decimal("0.00")
    total_amount: Decimal = Decimal("0.00")

    @property
    def duplicate_share(self) -> Decimal | None:
        """Fazlalık kopyaların kayıtlı gider toplamındaki payı (%)."""
        if self.total_amount <= 0:
            return None
        return (self.duplicate_amount / self.total_amount * Decimal("100")).quantize(
            Decimal("0.1")
        )


async def duplicate_groups(session: AsyncSession) -> list[DuplicateGroup]:
    """Aynı tedarikçi + gün + tutar üçlüsüne düşen fiş grupları.

    Gruplama SQL'de değil Python'da: `group_concat` ve `date()` SQLite'a özgü,
    prod ise Postgres (`string_agg`, `::date`). Tek satırlık bir tasarruf için
    tanımı lehçeye bağlamak, veri sağlığı kartının yalnızca lokalde çalışması
    demekti.

    **İptal ve reddedilmiş fişler sayılmıyor.** Bunlar karar verilmiş
    kayıtlar: hiçbir toplama, fiyata ya da bakiyeye girmiyorlar. Sayıldıklarında
    kullanıcı kendi çözdüğü mükerreri uyarı olarak görmeye devam ediyordu —
    üretimde tam olarak bu oldu (aynı MİGROS faturasının kopyası iptal
    edilmişti, aynı kuru temizleme faturası reddedilmişti, ikisi de hâlâ
    "mükerrer şüphesi" diye rapor ediliyordu). Karar verilmiş bir şey için
    uyarı üretmek, uyarıların tamamına olan güveni bitirir.

    Onay bekleyenler DAHİL: henüz karar verilmemiş bir kopya onaylanabilir ve
    o an gerçek bir mükerrer olur.
    """
    decided_away = (ReceiptStatus.cancelled, ReceiptStatus.rejected)
    rows = (
        await session.execute(
            select(
                ExpenseRecord.receipt_id,
                ExpenseRecord.supplier_id,
                ExpenseRecord.document_date,
                ExpenseRecord.grand_total,
            )
            .join(Receipt, Receipt.id == ExpenseRecord.receipt_id)
            .where(Receipt.status.notin_(decided_away))
        )
    ).all()

    buckets: dict[tuple, list[int]] = {}
    meta: dict[tuple, tuple[int | None, str | None, Decimal | None]] = {}
    for receipt_id, supplier_id, doc_date, grand_total in rows:
        day = doc_date.date().isoformat() if doc_date else None
        total = Decimal(str(grand_total)) if grand_total is not None else None
        key = (supplier_id, day, total)
        buckets.setdefault(key, []).append(receipt_id)
        meta[key] = (supplier_id, day, total)

    return [
        DuplicateGroup(
            supplier_id=meta[key][0],
            day=meta[key][1],
            grand_total=meta[key][2],
            receipt_ids=sorted(ids),
        )
        for key, ids in buckets.items()
        if len(ids) > 1
    ]


async def _uncategorized(session: AsyncSession) -> int:
    """Kategorisi atanmamış **onaylı** kayıt sayısı.

    Yalnızca onaylılar: bekleyen fiş zaten kuyrukta ve orada atanacak.
    """
    return int(
        await session.scalar(
            select(func.count(ExpenseRecord.id))
            .join(Receipt, Receipt.id == ExpenseRecord.receipt_id)
            .where(
                ExpenseRecord.category_id.is_(None),
                Receipt.status == ReceiptStatus.approved,
            )
        )
        or 0
    )


async def _unpriced_products(session: AsyncSession) -> int:
    """Hiç geçerli fiyat satırı olmayan ürün kartı sayısı.

    Havuz tanımı `pricing.priced_filters()` — ürün ekranıyla aynı kapı.
    """
    priced = select(LineItem.product_id).where(*pricing.priced_filters())
    return int(
        await session.scalar(
            select(func.count(Product.id)).where(
                Product.merged_into_id.is_(None),
                Product.id.not_in(priced),
            )
        )
        or 0
    )


async def data_health(session: AsyncSession) -> DataHealth:
    """Panelin altındaki verinin durumu — tek çağrı, üç ölçüm."""
    groups = await duplicate_groups(session)
    extra_ids = [receipt_id for group in groups for receipt_id in group.extra_ids]

    total = Decimal(
        str(await session.scalar(select(func.sum(ExpenseRecord.grand_total))) or 0)
    )
    duplicate_amount = Decimal("0.00")
    if extra_ids:
        duplicate_amount = Decimal(
            str(
                await session.scalar(
                    select(func.sum(ExpenseRecord.grand_total)).where(
                        ExpenseRecord.receipt_id.in_(extra_ids)
                    )
                )
                or 0
            )
        )

    return DataHealth(
        uncategorized=await _uncategorized(session),
        duplicate_receipts=len(extra_ids),
        unpriced_products=await _unpriced_products(session),
        duplicate_groups=groups,
        duplicate_amount=duplicate_amount,
        total_amount=total,
    )
