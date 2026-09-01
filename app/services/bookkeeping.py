"""Muhasebe paketi — ayın onaylı belgeleri tek PDF + Excel + manifest.

Amaç ay sonunda muhasebeciye tek seferde gönderilebilecek bir paket üretmek.
Üç parçası var ve üçü de aynı satır kümesinden (`report.fetch_rows`) türüyor:

1. **PDF** — belge görüntüleri, belge tarihine göre sıralı. Fotoğraflar A4'e
   yerleştirilip alt şeride "fiş no · tarih · tedarikçi · tutar" basılıyor.
2. **Excel** — mevcut gider raporunun aynısı (`report.to_excel`).
3. **Manifest** — hangi belgenin PDF'in kaçıncı sayfasında olduğu; Excel'in
   üçüncü sayfası olarak gidiyor ki muhasebeci iki dosyayı elle eşleştirmesin.

Tasarım kararları:

- **Yalnızca `approved` belgeler.** Excel zaten onaylıları sayıyor; PDF'e
  onaylanmamış bir belge koymak muhasebeciye "bu gideri işle" demek olurdu.
- **Altlık yalnızca fotoğraf sayfalarında.** Tuvali biz kurduğumuz için oraya
  yazmak bedava ve gerekli: bir termal fiş fotoğrafı başka türlü hangi kayıt
  olduğunu söylemiyor. e-Fatura PDF'lerine damga basmak ise ancak belgenin
  üstünü kapatarak mümkün — belgeyi bozmak, etiketlemekten kötü. Onları
  manifest ve PDF içi yer imleri (bookmark) tanımlıyor.
- **Font repoda gömülü** (`app/assets/DejaVuSans.ttf`). Pillow'un gömülü
  fontunda Türkçe karakter yok ("Fiş" → "Fi□"), Docker imajında da hiç sistem
  fontu bulunmuyor. Tek deterministik yol dosyayı taşımak.
- **Sessiz kırpma yok.** Paket Telegram'ın yükleme sınırını aşarsa belge
  sınırından bölünüp "1/2, 2/2" olarak gönderilir; her bölümün kendi kapağı ve
  kendi manifesti olur. Tek başına sınırı aşan belge bölünemez — uyarı verilir.
- **Mükerrer kararı kullanıcının.** Aynı fatura muhasebeye iki kez gitmemeli
  ama hangi kopyanın doğru olduğunu bu modül bilmiyor; fazlalıkları çıkarmak
  isteğe bağlı (`skip_duplicate_extras`) ve tanım `health` ile aynı yerden.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from functools import lru_cache
from io import BytesIO
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.enums import ReceiptStatus
from app.db.models import ExpenseRecord, Receipt
from app.services import health
from app.services import report as rpt

logger = logging.getLogger(__name__)

FONT_PATH = Path(__file__).resolve().parent.parent / "assets" / "DejaVuSans.ttf"

# A4, 150 dpi. Pillow PDF'i piksel/çözünürlük oranından sayfa boyutu üretiyor,
# yani 1240x1754 @150dpi tam A4 (595x842 pt) oluyor.
_A4_MM = (210, 297)
MARGIN = 60
FOOTER_H = 58
# Kapak yerleşimi. Satır sayısı SABİT DEĞİL: uyarılar sarıldığı için başlık
# bloğunun yüksekliği değişiyor ve sabit 36 satır, uzun uyarıda tabloyu
# sayfadan taşırıyordu. `_cover_rows_per_page` gerçek boşluktan hesaplıyor;
# manifestteki sayfa numaraları kapak sayfa sayısını bilmek zorunda olduğu
# için aynı hesap iki yerden değil tek yerden geliyor.
COVER_ROW_H = 27
COVER_HEAD_H = 52 + 34 + 34      # başlık + dönem + özet satırı
COVER_WARN_H = 30                # uyarı satırı başına
COVER_TABLE_HEAD_H = 30 + 12 + 26 + 8   # manifest göstergesi + boşluk + başlık
# Son satırın taban çizgisi sayfa kenarını öpmesin; hesap tam sığdırınca
# 7 px kalıyordu ve harflerin alt çıkıntısı kırpılma riski taşıyordu.
COVER_BOTTOM_SAFETY = 28

# Kapak sayfası kolonları: (başlık, genişlik, sağa_hizalı)
_COVER_COLUMNS: list[tuple[str, int, bool]] = [
    ("Fiş", 70, False),
    ("Tarih", 120, False),
    ("Tedarikçi", 400, False),
    ("Belge No", 190, False),
    ("Tutar", 170, True),
    ("Sayfa", 90, True),
]

_MISSING = "missing"
_UNREADABLE = "unreadable"
_OK = "ok"


# --------------------------------------------------------------------------- #
# Veri modeli
# --------------------------------------------------------------------------- #
@dataclass
class ManifestEntry:
    """Bir belgenin pakette nerede olduğu."""

    receipt_id: int
    doc_date: datetime | None
    supplier: str
    document_number: str | None
    total: Decimal
    status: str = _OK
    part: int | None = None   # 1 tabanlı bölüm numarası
    page: int | None = None   # bölüm içindeki 1 tabanlı sayfa
    pages: int = 0

    @property
    def located(self) -> bool:
        return self.status == _OK and self.page is not None

    def page_text(self) -> str:
        if not self.located:
            return {
                _MISSING: "dosya yok",
                _UNREADABLE: "okunamadı",
            }.get(self.status, "—")
        if self.pages > 1:
            return f"{self.page}–{self.page + self.pages - 1}"
        return str(self.page)


@dataclass
class PackagePart:
    """Telegram'a tek dosya olarak gidecek PDF bölümü."""

    index: int
    total: int
    pdf: bytes
    entries: list[ManifestEntry]

    @property
    def label(self) -> str:
        return f"{self.index}/{self.total}"


@dataclass
class Package:
    year: int
    month: int
    label: str
    report: rpt.Report
    parts: list[PackagePart] = field(default_factory=list)
    excel: bytes = b""
    manifest: list[ManifestEntry] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    excluded_receipt_ids: list[int] = field(default_factory=list)

    @property
    def document_count(self) -> int:
        return len(self.manifest)

    @property
    def attached_count(self) -> int:
        """Görüntüsü pakete giren belge sayısı."""
        return sum(1 for e in self.manifest if e.located)

    def excel_filename(self) -> str:
        return f"{_slug()}_muhasebe_{self.year}-{self.month:02d}.xlsx"

    def pdf_filename(self, part: PackagePart) -> str:
        base = f"{_slug()}_belgeler_{self.year}-{self.month:02d}"
        if part.total > 1:
            return f"{base}_bolum{part.index}-{part.total}.pdf"
        return f"{base}.pdf"


# Dosya adı slug'ı `report.business_slug` — tek tanım. İkinci bir kopya
# çıkarsa iki dosya farklı adla iner ve hangisinin hangi işletmeye ait olduğu
# belirsizleşir.
_slug = rpt.business_slug


# --------------------------------------------------------------------------- #
# Ay listesi
# --------------------------------------------------------------------------- #
@dataclass
class MonthOption:
    year: int
    month: int
    count: int
    total: Decimal

    @property
    def key(self) -> str:
        return f"{self.year}-{self.month:02d}"

    @property
    def label(self) -> str:
        return f"{rpt.TR_MONTHS[self.month]} {self.year}"


async def available_months(
    session: AsyncSession, limit: int = 12
) -> list[MonthOption]:
    """Onaylı kaydı olan aylar — en yeni önce.

    Klavyeyi bundan kuruyoruz: boş bir ay seçtirip "kayıt yok" demek, seçenek
    olarak hiç göstermemekten kötü.

    Gruplama SQL'de değil **Python'da**, iki nedenle: (1) `strftime` SQLite'a
    özgü, prod Postgres — sorgu lehçeye bağlanmamalı; (2) ay sınırı **yerel**
    saatte olmak zorunda. 1 Ağustos 01:00 Istanbul kaydı UTC'de 31 Temmuz
    22:00'dir; damgayı UTC'de kesen bir gruplama onu Temmuz'a yazar.
    `fetch_rows` tarihi zaten yerel saate çevirmiş veriyor ve pakete girecek
    satır kümesiyle birebir aynı — ay listesi ile paketin içeriği ayrışamaz.
    """
    acc: dict[tuple[int, int], MonthOption] = {}
    for row in await rpt.fetch_rows(session):
        if row.doc_date is None:
            continue
        key = (row.doc_date.year, row.doc_date.month)
        option = acc.get(key)
        if option is None:
            option = acc[key] = MonthOption(
                year=key[0], month=key[1], count=0, total=rpt.ZERO
            )
        option.count += 1
        option.total += row.total

    out = sorted(acc.values(), key=lambda o: (o.year, o.month), reverse=True)
    return out[:limit]


async def duplicate_extras(
    session: AsyncSession, year: int, month: int
) -> list[health.DuplicateGroup]:
    """Bu ay içinde mükerrer şüphesi taşıyan gruplar.

    Tanım `health.duplicate_groups` ile aynı: iki yerde iki farklı "mükerrer"
    tanımı olursa veri sağlığı kartı 6 der, paket 4 der ve ikisine de
    güvenilmez.
    """
    start, end, _ = rpt.month_range(year, month)
    ids = set(
        (
            await session.scalars(
                select(ExpenseRecord.receipt_id)
                .join(Receipt, Receipt.id == ExpenseRecord.receipt_id)
                .where(
                    Receipt.status == ReceiptStatus.approved,
                    func.coalesce(
                        ExpenseRecord.document_date, ExpenseRecord.created_at
                    )
                    >= start,
                    func.coalesce(
                        ExpenseRecord.document_date, ExpenseRecord.created_at
                    )
                    < end,
                )
            )
        ).all()
    )
    groups = await health.duplicate_groups(session)
    return [g for g in groups if ids.intersection(g.receipt_ids)]


# --------------------------------------------------------------------------- #
# Çizim
# --------------------------------------------------------------------------- #
@lru_cache(maxsize=8)
def _font(size: int):
    from PIL import ImageFont

    return ImageFont.truetype(str(FONT_PATH), size)


def _page_size(landscape: bool = False) -> tuple[int, int]:
    dpi = settings.package_page_dpi
    w = round(_A4_MM[0] / 25.4 * dpi)
    h = round(_A4_MM[1] / 25.4 * dpi)
    return (h, w) if landscape else (w, h)


def _fit(text: str, font, max_width: int) -> str:
    """Genişliğe sığmıyorsa sonuna … koyarak kısaltır.

    Kırpma **görünür** olmak zorunda: sessizce kesilen bir tedarikçi adı
    ("GÜRMAR GIDA SAN" → "GÜRMAR GIDA") başka bir firmaya benzeyebilir.
    """
    if font.getlength(text) <= max_width:
        return text
    ellipsis = "…"
    out = text
    while out and font.getlength(out + ellipsis) > max_width:
        out = out[:-1]
    return (out + ellipsis) if out else ellipsis


def _wrap(text: str, font, max_width: int) -> list[str]:
    """Metni genişliğe göre satırlara böler — hiçbir şey kırpılmadan.

    `_fit` tek satıra sığdırıp fazlasını atıyor; uyarılar için yanlış davranış.
    Tek bir sözcük bile satıra sığmıyorsa (ör. çok uzun bir belge numarası)
    o sözcük `_fit` ile kısaltılıyor: sonsuz döngüye girmemek için.
    """
    lines: list[str] = []
    current = ""
    for word in text.split():
        candidate = f"{current} {word}".strip()
        if current and font.getlength(candidate) > max_width:
            lines.append(current)
            current = word if font.getlength(word) <= max_width else _fit(
                word, font, max_width
            )
        else:
            current = candidate
    if current:
        lines.append(current)
    return lines or [""]


def _to_pdf_bytes(img) -> bytes:
    buf = BytesIO()
    img.save(buf, "PDF", resolution=float(settings.package_page_dpi))
    return buf.getvalue()


def _footer_parts(entry: ManifestEntry) -> tuple[str, str]:
    """Altlığın sol ve sağ yarısı.

    Tek bir metin olarak kısaltmak **tutarı kaybettiriyordu**: uzun tedarikçi
    adı ("Gürmar Urla - 136 (Gürsan Süt ve Et Ürün. Besi. Gıda İnş. …") satırı
    doldurup sonundaki tutarı kırpıyordu. Belgeyi tanımlayan en önemli alanın
    kırpılan alan olması kabul edilemez, bu yüzden tutar ve belge no sağa
    sabitleniyor; daralan tek şey tedarikçi adı.
    """
    left = f"Fiş #{entry.receipt_id}"
    if entry.doc_date:
        left += f"  ·  {entry.doc_date.strftime('%d.%m.%Y')}"
    right = rpt.money(entry.total)
    if entry.document_number:
        right = f"{entry.document_number}  ·  {right}"
    return left, right


def _render_document_page(path: Path, entry: ManifestEntry) -> bytes:
    """Bir belge fotoğrafını altlıklı tek sayfalık PDF'e çevirir."""
    from PIL import Image, ImageDraw, ImageOps

    with Image.open(path) as raw:
        # Telefon fotoğraflarında dönüş EXIF'te duruyor; uygulanmazsa fişler
        # yan yatık çıkar ve muhasebeci her sayfayı elle çevirir.
        img = ImageOps.exif_transpose(raw)
        if img.mode not in ("RGB", "L"):
            background = Image.new("RGB", img.size, "white")
            background.paste(img, mask=img.getchannel("A") if "A" in img.mode else None)
            img = background
        elif img.mode == "L":
            img = img.convert("RGB")

        landscape = img.width > img.height
        page_w, page_h = _page_size(landscape)
        box_w = page_w - 2 * MARGIN
        box_h = page_h - 2 * MARGIN - FOOTER_H

        scale = min(box_w / img.width, box_h / img.height)
        target = (max(1, round(img.width * scale)), max(1, round(img.height * scale)))
        resized = img.resize(target, Image.LANCZOS)

        page = Image.new("RGB", (page_w, page_h), "white")
        page.paste(
            resized,
            (
                MARGIN + (box_w - target[0]) // 2,
                MARGIN + (box_h - target[1]) // 2,
            ),
        )

        draw = ImageDraw.Draw(page)
        font = _font(22)
        line_y = page_h - MARGIN - FOOTER_H + 8
        draw.line([(MARGIN, line_y), (page_w - MARGIN, line_y)], fill="#b0b0b0", width=2)

        left, right = _footer_parts(entry)
        text_y = line_y + 14
        right_w = font.getlength(right)
        draw.text((page_w - MARGIN - right_w, text_y), right, fill="#303030", font=font)

        gap = 30
        prefix_w = font.getlength(left + "  ·  ")
        supplier_room = box_w - right_w - gap - prefix_w
        if supplier_room > 40:
            left += "  ·  " + _fit(entry.supplier, font, supplier_room)
        draw.text((MARGIN, text_y), left, fill="#303030", font=font)
        return _to_pdf_bytes(page)


def _render_cover(
    *,
    title: str,
    period: str,
    entries: list[ManifestEntry],
    part_label: str | None,
    summary: str,
    warnings: list[str],
    page_count: int,
    rows_per_page: int,
) -> bytes:
    """Kapak + manifest sayfaları.

    `page_count` önceden hesaplanıp veriliyor: manifestteki sayfa numaraları
    kapağın kaç sayfa olduğunu bilmek zorunda ve kapak belgelerden **önce**
    geliyor. Satır sayısı baştan bilindiği için sayfa sayısı deterministik.
    """
    from PIL import Image, ImageDraw

    page_w, page_h = _page_size()
    title_font = _font(38)
    sub_font = _font(23)
    head_font = _font(20)
    row_font = _font(19)

    pages = []
    chunks = [
        entries[i : i + rows_per_page]
        for i in range(0, max(len(entries), 1), rows_per_page)
    ] or [[]]

    for page_no, chunk in enumerate(chunks, start=1):
        page = Image.new("RGB", (page_w, page_h), "white")
        draw = ImageDraw.Draw(page)
        y = MARGIN

        heading = title if part_label is None else f"{title} · Bölüm {part_label}"
        draw.text((MARGIN, y), heading, fill="#101010", font=title_font)
        y += 52
        draw.text((MARGIN, y), period, fill="#404040", font=sub_font)
        y += 34
        draw.text((MARGIN, y), summary, fill="#404040", font=sub_font)
        y += 34
        for note in warnings:
            # Uyarı **sarılır, kırpılmaz.** İlk sürümde tek satıra sığdırılıp
            # "…" ile kesiliyordu ve gerçek veride mükerrer uyarısı cümlenin
            # ortasında kopuyordu ("aynı be…"). Kapaktaki uyarının işi tam
            # olarak neyin yanlış olabileceğini söylemek; yarısı kesilirse
            # uyarı olmaktan çıkıp süse dönüşüyor.
            for line in _wrap("! " + note, sub_font, page_w - 2 * MARGIN):
                draw.text((MARGIN, y), line, fill="#8a4b00", font=sub_font)
                y += 30
        if len(chunks) > 1:
            draw.text(
                (MARGIN, y),
                f"Manifest sayfası {page_no}/{len(chunks)}",
                fill="#606060",
                font=sub_font,
            )
            y += 30
        y += 12

        # Manifest tablosu
        x = MARGIN
        for label, width, right in _COVER_COLUMNS:
            tx = x + width - head_font.getlength(label) if right else x
            draw.text((tx, y), label, fill="#101010", font=head_font)
            x += width
        y += 26
        draw.line([(MARGIN, y), (page_w - MARGIN, y)], fill="#404040", width=2)
        y += 8

        for entry in chunk:
            values = [
                f"#{entry.receipt_id}",
                entry.doc_date.strftime("%d.%m.%Y") if entry.doc_date else "—",
                entry.supplier,
                entry.document_number or "—",
                rpt.money(entry.total),
                entry.page_text(),
            ]
            x = MARGIN
            for (_, width, right), value in zip(_COVER_COLUMNS, values):
                text = _fit(value, row_font, width - 12)
                tx = x + width - row_font.getlength(text) if right else x
                colour = "#101010" if entry.located else "#8a4b00"
                draw.text((tx, y), text, fill=colour, font=row_font)
                x += width
            y += 27

        if not chunk:
            draw.text((MARGIN, y), "Bu bölümde belge yok.", fill="#606060", font=row_font)

        pages.append(page)

    if len(pages) != page_count:  # pragma: no cover - hesap tutmazsa manifest yanlış olur
        raise RuntimeError(
            f"Kapak sayfa sayısı tutmadı: beklenen {page_count}, üretilen {len(pages)}"
        )

    buf = BytesIO()
    pages[0].save(
        buf,
        "PDF",
        resolution=float(settings.package_page_dpi),
        save_all=True,
        append_images=pages[1:],
    )
    return buf.getvalue()


def _cover_rows_per_page(warning_lines: int = 0) -> int:
    """Kapak sayfasına sığan manifest satırı sayısı."""
    page_h = _page_size()[1]
    head = COVER_HEAD_H + warning_lines * COVER_WARN_H + COVER_TABLE_HEAD_H
    available = page_h - 2 * MARGIN - head - COVER_BOTTOM_SAFETY
    # Alt sınır: uyarılar sayfayı tamamen yerse bile manifest satır göstermeli.
    return max(8, available // COVER_ROW_H)


def _cover_page_count(entry_count: int, rows_per_page: int | None = None) -> int:
    per_page = rows_per_page or _cover_rows_per_page()
    return max(1, -(-entry_count // per_page))


# --------------------------------------------------------------------------- #
# Belge hazırlığı
# --------------------------------------------------------------------------- #
@dataclass
class _Rendered:
    entry: ManifestEntry
    pdf: bytes = b""
    pages: int = 0

    @property
    def size(self) -> int:
        return len(self.pdf)


def _bookmark_title(entry: ManifestEntry) -> str:
    """Yer imi başlığı — kısaltma yok, PDF görüntüleyici kendi keser."""
    parts = [f"Fiş #{entry.receipt_id}"]
    if entry.doc_date:
        parts.append(entry.doc_date.strftime("%d.%m.%Y"))
    parts.append(entry.supplier)
    if entry.document_number:
        parts.append(entry.document_number)
    parts.append(rpt.money(entry.total))
    return "  ·  ".join(parts)


def _prepare(row: rpt.ReportRow, source: tuple[str | None, str | None]) -> _Rendered:
    """Bir gider satırını pakete girecek PDF parçasına çevirir."""
    from pypdf import PdfReader

    entry = ManifestEntry(
        receipt_id=row.receipt_id,
        doc_date=row.doc_date,
        supplier=row.supplier,
        document_number=row.document_number,
        total=row.total,
    )

    file_path, mime_type = source
    path = Path(file_path) if file_path else None
    if path is None or not path.is_file():
        entry.status = _MISSING
        return _Rendered(entry=entry)

    try:
        if (mime_type or "").lower() == "application/pdf":
            data = path.read_bytes()
            pages = len(PdfReader(BytesIO(data)).pages)
            if pages == 0:
                raise ValueError("sayfasız PDF")
            return _Rendered(entry=entry, pdf=data, pages=pages)
        return _Rendered(
            entry=entry, pdf=_render_document_page(path, entry), pages=1
        )
    except Exception:
        logger.exception("Belge pakete eklenemedi: fiş %s (%s)", row.receipt_id, path)
        entry.status = _UNREADABLE
        return _Rendered(entry=entry)


def _partition(items: list[_Rendered], budget: int) -> list[list[_Rendered]]:
    """Belgeleri boyut sınırına göre bölümlere ayırır — belge asla bölünmez.

    Eklenecek belge yoksa **hiç bölüm üretilmez**: yalnızca kapaktan oluşan bir
    PDF göndermek "işte belgeleriniz" demek olurdu.
    """
    if not items:
        return []

    parts: list[list[_Rendered]] = []
    current: list[_Rendered] = []
    used = 0
    for item in items:
        if current and used + item.size > budget:
            parts.append(current)
            current, used = [], 0
        current.append(item)
        used += item.size
    parts.append(current)
    return parts


# --------------------------------------------------------------------------- #
# Paket
# --------------------------------------------------------------------------- #
async def build_package(
    session: AsyncSession,
    year: int,
    month: int,
    *,
    skip_duplicate_extras: bool = False,
) -> Package:
    """Bir ayın muhasebe paketini üretir (PDF bölümleri + Excel + manifest).

    Veritabanı okumaları burada, **çizim ve dosya üretimi ayrı bir thread'de**:
    yüz belgelik bir ay yüzlerce görüntü ölçekleme demek ve bu iş event loop'ta
    yapılırsa bot paket hazırlanırken hiçbir mesaja cevap vermez.
    """
    start, end, label = rpt.month_range(year, month)
    rows = await rpt.fetch_rows(session, start=start, end=end)

    # Mükerrer her durumda ölçülüyor. Fazlalıklar çıkarılmadıysa bile paketin
    # içinde durduğu **yazılmak** zorunda: aynı faturayı iki kez gören
    # muhasebeci onu iki kez işler ve kimse uyarmazsa bu sessizce olur.
    groups = await duplicate_extras(session, year, month)
    drop = sorted({rid for g in groups for rid in g.extra_ids})

    excluded: list[int] = []
    duplicate_note: str | None = None
    if drop and skip_duplicate_extras:
        excluded = drop
        rows = [r for r in rows if r.receipt_id not in set(drop)]
    elif drop:
        duplicate_note = (
            f"{len(drop)} fiş mükerrer şüphesi taşıyor ve pakete dahil edildi "
            f"(fiş {', '.join('#' + str(i) for i in drop)}) — aynı belge birden "
            "çok sayfada olabilir."
        )

    report = rpt.Report(
        period_key=f"{year}-{month:02d}", label=label, start=start, end=end, rows=rows
    )

    # ORM nesnesi thread'e taşınmaz (lazy yükleme başka bir loop'ta patlar);
    # gereken iki alan düz veri olarak çıkarılıyor.
    sources: dict[int, tuple[str | None, str | None]] = {}
    if rows:
        found = await session.execute(
            select(Receipt.id, Receipt.file_path, Receipt.mime_type).where(
                Receipt.id.in_([r.receipt_id for r in rows])
            )
        )
        sources = {rid: (path, mime) for rid, path, mime in found.all()}

    return await asyncio.to_thread(
        _assemble, report, sources, year, month, label, excluded, duplicate_note
    )


def _assemble(
    report: rpt.Report,
    sources: dict[int, tuple[str | None, str | None]],
    year: int,
    month: int,
    label: str,
    excluded: list[int],
    duplicate_note: str | None = None,
) -> Package:
    """Paketin dosyalarını üretir — senkron, veritabanına dokunmaz."""
    from pypdf import PdfWriter

    rows = report.rows
    prepared = [_prepare(row, sources.get(row.receipt_id, (None, None))) for row in rows]
    warnings: list[str] = [duplicate_note] if duplicate_note else []

    missing = [p.entry.receipt_id for p in prepared if p.entry.status == _MISSING]
    unreadable = [p.entry.receipt_id for p in prepared if p.entry.status == _UNREADABLE]
    if missing:
        warnings.append(
            f"{len(missing)} belgenin dosyası bulunamadı "
            f"(fiş {', '.join('#' + str(i) for i in missing)}) — Excel'de var, PDF'te yok."
        )
    if unreadable:
        warnings.append(
            f"{len(unreadable)} belge okunamadı "
            f"(fiş {', '.join('#' + str(i) for i in unreadable)})."
        )
    if excluded:
        warnings.append(
            f"{len(excluded)} mükerrer kopya pakete alınmadı "
            f"(fiş {', '.join('#' + str(i) for i in excluded)})."
        )

    attachable = [p for p in prepared if p.pages > 0]
    # Kapak kendi yerini de kaplıyor; bütçeden pay ayrılmazsa bölüm sınırı aşılır.
    cover_reserve = 400 * 1024
    budget = max(settings.telegram_max_upload_bytes - cover_reserve, 1)
    oversized = [p for p in attachable if p.size > budget]
    if oversized:
        warnings.append(
            f"{len(oversized)} belge tek başına yükleme sınırını aşıyor "
            f"(fiş {', '.join('#' + str(p.entry.receipt_id) for p in oversized)}) — "
            "bölünemedi, kendi bölümünde gönderiliyor."
        )

    groups = _partition(attachable, budget)
    total_parts = len(groups)
    title = f"{settings.business_name} · Muhasebe Paketi"

    parts: list[PackagePart] = []
    # Uyarılar kaç satıra sarıyor — kapak yerleşimi buna bağlı, ve sayfa
    # numaraları kapak sayfa sayısını bilmek zorunda.
    warn_font = _font(23)
    warn_lines = sum(
        len(_wrap("! " + note, warn_font, _page_size()[0] - 2 * MARGIN))
        for note in warnings
    )
    rows_per_page = _cover_rows_per_page(warn_lines)

    for index, group in enumerate(groups, start=1):
        entries = [p.entry for p in group]
        cover_pages = _cover_page_count(len(entries), rows_per_page)

        cursor = cover_pages + 1
        for item in group:
            item.entry.part = index
            item.entry.page = cursor
            item.entry.pages = item.pages
            cursor += item.pages

        summary = (
            f"{len(entries)} belge · {cursor - cover_pages - 1} sayfa · "
            f"toplam {rpt.money(sum((e.total for e in entries), rpt.ZERO))}"
        )
        cover = _render_cover(
            title=title,
            period=label,
            entries=entries,
            part_label=f"{index}/{total_parts}" if total_parts > 1 else None,
            summary=summary,
            warnings=warnings,
            page_count=cover_pages,
            rows_per_page=rows_per_page,
        )

        writer = PdfWriter()
        writer.append(BytesIO(cover))
        for item in group:
            writer.append(BytesIO(item.pdf))
            # Yer imi dijital kullanımda belgeye tek tıkla götürür; basılı
            # kopyada manifest aynı işi yapıyor.
            writer.add_outline_item(
                _bookmark_title(item.entry), (item.entry.page or 1) - 1
            )

        buf = BytesIO()
        writer.write(buf)
        parts.append(
            PackagePart(index=index, total=total_parts, pdf=buf.getvalue(), entries=entries)
        )

    manifest = [p.entry for p in prepared]
    excel = rpt.to_excel(report, extra_sheet=_manifest_sheet(manifest, warnings))

    return Package(
        year=year,
        month=month,
        label=label,
        report=report,
        parts=parts,
        excel=excel,
        manifest=manifest,
        warnings=warnings,
        excluded_receipt_ids=excluded,
    )


def _manifest_sheet(
    manifest: list[ManifestEntry], warnings: list[str]
) -> rpt.ExtraSheet:
    return rpt.ExtraSheet(
        title="Muhasebe Paketi",
        headers=[
            ("Fiş No", 8),
            ("Belge Tarihi", 14),
            ("Tedarikçi", 42),
            ("Belge No", 16),
            ("Tutar", 14),
            ("PDF Bölümü", 12),
            ("PDF Sayfası", 12),
        ],
        rows=[
            [
                e.receipt_id,
                e.doc_date.date() if e.doc_date else None,
                e.supplier,
                e.document_number,
                e.total,
                e.part if e.located else None,
                e.page_text(),
            ]
            for e in manifest
        ],
        money_columns=(5,),
        date_columns=(2,),
        notes=warnings,
    )


def summary_text(package: Package) -> str:
    """Telegram'a gidecek paket özeti."""
    lines = [
        f"📦 Muhasebe paketi — {package.label}",
        "",
        f"Belge: {package.document_count}"
        + (
            f" ({package.attached_count} tanesi PDF'te)"
            if package.attached_count != package.document_count
            else ""
        ),
        f"Toplam: {rpt.money(package.report.total)}",
        f"PDF: {len(package.parts)} dosya",
    ]
    if package.warnings:
        lines += ["", "Dikkat:"]
        lines += [f"• {w}" for w in package.warnings]
    return "\n".join(lines)
