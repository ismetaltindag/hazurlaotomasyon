"""Arşivle ve temizle.

Bu modülün tek değişmezi var ve her şey ona bağlı: **arşiv diske yazılıp
doğrulanmadan hiçbir kayıt silinmiyor.** Sıra tersine dönerse tek bir disk
hatası kayıtları geri dönüşsüz kaybettirir — ve bu, kullanıcının kaybı fark
etmesi için ayın sonunu beklemesi gerektiği için en pahalı hata sınıfı.

Diğer test edilenler:

- **Kesme tarihi.** Sınırdaki gün hangi tarafta kalıyor (1 Eylül seçilince
  31 Ağustos gider, 1 Eylül kalır).
- **Etkin tarih üç kaynaktan.** Gider belge tarihi → gelir rapor tarihi →
  yükleme tarihi. Yanlış kaynağı seçmek yanlış kaydı siler.
- **Bağlı satırlar.** Satır kalemleri, gelir kayıtları ve denetim izi doğru
  şekilde ele alınıyor mu (audit korunur, `receipt_id` NULL'lanır).
- **Geçersiz tarih varsayılana düşmüyor.** "1 Eylül" yazmak isteyip yanlış
  yazan biri için sessizce başka bir tarihi silmek, hata vermekten kötü.
"""
from __future__ import annotations

import zipfile
from datetime import date, datetime, time, timezone
from decimal import Decimal
from io import BytesIO
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.enums import PaymentMethod, ReceiptKind, ReceiptStatus, Role
from app.db.models import (
    AuditLog,
    Base,
    DailyIncome,
    ExpenseRecord,
    LineItem,
    Personnel,
    Receipt,
)
from app.services import archive
from app.services import report as rpt

TZ = rpt.TZ


@pytest_asyncio.fixture
async def session(tmp_path, monkeypatch):
    # Arşivler geçici storage köküne yazılsın; gerçek storage'a dokunmuyoruz.
    monkeypatch.setattr(archive.settings, "storage_dir", str(tmp_path / "storage"))
    monkeypatch.setattr(rpt.settings, "business_name", "HAZ")

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path/'arc.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        s.add(Personnel(telegram_user_id=1, name="İsmet", role=Role.admin))
        await s.flush()
        yield s
    await engine.dispose()


@pytest.fixture
def admin_factory(session):
    async def get() -> Personnel:
        return await session.scalar(select(Personnel).where(Personnel.telegram_user_id == 1))

    return get


def _file(tmp_path, name: str) -> str:
    from PIL import Image

    path = tmp_path / name
    Image.new("RGB", (400, 600), "white").save(path, "JPEG")
    return str(path)


async def _expense(
    session,
    *,
    day: date,
    total: str,
    file_path: str | None = None,
    supplier: str = "GÜRMAR ŞARKÜTERİ",
    status: ReceiptStatus = ReceiptStatus.approved,
    lines: int = 0,
) -> Receipt:
    receipt = Receipt(
        uploader_id=1, status=status, file_path=file_path, mime_type="image/jpeg"
    )
    session.add(receipt)
    await session.flush()
    moment = datetime.combine(day, time(12), tzinfo=TZ).astimezone(timezone.utc)
    session.add(
        ExpenseRecord(
            receipt_id=receipt.id,
            supplier_name=supplier,
            document_number="A-1",
            document_date=moment,
            grand_total=Decimal(total),
            payment_method=PaymentMethod.cash,
        )
    )
    for i in range(lines):
        session.add(
            LineItem(
                receipt_id=receipt.id,
                line_no=i,
                raw_name=f"ÜRÜN {i}",
                normalized_name=f"urun {i}",
                amount=Decimal("10"),
            )
        )
    session.add(AuditLog(actor_id=1, action="upload", receipt_id=receipt.id))
    await session.flush()
    return receipt


async def _income(session, *, day: date, gross: str, file_path: str | None = None) -> Receipt:
    receipt = Receipt(
        uploader_id=1,
        status=ReceiptStatus.approved,
        kind=ReceiptKind.income,
        file_path=file_path,
        mime_type="image/jpeg",
    )
    session.add(receipt)
    await session.flush()
    session.add(
        DailyIncome(
            receipt_id=receipt.id,
            report_date=datetime.combine(day, time.min, tzinfo=timezone.utc),
            z_number="0042",
            gross_total=Decimal(gross),
        )
    )
    await session.flush()
    return receipt


# --------------------------------------------------------------------------- #
# Kapsam
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_cutoff_is_exclusive_on_the_boundary_day(session, tmp_path):
    """1 Eylül seçilince 31 Ağustos gider, 1 Eylül KALIR."""
    gone = await _expense(session, day=date(2026, 8, 31), total="100")
    stays = await _expense(session, day=date(2026, 9, 1), total="200")

    target = await archive.scope(session, date(2026, 9, 1))

    assert [i.receipt_id for i in target.items] == [gone.id]
    assert stays.id not in {i.receipt_id for i in target.items}


@pytest.mark.asyncio
async def test_scope_includes_every_status_not_just_approved(session, tmp_path):
    """Temizlik onaylıyla sınırlı değil: taslak/reddedilen de gider.

    Amaç defteri sıfırlamak; ekranda görünmeyen ama veritabanını dolduran
    kayıtları bırakmak "temizlendi" demeyi yanlış kılardı.
    """
    await _expense(session, day=date(2026, 8, 10), total="100")
    await _expense(
        session, day=date(2026, 8, 11), total="200", status=ReceiptStatus.rejected
    )
    await _expense(
        session, day=date(2026, 8, 12), total="300",
        status=ReceiptStatus.pending_approval,
    )

    target = await archive.scope(session, date(2026, 9, 1))
    assert target.count == 3
    # Ekranda gösterilen tutar yalnızca ONAYLI olan: diğerleri raporlara
    # hiç girmiyordu, onları da saymak "şu kadar gider siliniyor" derken
    # olduğundan büyük görünürdü.
    assert target.approved_total == Decimal("100")


@pytest.mark.asyncio
async def test_income_uses_report_date_not_upload_date(session, tmp_path):
    """Gelir kaydının etkin tarihi Z raporunun tarihi."""
    await _income(session, day=date(2026, 8, 20), gross="5000")
    target = await archive.scope(session, date(2026, 9, 1))
    assert target.income_count == 1
    assert target.items[0].effective.date() == date(2026, 8, 20)


@pytest.mark.asyncio
async def test_receipt_without_expense_uses_upload_date(session, tmp_path):
    """Gider kaydı hiç oluşmamış belge (okunamayan fiş) de kapsamda.

    Bu kayıtlar hiçbir rapora girmiyor ama veritabanında duruyor; tarih
    kaynağı olarak yükleme zamanı kullanılıyor.
    """
    receipt = Receipt(uploader_id=1, status=ReceiptStatus.processing_failed)
    session.add(receipt)
    await session.flush()
    # created_at server_default ile şimdi -> gelecekteki bir kesme tarihi
    target = await archive.scope(session, date(2099, 1, 1))
    assert receipt.id in {i.receipt_id for i in target.items}


# --------------------------------------------------------------------------- #
# Arşivin içeriği
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_archive_contains_original_files_and_workbook(session, tmp_path, admin_factory):
    await _expense(
        session, day=date(2026, 8, 10), total="100", file_path=_file(tmp_path, "a.jpg")
    )
    await _income(
        session, day=date(2026, 8, 11), gross="5000", file_path=_file(tmp_path, "z.jpg")
    )
    admin = await admin_factory()

    target = await archive.scope(session, date(2026, 9, 1))
    content, members = archive.build_archive(target, admin.name)

    with zipfile.ZipFile(BytesIO(content)) as zf:
        names = zf.namelist()
        assert "kayitlar.xlsx" in names
        assert "ARSIV.txt" in names
        belgeler = [n for n in names if n.startswith("belgeler/")]
        assert len(belgeler) == 2
        # Dosya adı fiş no ile başlıyor -> ZIP içi sıralama kayıt sırası
        assert all(Path(n).name.startswith("fis-") for n in belgeler)
        # Gün sonu belgesi ayırt edilebiliyor
        assert any("gunsonu" in n for n in belgeler)

        readme = zf.read("ARSIV.txt").decode("utf-8")
        assert "01.09.2026" in readme          # kesme tarihi yazılı
        assert "İsmet" in readme               # kim yaptı
        assert "yedektir" in readme            # ne olduğu

        # Excel iki sayfalı ve arşivdeki dosya adını taşıyor
        from openpyxl import load_workbook

        wb = load_workbook(BytesIO(zf.read("kayitlar.xlsx")))
        assert wb.sheetnames == ["Giderler", "Gelirler"]
        assert wb["Giderler"].cell(row=2, column=8).value.startswith("belgeler/")

    assert len(members) == 2


@pytest.mark.asyncio
async def test_missing_file_is_reported_in_readme(session, tmp_path, admin_factory):
    """Diskte bulunamayan dosya sessizce atlanmıyor, ARSIV.txt'ye yazılıyor."""
    await _expense(
        session, day=date(2026, 8, 10), total="100",
        file_path=str(tmp_path / "yok.jpg"),
    )
    admin = await admin_factory()
    target = await archive.scope(session, date(2026, 9, 1))
    content, members = archive.build_archive(target, admin.name)

    assert members == {}
    with zipfile.ZipFile(BytesIO(content)) as zf:
        readme = zf.read("ARSIV.txt").decode("utf-8")
    assert "bulunamadı" in readme


def test_slug_keeps_filenames_ascii():
    assert archive._slug("GÜRMAR ŞARKÜTERİ") == "GURMAR_SARKUTERI"
    assert archive._slug("Pietra/Social") == "Pietra_Social"
    assert archive._slug(None) == "bilinmiyor"
    assert archive._slug("   ") == "bilinmiyor"


# --------------------------------------------------------------------------- #
# Değişmez: arşiv yazılmadan silme YOK
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_nothing_is_deleted_when_archive_cannot_be_written(
    session, tmp_path, admin_factory, monkeypatch
):
    """Arşiv diske yazılamazsa hiçbir kayıt silinmiyor.

    Bu modülün tek değişmezi. Sıra tersine dönerse tek bir disk hatası
    kayıtları geri dönüşsüz kaybettirir.
    """
    await _expense(
        session, day=date(2026, 8, 10), total="100",
        file_path=_file(tmp_path, "a.jpg"), lines=3,
    )
    admin = await admin_factory()

    def boom(content, name):
        raise OSError("disk dolu")

    monkeypatch.setattr(archive, "write_archive", boom)

    with pytest.raises(OSError):
        await archive.archive_and_purge(session, date(2026, 9, 1), admin)

    # Hiçbir şey gitmemiş
    assert await session.scalar(select(func.count()).select_from(Receipt)) == 1
    assert await session.scalar(select(func.count()).select_from(ExpenseRecord)) == 1
    assert await session.scalar(select(func.count()).select_from(LineItem)) == 3


@pytest.mark.asyncio
async def test_write_archive_rejects_corrupt_zip(tmp_path, monkeypatch):
    """Bozuk ZIP diske yazılsa bile kabul edilmiyor."""
    monkeypatch.setattr(archive.settings, "storage_dir", str(tmp_path))
    with pytest.raises(OSError):
        archive.write_archive(b"bu bir zip degil", "bozuk.zip")


@pytest.mark.asyncio
async def test_archive_and_purge_removes_records_and_files(
    session, tmp_path, admin_factory
):
    path_a = _file(tmp_path, "a.jpg")
    old = await _expense(
        session, day=date(2026, 8, 10), total="100", file_path=path_a, lines=2
    )
    old_income = await _income(session, day=date(2026, 8, 11), gross="5000")
    new = await _expense(session, day=date(2026, 9, 2), total="999")
    admin = await admin_factory()

    result = await archive.archive_and_purge(session, date(2026, 9, 1), admin)

    assert result.receipts == 2
    assert result.expense_count == 1 and result.income_count == 1
    assert result.files_archived == 1
    assert result.files_deleted == 1
    assert not Path(path_a).exists()          # dosya diskten gitti
    assert archive.archive_dir().joinpath(result.archive_name).is_file()

    # Eski kayıtlar gitti, yeni kayıt duruyor
    remaining = list(await session.scalars(select(Receipt.id)))
    assert remaining == [new.id]
    assert await session.scalar(select(func.count()).select_from(LineItem)) == 0
    assert await session.scalar(select(func.count()).select_from(DailyIncome)) == 0
    assert old.id not in remaining and old_income.id not in remaining


@pytest.mark.asyncio
async def test_audit_trail_survives_but_loses_dangling_reference(
    session, tmp_path, admin_factory
):
    """Denetim kaydı silinmiyor; yalnızca olmayan fişe işaret etmiyor.

    `audit_log`'un varlık sebebi değiştirilemez geçmiş tutmak — onu da silen
    bir temizlik kendi izini yok ederdi.
    """
    await _expense(session, day=date(2026, 8, 10), total="100")
    admin = await admin_factory()
    before = await session.scalar(select(func.count()).select_from(AuditLog))

    await archive.archive_and_purge(session, date(2026, 9, 1), admin)

    after = await session.scalar(select(func.count()).select_from(AuditLog))
    assert after >= before                     # satır sayısı azalmadı
    dangling = await session.scalar(
        select(func.count()).select_from(AuditLog).where(AuditLog.receipt_id.is_not(None))
    )
    assert dangling == 0
    # Temizliğin kendisi de yazıldı
    actions = list(await session.scalars(select(AuditLog.action)))
    assert "purge_scoped" in actions


@pytest.mark.asyncio
async def test_empty_scope_refuses_instead_of_writing_empty_archive(
    session, tmp_path, admin_factory
):
    """Silinecek kayıt yoksa boş arşiv üretilmiyor."""
    await _expense(session, day=date(2026, 9, 5), total="100")
    admin = await admin_factory()

    with pytest.raises(ValueError):
        await archive.archive_and_purge(session, date(2026, 9, 1), admin)
    assert archive.list_archives() == []


@pytest.mark.asyncio
async def test_resolve_archive_blocks_path_escape(tmp_path, monkeypatch):
    """Arşiv adı dizin dışına çıkamaz."""
    monkeypatch.setattr(archive.settings, "storage_dir", str(tmp_path))
    archive.archive_dir().mkdir(parents=True, exist_ok=True)
    real = archive.archive_dir() / "iyi.zip"
    with zipfile.ZipFile(real, "w") as zf:
        zf.writestr("x.txt", "y")
    secret = tmp_path / "gizli.zip"
    secret.write_bytes(b"gizli")

    assert archive.resolve_archive("iyi.zip") == real.resolve()
    for bad in ("../gizli.zip", "..\\gizli.zip", str(secret), "yok.zip"):
        with pytest.raises(FileNotFoundError):
            archive.resolve_archive(bad)


# --------------------------------------------------------------------------- #
# Varsayılan davranış: arşivle, SİLME
# --------------------------------------------------------------------------- #
# Karar değişti: geçmiş fişler her ay veritabanından silinmiyor. Yıllık fiyat
# değişimi, tedarikçi karşılaştırması, ürün enflasyonu ve reçete maliyet
# geçmişi bu veriye bağlı; silmek bu analizleri geri dönüşsüz olarak imkânsız
# kılıyor. `archive_and_purge` acil/manuel araç olarak kalıyor.


@pytest.mark.asyncio
async def test_archive_only_hicbir_kaydi_silmez(session, tmp_path, admin_factory):
    """Asıl değişmez: arşiv üretilir, kayıtlar yerinde kalır."""
    admin = await admin_factory()
    await _expense(session, day=date(2026, 7, 15), total="100.00",
                   file_path=_file(tmp_path, "a.jpg"), lines=2)
    await _expense(session, day=date(2026, 7, 20), total="250.00",
                   file_path=_file(tmp_path, "b.jpg"))
    await _income(session, day=date(2026, 7, 18), gross="900.00")
    await session.commit()

    result = await archive.archive_only(session, date(2026, 9, 1), admin)

    assert result.purged is False
    assert result.receipts == 3
    assert result.files_deleted == 0

    # Kayıtların HİÇBİRİ gitmedi.
    assert await session.scalar(select(func.count(Receipt.id))) == 3
    assert await session.scalar(select(func.count(ExpenseRecord.id))) == 2
    assert await session.scalar(select(func.count(DailyIncome.id))) == 1
    assert await session.scalar(select(func.count(LineItem.id))) == 2


@pytest.mark.asyncio
async def test_archive_only_dosyalari_diskte_birakir(session, tmp_path, admin_factory):
    """Belge dosyası arşive kopyalanır, aslı silinmez."""
    admin = await admin_factory()
    path = _file(tmp_path, "fis.jpg")
    await _expense(session, day=date(2026, 7, 15), total="100.00", file_path=path)
    await session.commit()

    result = await archive.archive_only(session, date(2026, 9, 1), admin)

    assert result.files_archived == 1
    assert Path(path).exists(), "orijinal dosya silinmemeliydi"
    # Arşivin içinde de duruyor.
    with zipfile.ZipFile(archive.resolve_archive(result.archive_name)) as zf:
        assert any(name.endswith(".jpg") for name in zf.namelist())


@pytest.mark.asyncio
async def test_archive_only_ozeti_silindi_demez(session, tmp_path, admin_factory):
    """Özet metni yanlış güven vermemeli: kayıt duruyorsa "duruyor" yazar."""
    admin = await admin_factory()
    await _expense(session, day=date(2026, 7, 15), total="100.00")
    await session.commit()

    result = await archive.archive_only(session, date(2026, 9, 1), admin)
    text = result.summary()
    assert "veritabanında duruyor" in text
    assert "silindi" not in text


@pytest.mark.asyncio
async def test_archive_and_purge_ozeti_silindi_der(session, tmp_path, admin_factory):
    admin = await admin_factory()
    await _expense(session, day=date(2026, 7, 15), total="100.00")
    await session.commit()

    result = await archive.archive_and_purge(session, date(2026, 9, 1), admin)
    assert result.purged is True
    assert "silindi" in result.summary()


@pytest.mark.asyncio
async def test_archive_only_denetim_kaydi_birakir(session, tmp_path, admin_factory):
    """"Bu ayın paketini kim üretti" sorusu silme kadar izlenebilir olmalı."""
    admin = await admin_factory()
    await _expense(session, day=date(2026, 7, 15), total="100.00")
    await session.commit()

    result = await archive.archive_only(session, date(2026, 9, 1), admin)

    row = await session.scalar(
        select(AuditLog).where(AuditLog.action == "archive_only")
    )
    assert row is not None
    assert row.actor_id == admin.id
    assert row.new_value["archive"] == result.archive_name
    assert row.new_value["before"] == "2026-09-01"


@pytest.mark.asyncio
async def test_archive_only_bos_kapsamda_reddeder(session, admin_factory):
    """Boş arşiv yazmak yerine hata: kullanıcı yanlış tarih yazmış olabilir."""
    admin = await admin_factory()
    await _expense(session, day=date(2026, 10, 5), total="50.00")
    await session.commit()

    with pytest.raises(ValueError):
        await archive.archive_only(session, date(2026, 9, 1), admin)
    assert archive.list_archives() == []
