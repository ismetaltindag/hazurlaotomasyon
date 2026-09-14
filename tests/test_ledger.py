"""Cari hesap — tedarikçi borcu, ödemeler, açılış bakiyesi.

Bu modülde en pahalı hata **yanlış ama güvenilir görünen bir bakiye**. Kimse
2.000 TL sapmayı gözle yakalamaz; tedarikçiye fazla ya da eksik ödeme yapılır.
Bu yüzden testler tutarı değil, tutarın **nasıl kurulduğunu** kilitliyor.

Kilitlenen dört şey:

1. **Açılış tarihi kesmesi.** Açılış bakiyesi "şu tarihte şu kadar borcum
   vardı" demek; o tarihten önceki fatura ve ödemeler bakiyenin İÇİNDE. Onları
   bir de ayrıca toplamak borcu iki katına çıkarır — bu modülün en olası
   sessiz hatası.
2. **`None` ile `0` ayrı.** Açılış girilmemiş tedarikçide "borcu yoktu"
   varsayılmıyor; bakiye eksik olarak işaretleniyor.
3. **Yalnızca veresiye borç yaratır.** Nakit/kart alım kasadan çıkmış,
   tedarikçiye borç doğurmuyor. Bunu karıştırmak borcu şişirir.
4. **Bakiye saklanmıyor, türetiliyor.** Ödeme silinince bakiye kendiliğinden
   düzelmek zorunda.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.enums import DocumentType, PaymentMethod, ReceiptStatus, Role
from app.db.models import (
    AuditLog,
    Base,
    ExpenseRecord,
    Payment,
    Personnel,
    Receipt,
    Supplier,
)
from app.services import ledger
from app.services import report as rpt

TZ = rpt.TZ


@pytest_asyncio.fixture
async def session(tmp_path, monkeypatch):
    monkeypatch.setattr(rpt.settings, "business_name", "HAZ")
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path/'cari.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        s.add(Personnel(telegram_user_id=1, name="İsmet", role=Role.admin))
        await s.flush()
        yield s
    await engine.dispose()


@pytest_asyncio.fixture
async def admin(session):
    return await session.scalar(
        select(Personnel).where(Personnel.telegram_user_id == 1)
    )


async def _supplier(session, name: str = "GÜRMAR") -> Supplier:
    supplier = Supplier(name=name, normalized_name=name.lower(), sort_key=name.lower())
    session.add(supplier)
    await session.flush()
    return supplier


async def _purchase(
    session,
    supplier: Supplier,
    *,
    day: date,
    total: str,
    method: PaymentMethod = PaymentMethod.credit,
    status: ReceiptStatus = ReceiptStatus.approved,
) -> Receipt:
    receipt = Receipt(uploader_id=1, status=status, mime_type="image/jpeg")
    session.add(receipt)
    await session.flush()
    session.add(
        ExpenseRecord(
            receipt_id=receipt.id,
            supplier_id=supplier.id,
            supplier_name=supplier.name,
            document_type=DocumentType.invoice,
            document_date=datetime.combine(day, time(12), tzinfo=TZ).astimezone(
                timezone.utc
            ),
            grand_total=Decimal(total),
            payment_method=method,
        )
    )
    await session.flush()
    return receipt


async def _one(session, supplier_id: int) -> ledger.SupplierBalance:
    result = await ledger.summary(session)
    row = next((r for r in result.rows if r.supplier_id == supplier_id), None)
    assert row is not None, "tedarikçi cari listesinde yok"
    return row


# --------------------------------------------------------------------------- #
# Temel hesap
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_veresiye_alis_borc_yaratir(session):
    supplier = await _supplier(session)
    await _purchase(session, supplier, day=date(2026, 8, 10), total="1000.00")
    await _purchase(session, supplier, day=date(2026, 8, 20), total="500.50")
    await session.commit()

    row = await _one(session, supplier.id)
    assert row.purchases == Decimal("1500.50")
    assert row.purchase_count == 2
    assert row.balance == Decimal("1500.50")


@pytest.mark.asyncio
async def test_nakit_ve_kart_alim_borc_yaratmaz(session):
    """Kasadan çıkmış para tedarikçiye borç değil."""
    supplier = await _supplier(session)
    await _purchase(
        session, supplier, day=date(2026, 8, 10), total="900.00",
        method=PaymentMethod.cash,
    )
    await _purchase(
        session, supplier, day=date(2026, 8, 11), total="800.00",
        method=PaymentMethod.business_card,
    )
    await session.commit()

    row = await _one(session, supplier.id)
    assert row.purchases == Decimal("0.00")
    assert row.balance == Decimal("0.00")
    # Bilgi olarak yine taşınıyor: "bu tedarikçiden ne kadar alıyorum".
    assert row.settled_purchases == Decimal("1700.00")


@pytest.mark.asyncio
async def test_odenmedi_de_borc_yaratir(session):
    """`unpaid` veresiyeden ayrı bir etiket ama para hâlâ tedarikçide değil."""
    supplier = await _supplier(session)
    await _purchase(
        session, supplier, day=date(2026, 8, 10), total="300.00",
        method=PaymentMethod.unpaid,
    )
    await session.commit()
    assert (await _one(session, supplier.id)).balance == Decimal("300.00")


@pytest.mark.asyncio
async def test_onaylanmamis_fis_borc_yaratmaz(session):
    """Cari tek kaynaktan okuyor (`fetch_rows`) ve o kaynak yalnızca onaylıyı verir.

    Onay bekleyen bir fatura henüz kesin değil; borç yazmak onaydan önce
    ödeme yapılmasına yol açardı.
    """
    supplier = await _supplier(session)
    await _purchase(
        session, supplier, day=date(2026, 8, 10), total="5000.00",
        status=ReceiptStatus.pending_approval,
    )
    await session.commit()

    result = await ledger.summary(session)
    assert result.rows == []


@pytest.mark.asyncio
async def test_odeme_bakiyeyi_dusurur(session, admin):
    supplier = await _supplier(session)
    await _purchase(session, supplier, day=date(2026, 8, 10), total="1000.00")
    await session.commit()

    await ledger.add_payment(
        session, supplier_id=supplier.id, amount="400",
        actor=admin, paid_on="15.08.2026", method=PaymentMethod.cash,
    )

    row = await _one(session, supplier.id)
    assert row.paid == Decimal("400.00")
    assert row.payment_count == 1
    assert row.balance == Decimal("600.00")


@pytest.mark.asyncio
async def test_fazla_odeme_eksi_bakiye_verir(session, admin):
    """Alacak durumu borçla netleştirilmiyor; ayrı taşınıyor."""
    supplier = await _supplier(session)
    await _purchase(session, supplier, day=date(2026, 8, 10), total="100.00")
    await session.commit()
    await ledger.add_payment(
        session, supplier_id=supplier.id, amount="250", actor=admin,
        paid_on="11.08.2026",
    )

    result = await ledger.summary(session)
    row = next(r for r in result.rows if r.supplier_id == supplier.id)
    assert row.balance == Decimal("-150.00")
    assert result.total_debt == Decimal("0.00")
    assert result.total_credit == Decimal("150.00")


# --------------------------------------------------------------------------- #
# Açılış bakiyesi — çift saymanın önlenmesi
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_acilis_bakiyesi_borca_eklenir(session, admin):
    supplier = await _supplier(session)
    await session.commit()
    await ledger.set_opening_balance(
        session, supplier.id, amount="10000", actor=admin, as_of="01.09.2026"
    )
    await _purchase(session, supplier, day=date(2026, 9, 5), total="2000.00")
    await session.commit()

    row = await _one(session, supplier.id)
    assert row.opening == Decimal("10000.00")
    assert row.purchases == Decimal("2000.00")
    assert row.balance == Decimal("12000.00")


@pytest.mark.asyncio
async def test_acilis_TARIHINDEN_ONCEKI_alis_TEKRAR_SAYILMAZ(session, admin):
    """Bu modülün en olası sessiz hatası.

    1 Eylül'de "10.000 TL borcum var" dendiyse, Ağustos'taki 8.000 TL'lik
    fatura o 10.000'in İÇİNDE. Ayrıca toplamak borcu 18.000 gösterir ve
    kimse farkı gözle yakalamaz.
    """
    supplier = await _supplier(session)
    await _purchase(session, supplier, day=date(2026, 8, 15), total="8000.00")
    await session.commit()
    await ledger.set_opening_balance(
        session, supplier.id, amount="10000", actor=admin, as_of="01.09.2026"
    )
    await _purchase(session, supplier, day=date(2026, 9, 3), total="1500.00")
    await session.commit()

    row = await _one(session, supplier.id)
    assert row.purchases == Decimal("1500.00"), "açılış öncesi alış tekrar sayıldı"
    assert row.balance == Decimal("11500.00")


@pytest.mark.asyncio
async def test_acilis_TARIHINDEN_ONCEKI_odeme_TEKRAR_SAYILMAZ(session, admin):
    """Aynı kural ödemede de geçerli — yoksa bakiye eksik çıkar.

    Açılış bakiyesi zaten geçmiş ödemeler düşülmüş hâlidir; onları bir de
    ayrıca düşmek borcu olduğundan az gösterir.
    """
    supplier = await _supplier(session)
    await session.commit()
    # Önce eski bir ödeme gir, sonra açılış tarihini onun SONRASINA koy.
    await ledger.add_payment(
        session, supplier_id=supplier.id, amount="3000", actor=admin,
        paid_on="20.08.2026",
    )
    await ledger.set_opening_balance(
        session, supplier.id, amount="10000", actor=admin, as_of="01.09.2026"
    )

    row = await _one(session, supplier.id)
    assert row.paid == Decimal("0.00"), "açılış öncesi ödeme tekrar düşüldü"
    assert row.payment_count == 0
    assert row.balance == Decimal("10000.00")


@pytest.mark.asyncio
async def test_acilis_tarihi_ile_ayni_gun_HESABA_GIRER(session, admin):
    """Sınır günü: açılış tarihinin kendisi dahil.

    "1 Eylül itibarıyla" dendiğinde 1 Eylül'deki fatura henüz o bakiyenin
    içinde değildir — sınırın hangi tarafta olduğu belirsiz kalmamalı.
    """
    supplier = await _supplier(session)
    await session.commit()
    await ledger.set_opening_balance(
        session, supplier.id, amount="1000", actor=admin, as_of="01.09.2026"
    )
    await _purchase(session, supplier, day=date(2026, 9, 1), total="250.00")
    await session.commit()

    row = await _one(session, supplier.id)
    assert row.purchases == Decimal("250.00")
    assert row.balance == Decimal("1250.00")


@pytest.mark.asyncio
async def test_acilis_girilmemisse_bakiye_EKSIK_isaretlenir(session):
    supplier = await _supplier(session)
    await _purchase(session, supplier, day=date(2026, 8, 10), total="700.00")
    await session.commit()

    row = await _one(session, supplier.id)
    assert row.opening is None
    assert row.opening_missing is True
    assert row.confidence_note and "açılış bakiyesi girilmedi" in row.confidence_note


@pytest.mark.asyncio
async def test_acilis_SIFIR_girilmesi_girilmemisten_farkli(session, admin):
    """0 = "borcu yoktu" bir bilgidir; None = "bilmiyoruz"."""
    supplier = await _supplier(session)
    await session.commit()
    await ledger.set_opening_balance(
        session, supplier.id, amount="0", actor=admin, as_of="01.09.2026"
    )
    await _purchase(session, supplier, day=date(2026, 9, 2), total="120.00")
    await session.commit()

    row = await _one(session, supplier.id)
    assert row.opening == Decimal("0.00")
    assert row.opening_missing is False
    assert row.confidence_note is None or "açılış" not in row.confidence_note


@pytest.mark.asyncio
async def test_acilis_bakiyesi_denetim_kaydi_birakir(session, admin):
    supplier = await _supplier(session)
    await session.commit()
    await ledger.set_opening_balance(
        session, supplier.id, amount="5000", actor=admin, as_of="01.09.2026",
        note="defterden",
    )
    row = await session.scalar(
        select(AuditLog).where(AuditLog.action == "opening_balance_set")
    )
    assert row is not None
    assert row.new_value["opening_balance"] == "5000.00"
    assert row.new_value["opening_balance_date"] == "2026-09-01"


@pytest.mark.asyncio
async def test_acilis_bakiyesi_bos_reddedilir(session, admin):
    """Boş bırakmak "0" demek değil; kullanıcı 0 yazmak zorunda."""
    supplier = await _supplier(session)
    await session.commit()
    with pytest.raises(ValueError, match="0 yazın"):
        await ledger.set_opening_balance(
            session, supplier.id, amount="", actor=admin, as_of="01.09.2026"
        )


@pytest.mark.asyncio
async def test_acilis_bakiyesi_eksi_reddedilir(session, admin):
    supplier = await _supplier(session)
    await session.commit()
    with pytest.raises(ValueError):
        await ledger.set_opening_balance(
            session, supplier.id, amount="-100", actor=admin, as_of="01.09.2026"
        )


# --------------------------------------------------------------------------- #
# Ödeme girişi
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_odeme_denetim_kaydi_birakir(session, admin):
    supplier = await _supplier(session)
    await session.commit()
    await ledger.add_payment(
        session, supplier_id=supplier.id, amount="1250,50", actor=admin,
        paid_on="10.08.2026", method=PaymentMethod.bank_transfer, note="havale",
    )
    row = await session.scalar(select(AuditLog).where(AuditLog.action == "payment_add"))
    assert row is not None
    assert row.new_value["amount"] == "1250.50"
    assert row.new_value["method"] == "bank_transfer"
    assert row.actor_id == admin.id


@pytest.mark.asyncio
async def test_odeme_tutari_TR_yazimiyla_okunur(session, admin):
    supplier = await _supplier(session)
    await session.commit()
    await ledger.add_payment(
        session, supplier_id=supplier.id, amount="12.500,75", actor=admin,
        paid_on="10.08.2026",
    )
    assert (await _one(session, supplier.id)).paid == Decimal("-12500.75") * -1


@pytest.mark.asyncio
async def test_odeme_sifir_veya_eksi_reddedilir(session, admin):
    supplier = await _supplier(session)
    await session.commit()
    for bad in ("0", "-50"):
        with pytest.raises(ValueError):
            await ledger.add_payment(
                session, supplier_id=supplier.id, amount=bad, actor=admin,
            )


@pytest.mark.asyncio
async def test_ileri_tarihli_odeme_reddedilir(session, admin):
    """Henüz çıkmamış para bakiyeyi bugünden düşürmemeli."""
    supplier = await _supplier(session)
    await session.commit()
    yarin = (datetime.now(TZ).date() + timedelta(days=1)).strftime("%d.%m.%Y")
    with pytest.raises(ValueError, match="İleri tarihli"):
        await ledger.add_payment(
            session, supplier_id=supplier.id, amount="100", actor=admin,
            paid_on=yarin,
        )


@pytest.mark.asyncio
async def test_odeme_sekli_veresiye_olamaz(session, admin):
    """"Veresiye ödeme" bakiyeyi düşürürken borcu da artırırdı."""
    supplier = await _supplier(session)
    await session.commit()
    with pytest.raises(ValueError, match="veresiye"):
        await ledger.add_payment(
            session, supplier_id=supplier.id, amount="100", actor=admin,
            method=PaymentMethod.credit,
        )


@pytest.mark.asyncio
async def test_birlestirilmis_tedarikciye_odeme_reddedilir(session, admin):
    """Ödeme ölü karta girilirse bakiye yanlış kartta görünür."""
    hedef = await _supplier(session, "GÜRMAR ŞARKÜTERİ")
    olu = await _supplier(session, "GURMAR")
    olu.merged_into_id = hedef.id
    await session.commit()

    with pytest.raises(ValueError, match="birleştiril"):
        await ledger.add_payment(
            session, supplier_id=olu.id, amount="100", actor=admin,
        )


@pytest.mark.asyncio
async def test_tarih_bos_birakilirsa_bugun(session, admin):
    supplier = await _supplier(session)
    await session.commit()
    await ledger.add_payment(
        session, supplier_id=supplier.id, amount="100", actor=admin, paid_on=""
    )
    payment = await session.scalar(select(Payment))
    assert rpt.as_local(payment.paid_on).date() == datetime.now(TZ).date()


@pytest.mark.asyncio
async def test_gecersiz_tarih_bugune_DUSMEZ(session, admin):
    """Sessizce başka bir tarihe yazmak, mutabakatı bozar ve fark edilmez."""
    supplier = await _supplier(session)
    await session.commit()
    with pytest.raises(ValueError, match="Tarih okunamadı"):
        await ledger.add_payment(
            session, supplier_id=supplier.id, amount="100", actor=admin,
            paid_on="32.13.2026",
        )


# --------------------------------------------------------------------------- #
# Silme — bakiye türetildiği için kendiliğinden düzelir
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_odeme_silinince_bakiye_geri_gelir(session, admin):
    supplier = await _supplier(session)
    await _purchase(session, supplier, day=date(2026, 8, 10), total="1000.00")
    await session.commit()
    payment = await ledger.add_payment(
        session, supplier_id=supplier.id, amount="400", actor=admin,
        paid_on="15.08.2026",
    )
    assert (await _one(session, supplier.id)).balance == Decimal("600.00")

    await ledger.delete_payment(session, payment.id, actor=admin)
    assert (await _one(session, supplier.id)).balance == Decimal("1000.00")
    assert await session.scalar(select(func.count(Payment.id))) == 0


@pytest.mark.asyncio
async def test_silinen_odeme_denetim_kaydinda_KORUNUR(session, admin):
    """Satır siliniyor ama bilgi kaybolmuyor: eski değer audit'te."""
    supplier = await _supplier(session)
    await session.commit()
    payment = await ledger.add_payment(
        session, supplier_id=supplier.id, amount="750,25", actor=admin,
        paid_on="12.08.2026", note="elden",
    )
    await ledger.delete_payment(session, payment.id, actor=admin)

    row = await session.scalar(
        select(AuditLog).where(AuditLog.action == "payment_delete")
    )
    assert row is not None
    assert row.old_value["amount"] == "750.25"
    assert row.old_value["note"] == "elden"
    assert row.old_value["paid_on"] == "2026-08-12"


# --------------------------------------------------------------------------- #
# Güvenilirlik bayrakları — bu modülün asıl başarısızlık biçimi
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_hic_odeme_girilmemis_tedarikci_isaretlenir(session):
    """Borcu var, ödemesi yok: ya gerçekten ödenmedi ya kâğıtta kaldı."""
    supplier = await _supplier(session)
    await _purchase(session, supplier, day=date(2026, 8, 10), total="900.00")
    await session.commit()

    row = await _one(session, supplier.id)
    assert row.never_paid is True
    assert "hiç ödeme girilmedi" in row.confidence_note


@pytest.mark.asyncio
async def test_borcu_olmayan_tedarikci_hic_odeme_diye_uyarmaz(session):
    """Nakit çalışılan tedarikçide "ödeme girilmedi" uyarısı gürültüdür."""
    supplier = await _supplier(session)
    await _purchase(
        session, supplier, day=date(2026, 8, 10), total="900.00",
        method=PaymentMethod.cash,
    )
    await session.commit()

    row = await _one(session, supplier.id)
    assert row.balance == Decimal("0.00")
    assert row.confidence_note is None or "hiç ödeme" not in row.confidence_note


@pytest.mark.asyncio
async def test_uzun_suredir_odeme_girilmeyen_bakiye_eski_sayilir(session, admin):
    supplier = await _supplier(session)
    await _purchase(session, supplier, day=date(2026, 8, 1), total="900.00")
    await session.commit()
    await ledger.add_payment(
        session, supplier_id=supplier.id, amount="100", actor=admin,
        paid_on="01.08.2026",
    )

    row = await _one(session, supplier.id)
    # Ödemeden çok sonra bakıldığında "eski" sayılır…
    assert row.is_stale(date(2026, 9, 30)) is True
    # …ödemenin hemen ertesinde sayılmaz.
    assert row.is_stale(date(2026, 8, 2)) is False


@pytest.mark.asyncio
async def test_borcu_kapanmis_tedarikci_eski_sayilmaz(session, admin):
    supplier = await _supplier(session)
    await _purchase(session, supplier, day=date(2026, 8, 1), total="500.00")
    await session.commit()
    await ledger.add_payment(
        session, supplier_id=supplier.id, amount="500", actor=admin,
        paid_on="02.08.2026",
    )
    row = await _one(session, supplier.id)
    assert row.balance == Decimal("0.00")
    assert row.is_stale(date(2027, 1, 1)) is False


@pytest.mark.asyncio
async def test_hareketsiz_tedarikci_listeye_GIRMEZ(session):
    """40 tedarikçinin 30'u nakitse cari ekranı onları göstermemeli."""
    await _supplier(session, "HAREKETSIZ")
    borclu = await _supplier(session, "BORÇLU")
    await _purchase(session, borclu, day=date(2026, 8, 10), total="100.00")
    await session.commit()

    result = await ledger.summary(session)
    assert [r.name for r in result.rows] == ["BORÇLU"]


@pytest.mark.asyncio
async def test_ozet_toplamlari(session, admin):
    a = await _supplier(session, "A")
    b = await _supplier(session, "B")
    await _purchase(session, a, day=date(2026, 8, 10), total="1000.00")
    await _purchase(session, b, day=date(2026, 8, 11), total="2000.00")
    await session.commit()
    await ledger.add_payment(
        session, supplier_id=a.id, amount="1000", actor=admin, paid_on="12.08.2026"
    )

    result = await ledger.summary(session)
    assert result.total_debt == Decimal("2000.00")
    assert result.suppliers_with_debt == 1
    assert result.opening_missing_count == 2
    assert result.never_paid_count == 1  # yalnızca B


@pytest.mark.asyncio
async def test_borca_gore_azalan_siralama(session):
    kucuk = await _supplier(session, "KÜÇÜK")
    buyuk = await _supplier(session, "BÜYÜK")
    await _purchase(session, kucuk, day=date(2026, 8, 10), total="100.00")
    await _purchase(session, buyuk, day=date(2026, 8, 10), total="9000.00")
    await session.commit()

    result = await ledger.summary(session)
    assert [r.name for r in result.rows] == ["BÜYÜK", "KÜÇÜK"]


# --------------------------------------------------------------------------- #
# Ekstre
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_ekstre_alis_ve_odemeleri_verir(session, admin):
    supplier = await _supplier(session)
    await _purchase(session, supplier, day=date(2026, 8, 10), total="1000.00")
    await _purchase(
        session, supplier, day=date(2026, 8, 11), total="700.00",
        method=PaymentMethod.cash,
    )
    await session.commit()
    await ledger.add_payment(
        session, supplier_id=supplier.id, amount="300", actor=admin,
        paid_on="12.08.2026",
    )

    balance, purchases, payments = await ledger.detail(session, supplier.id)
    assert balance.balance == Decimal("700.00")
    # Ekstrede yalnızca borç yaratan alışlar var: nakit alım bakiyeyi
    # etkilemediği için ekstreye girmesi kafa karıştırırdı.
    assert [p.total for p in purchases] == [Decimal("1000.00")]
    assert [p.amount for p in payments] == [Decimal("300.00")]


@pytest.mark.asyncio
async def test_ekstre_acilis_oncesini_gostermez(session, admin):
    supplier = await _supplier(session)
    await _purchase(session, supplier, day=date(2026, 8, 1), total="8000.00")
    await session.commit()
    await ledger.set_opening_balance(
        session, supplier.id, amount="10000", actor=admin, as_of="01.09.2026"
    )
    await _purchase(session, supplier, day=date(2026, 9, 5), total="500.00")
    await session.commit()

    _balance, purchases, _payments = await ledger.detail(session, supplier.id)
    assert [p.total for p in purchases] == [Decimal("500.00")]


@pytest.mark.asyncio
async def test_ekstre_olmayan_tedarikcide_hata(session):
    with pytest.raises(ValueError):
        await ledger.detail(session, 9999)


# --------------------------------------------------------------------------- #
# Telegram metni — sayı tek başına yazılmıyor
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_bakiye_metni_bilinmeyeni_de_yaziyor(session):
    supplier = await _supplier(session)
    await _purchase(session, supplier, day=date(2026, 8, 10), total="1500.00")
    await session.commit()

    text = ledger.balance_text(await _one(session, supplier.id))
    assert "Bakiye" in text
    # Açılış girilmediği için bu tutar gerçek borç değil; metin söylemeli.
    assert "açılış bakiyesi girilmedi" in text
    assert "sistemden önceki borç dahil değil" in text


@pytest.mark.asyncio
async def test_ozet_metni_bos_cariyi_aciklar(session):
    text = ledger.summary_text(await ledger.summary(session))
    assert "hareket yok" in text


@pytest.mark.asyncio
async def test_ozet_metni_uyarilari_tasir(session):
    supplier = await _supplier(session)
    await _purchase(session, supplier, day=date(2026, 8, 10), total="1500.00")
    await session.commit()

    text = ledger.summary_text(await ledger.summary(session))
    assert "Cari toplam borç" in text
    assert "açılış bakiyesi girilmedi" in text
    assert "gerçek borcu göstermiyor olabilir" in text


# Manual debt and optional opening balance.
@pytest.mark.asyncio
async def test_manual_debt_and_payment_without_opening(session, admin):
    from app.web.api import build_ledger_detail
    from app.db.models import SupplierDebt
    supplier = await _supplier(session)
    other = await _supplier(session, "OTHER")
    await ledger.add_debt(session, supplier_id=supplier.id, amount="1.234,50", actor=admin, note="Eski borç")
    await ledger.add_debt(session, supplier_id=other.id, amount="50", actor=admin)
    await ledger.add_payment(session, supplier_id=supplier.id, amount="234,50", actor=admin)
    result = await build_ledger_detail(session, supplier.id)
    assert result["balance"]["opening"]["value"] is None
    assert result["balance"]["balance"]["value"] == 1000
    assert result["balance"]["purchases"]["value"] == 0
    assert result["balance"]["manual_debt"]["value"] == 1234.5
    assert len(result["debts"]) == 1
    assert result["debts"][0]["note"] == "Eski borç"
    assert (await _one(session, other.id)).balance == Decimal("50")
    assert await session.scalar(select(func.count()).select_from(ExpenseRecord)) == 0
    assert await session.scalar(select(func.count()).select_from(SupplierDebt)) == 2


@pytest.mark.asyncio
async def test_manual_debt_opening_cutoff(session, admin):
    from app.web.api import build_ledger_detail
    supplier = await _supplier(session)
    await ledger.add_debt(session, supplier_id=supplier.id, amount="100", actor=admin, incurred_on="2026-01-01")
    await ledger.add_debt(session, supplier_id=supplier.id, amount="30", actor=admin, incurred_on="2026-01-02")
    await ledger.set_opening_balance(session, supplier.id, amount="500", actor=admin, as_of="2026-01-02")
    result = await build_ledger_detail(session, supplier.id)
    assert result["balance"]["balance"]["value"] == 530
    assert len(result["debts"]) == 1
    assert result["debts"][0]["amount"]["value"] == 30


@pytest.mark.asyncio
async def test_manual_debt_delete_is_audited(session, admin):
    supplier = await _supplier(session)
    debt = await ledger.add_debt(session, supplier_id=supplier.id, amount="25", actor=admin, note="Düzeltilecek")
    assert await ledger.delete_debt(session, debt.id, actor=admin) == supplier.id
    balance, _, _ = await ledger.detail(session, supplier.id)
    assert balance.balance == Decimal("0")
    entries = (await session.scalars(select(AuditLog).where(AuditLog.action.like("supplier_debt_%")))).all()
    assert len(entries) == 2
    deleted = next(a for a in entries if a.action == "supplier_debt_delete")
    assert deleted.old_value["amount"] == "25.00"
    assert deleted.old_value["note"] == "Düzeltilecek"


@pytest.mark.asyncio
@pytest.mark.parametrize("amount", ["0", "-1", "NaN", "Infinity", "1000000001", "", "abc"])
async def test_manual_debt_bad_amount(session, admin, amount):
    supplier = await _supplier(session)
    with pytest.raises(ValueError):
        await ledger.add_debt(session, supplier_id=supplier.id, amount=amount, actor=admin)


@pytest.mark.asyncio
async def test_manual_debt_invalid_supplier_and_future(session, admin):
    with pytest.raises(ValueError):
        await ledger.add_debt(session, supplier_id=99999, amount="10", actor=admin)
    supplier = await _supplier(session)
    with pytest.raises(ValueError):
        await ledger.add_debt(session, supplier_id=supplier.id, amount="10", actor=admin, incurred_on="2999-01-01")
    other = await _supplier(session, "OTHER")
    supplier.merged_into_id = other.id
    await session.flush()
    with pytest.raises(ValueError):
        await ledger.add_debt(session, supplier_id=supplier.id, amount="10", actor=admin)
