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


async def resolve(
    session: AsyncSession, *, raw_name: str | None, base_unit: str | None = None
) -> Product | None:
    """Satır adını ürün kartına bağlar; yoksa yeni kart açar.

    Kayıt eklenir ama commit edilmez — çağıran işlemin parçası kalır.
    """
    normalized = normalize_product_name(raw_name)
    if not normalized:
        return None

    found = await session.scalar(
        select(Product).where(
            Product.normalized_name == normalized, Product.merged_into_id.is_(None)
        )
    )
    if found is None:
        alias = await session.scalar(
            select(ProductAlias).where(ProductAlias.normalized_name == normalized)
        )
        if alias is not None:
            found = await _follow(session, await session.get(Product, alias.product_id))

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
