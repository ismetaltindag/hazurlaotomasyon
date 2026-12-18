"""Ürün fiyat geçmişi — reçete maliyetinin besleyeceği katman.

Karar (2026-08-04, İsmet): malzeme maliyeti **seçilen dönemin ortalaması**
üzerinden hesaplanır.

Ortalama *miktar ağırlıklı*: dönemin toplam harcaması / dönemin toplam
miktarı. Basit ortalama alsaydık 0,2 kg'lık bir alışla 50 kg'lık bir alış
eşit ağırlıkta olurdu ve maliyet gerçeği yansıtmazdı.

Havuza yalnızca **onaylanmış** belgelerin satırları girer (bkz.
`priced_filters` — geçerli fiyat satırının tek tanımı). Bekleyen ya da
reddedilmiş bir belgeden fiyat türetmek, olmayan bir alışı fiyat geçmişine
yazmak olurdu.

Dönemde o üründen hiç alış yoksa fiyat **dönem dışındaki en son alıştan**
gelir ve `source="donem_disi"` olarak işaretlenir. Arayüz bunu göstermek
zorunda: sessizce eski fiyatı kullanmak, kullanıcının bilmediği bir varsayımla
maliyet üretmek olurdu. Hiç alış yoksa `source="yok"` ve fiyat None — sıfır
göstermek en kötüsü olurdu.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.enums import ReceiptStatus
from app.db.models import ExpenseRecord, LineItem, Product, Receipt, Supplier
from app.services.effective_dates import line_date_sql

CENT = Decimal("0.0001")


@dataclass
class PricePoint:
    """Tek bir alış — "şu tarihte, şu tedarikçiden, şu birim fiyata"."""

    receipt_id: int
    document_date: datetime | None
    supplier_name: str | None
    unit_price: Decimal
    quantity: Decimal | None
    unit: str | None


@dataclass
class ProductPrice:
    product_id: int
    name: str
    unit: str | None
    # Dönem ortalaması (miktar ağırlıklı) ya da dönem dışı son fiyat
    price: Decimal | None
    # "donem"      dönemin miktar ağırlıklı ortalaması (belgeden)
    # "donem_disi" dönemde alış yok, en son bilinen belge fiyatı
    # "elle"       hiç belge fiyatı yok, ürün kartına elle girilmiş referans
    # "yok"        hiçbir fiyat yok — tutar gösterilmez
    source: str
    purchases: int          # dönemdeki alış satırı sayısı
    total_amount: Decimal   # dönemde bu ürüne ödenen toplam
    total_quantity: Decimal
    last: PricePoint | None


# Fiyat havuzuna hangi belge durumu girer. Tek elemanlı ama liste: ileride
# başka bir kesinleşmiş durum eklenirse tek yerden genişler.
PRICE_POOL_STATUSES: tuple[ReceiptStatus, ...] = (ReceiptStatus.approved,)


def approved_receipt_filter():
    """Satırın **kesinleşmiş** bir belgeden geldiği koşulu.

    Fiyat alanlarını şart koşmaz; "o tarihte ne aldım" gibi sorularda tek
    başına kullanılır. Fiyat hesapları `priced_filters()` üzerinden geçer.
    """
    return LineItem.receipt_id.in_(
        select(Receipt.id).where(Receipt.status.in_(PRICE_POOL_STATUSES))
    )


def priced_filters(*, compatible_units: bool = True) -> list:
    """**Geçerli fiyat satırının tek tanımı.**

    Dönem ortalaması, son alış, fiyat alarmı, reçete maliyeti ve menü
    kârlılığı — hepsi buradan geçmek zorunda. Aynı koşulları ikinci bir yere
    kopyalamak, iki ekranın farklı sayı göstermesinin en kısa yolu; nitekim
    `recipe._vat_context` bir süre kendi tanımını kullandı ve reddedilmiş bir
    belgeden KDV tabanı okuyabiliyordu.

    Kural: yalnızca **onaylanmış** belgenin satırı fiyat üretir. Bekleyen,
    reddedilen, okunamayan ya da taslak belge fiyat geçmişine girmez —
    onaylanmamış bir belge "bu ürüne şu parayı ödedim"in kanıtı değil.

    Karar (2026-08-28, İsmet): yanlış veriyle fiyat göstermek yerine veri
    olmadığını göstermek tercih edilir; bazı ürünler "yeterli veri yok"a
    düşse bile. Semantik mükerrer kontrolü gelene kadar bu filtre ilk
    güvenlik katmanı — ama tek katman değil, birebir mükerrer kopyalar hâlâ
    aynı belgeyi iki kez sayıyor (bkz. README "Bilinen açıklar").
    """
    return [
        approved_receipt_filter(),
        LineItem.product_id.is_not(None),
        LineItem.unit_price.is_not(None),
        LineItem.quantity.is_not(None),
        LineItem.quantity > 0,
        LineItem.amount.is_not(None),
        # Mapping a package to a volume card is not a verified conversion.
        LineItem.product_id.in_(select(Product.id).where(
            (Product.base_unit.is_(None)) | (Product.base_unit == LineItem.unit)).correlate(LineItem)) if compatible_units else True,
    ]


def _in_period(stmt: Select, start: datetime | None, end: datetime | None) -> Select:
    if start is not None:
        stmt = stmt.where(
            line_date_sql() >= start, line_date_sql() < end
        )
    return stmt


async def _last_purchase(
    session: AsyncSession, product_id: int, before: datetime | None = None
) -> PricePoint | None:
    stmt = (
        select(LineItem, Supplier.name, line_date_sql())
        .outerjoin(Supplier, LineItem.supplier_id == Supplier.id)
        .where(LineItem.product_id == product_id, *priced_filters())
        .order_by(line_date_sql().desc(), LineItem.id.desc())
        .limit(1)
    )
    if before is not None:
        stmt = stmt.where(line_date_sql() < before)

    row = (await session.execute(stmt)).first()
    if row is None:
        return None
    item, supplier_name, effective_date = row
    return PricePoint(
        receipt_id=item.receipt_id,
        document_date=effective_date,
        supplier_name=supplier_name,
        unit_price=Decimal(str(item.unit_price)),
        quantity=Decimal(str(item.quantity)) if item.quantity is not None else None,
        unit=item.unit,
    )


async def comparable_changes(session: AsyncSession, *, start: datetime, end: datetime) -> dict:
    """Latest two approved purchase documents per product/supplier, batched.

    Rank BEFORE testing comparability: never skip a newer incompatible price
    to manufacture a change against an older price. Ambiguous multiple lines
    per document and package/adet units are deliberately not compared.
    Existing weighted-average and manual-price behavior is unchanged.
    """
    from app.services import report as rpt

    ranked = select(
        LineItem.id.label('item_id'),
        func.dense_rank().over(
            partition_by=(LineItem.product_id, LineItem.supplier_id),
            order_by=(line_date_sql().desc(), LineItem.receipt_id.desc()),
        ).label('position'),
    ).where(*priced_filters(compatible_units=False), line_date_sql() < end).subquery()
    rows = (await session.execute(
        select(LineItem, Product.name, Supplier.name, ExpenseRecord.currency, line_date_sql(), Product.base_unit)
        .join(ranked, ranked.c.item_id == LineItem.id)
        .join(Product, Product.id == LineItem.product_id)
        .join(Supplier, Supplier.id == LineItem.supplier_id)
        .join(ExpenseRecord, ExpenseRecord.receipt_id == LineItem.receipt_id)
        .where(ranked.c.position <= 2, Product.merged_into_id.is_(None), Supplier.merged_into_id.is_(None))
        .order_by(line_date_sql().desc(), LineItem.receipt_id.desc(), LineItem.id.desc())
    )).all()
    groups = {}
    for row in rows:
        groups.setdefault((row[0].product_id, row[0].supplier_id), []).append(row)
    changes, excluded = [], 0
    for rows in groups.values():
        current, product_name, supplier_name, currency, current_date, base_unit = rows[0]
        if rpt.as_local(current_date) < rpt.as_local(start):
            continue
        if len(rows) != 2:
            excluded += 1
            continue
        previous, _, _, previous_currency, previous_date, _ = rows[1]
        if (current.receipt_id == previous.receipt_id
            or (base_unit is not None and current.unit != base_unit)
            or current.unit not in ('kg', 'lt') or current.unit != previous.unit
            or currency != 'TRY' or currency != previous_currency
            or current.vat_included is None or previous.vat_included is None
            or current.vat_included != previous.vat_included
            or current.vat_rate is None or current.vat_rate != previous.vat_rate
            or previous.unit_price <= 0 or current.unit_price <= 0):
            excluded += 1
            continue
        if current.unit_price == previous.unit_price:
            continue
        changes.append(dict(
            product_id=current.product_id, product_name=product_name,
            supplier_id=current.supplier_id, supplier_name=supplier_name,
            unit=current.unit, currency=currency, comparable=True,
            vat_included=current.vat_included, vat_rate=current.vat_rate,
            previous_price=previous.unit_price, current_price=current.unit_price,
            percentage_change=rpt.change_percent(current.unit_price, previous.unit_price),
            previous_date=rpt.as_local(previous_date).date().isoformat(),
            current_date=rpt.as_local(current_date).date().isoformat(),
            previous_receipt_id=previous.receipt_id, current_receipt_id=current.receipt_id,
        ))
    changes.sort(key=lambda row: (-abs(row['percentage_change']), row['product_id'], row['supplier_id']))
    return {'rows': changes[:10], 'total': len(changes), 'excluded_pairs': excluded}


async def product_price(
    session: AsyncSession,
    product: Product,
    *,
    start: datetime | None = None,
    end: datetime | None = None,
) -> ProductPrice:
    """Bir ürünün dönem fiyatını hesaplar (miktar ağırlıklı ortalama)."""
    stmt = _in_period(
        select(
            func.sum(LineItem.amount),
            func.sum(LineItem.quantity),
            func.count(LineItem.id),
        ).where(LineItem.product_id == product.id, *priced_filters()),
        start,
        end,
    )
    total_amount, total_quantity, purchases = (await session.execute(stmt)).one()

    total_amount = Decimal(str(total_amount or 0))
    total_quantity = Decimal(str(total_quantity or 0))
    purchases = int(purchases or 0)

    last = await _last_purchase(session, product.id)

    if purchases and total_quantity > 0:
        price = (total_amount / total_quantity).quantize(CENT, rounding=ROUND_HALF_UP)
        source = "donem"
    elif last is not None:
        # Dönemde alış yok — en son bilinen fiyata düşülüyor, işaretlenerek.
        price = last.unit_price
        source = "donem_disi"
    elif product.manual_unit_price is not None:
        # **En son sıra.** Elle girilen fiyat belgeden gelenin yerine geçmiyor;
        # yalnızca hiç belge fiyatı yokken devreye giriyor ve "elle" olarak
        # etiketleniyor. Bu sıralama önemli: elle girilen bir tahmin, gerçek
        # alış fiyatını gölgelerse maliyet sessizce yanlışa döner.
        price = Decimal(str(product.manual_unit_price)).quantize(
            CENT, rounding=ROUND_HALF_UP
        )
        source = "elle"
    else:
        price = None
        source = "yok"

    return ProductPrice(
        product_id=product.id,
        name=product.name,
        # Elle fiyat kendi birimiyle girilmiş olabilir (kart birimi hiç
        # öğrenilmemişse); o zaman ekranda gösterilen birim de o.
        unit=product.base_unit or (
            product.manual_price_unit if source == "elle" else None
        ),
        price=price,
        source=source,
        purchases=purchases,
        total_amount=total_amount,
        total_quantity=total_quantity,
        last=last,
    )


async def price_list(
    session: AsyncSession,
    *,
    start: datetime | None = None,
    end: datetime | None = None,
) -> list[ProductPrice]:
    """Tüm ürünlerin dönem fiyatı — harcamaya göre azalan."""
    products = (
        await session.scalars(
            select(Product).where(Product.merged_into_id.is_(None)).order_by(Product.name)
        )
    ).all()
    prices = [await product_price(session, p, start=start, end=end) for p in products]
    prices.sort(key=lambda p: (p.total_amount, p.purchases), reverse=True)
    return prices


async def purchases_on_date(
    session: AsyncSession, *, start: datetime, end: datetime
) -> list[tuple[LineItem, str | None, str | None]]:
    """Bir dönemde alınan ürün satırları — (satır, ürün adı, tedarikçi adı).

    "O tarihte hangi ürünleri aldım" sorusunun doğrudan cevabı.
    """
    stmt = (
        select(LineItem, Product.name, Supplier.name)
        .outerjoin(Product, LineItem.product_id == Product.id)
        .outerjoin(Supplier, LineItem.supplier_id == Supplier.id)
        .where(
            line_date_sql() >= start,
            line_date_sql() < end,
            # "Ne aldım" sorusunun cevabı da yalnızca kesinleşmiş belgelerden
            # kurulur: onaylanmamış bir fişteki satır henüz bir alış değil.
            approved_receipt_filter(),
        )
        .order_by(line_date_sql(), LineItem.receipt_id, LineItem.line_no)
    )
    return [(item, product_name, supplier_name) for item, product_name, supplier_name in (await session.execute(stmt)).all()]
