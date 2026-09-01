"""Tedarikçi çözümleme ve birleştirme testleri — geçici DB, haz.db'ye dokunmaz.

Kritik davranışlar:
- Vergi no birebir eşleşirse aynı tedarikçi kullanılır (isim farklı olsa bile).
- Aynı sözcükler farklı sırayla yazıldıysa otomatik eşleşir.
- Bulanık benzerlik ASLA otomatik birleştirmez; öneri üretir.
- Reddedilen çift bir daha sorulmaz.
- Birleştirmede gider kayıtları taşınır, alias yazılır, audit'e düşer.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.enums import MergeStatus, ReceiptStatus, Role
from app.db.models import (
    AuditLog,
    Base,
    ExpenseRecord,
    Personnel,
    Receipt,
    Supplier,
    SupplierAlias,
)
from app.services import supplier_registry as registry

DOC_DATE = datetime(2026, 7, 15, tzinfo=timezone.utc)


@pytest_asyncio.fixture
async def session(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path/'reg.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        yield s
    await engine.dispose()


@pytest_asyncio.fixture
async def manager(session):
    person = Personnel(telegram_user_id=1, name="İsmet", role=Role.admin)
    session.add(person)
    await session.commit()
    return person


async def _resolve(session, name, tax=None, receipt_id=None):
    result = await registry.resolve(
        session,
        raw_name=name,
        tax_number=tax,
        document_date=DOC_DATE,
        receipt_id=receipt_id,
    )
    await session.commit()
    return result


# --------------------------------------------------------------------------- #
# Kesin eşleşmeler
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_first_sighting_creates_supplier(session):
    result = await _resolve(session, "Migros Ticaret A.Ş.")
    assert result.created is True
    assert result.supplier.normalized_name == "MIGROS TICARET"
    assert result.suggestion is None


@pytest.mark.asyncio
async def test_same_normalized_name_reuses_supplier(session):
    first = await _resolve(session, "Migros Ticaret A.Ş.")
    second = await _resolve(session, "MİGROS TİCARET ANONİM ŞİRKETİ")
    assert second.created is False
    assert second.supplier.id == first.supplier.id
    assert second.matched_by == "normalized"


@pytest.mark.asyncio
async def test_tax_number_wins_over_different_name(session):
    """Aynı vergi no, bambaşka yazım — yine aynı firma."""
    first = await _resolve(session, "Migros Ticaret A.Ş.", tax="1234567890")
    second = await _resolve(session, "MMM Migros Kasım Sokak Şubesi", tax="1234567890")
    assert second.matched_by == "tax_number"
    assert second.supplier.id == first.supplier.id
    assert second.created is False


@pytest.mark.asyncio
async def test_tax_number_learned_later_is_stored(session):
    first = await _resolve(session, "Migros Ticaret A.Ş.")
    assert first.supplier.tax_number is None
    await _resolve(session, "Migros Ticaret A.Ş.", tax="1234567890")
    assert first.supplier.tax_number == "1234567890"


@pytest.mark.asyncio
async def test_word_order_variant_matches_automatically(session):
    """Gerçek veri: şube kodu bir kayıtta başta, diğerinde parantez içinde."""
    first = await _resolve(
        session, "Gürmar Urla - 136 (Gürsan Süt ve Et Ürün. Besi. Gıda A.Ş.)"
    )
    second = await _resolve(
        session, "GÜRSAN SÜT VE ET ÜRÜN. BESİ. GIDA A.Ş. (Gürmar Urla-136)"
    )
    assert second.matched_by == "sort_key"
    assert second.supplier.id == first.supplier.id


@pytest.mark.asyncio
async def test_alias_is_recorded_for_new_spelling(session):
    await _resolve(session, "Migros Ticaret A.Ş.", tax="1234567890")
    await _resolve(session, "MMM Migros Kasım Sokak", tax="1234567890")
    aliases = (await session.scalars(select(SupplierAlias))).all()
    assert [a.normalized_name for a in aliases] == ["MMM MIGROS KASIM SOKAK"]


@pytest.mark.asyncio
async def test_known_alias_matches_without_tax_number(session):
    await _resolve(session, "Migros Ticaret A.Ş.", tax="1234567890")
    await _resolve(session, "MMM Migros Kasım Sokak", tax="1234567890")
    # Vergi no okunamamış üçüncü belge, alias üzerinden bulunmalı
    third = await _resolve(session, "MMM MİGROS KASIM SOKAK")
    assert third.matched_by == "alias"
    assert third.created is False


@pytest.mark.asyncio
async def test_unknown_name_returns_no_supplier(session):
    result = await _resolve(session, None)
    assert result.supplier is None
    assert result.matched_by == "yok"


# --------------------------------------------------------------------------- #
# Bulanık eşleşme — asla otomatik birleşmez
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_fuzzy_match_creates_suggestion_not_merge(session):
    """Gerçek veri: aynı firma 'Turizm' ve 'Tourism' olarak kayıtlı."""
    first = await _resolve(session, "Pietra Social Turizm Otelcilik Ltd. Şti.")
    second = await _resolve(session, "Pietra Social Tourism Otelcilik Ltd. Şti.")

    assert second.created is True, "bulanık eşleşme otomatik birleşmemeli"
    assert second.supplier.id != first.supplier.id
    assert second.suggestion is not None
    assert second.suggestion.status is MergeStatus.pending
    assert float(second.suggestion.score) >= 0.80


@pytest.mark.asyncio
async def test_distinct_companies_produce_no_suggestion(session):
    await _resolve(session, "A101 Yeni Mağazacılık A.Ş.")
    second = await _resolve(session, "GÜRSAN SÜT VE ET ÜRÜNLERİ")
    assert second.suggestion is None


@pytest.mark.asyncio
async def test_rejected_pair_is_not_suggested_again(session, manager):
    await _resolve(session, "Pietra Social Turizm Otelcilik Ltd. Şti.")
    second = await _resolve(session, "Pietra Social Tourism Otelcilik Ltd. Şti.")
    await registry.reject_merge(session, second.suggestion, manager)

    third = await _resolve(session, "Pietra Social Tourism Otelcilik Ltd. Şti.")
    # Aynı yazım artık normalize eşleşmesiyle bulunur, yeni öneri üretilmez
    assert third.suggestion is None


# --------------------------------------------------------------------------- #
# Birleştirme
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_accept_merge_moves_records_and_writes_alias(session, manager):
    first = await _resolve(session, "Pietra Social Turizm Otelcilik Ltd. Şti.")
    second = await _resolve(session, "Pietra Social Tourism Otelcilik Ltd. Şti.")

    receipt = Receipt(uploader_id=manager.id, status=ReceiptStatus.approved)
    session.add(receipt)
    await session.flush()
    session.add(
        ExpenseRecord(receipt_id=receipt.id, supplier_id=second.supplier.id)
    )
    await session.commit()

    target, source_name = await registry.accept_merge(session, second.suggestion, manager)

    assert target.id == first.supplier.id
    assert "Tourism" in source_name

    moved = await session.scalar(
        select(func.count()).select_from(ExpenseRecord).where(
            ExpenseRecord.supplier_id == first.supplier.id
        )
    )
    assert moved == 1

    aliases = (await session.scalars(select(SupplierAlias))).all()
    assert any("TOURISM" in a.normalized_name for a in aliases)
    assert all(a.supplier_id == first.supplier.id for a in aliases)


@pytest.mark.asyncio
async def test_accept_merge_is_audited(session, manager):
    await _resolve(session, "Pietra Social Turizm Otelcilik Ltd. Şti.")
    second = await _resolve(session, "Pietra Social Tourism Otelcilik Ltd. Şti.")
    await registry.accept_merge(session, second.suggestion, manager)

    entries = (
        await session.scalars(
            select(AuditLog).where(AuditLog.action == "supplier_merge")
        )
    ).all()
    assert len(entries) == 1
    assert entries[0].actor_id == manager.id


@pytest.mark.asyncio
async def test_merged_source_stops_counting(session, manager):
    await _resolve(session, "Pietra Social Turizm Otelcilik Ltd. Şti.")
    second = await _resolve(session, "Pietra Social Tourism Otelcilik Ltd. Şti.")
    source_id = second.supplier.id

    await registry.accept_merge(session, second.suggestion, manager)

    source = await session.get(Supplier, source_id)
    assert source.transaction_count == 0, "birleşen kaynak listelerde görünmemeli"


@pytest.mark.asyncio
async def test_after_merge_new_spelling_resolves_to_target(session, manager):
    first = await _resolve(session, "Pietra Social Turizm Otelcilik Ltd. Şti.")
    second = await _resolve(session, "Pietra Social Tourism Otelcilik Ltd. Şti.")
    await registry.accept_merge(session, second.suggestion, manager)

    again = await _resolve(session, "PIETRA SOCIAL TOURISM OTELCILIK")
    assert again.supplier.id == first.supplier.id
    assert again.created is False


@pytest.mark.asyncio
async def test_reject_keeps_two_suppliers(session, manager):
    first = await _resolve(session, "Pietra Social Turizm Otelcilik Ltd. Şti.")
    second = await _resolve(session, "Pietra Social Tourism Otelcilik Ltd. Şti.")
    await registry.reject_merge(session, second.suggestion, manager)

    assert second.supplier.id != first.supplier.id
    assert second.suggestion.status is MergeStatus.rejected
    count = await session.scalar(select(func.count()).select_from(Supplier))
    assert count == 2
