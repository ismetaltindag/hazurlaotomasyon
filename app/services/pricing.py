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
from app.db.models import LineItem, Product, Receipt, Supplier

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


def priced_filters() -> list:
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
    ]


def _in_period(stmt: Select, start: datetime | None, end: datetime | None) -> Select:
    if start is not None:
        stmt = stmt.where(
            LineItem.document_date >= start, LineItem.document_date < end
        )
    return stmt


async def _last_purchase(
    session: AsyncSession, product_id: int, before: datetime | None = None
) -> PricePoint | None:
    stmt = (
        select(LineItem, Supplier.name)
        .outerjoin(Supplier, LineItem.supplier_id == Supplier.id)
        .where(LineItem.product_id == product_id, *priced_filters())
        .order_by(LineItem.document_date.desc(), LineItem.id.desc())
        .limit(1)
    )
    if before is not None:
        stmt = stmt.where(LineItem.document_date < before)

    row = (await session.execute(stmt)).first()
    if row is None:
        return None
    item, supplier_name = row
    return PricePoint(
        receipt_id=item.receipt_id,
        document_date=item.document_date,
        supplier_name=supplier_name,
        unit_price=Decimal(str(item.unit_price)),
        quantity=Decimal(str(item.quantity)) if item.quantity is not None else None,
        unit=item.unit,
    )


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
            LineItem.document_date >= start,
            LineItem.document_date < end,
            # "Ne aldım" sorusunun cevabı da yalnızca kesinleşmiş belgelerden
            # kurulur: onaylanmamış bir fişteki satır henüz bir alış değil.
            approved_receipt_filter(),
        )
        .order_by(LineItem.document_date, LineItem.receipt_id, LineItem.line_no)
    )
    return [(item, product_name, supplier_name) for item, product_name, supplier_name in (await session.execute(stmt)).all()]
