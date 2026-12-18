"""Ürün kartı çözümleme.

Tedarikçiden ayrı bir dosya çünkü **kural farklı**: tedarikçide bulanık
eşleşme öneriye dönüşür, üründe hiç yapılmaz.

Neden: ürün adları kısa ve birbirine benzer, ayırt eden şey küçük bir token
oluyor — "SUT 1L" / "SUT 500ML", "TAM YAGLI" / "YARIM YAGLI", "DANA KIYMA" /
"KUZU KIYMA". Bunlarda %90 benzerlik normaldir ve birleştirmek tabak
maliyetini sessizce yanlışlar. Emin olamadığımızda yeni kart açıyoruz: fazla
kart raporda görülür ve elle birleştirilir, yanlış kart görünmez.
"""
from __future__ import annotations

import re

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Product, ProductAlias
from app.services.supplier import fold

_PUNCT = re.compile(r"[^\w\s]", re.UNICODE)
_SPACES = re.compile(r"\s+")
# Fiş satırlarının başındaki kasa/stok kodu: "001 DOMATES", "12345678 SUT"
_LEADING_CODE = re.compile(r"^\d{3,}\s+")


def normalize_product_name(raw: str | None) -> str:
    """'Dmstc Süt 1L' -> 'DMSTC SUT 1L'.

    Boyut/gramaj token'ları KORUNUR: ürün kimliğinin parçası.
    """
    if not raw:
        return ""
    text = fold(str(raw))
    text = _LEADING_CODE.sub("", text)
    text = _PUNCT.sub(" ", text)
    return " ".join(t for t in _SPACES.split(text) if t)


async def _follow(session: AsyncSession, product: Product | None) -> Product | None:
    seen: set[int] = set()
    while product is not None and product.merged_into_id is not None:
        if product.id in seen:
            return product
        seen.add(product.id)
        product = await session.get(Product, product.merged_into_id)
    return product


async def find_exact(session: AsyncSession, raw_name: str | None) -> Product | None:
    """Explicit exact alias wins over an automatically created raw-name card."""
    normalized = normalize_product_name(raw_name)
    if not normalized:
        return None
    alias = await session.scalar(select(ProductAlias).where(ProductAlias.normalized_name == normalized))
    if alias:
        return await _follow(session, await session.get(Product, alias.product_id))
    return await session.scalar(select(Product).where(
        Product.normalized_name == normalized, Product.merged_into_id.is_(None)))


async def resolve(
    session: AsyncSession, *, raw_name: str | None, base_unit: str | None = None
) -> Product | None:
    """Satır adını ürün kartına bağlar; yoksa yeni kart açar.

    Kayıt eklenir ama commit edilmez — çağıran işlemin parçası kalır.
    """
    normalized = normalize_product_name(raw_name)
    if not normalized:
        return None

    found = await find_exact(session, raw_name)

    if found is not None:
        # Birim ilk kez öğrenildiyse karta işle.
        if base_unit and not found.base_unit:
            found.base_unit = base_unit
        return found

    product = Product(
        name=str(raw_name).strip(),
        normalized_name=normalized,
        base_unit=base_unit,
    )
    session.add(product)
    await session.flush()
    return product

# Manager-controlled product introduction. Matching remains exact, never semantic.
class ProductMappingError(ValueError):
    pass


def _manager(actor):
    from app.core.enums import Role
    if not actor.is_active or actor.role not in {Role.admin, Role.manager}:
        raise ProductMappingError("Bu işlem için yönetici yetkisi gerekiyor.")


async def ensure_alias(session, product, raw_name):
    """Reserve an exact alias without overwriting any existing mapping."""
    normalized = normalize_product_name(raw_name)
    if not normalized or len(normalized) > 256:
        raise ProductMappingError("Geçerli bir ürün adı gerekiyor (en fazla 256 karakter).")
    alias = await session.scalar(select(ProductAlias)
        .where(ProductAlias.normalized_name == normalized).with_for_update())
    if alias is not None:
        owner = await _follow(session, await session.get(Product, alias.product_id))
        if owner is None or owner.id != product.id:
            raise ProductMappingError("Bu fiş adı başka bir ürün kartına bağlı. Kalıcı eşleştirme değiştirilemez; yalnızca bu satırı düzeltin.")
        return alias
    canonical = await session.scalar(select(Product).where(
        Product.normalized_name == normalized, Product.merged_into_id.is_(None)))
    if canonical and canonical.id != product.id and canonical.reviewed_at is not None:
        raise ProductMappingError("Bu ad başka bir tanıtılmış ürün kartının adı.")
    alias = ProductAlias(product_id=product.id, raw_name=raw_name,
                         normalized_name=normalized)
    session.add(alias)
    await session.flush()
    return alias


def _unmapped_query():
    from sqlalchemy import or_, exists
    from app.core.enums import ReceiptStatus
    from app.db.models import LineItem, Receipt
    # Old explicit aliases are evidence of a human link; no historical guessing.
    has_alias = exists(select(ProductAlias.id).where(
        ProductAlias.normalized_name == LineItem.normalized_name,
        ProductAlias.product_id == LineItem.product_id))
    return (select(LineItem.id, LineItem.normalized_name)
        .join(Receipt, Receipt.id == LineItem.receipt_id)
        .outerjoin(Product, Product.id == LineItem.product_id)
        .where(Receipt.status.notin_([ReceiptStatus.rejected, ReceiptStatus.cancelled]),
               or_(LineItem.product_id.is_(None), Product.id.is_(None),
                   Product.merged_into_id.is_not(None),
                   (Product.reviewed_at.is_(None) & ~has_alias))))


async def unmapped(session, *, offset=0, limit=25):
    """One row per exact receipt spelling, bounded and batched."""
    from sqlalchemy import func
    from app.core.enums import ReceiptStatus
    from app.db.models import LineItem, ExpenseRecord, Supplier, Receipt
    from app.services import report as rpt, units
    from app.services.effective_dates import line_date_sql
    candidate = _unmapped_query().subquery()
    total = await session.scalar(select(func.count(func.distinct(candidate.c.normalized_name))))
    ranked = (select(LineItem.id.label("line_id"), LineItem.normalized_name,
        func.row_number().over(partition_by=LineItem.normalized_name,
            order_by=(line_date_sql().desc(), LineItem.id.desc())).label("position"))
        .join(candidate, candidate.c.id == LineItem.id).subquery())
    names = (select(ranked.c.line_id).where(ranked.c.position == 1)
             .order_by(ranked.c.line_id.desc()).offset(offset).limit(limit))
    selected = list((await session.execute(
        select(LineItem, Supplier.name, line_date_sql())
        .outerjoin(Supplier, Supplier.id == LineItem.supplier_id)
        .where(LineItem.id.in_(names)).order_by(LineItem.id.desc()))).all())
    normalized = [row[0].normalized_name for row in selected]
    counts = dict((await session.execute(select(LineItem.normalized_name,
        func.count(func.distinct(LineItem.receipt_id))).join(Receipt)
        .where(LineItem.normalized_name.in_(normalized),
               Receipt.status.notin_([ReceiptStatus.rejected, ReceiptStatus.cancelled]))
        .group_by(LineItem.normalized_name))).all()) if normalized else {}
    return {"count": total or 0, "offset": offset, "limit": limit, "items": [
        {"line_item_id": item.id, "raw_name": item.raw_name,
         "normalized_name": item.normalized_name, "receipt_id": item.receipt_id,
         "date": rpt.as_local(effective).strftime("%d.%m.%Y") if effective else None,
         "supplier": supplier, "quantity_raw": item.quantity_raw,
         "quantity": units.format_quantity(item.quantity, item.unit),
         "unit": item.unit, "amount": rpt.money(item.amount) if item.amount is not None else None,
         "unit_price": rpt.money(item.unit_price) if item.unit_price is not None else None,
         "document_count": counts.get(item.normalized_name, 0)}
        for item, supplier, effective in selected]}


async def choices(session, *, query="", limit=50):
    """Literal search is a manual picker, never an automatic fuzzy match."""
    normalized = normalize_product_name(query)
    stmt = select(Product).where(Product.merged_into_id.is_(None))
    if normalized:
        stmt = stmt.where(Product.normalized_name.contains(normalized, autoescape=True))
    rows = await session.scalars(stmt.order_by(Product.reviewed_at.desc(), Product.name).limit(limit))
    return [{"id": p.id, "name": p.name, "base_unit": p.base_unit,
             "reviewed": p.reviewed_at is not None} for p in rows]


async def map_line_item(session, *, line_item_id, actor, product_id=None,
                        create=None, remember_alias=True, include_history=False,
                        quantity_raw=None):
    """Create/link the card, exact alias, affected facts and audit atomically."""
    from datetime import datetime, timezone
    from sqlalchemy.exc import IntegrityError
    from app.core.enums import ReceiptStatus, ReceiptKind
    from app.db.models import Category, LineItem, Receipt
    from app.services import expense, units
    _manager(actor)
    if include_history and not remember_alias:
        raise ProductMappingError("Geçmiş satırlar için kalıcı eşleştirme seçilmeli.")
    if (create is None) == (product_id is None):
        raise ProductMappingError("Mevcut ürün veya yeni ürün bilgisi seçin.")
    try:
        async with session.begin_nested():
            item = await session.scalar(select(LineItem).where(LineItem.id == line_item_id)
                .with_for_update().execution_options(populate_existing=True))
            if item is None:
                raise ProductMappingError("Fiş satırı bulunamadı.")
            receipt = await session.get(Receipt, item.receipt_id)
            if receipt.kind != ReceiptKind.expense or receipt.status in {
                ReceiptStatus.rejected, ReceiptStatus.cancelled, ReceiptStatus.processing,
            }:
                raise ProductMappingError("Bu belgenin ürünleri düzenlenemez.")
            normalized = normalize_product_name(item.raw_name)
            if not normalized or normalized != item.normalized_name:
                raise ProductMappingError("Satır adı tutarsız; belgeyi kontrol edin.")
            if create is not None:
                name = str(create.get("name") or "").strip()
                normalized_card = normalize_product_name(name)
                if not normalized_card or len(name) > 256 or len(normalized_card) > 256:
                    raise ProductMappingError("Ürün adı zorunlu ve en fazla 256 karakter olmalı.")
                # Reuse units.py: gr/ml become kg/lt; quantities are NEVER changed here.
                _, base_unit = units.parse_quantity("1 " + str(create.get("base_unit") or ""))
                if create.get("base_unit") not in {*units.BASE_UNITS, "gr", "ml"} or base_unit not in units.BASE_UNITS:
                    raise ProductMappingError("Geçerli bir temel birim seçin.")
                category_id = create.get("category_id")
                if category_id is not None and await session.get(Category, category_id) is None:
                    raise ProductMappingError("Kategori bulunamadı.")
                if await session.scalar(select(Product.id).where(Product.normalized_name == normalized_card)):
                    raise ProductMappingError("Bu adla ürün kartı var; mevcut ürünü seçin.")
                note = str(create.get("note") or "").strip()
                if len(note) > 255:
                    raise ProductMappingError("Not en fazla 255 karakter olabilir.")
                target = Product(name=name, normalized_name=normalized_card, base_unit=base_unit,
                    category_id=category_id, note=note or None)
                session.add(target)
                await session.flush()
            else:
                target = await session.scalar(select(Product).where(Product.id == product_id)
                    .with_for_update().execution_options(populate_existing=True))
                if target is None or target.merged_into_id is not None:
                    raise ProductMappingError("Etkin ürün kartı bulunamadı.")
            corrected_quantity = None
            if quantity_raw is not None:
                corrected_quantity, corrected_unit = units.parse_quantity(quantity_raw)
                if corrected_quantity is None or corrected_quantity <= 0 or corrected_quantity > 1000000:
                    raise ProductMappingError("Toplam miktarı birimiyle yazın; örneğin 1000 ml veya 1 lt.")
                if corrected_unit != target.base_unit:
                    raise ProductMappingError("Toplam miktarın birimi seçilen ürünün temel birimiyle uyuşmalı.")
            if remember_alias:
                await ensure_alias(session, target, item.raw_name)
            affected = [item]
            if include_history:
                affected = list(await session.scalars(select(LineItem).join(Receipt)
                    .where(LineItem.normalized_name == normalized,
                           Receipt.kind == ReceiptKind.expense,
                           Receipt.status.notin_([ReceiptStatus.rejected, ReceiptStatus.cancelled,
                                                 ReceiptStatus.processing]))
                    .order_by(LineItem.id).with_for_update()))
                # Never trust a stale normalized field to widen the scope.
                if any(normalize_product_name(row.raw_name) != normalized for row in affected):
                    raise ProductMappingError("Geçmiş satır adları tutarsız; yalnızca bu satırı düzeltin.")
            old = {"lines": [{"id": row.id, "product_id": row.product_id} for row in affected],
                   "product_reviewed_at": target.reviewed_at.isoformat() if target.reviewed_at else None}
            if corrected_quantity is not None:
                old["quantity"] = {"raw": item.quantity_raw, "value": str(item.quantity) if item.quantity is not None else None,
                                   "unit": item.unit, "unit_price": str(item.unit_price) if item.unit_price is not None else None}
                item.quantity_raw = quantity_raw
                item.quantity = corrected_quantity
                item.unit = corrected_unit
                item.unit_price = units.unit_price(item.amount, corrected_quantity)
            target.reviewed_at = target.reviewed_at or datetime.now(timezone.utc)
            for row in affected:
                row.product_id = target.id
            details = {"product_id": target.id, "raw_name": item.raw_name, "normalized_alias": normalized,
                       "affected_line_item_count": len(affected), "include_history": include_history,
                       "remember_alias": remember_alias, "base_unit": target.base_unit,
                       "category_id": target.category_id, "note": target.note}
            if corrected_quantity is not None:
                details["quantity"] = {"line_item_id": item.id, "raw": quantity_raw,
                    "value": str(item.quantity), "unit": item.unit,
                    "unit_price": str(item.unit_price) if item.unit_price is not None else None}
            actions = ["change_line_item_product"]
            if remember_alias:
                actions.append("assign_product_alias")
            if create is not None:
                actions.append("create_product_from_line_item")
            for action in actions:
                await expense.audit(session, actor_id=actor.id, action=action,
                    receipt_id=item.receipt_id, old=old, new=details, source="panel")
            await session.flush()
            warnings = []
            if any(row.unit != target.base_unit for row in affected):
                warnings.append("Satır birimi ürünün temel birimiyle farklı. Ambalaj dönüşümü tanımlı değil; bu satırlar maliyet fiyatına alınmaz.")
            result = dict(details, product_name=target.name, warnings=warnings)
        await session.commit()
        return result
    except IntegrityError:
        await session.rollback()
        raise ProductMappingError("Ürün adı veya alias başka bir işlemde kaydedildi; listeyi yenileyin.") from None
    except Exception:
        await session.rollback()
        raise
