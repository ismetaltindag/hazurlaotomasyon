"""Tedarikçi çözümleme ve birleştirme — DB tarafı.

Saf normalizasyon/benzerlik `services/supplier.py`'de; burada yalnızca o
fonksiyonların veritabanına uygulanışı var.

Eşleştirme sırası (kesinden belirsize):

1. **Vergi/TC no** — en güçlü anahtar, birebir eşleşirse tartışma yok.
2. **Normalize ad** — birebir aynı kanonik ad.
3. **Alias** — yöneticinin daha önce "aynı firma" dediği yazım.
4. **Sıradan bağımsız anahtar** — aynı sözcükler, farklı sıra.
5. **Bulanık benzerlik** — eşiğin üstündeyse YENİ tedarikçi açılır ve
   yöneticiye "aynı firma mı?" diye sorulur. **Asla otomatik birleşmez.**

5. adımın neden otomatik olmadığı önemli: iki farklı firmayı tek cariye
toplamak, aynı firmayı ikiye bölmekten çok daha pahalı bir hata — birincisi
sessizce yanlış bakiye üretir, ikincisi sadece raporda iki satır gösterir.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.enums import MergeStatus
from app.db.models import (
    AuditLog,
    ExpenseRecord,
    Payment,
    LineItem,
    Personnel,
    Supplier,
    SupplierAlias,
    SupplierDebt,
    SupplierMergeSuggestion,
)
from app.services import supplier as norm

logger = logging.getLogger(__name__)


@dataclass
class Resolution:
    """Çözümleme sonucu — çağıran katman ne olduğunu bilsin diye açık."""

    supplier: Supplier | None
    created: bool = False
    matched_by: str = "yok"  # tax_number | normalized | alias | sort_key | new
    suggestion: SupplierMergeSuggestion | None = None


def _as_utc(value: datetime | None) -> datetime | None:
    """SQLite tzinfo saklamıyor; karşılaştırmadan önce UTC-aware yap."""
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


async def _follow(session: AsyncSession, found: Supplier | None) -> Supplier | None:
    """Birleştirme işaretçisini izleyerek yaşayan tedarikçiyi döndürür.

    Zincir uzunluğu sınırlı: veri bozulup döngü oluşsa bile sonsuza gitmesin.
    """
    seen: set[int] = set()
    while found is not None and found.merged_into_id is not None:
        if found.id in seen:
            logger.error("Tedarikçi birleştirme zincirinde döngü: %s", found.id)
            return found
        seen.add(found.id)
        found = await session.get(Supplier, found.merged_into_id)
    return found


# Ölü (birleştirilmiş) satırlar hiçbir aramada eşleşmemeli.
def _alive():
    return Supplier.merged_into_id.is_(None)


async def _by_tax_number(session: AsyncSession, tax: str) -> Supplier | None:
    return await session.scalar(
        select(Supplier).where(Supplier.tax_number == tax, _alive())
    )


async def _by_normalized(session: AsyncSession, normalized: str) -> Supplier | None:
    return await session.scalar(
        select(Supplier).where(Supplier.normalized_name == normalized, _alive())
    )


async def _by_alias(session: AsyncSession, normalized: str) -> Supplier | None:
    alias = await session.scalar(
        select(SupplierAlias).where(SupplierAlias.normalized_name == normalized)
    )
    if alias is None:
        return None
    return await _follow(session, await session.get(Supplier, alias.supplier_id))


async def _by_sort_key(session: AsyncSession, key: str) -> Supplier | None:
    if not key:
        return None
    return await session.scalar(
        select(Supplier).where(Supplier.sort_key == key, _alive())
    )


async def _rejected_before(
    session: AsyncSession, source_normalized: str, candidate_id: int
) -> bool:
    """Yönetici bu çifti daha önce 'ayrı firma' dediyse bir daha sorma."""
    rows = await session.scalars(
        select(SupplierMergeSuggestion)
        .join(Supplier, SupplierMergeSuggestion.source_supplier_id == Supplier.id)
        .where(
            SupplierMergeSuggestion.status == MergeStatus.rejected,
            SupplierMergeSuggestion.candidate_supplier_id == candidate_id,
            Supplier.normalized_name == source_normalized,
        )
    )
    return rows.first() is not None


async def _best_fuzzy(
    session: AsyncSession, normalized: str
) -> tuple[Supplier | None, float]:
    """Eşik üstündeki en benzer tedarikçiyi bulur.

    Tüm tedarikçiler belleğe alınıp karşılaştırılıyor: tablo işletme ölçeğinde
    birkaç yüz satır, SQL'de bulanık eşleştirme kurmaya değmez.
    """
    best: Supplier | None = None
    best_score = 0.0
    for candidate in await session.scalars(select(Supplier).where(_alive())):
        score = norm.similarity(normalized, candidate.normalized_name)
        if score > best_score:
            best, best_score = candidate, score
    if best is None or best_score < norm.SIMILARITY_THRESHOLD:
        return None, best_score
    return best, best_score


async def _ensure_alias(session: AsyncSession, supplier: Supplier, raw_name: str) -> None:
    """Bu yazım tedarikçiye bağlı değilse alias olarak kaydet."""
    normalized = norm.normalize_name(raw_name)
    if not normalized or normalized == supplier.normalized_name:
        return
    exists = await session.scalar(
        select(SupplierAlias).where(SupplierAlias.normalized_name == normalized)
    )
    if exists:
        return
    session.add(
        SupplierAlias(
            supplier_id=supplier.id,
            raw_name=raw_name,
            normalized_name=normalized,
            sort_key=norm.sort_key(normalized),
        )
    )


def _touch(supplier: Supplier, document_date: datetime | None) -> None:
    supplier.transaction_count = (supplier.transaction_count or 0) + 1
    current = _as_utc(supplier.last_document_date)
    incoming = _as_utc(document_date)
    if incoming and (current is None or incoming > current):
        supplier.last_document_date = incoming


async def resolve(
    session: AsyncSession,
    *,
    raw_name: str | None,
    tax_number: str | None = None,
    document_date: datetime | None = None,
    receipt_id: int | None = None,
) -> Resolution:
    """Belgeden okunan tedarikçi adını `Supplier` kaydına bağlar.

    Kayıt eklenir ama **commit edilmez** — çağıran işlemin parçası kalır.
    """
    normalized = norm.normalize_name(raw_name)
    if not normalized:
        return Resolution(supplier=None, matched_by="yok")

    tax = norm.normalize_tax_number(tax_number)
    key = norm.sort_key(normalized)

    # 1-4: kesin eşleşmeler
    found, matched_by = None, "new"
    if tax:
        found = await _by_tax_number(session, tax)
        matched_by = "tax_number"
    if found is None:
        found = await _by_normalized(session, normalized)
        matched_by = "normalized" if found else matched_by
    if found is None:
        found = await _by_alias(session, normalized)
        matched_by = "alias" if found else matched_by
    if found is None:
        found = await _by_sort_key(session, key)
        matched_by = "sort_key" if found else matched_by

    if found is not None:
        # Vergi no ilk kez öğrenildiyse tedarikçiye işle.
        if tax and not found.tax_number:
            found.tax_number = tax
        await _ensure_alias(session, found, str(raw_name))
        _touch(found, document_date)
        return Resolution(supplier=found, matched_by=matched_by)

    # 5: bulanık — yeni tedarikçi aç, kararı yöneticiye bırak
    candidate, score = await _best_fuzzy(session, normalized)

    created = Supplier(
        name=str(raw_name).strip(),
        normalized_name=normalized,
        sort_key=key,
        tax_number=tax,
    )
    session.add(created)
    await session.flush()  # id lazım
    _touch(created, document_date)

    suggestion = None
    if candidate is not None and not await _rejected_before(
        session, normalized, candidate.id
    ):
        suggestion = SupplierMergeSuggestion(
            receipt_id=receipt_id,
            source_supplier_id=created.id,
            candidate_supplier_id=candidate.id,
            score=Decimal(f"{score:.3f}"),
            status=MergeStatus.pending,
        )
        session.add(suggestion)
        logger.info(
            "Tedarikçi birleştirme önerisi: %r ~ %r (%.2f)",
            created.name,
            candidate.name,
            score,
        )

    return Resolution(
        supplier=created, created=True, matched_by="new", suggestion=suggestion
    )


async def pending_suggestion(
    session: AsyncSession, receipt_id: int
) -> SupplierMergeSuggestion | None:
    return await session.scalar(
        select(SupplierMergeSuggestion).where(
            SupplierMergeSuggestion.receipt_id == receipt_id,
            SupplierMergeSuggestion.status == MergeStatus.pending,
        )
    )


async def _accept_merge(
    session: AsyncSession, suggestion: SupplierMergeSuggestion, manager: Personnel
) -> tuple[Supplier, str]:
    """Öneriyi kabul eder: source'un her şeyi candidate'a taşınır.

    Geri dönüş: (kalan tedarikçi, taşınan kaynağın adı).
    """
    suggestion = await session.scalar(select(SupplierMergeSuggestion)
        .where(SupplierMergeSuggestion.id == suggestion.id).with_for_update()
        .execution_options(populate_existing=True))
    if suggestion is None or suggestion.status != MergeStatus.pending:
        raise ValueError("Bu birleştirme önerisi artık beklemiyor.")
    ids = sorted({suggestion.source_supplier_id, suggestion.candidate_supplier_id})
    suppliers = {s.id: s for s in await session.scalars(
        select(Supplier).where(Supplier.id.in_(ids)).order_by(Supplier.id)
        .with_for_update().execution_options(populate_existing=True))}
    source = suppliers.get(suggestion.source_supplier_id)
    target = suppliers.get(suggestion.candidate_supplier_id)
    if source is None or target is None:
        raise ValueError("Birleştirilecek tedarikçi bulunamadı.")

    if source.id == target.id or source.merged_into_id or target.merged_into_id:
        raise ValueError("Birleştirme hedefleri değişmiş; öneriyi yeniden değerlendirin.")
    if (_as_utc(source.opening_balance_date) != _as_utc(target.opening_balance_date)
            or (source.opening_balance is None) != (target.opening_balance is None)):
        raise ValueError("Açılış bakiyeleri önce uzlaştırılmalı: iki bakiye de bilinmeli ve tarihleri aynı olmalı.")

    opening_fields = ("opening_balance", "opening_balance_date", "opening_balance_by_id",
                      "opening_balance_at", "opening_balance_note")
    openings = {label: {f: str(getattr(s, f)) if getattr(s, f) is not None else None
                        for f in opening_fields} for label, s in (("source", source), ("target", target))}
    moved = {}
    for model in (Payment, SupplierDebt, ExpenseRecord, LineItem, SupplierAlias):
        moved[model.__tablename__] = list(await session.scalars(
            select(model.id).where(model.supplier_id == source.id)))
    if source.opening_balance is not None:
        target.opening_balance += source.opening_balance
        target.opening_balance_by_id = manager.id
        target.opening_balance_at = datetime.now(timezone.utc)
        target.opening_balance_note = f"Birleştirme #{suggestion.id}; önceki bakiyeler denetim kaydında."
    for field in opening_fields:
        setattr(source, field, None)

    source_name = source.name
    for model in (Payment, LineItem):
        await session.execute(update(model).where(model.supplier_id == source.id)
                              .values(supplier_id=target.id))

    # Manual account debts follow the same canonical supplier as documents.
    await session.execute(
        update(SupplierDebt).where(SupplierDebt.supplier_id == source.id)
        .values(supplier_id=target.id)
    )
    # Gider kayıtlarını taşı
    await session.execute(
        update(ExpenseRecord)
        .where(ExpenseRecord.supplier_id == source.id)
        .values(supplier_id=target.id)
    )
    # Kaynağın alias'larını devret (unique çakışanları at)
    source_aliases = (
        await session.scalars(
            select(SupplierAlias).where(SupplierAlias.supplier_id == source.id)
        )
    ).all()
    for alias in source_aliases:
        clash = await session.scalar(
            select(SupplierAlias).where(
                SupplierAlias.normalized_name == alias.normalized_name,
                SupplierAlias.supplier_id != source.id,
            )
        )
        if clash is None:
            alias.supplier_id = target.id
        else:
            await session.delete(alias)
    # Kaynağın kendi adı da artık bir yazım biçimi
    await _ensure_alias(session, target, source_name)

    if not target.tax_number and source.tax_number:
        target.tax_number = source.tax_number
    source_date = _as_utc(source.last_document_date)
    target_date = _as_utc(target.last_document_date)
    if source_date and (target_date is None or source_date > target_date):
        target.last_document_date = source_date

    suggestion.status = MergeStatus.accepted
    suggestion.decided_by_id = manager.id
    suggestion.decided_at = datetime.now(timezone.utc)

    # Bu kaynağa bakan diğer öneriler anlamsızlaştı
    await session.execute(
        update(SupplierMergeSuggestion)
        .where(
            ((SupplierMergeSuggestion.source_supplier_id == source.id)
             | (SupplierMergeSuggestion.candidate_supplier_id == source.id)),
            SupplierMergeSuggestion.id != suggestion.id,
            SupplierMergeSuggestion.status == MergeStatus.pending,
        )
        .values(status=MergeStatus.rejected)
    )
    # Kaynak satırı silmiyoruz: öneri kayıtları ona FK ile bağlı ve denetim
    # geçmişinin hangi tedarikçiden birleşildiğini göstermesi gerekiyor.
    # Bunun yerine hedefe işaret ettiriyoruz — çözümleme artık ölü satıra
    # eşleşmez, eski adla gelen belge doğrudan hedefe düşer.
    source.merged_into_id = target.id
    source.transaction_count = 0
    await session.flush()
    target.transaction_count = await session.scalar(
        select(func.count()).select_from(ExpenseRecord).where(
            ExpenseRecord.supplier_id == target.id
        )
    )

    session.add(
        AuditLog(
            actor_id=manager.id,
            action="supplier_merge",
            receipt_id=suggestion.receipt_id,
            old_value={"source": source_name, "source_id": source.id, "openings": openings},
            new_value={
                "target": target.name,
                "target_id": target.id,
                "score": str(suggestion.score),
                "moved_ids": moved,
                "opening_balance": str(target.opening_balance) if target.opening_balance is not None else None,
            },
        )
    )
    await session.flush()
    return target, source_name


async def accept_merge(
    session: AsyncSession, suggestion: SupplierMergeSuggestion, manager: Personnel
) -> tuple[Supplier, str]:
    """Move every accounting fact and its audit in a single transaction."""
    try:
        async with session.begin_nested():
            result = await _accept_merge(session, suggestion, manager)
        await session.commit()
        return result
    except Exception:
        await session.rollback()
        raise


async def reject_merge(
    session: AsyncSession, suggestion: SupplierMergeSuggestion, manager: Personnel
) -> None:
    """Öneriyi reddeder: iki tedarikçi ayrı kalır ve bir daha sorulmaz."""
    suggestion.status = MergeStatus.rejected
    suggestion.decided_by_id = manager.id
    suggestion.decided_at = datetime.now(timezone.utc)
    session.add(
        AuditLog(
            actor_id=manager.id,
            action="supplier_merge_rejected",
            receipt_id=suggestion.receipt_id,
            new_value={
                "source_id": suggestion.source_supplier_id,
                "candidate_id": suggestion.candidate_supplier_id,
            },
        )
    )
    await session.commit()


async def edit_supplier(session, *, supplier_id, actor, name, tax_number=None):
    """Edit identity fields without moving any financial history."""
    from sqlalchemy.exc import IntegrityError
    from app.services.expense import audit
    try:
        async with session.begin_nested():
            supplier = await session.scalar(select(Supplier).where(Supplier.id == supplier_id)
                .with_for_update().execution_options(populate_existing=True))
            if supplier is None or supplier.merged_into_id is not None:
                raise ValueError("Etkin tedarikçi bulunamadı.")
            normalized = norm.normalize_name(name)
            tax = norm.normalize_tax_number(tax_number)
            if not normalized:
                raise ValueError("Tedarikçi adı zorunlu.")
            clash = await session.scalar(select(Supplier.id).where(
                Supplier.id != supplier_id, Supplier.merged_into_id.is_(None),
                (Supplier.normalized_name == normalized) |
                (Supplier.tax_number == tax if tax else False)))
            alias = await session.scalar(select(SupplierAlias).where(SupplierAlias.normalized_name == normalized))
            if clash or (alias and alias.supplier_id != supplier_id):
                raise ValueError("Bu ad veya vergi numarası başka tedarikçiye ait; birleştirme akışını kullanın.")
            old = {"supplier_id": supplier.id, "name": supplier.name, "tax_number": supplier.tax_number}
            previous_name = supplier.name
            supplier.name, supplier.normalized_name = name.strip(), normalized
            supplier.sort_key, supplier.tax_number = norm.sort_key(normalized), tax
            await _ensure_alias(session, supplier, previous_name)
            await audit(session, actor_id=actor.id, action="edit_supplier", source="panel",
                old=old, new={"supplier_id": supplier.id, "name": supplier.name, "tax_number": tax})
        await session.commit()
        return supplier
    except IntegrityError:
        await session.rollback()
        raise ValueError("Tedarikçi bilgisi başka bir işlemde değişti; yenileyin.") from None
    except Exception:
        await session.rollback()
        raise
