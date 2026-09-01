"""Muhasebe paketi — PDF birleştirme, manifest ve bölümleme.

Burada sessizce bozulabilecek ve bozulduğunda muhasebeciye yanlış paket giden
şeyler test ediliyor:

- **Manifest sayfa numarası.** Kapak belgelerden önce geliyor; kapağın kaç
  sayfa olduğu yanlış hesaplanırsa manifestteki her numara kayar.
- **Sessiz kırpma.** Yükleme sınırını aşan paket bölünmek zorunda; belge
  düşürmek muhasebeye eksik gitmek demek.
- **Dosyası olmayan belge.** Excel'de görünüp PDF'te olmaması normal ama
  **söylenmek** zorunda, yoksa muhasebeci eksik belgeyi hiç fark etmez.
- **Türkçe karakter.** Pillow'un gömülü fontunda ş/ğ/İ yok; font repodan
  yüklenmezse altlıklar kutucuk olur ve kimse test etmeden fark etmez.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from io import BytesIO

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.enums import PaymentMethod, ReceiptStatus, Role
from app.db.models import Base, Category, ExpenseRecord, Personnel, Receipt
from app.services import bookkeeping
from app.services import report as rpt

TZ = rpt.TZ


@pytest_asyncio.fixture
async def session(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path/'acc.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        s.add(Personnel(telegram_user_id=1, name="İsmet", role=Role.admin))
        s.add(Category(code="market", label_tr="Market"))
        await s.flush()
        yield s
    await engine.dispose()


def _jpeg(tmp_path, name: str, size=(900, 1400), colour="white") -> str:
    from PIL import Image, ImageDraw

    path = tmp_path / name
    img = Image.new("RGB", size, colour)
    ImageDraw.Draw(img).rectangle([40, 40, size[0] - 40, size[1] - 40], outline="black")
    img.save(path, "JPEG", quality=80)
    return str(path)


def _pdf(tmp_path, name: str, pages: int = 2) -> str:
    """Çok sayfalı bir 'e-fatura' — pakete olduğu gibi girmeli."""
    from PIL import Image

    path = tmp_path / name
    sheets = [Image.new("RGB", (1240, 1754), "white") for _ in range(pages)]
    sheets[0].save(path, "PDF", save_all=True, append_images=sheets[1:])
    return str(path)


async def _record(
    session,
    *,
    receipt_id_hint: str,
    day: int,
    total: str,
    file_path: str | None,
    mime: str = "image/jpeg",
    supplier: str = "GÜRMAR ŞARKÜTERİ",
    status: ReceiptStatus = ReceiptStatus.approved,
    month: int = 8,
    document_number: str | None = None,
) -> Receipt:
    receipt = Receipt(
        uploader_id=1, status=status, file_path=file_path, mime_type=mime
    )
    session.add(receipt)
    await session.flush()
    moment = datetime(2026, month, day, 12, 0, tzinfo=TZ).astimezone(timezone.utc)
    session.add(
        ExpenseRecord(
            receipt_id=receipt.id,
            supplier_name=supplier,
            document_number=document_number or receipt_id_hint,
            document_date=moment,
            grand_total=Decimal(total),
            payment_method=PaymentMethod.credit,
        )
    )
    await session.flush()
    return receipt


def _page_count(pdf: bytes) -> int:
    from pypdf import PdfReader

    return len(PdfReader(BytesIO(pdf)).pages)


# --------------------------------------------------------------------------- #
# Font — Türkçe karakter
# --------------------------------------------------------------------------- #
def test_vendored_font_has_turkish_glyphs():
    """Font repoda ve Türkçe harfleri çizebiliyor.

    Pillow'un `load_default()` fontu ş/ğ/İ için boş kutu basıyor; Docker
    imajında da hiç sistem fontu yok. Bu test o iki tuzağın nöbetçisi.
    """
    assert bookkeeping.FONT_PATH.is_file()
    font = bookkeeping._font(22)
    assert font.getlength("Fiş") > font.getlength("Fi")
    assert font.getmask("ş").getbbox() is not None
    assert font.getmask("Ğ").getbbox() is not None


def test_footer_never_truncates_the_amount():
    """Uzun tedarikçi adı tutarı yemiyor.

    İlk sürümde altlık tek metin olarak kısaltılıyordu ve gerçek veride
    "Gürmar Urla - 136 (Gürsan Süt ve Et Ürün. Besi. Gıda İnş. …" satırı
    doldurup **tutarı** kırpıyordu: belgeyi tanımlayan en önemli alan.
    """
    entry = bookkeeping.ManifestEntry(
        receipt_id=2,
        doc_date=datetime(2026, 7, 24, 16, 36, tzinfo=TZ),
        supplier="Gürmar Urla - 136 (Gürsan Süt ve Et Ürün. Besi. Gıda İnş. "
                 "Ulaş. Tur. San. ve Tic. A.Ş.)",
        document_number="0163",
        total=Decimal("841.67"),
    )
    left, right = bookkeeping._footer_parts(entry)

    assert right == "0163  ·  841,67 TL"
    assert "Gürmar" not in right          # tutar tarafına tedarikçi sızmıyor
    assert left.startswith("Fiş #2")
    assert "24.07.2026" in left


def test_warnings_wrap_instead_of_being_cut():
    """Uyarı satır sonunda kesilmiyor, alt satıra sarıyor.

    Gerçek veride kapaktaki mükerrer uyarısı cümlenin ortasında kopuyordu
    ("aynı be…"). Uyarının işi tam olarak neyin yanlış olabileceğini söylemek;
    yarısı kesilirse uyarı olmaktan çıkıp süse dönüşür.
    """
    font = bookkeeping._font(23)
    note = (
        "! 6 fiş mükerrer şüphesi taşıyor ve pakete dahil edildi "
        "(fiş #3, #6, #7, #9, #11, #12) — aynı belge birden çok sayfada olabilir."
    )
    lines = bookkeeping._wrap(note, font, 1120)

    assert len(lines) > 1                       # sarmış
    assert not any(l.endswith("…") for l in lines)   # kırpılmamış
    assert all(font.getlength(l) <= 1120 for l in lines)
    # Hiçbir sözcük kaybolmuyor
    assert " ".join(lines).split() == note.split()


def test_wrap_shortens_only_unbreakable_words():
    """Satıra sığmayan tek sözcük kısaltılır — sonsuz döngüye girilmez."""
    font = bookkeeping._font(23)
    lines = bookkeeping._wrap("kısa " + "X" * 400, font, 200)
    assert lines[-1].endswith("…")
    assert all(font.getlength(l) <= 200 for l in lines)


def test_cover_layout_shrinks_when_warnings_grow():
    """Uyarı uzadıkça sayfaya sığan manifest satırı azalıyor.

    Satır sayısı sabit kalsaydı uzun uyarıda tablo sayfadan taşardı; sayfa
    numaraları da kapak sayfa sayısına bağlı olduğu için manifest kayardı.
    """
    none = bookkeeping._cover_rows_per_page(0)
    some = bookkeeping._cover_rows_per_page(6)
    many = bookkeeping._cover_rows_per_page(30)
    assert none > some > many >= 8

    # Hiçbir durumda sayfa taşmıyor
    page_h = bookkeeping._page_size()[1]
    for warn_lines in (0, 6, 30):
        rows = bookkeeping._cover_rows_per_page(warn_lines)
        used = (
            2 * bookkeeping.MARGIN
            + bookkeeping.COVER_HEAD_H
            + warn_lines * bookkeeping.COVER_WARN_H
            + bookkeeping.COVER_TABLE_HEAD_H
            + rows * bookkeeping.COVER_ROW_H
        )
        assert used <= page_h, f"{warn_lines} uyarı satırında taşıyor: {used}>{page_h}"


def test_fit_marks_truncation_visibly():
    font = bookkeeping._font(22)
    long_name = "GÜRMAR GIDA SANAYİ VE TİCARET LİMİTED ŞİRKETİ"
    out = bookkeeping._fit(long_name, font, 120)
    assert out.endswith("…")
    assert font.getlength(out) <= 120


# --------------------------------------------------------------------------- #
# Ay listesi
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_available_months_only_lists_approved_months(session, tmp_path):
    await _record(
        session, receipt_id_hint="A", day=5, total="100", month=7,
        file_path=_jpeg(tmp_path, "a.jpg"),
    )
    await _record(
        session, receipt_id_hint="B", day=6, total="200", month=8,
        file_path=_jpeg(tmp_path, "b.jpg"),
    )
    await _record(
        session, receipt_id_hint="C", day=7, total="300", month=9,
        file_path=_jpeg(tmp_path, "c.jpg"),
        status=ReceiptStatus.pending_approval,
    )

    months = await bookkeeping.available_months(session)

    assert [(m.year, m.month) for m in months] == [(2026, 8), (2026, 7)]
    assert months[0].total == Decimal("200")
    assert months[0].label == "Ağustos 2026"


@pytest.mark.asyncio
async def test_available_months_groups_in_local_time(session, tmp_path):
    """1 Ağustos 00:30 Istanbul kaydı Ağustos'a düşer, Temmuz'a değil.

    UTC'de bu damga 31 Temmuz 21:30. SQL'de `strftime` ile gruplamak onu
    Temmuz'a yazardı ve ay sonu kayıtları her ay yanlış paketle giderdi.
    """
    receipt = Receipt(uploader_id=1, status=ReceiptStatus.approved)
    session.add(receipt)
    await session.flush()
    session.add(
        ExpenseRecord(
            receipt_id=receipt.id,
            supplier_name="MIGROS",
            document_date=datetime(2026, 8, 1, 0, 30, tzinfo=TZ).astimezone(timezone.utc),
            grand_total=Decimal("50"),
        )
    )
    await session.flush()

    months = await bookkeeping.available_months(session)
    assert [(m.year, m.month) for m in months] == [(2026, 8)]


# --------------------------------------------------------------------------- #
# Paket
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_package_pages_match_manifest(session, tmp_path):
    """Manifestteki sayfa numarası PDF'te gerçekten o belgeye denk geliyor."""
    r1 = await _record(
        session, receipt_id_hint="F1", day=3, total="120.50",
        file_path=_jpeg(tmp_path, "1.jpg"),
    )
    r2 = await _record(
        session, receipt_id_hint="F2", day=4, total="340.00",
        file_path=_pdf(tmp_path, "2.pdf", pages=3), mime="application/pdf",
    )
    r3 = await _record(
        session, receipt_id_hint="F3", day=5, total="90.00",
        file_path=_jpeg(tmp_path, "3.jpg", size=(1600, 900)),
    )

    package = await bookkeeping.build_package(session, 2026, 8)

    assert len(package.parts) == 1
    part = package.parts[0]
    by_id = {e.receipt_id: e for e in package.manifest}

    cover_pages = bookkeeping._cover_page_count(3)
    assert by_id[r1.id].page == cover_pages + 1
    assert by_id[r2.id].page == cover_pages + 2
    assert by_id[r2.id].pages == 3          # e-fatura sayfaları korunuyor
    assert by_id[r3.id].page == cover_pages + 5

    # Toplam sayfa: kapak + 1 + 3 + 1
    assert _page_count(part.pdf) == cover_pages + 5
    assert by_id[r2.id].page_text() == f"{cover_pages + 2}–{cover_pages + 4}"


@pytest.mark.asyncio
async def test_package_excel_carries_manifest_sheet(session, tmp_path):
    await _record(
        session, receipt_id_hint="F1", day=3, total="120.50",
        file_path=_jpeg(tmp_path, "1.jpg"),
    )
    package = await bookkeeping.build_package(session, 2026, 8)

    from openpyxl import load_workbook

    wb = load_workbook(BytesIO(package.excel))
    assert wb.sheetnames == ["Giderler", "Özet", "Muhasebe Paketi"]
    values = [
        [c.value for c in row]
        for row in wb["Muhasebe Paketi"].iter_rows(min_row=1, max_row=3)
    ]
    assert "Fiş No" in values[0]
    assert values[1][0] == 1


@pytest.mark.asyncio
async def test_missing_file_is_warned_not_hidden(session, tmp_path):
    """Dosyası olmayan belge Excel'de kalır, PDF'te olmadığı **yazılır**."""
    present = await _record(
        session, receipt_id_hint="F1", day=3, total="100",
        file_path=_jpeg(tmp_path, "1.jpg"),
    )
    gone = await _record(
        session, receipt_id_hint="F2", day=4, total="200",
        file_path=str(tmp_path / "yok.jpg"),
    )

    package = await bookkeeping.build_package(session, 2026, 8)

    assert package.document_count == 2
    assert package.attached_count == 1
    entry = next(e for e in package.manifest if e.receipt_id == gone.id)
    assert entry.status == "missing"
    assert entry.page_text() == "dosya yok"
    assert any("dosyası bulunamadı" in w for w in package.warnings)
    # Excel toplamı eksilmiyor: gider kaydı duruyor, yalnızca görüntüsü yok
    assert package.report.total == Decimal("300")
    assert present.id in {e.receipt_id for e in package.parts[0].entries}


@pytest.mark.asyncio
async def test_oversized_package_splits_instead_of_truncating(session, tmp_path, monkeypatch):
    """Sınır aşılınca paket bölünür; hiçbir belge düşmez."""
    for i in range(4):
        await _record(
            session, receipt_id_hint=f"F{i}", day=3 + i, total="100",
            file_path=_jpeg(tmp_path, f"{i}.jpg", size=(1500, 2000)),
        )

    single = await bookkeeping.build_package(session, 2026, 8)
    assert len(single.parts) == 1
    one_doc_size = len(single.parts[0].pdf) // 4

    # Bütçeyi iki belge sığacak kadar daralt
    monkeypatch.setattr(
        bookkeeping.settings, "telegram_max_upload_bytes", one_doc_size * 2 + 400 * 1024
    )
    split = await bookkeeping.build_package(session, 2026, 8)

    assert len(split.parts) > 1
    packed = [e.receipt_id for part in split.parts for e in part.entries]
    assert sorted(packed) == sorted(e.receipt_id for e in single.parts[0].entries)
    assert all(part.total == len(split.parts) for part in split.parts)
    # Sayfa numaraları her bölümde kendi kapağından sonra başlıyor
    for part in split.parts:
        first = part.entries[0]
        assert first.page == bookkeeping._cover_page_count(len(part.entries)) + 1
        assert first.part == part.index


@pytest.mark.asyncio
async def test_duplicate_extras_can_be_excluded_but_not_silently(session, tmp_path):
    """Aynı fatura iki kez kayıtlıysa karar kullanıcının; çıkarılan yazılır."""
    keep = await _record(
        session, receipt_id_hint="F1", day=3, total="500", supplier="META",
        file_path=_jpeg(tmp_path, "1.jpg"), document_number="A-1",
    )
    copy = await _record(
        session, receipt_id_hint="F2", day=3, total="500", supplier="META",
        file_path=_jpeg(tmp_path, "2.jpg"), document_number="A-1",
    )

    groups = await bookkeeping.duplicate_extras(session, 2026, 8)
    assert [g.extra_ids for g in groups] == [[copy.id]]

    full = await bookkeeping.build_package(session, 2026, 8)
    assert full.document_count == 2
    assert full.report.total == Decimal("1000")

    trimmed = await bookkeeping.build_package(
        session, 2026, 8, skip_duplicate_extras=True
    )
    assert trimmed.document_count == 1
    assert trimmed.report.total == Decimal("500")
    assert trimmed.excluded_receipt_ids == [copy.id]
    assert any("mükerrer kopya" in w for w in trimmed.warnings)
    assert [e.receipt_id for e in trimmed.manifest] == [keep.id]


@pytest.mark.asyncio
async def test_included_duplicates_are_still_flagged(session, tmp_path):
    """Fazlalık çıkarılmadıysa pakette durduğu yazılır.

    Sessiz kalmak muhasebecinin aynı faturayı iki kez işlemesi demek; kararı
    kullanıcı verse bile uyarı belgenin üstünde (kapak + Excel notu) kalmalı.
    """
    await _record(
        session, receipt_id_hint="F1", day=3, total="500", supplier="META",
        file_path=_jpeg(tmp_path, "1.jpg"),
    )
    copy = await _record(
        session, receipt_id_hint="F2", day=3, total="500", supplier="META",
        file_path=_jpeg(tmp_path, "2.jpg"),
    )

    package = await bookkeeping.build_package(session, 2026, 8)

    assert package.excluded_receipt_ids == []
    assert package.document_count == 2
    note = next(w for w in package.warnings if "mükerrer şüphesi" in w)
    assert f"#{copy.id}" in note

    # Uyarı Excel'in manifest sayfasında da duruyor
    from openpyxl import load_workbook

    wb = load_workbook(BytesIO(package.excel))
    first_cell = wb["Muhasebe Paketi"].cell(row=1, column=1).value
    assert "mükerrer şüphesi" in first_cell


@pytest.mark.asyncio
async def test_duplicate_extras_ignores_other_months(session, tmp_path):
    await _record(
        session, receipt_id_hint="F1", day=3, total="500", supplier="META", month=7,
        file_path=_jpeg(tmp_path, "1.jpg"),
    )
    await _record(
        session, receipt_id_hint="F2", day=3, total="500", supplier="META", month=7,
        file_path=_jpeg(tmp_path, "2.jpg"),
    )
    assert await bookkeeping.duplicate_extras(session, 2026, 8) == []
    assert len(await bookkeeping.duplicate_extras(session, 2026, 7)) == 1


@pytest.mark.asyncio
async def test_empty_month_yields_no_parts(session, tmp_path):
    await _record(
        session, receipt_id_hint="F1", day=3, total="100", month=7,
        file_path=_jpeg(tmp_path, "1.jpg"),
    )
    package = await bookkeeping.build_package(session, 2026, 8)
    assert package.report.rows == []
    assert package.manifest == []
    assert package.parts == []


@pytest.mark.asyncio
async def test_unapproved_documents_stay_out(session, tmp_path):
    await _record(
        session, receipt_id_hint="F1", day=3, total="100",
        file_path=_jpeg(tmp_path, "1.jpg"),
    )
    await _record(
        session, receipt_id_hint="F2", day=4, total="999",
        file_path=_jpeg(tmp_path, "2.jpg"), status=ReceiptStatus.pending_approval,
    )
    package = await bookkeeping.build_package(session, 2026, 8)
    assert package.document_count == 1
    assert package.report.total == Decimal("100")


@pytest.mark.asyncio
async def test_filenames_are_ascii_and_dated(session, tmp_path, monkeypatch):
    monkeypatch.setattr(bookkeeping.settings, "business_name", "HAZ Urla Şube")
    await _record(
        session, receipt_id_hint="F1", day=3, total="100",
        file_path=_jpeg(tmp_path, "1.jpg"),
    )
    package = await bookkeeping.build_package(session, 2026, 8)

    excel_name = package.excel_filename()
    pdf_name = package.pdf_filename(package.parts[0])
    assert excel_name == "HAZ_Urla_Sube_muhasebe_2026-08.xlsx"
    assert pdf_name == "HAZ_Urla_Sube_belgeler_2026-08.pdf"
    assert excel_name.isascii() and pdf_name.isascii()


def test_month_range_bounds_are_local_midnight_in_utc():
    start, end, label = rpt.month_range(2026, 8)
    assert start.isoformat() == "2026-07-31T21:00:00+00:00"
    assert end.isoformat() == "2026-08-31T21:00:00+00:00"
    assert label == "Ağustos 2026"


def test_month_range_rejects_bad_month():
    with pytest.raises(ValueError):
        rpt.month_range(2026, 13)
