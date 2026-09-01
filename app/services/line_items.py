"""Fiş satır kalemlerinin tabloya alınması.

AI zaten `raw_extraction.line_items` içinde satırları döndürüyordu ama veri
yalnızca JSON'da duruyordu: sorgulanamıyor, fiyat geçmişi çıkarılamıyordu.
Burada o JSON deterministik olarak `line_items` tablosuna çevriliyor.

Satır tutarı ile miktar varsa birim fiyat türetilir (fişlerin çoğunda birim
fiyat basılı değildir). Miktar okunamazsa satır yine kaydedilir — ürünün o
tarihte alındığı bilgisi, kaç liraya alındığından bağımsız olarak değerli.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import LineItem
from app.services import normalize, product as product_service, units

logger = logging.getLogger(__name__)


@dataclass
class VatBasis:
    """Satır tutarlarının KDV durumu ve belgenin efektif oranı."""

    included: bool | None
    rate: Decimal | None
    reason: str


def detect_vat_basis(
    line_total: Decimal,
    subtotal: Decimal | None,
    vat_total: Decimal | None,
    grand_total: Decimal | None,
) -> VatBasis:
    """Satır tutarları KDV dahil mi hariç mi — tahmin değil, ölçüm.

    Gerçek veride iki desen de var:
    - ÖKC fişi (Migros): satırlar toplamı **genel toplama** eşit -> KDV dahil.
    - e-Fatura (META): satırlar toplamı **ara toplama** eşit -> KDV hariç.

    Hangisine daha yakınsa o kabul edilir. İkisi de yoksa ya da eşit uzaksa
    `included=None` döner; maliyet raporunda "KDV durumu bilinmiyor" olarak
    işaretlenir. Yanlış tarafa yuvarlamak maliyeti %20 kaydırırdı.
    """
    rate: Decimal | None = None
    if subtotal and subtotal > 0 and vat_total is not None:
        rate = (vat_total / subtotal).quantize(Decimal("0.0001"))

    if line_total <= 0:
        return VatBasis(None, rate, "satır toplamı yok")

    to_subtotal = abs(line_total - subtotal) if subtotal is not None else None
    to_grand = abs(line_total - grand_total) if grand_total is not None else None

    if to_subtotal is None and to_grand is None:
        return VatBasis(None, rate, "belge toplamları yok")
    if to_grand is None:
        return VatBasis(False, rate, "yalnızca ara toplam biliniyor")
    if to_subtotal is None:
        return VatBasis(True, rate, "yalnızca genel toplam biliniyor")
    if to_subtotal == to_grand:
        return VatBasis(None, rate, "iki toplama eşit uzaklıkta")
    if to_subtotal < to_grand:
        return VatBasis(False, rate, "satırlar ara toplama denk geliyor")
    return VatBasis(True, rate, "satırlar genel toplama denk geliyor")


async def store(
    session: AsyncSession,
    *,
    receipt_id: int,
    raw_extraction: dict | None,
    supplier_id: int | None = None,
    document_date: datetime | None = None,
    subtotal: Decimal | None = None,
    vat_total: Decimal | None = None,
    grand_total: Decimal | None = None,
) -> list[LineItem]:
    """`raw_extraction.line_items` -> `line_items` tablosu.

    Aynı fiş yeniden işlenirse önceki satırlar silinip yeniden yazılır
    (idempotent): fallback modeliyle ikinci kez okunan fiş satırları
    çoğaltmasın.
    """
    rows = (raw_extraction or {}).get("line_items") or []
    if not isinstance(rows, list):
        logger.warning("Fiş %s: line_items beklenen biçimde değil.", receipt_id)
        return []

    await session.execute(delete(LineItem).where(LineItem.receipt_id == receipt_id))

    # KDV tabanı satır bazında değil **belge bazında** belirlenir: tek bir
    # satıra bakarak anlaşılamaz, toplamların hangisine denk geldiğine bakılır.
    parsed = []
    line_total = Decimal("0")
    for index, row in enumerate(rows, start=1):
        if not isinstance(row, dict):
            continue
        raw_name = (row.get("name") or "").strip()
        if not raw_name:
            continue
        amount = normalize.parse_money(row.get("amount_raw"))
        if amount is not None:
            line_total += amount
        parsed.append((index, raw_name, row, amount))

    basis = detect_vat_basis(line_total, subtotal, vat_total, grand_total)
    logger.debug("Fiş %s KDV tabanı: %s (%s)", receipt_id, basis.included, basis.reason)

    stored: list[LineItem] = []
    for index, raw_name, row, amount in parsed:
        quantity_raw = row.get("quantity")
        quantity, unit = units.parse_quantity(quantity_raw)

        product = await product_service.resolve(
            session, raw_name=raw_name, base_unit=unit
        )

        item = LineItem(
            receipt_id=receipt_id,
            line_no=index,
            raw_name=raw_name[:256],
            normalized_name=product_service.normalize_product_name(raw_name)[:256],
            product_id=product.id if product else None,
            quantity=quantity,
            unit=unit,
            quantity_raw=str(quantity_raw)[:64] if quantity_raw else None,
            amount=amount,
            unit_price=units.unit_price(amount, quantity),
            vat_included=basis.included,
            vat_rate=basis.rate,
            supplier_id=supplier_id,
            document_date=document_date,
        )
        session.add(item)
        stored.append(item)

    return stored
