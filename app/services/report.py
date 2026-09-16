"""Onaylanmış giderlerin dönemsel raporu + Excel export — PRD §21.

Tasarım notları:
- Rapor **yalnızca `approved`** fişleri sayar; taslak/bekleyen kayıt deftere girmez.
- Dönem sınırları yerel saatte (Europe/Istanbul) hesaplanır, sorguya **UTC**
  olarak bindlenir. SQLite tzinfo'yu saklamadığı için bind değerini UTC'ye
  çevirmek şart — yoksa +03:00 kaymasıyla ay başı/sonu kayıtları yanlış döneme
  düşer.
- Belge tarihi boşsa yükleme tarihi kullanılır (`coalesce`), böylece hiçbir
  onaylı kayıt rapor dışında kalmaz.
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from io import BytesIO
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.config import settings
from app.core.enums import DocumentType, PaymentMethod, ReceiptStatus
from app.db.models import Category, ExpenseRecord, Personnel, Receipt, Supplier
from app.services import normalize

TZ = ZoneInfo(settings.timezone)
ZERO = Decimal("0.00")

TR_MONTHS = [
    "", "Ocak", "Şubat", "Mart", "Nisan", "Mayıs", "Haziran",
    "Temmuz", "Ağustos", "Eylül", "Ekim", "Kasım", "Aralık",
]

PAYMENT_TR: dict[PaymentMethod, str] = {
    PaymentMethod.cash: "Nakit",
    PaymentMethod.business_card: "İşletme kartı",
    PaymentMethod.personal_card: "Kişisel kart",
    PaymentMethod.bank_transfer: "Havale/EFT",
    PaymentMethod.credit: "Veresiye",
    PaymentMethod.unpaid: "Ödenmedi",
    PaymentMethod.other: "Diğer",
}

DOCTYPE_TR: dict[DocumentType, str] = {
    DocumentType.receipt: "Fiş",
    DocumentType.invoice: "Fatura",
    DocumentType.undocumented: "Belgesiz",
    DocumentType.unsupported: "Desteklenmeyen",
}

# /rapor klavyesindeki sıra ile aynı
PERIOD_LABELS: OrderedDict[str, str] = OrderedDict(
    [
        ("today", "Bugün"),
        ("week", "Son 7 gün"),
        ("this_month", "Bu ay"),
        ("last_month", "Geçen ay"),
        ("all", "Tüm zamanlar"),
    ]
)


# --------------------------------------------------------------------------- #
# Zaman yardımcıları
# --------------------------------------------------------------------------- #
def _as_utc(dt: datetime | None) -> datetime | None:
    """DB'den gelen değeri UTC-aware yap (SQLite naive döndürür)."""
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _as_local(dt: datetime | None) -> datetime | None:
    utc = _as_utc(dt)
    return utc.astimezone(TZ) if utc else None


def as_local(dt: datetime | None) -> datetime | None:
    """`_as_local`in dışarıya açık hâli — gelir modülü de aynı çeviriyi kullanıyor.

    İki modülün saat dilimi çevirisi ayrışırsa aynı kayıt panelde bir tarihte,
    raporda başka tarihte görünür.
    """
    return _as_local(dt)


def _first_of_next_month(d: date) -> date:
    return date(d.year + 1, 1, 1) if d.month == 12 else date(d.year, d.month + 1, 1)


def _to_utc_bound(d: date) -> datetime:
    """Yerel gün başlangıcını sorguya uygun UTC damgasına çevir."""
    return datetime.combine(d, time.min, tzinfo=TZ).astimezone(timezone.utc)


def period_range(
    key: str, now: datetime | None = None
) -> tuple[datetime | None, datetime | None, str]:
    """Dönem anahtarından (başlangıç_utc, bitiş_utc, etiket) üretir.

    Bitiş sınırı dışlayıcıdır (yarı açık aralık: start <= x < end).
    """
    today = (now or datetime.now(timezone.utc)).astimezone(TZ).date()

    if key == "today":
        start_d, end_d = today, today + timedelta(days=1)
        label = f"Bugün ({today:%d.%m.%Y})"
    elif key == "week":
        start_d, end_d = today - timedelta(days=6), today + timedelta(days=1)
        label = f"Son 7 gün ({start_d:%d.%m.%Y} – {today:%d.%m.%Y})"
    elif key == "this_month":
        start_d = today.replace(day=1)
        end_d = _first_of_next_month(start_d)
        label = f"{TR_MONTHS[start_d.month]} {start_d.year}"
    elif key == "last_month":
        first_this = today.replace(day=1)
        start_d = (first_this - timedelta(days=1)).replace(day=1)
        end_d = first_this
        label = f"{TR_MONTHS[start_d.month]} {start_d.year}"
    elif key == "all":
        return None, None, "Tüm zamanlar"
    else:
        raise ValueError(f"Bilinmeyen dönem: {key}")

    return _to_utc_bound(start_d), _to_utc_bound(end_d), label


def month_range(year: int, month: int) -> tuple[datetime, datetime, str]:
    """Takvim ayının (başlangıç_utc, bitiş_utc, etiket) üçlüsü.

    `period_range` yalnızca göreli dönemleri (bu ay/geçen ay) biliyor; muhasebe
    paketi geçmiş bir ayı adıyla istiyor. Sınırlar aynı kuralla kurulur: yerel
    gün başlangıcı, UTC'ye çevrilmiş.
    """
    if not 1 <= month <= 12:
        raise ValueError(f"Geçersiz ay: {month}")
    start_d = date(year, month, 1)
    return (
        _to_utc_bound(start_d),
        _to_utc_bound(_first_of_next_month(start_d)),
        f"{TR_MONTHS[month]} {year}",
    )


@dataclass
class Comparison:
    """Kısmi ay hizalı dönem karşılaştırması.

    Ayın 12'sindeysek "bu ay 684.200 TL, geçen ay 1.120.000 TL" demek yanıltıcı:
    12 günü 31 güne kıyaslıyor ve her ay başı işletmeyi çöküyormuş gibi
    gösterir. Karşılaştırma bu yüzden **aynı gün aralığı** üzerinden yapılır:
    1–12 Ağustos ile 1–12 Temmuz.

    Üç aralık var, çünkü iki soru farklı:
    - `current_start..current_end`  -> "Bu ay ne harcadım" (ayın tamamı, bugüne
      kadar). KPI kartında bu görünür.
    - `current_start..compare_end`  -> yüzde değişimin **kendi** tarafı.
    - `previous_start..previous_end` -> karşılaştırılan taraf.

    İkisi ancak geçen ay daha kısa olduğunda ayrışır (31 Mart ↔ Şubat). O
    durumda `truncated` doğru olur ve arayüz hangi aralığın kıyaslandığını
    yazmak zorunda.
    """

    current_start: datetime
    current_end: datetime
    compare_end: datetime
    previous_start: datetime
    previous_end: datetime
    current_label: str
    previous_label: str
    days: int          # kıyaslanan gün sayısı (iki tarafta da aynı)
    month_days: int    # bu ayda bugüne kadar geçen gün sayısı
    truncated: bool


def month_to_date_comparison(now: datetime | None = None) -> Comparison:
    """Bu ayın bugüne kadarki kısmı ile geçen ayın aynı gün aralığı."""
    today = (now or datetime.now(timezone.utc)).astimezone(TZ).date()
    first = today.replace(day=1)
    month_days = today.day

    previous_last = first - timedelta(days=1)
    previous_first = previous_last.replace(day=1)
    # Geçen ay daha kısaysa (31 Mart ↔ 28 Şubat) kıyas penceresi kısa olanla
    # sınırlanır; uzun tarafı kırpmadan yüzde üretmek 3 günlük hayali bir
    # düşüş gösterirdi.
    days = min(month_days, previous_last.day)

    # Yıl ancak ayrıştığında yazılır (Ocak ↔ Aralık): her etikete yıl basmak
    # gürültü, hiç basmamak Ocak'ta hangi Aralık olduğunu belirsiz bırakır.
    show_year = previous_first.year != first.year

    def label(day_one: date, month: int, year: int) -> str:
        span = f"{day_one.day}" if days == 1 else f"1–{days}"
        return f"{span} {TR_MONTHS[month]}" + (f" {year}" if show_year else "")

    return Comparison(
        current_start=_to_utc_bound(first),
        current_end=_to_utc_bound(today + timedelta(days=1)),
        compare_end=_to_utc_bound(first + timedelta(days=days)),
        previous_start=_to_utc_bound(previous_first),
        previous_end=_to_utc_bound(previous_first + timedelta(days=days)),
        current_label=label(first, first.month, first.year),
        previous_label=label(previous_first, previous_first.month, previous_first.year),
        days=days,
        month_days=month_days,
        truncated=days != month_days,
    )


def trailing_months_range(
    months: int = 6, now: datetime | None = None
) -> tuple[datetime, datetime, str]:
    """Son N ayın tamamı (içinde bulunulan ay dahil) — eğilim şeridi için.

    Kısmi ay hizalaması burada **yok**: eğilim grafiğinde geçmiş ayların
    tamamını görmek doğru, kıyas penceresi yalnızca yüzde değişimin işi.
    İçinde bulunulan ay doğal olarak eksik ve grafikte son sütun olarak
    duruyor; arayüz onu "bu ay (devam ediyor)" diye söylemek zorunda.
    """
    today = (now or datetime.now(timezone.utc)).astimezone(TZ).date()
    first = today.replace(day=1)

    year, month = first.year, first.month - (months - 1)
    while month < 1:
        month += 12
        year -= 1
    start = date(year, month, 1)

    label = (
        f"{TR_MONTHS[start.month]} {start.year} – {TR_MONTHS[first.month]} {first.year}"
    )
    return _to_utc_bound(start), _to_utc_bound(_first_of_next_month(first)), label


def change_percent(current: Decimal, previous: Decimal) -> Decimal | None:
    """Yüzde değişim. Önceki dönem sıfırsa **None** döner.

    Sıfırdan artışın yüzdesi yok; "+%100" ya da "+∞" yazmak uydurma olur.
    Arayüz bu durumda "geçen ay kayıt yok" demek zorunda.
    """
    if previous is None or previous <= 0:
        return None
    return ((current - previous) / previous * Decimal("100")).quantize(Decimal("0.1"))


# --------------------------------------------------------------------------- #
# Veri modeli
# --------------------------------------------------------------------------- #
@dataclass
class ReportRow:
    receipt_id: int
    doc_date: datetime | None  # yerel saat
    supplier: str              # kanonik ad (tedarikçi kaydı varsa ondan)
    document_number: str | None
    document_type: str
    category: str
    subtotal: Decimal | None
    vat: Decimal | None
    total: Decimal
    payment: str
    uploader: str
    approver: str | None
    approved_at: datetime | None  # yerel saat
    note: str | None
    # Tedarikçi kimliği — kırılımı isim yerine kimlikten gruplamak için.
    # Sona ve varsayılanlı: eski çağrı yerlerini (ve Sheets testlerini) bozmasın.
    supplier_id: int | None = None
    # `payment` insan için TR etiket; filtreleme bunun üzerinden yapılmaz.
    # Yerelleştirilmiş metinle koşul yazmak, etiket değişince sessizce boş
    # sonuç döndürür (ör. veresiye kırılımı bir gün boşalır ve kimse anlamaz).
    payment_method: PaymentMethod | None = None
    category_id: int | None = None


@dataclass
class Report:
    period_key: str
    label: str
    start: datetime | None
    end: datetime | None
    rows: list[ReportRow] = field(default_factory=list)

    @property
    def count(self) -> int:
        return len(self.rows)

    @property
    def subtotal(self) -> Decimal:
        return sum((r.subtotal or ZERO for r in self.rows), ZERO)

    @property
    def vat(self) -> Decimal:
        return sum((r.vat or ZERO for r in self.rows), ZERO)

    @property
    def total(self) -> Decimal:
        return sum((r.total for r in self.rows), ZERO)

    def _grouped_keyed(self, keyfunc) -> list[tuple[str, str, int, Decimal]]:
        """(anahtar, etiket, adet, tutar) — tutara göre azalan.

        Anahtar dışarıya da veriliyor çünkü bazı kırılımlar **etikete göre
        değil anahtara göre** sıralanmak zorunda: ay kırılımında etiket
        "Ağustos 2026" ve alfabetik sıralamak Ağustos'u Temmuz'un önüne
        koyuyordu. Tek aylı veride görünmeyen, iki aylı veride grafiği ters
        çeviren bir hataydı.
        """
        acc: dict[str, list] = {}
        for r in self.rows:
            gkey, glabel = keyfunc(r)
            slot = acc.setdefault(gkey, [gkey, glabel, 0, ZERO])
            slot[2] += 1
            slot[3] += r.total
        out = [(key, lbl, cnt, amt) for key, lbl, cnt, amt in acc.values()]
        out.sort(key=lambda x: x[3], reverse=True)
        return out

    def _grouped(self, keyfunc) -> list[tuple[str, int, Decimal]]:
        """(etiket, adet, tutar) üçlüleri — tutara göre azalan."""
        return [(lbl, cnt, amt) for _, lbl, cnt, amt in self._grouped_keyed(keyfunc)]

    def by_payment(self) -> list[tuple[str, int, Decimal]]:
        return self._grouped(lambda r: (r.payment, r.payment))

    def by_supplier(self) -> list[tuple[str, int, Decimal]]:
        """Tedarikçi kırılımı — mümkünse **kimlik** üzerinden gruplar.

        `supplier_id` varsa yazım ne olursa olsun tek satır çıkar. Kimliğe
        bağlanmamış eski kayıtlar için isim tabanlı sadeleştirmeye düşülür.
        """

        def key(r: ReportRow) -> tuple[str, str]:
            if r.supplier_id is not None:
                return (f"id:{r.supplier_id}", r.supplier)
            return (" ".join(r.supplier.split()).upper(), r.supplier)

        return self._grouped(key)

    def by_category(self) -> list[tuple[str, int, Decimal]]:
        return self._grouped(lambda r: (r.category, r.category))

    def by_month(self) -> list[tuple[str, int, Decimal]]:
        def key(r: ReportRow) -> tuple[str, str]:
            if not r.doc_date:
                return ("0000-00", "Tarihsiz")
            return (
                f"{r.doc_date.year:04d}-{r.doc_date.month:02d}",
                f"{TR_MONTHS[r.doc_date.month]} {r.doc_date.year}",
            )

        # Kronolojik sıra anahtardan gelir ("2026-07" < "2026-08"); etiketle
        # sıralamak alfabetik olurdu. "Tarihsiz" anahtarı "0000-00" ile başa
        # düşer — bilinmeyen tarih, bilinen ayların önüne.
        rows = self._grouped_keyed(key)
        rows.sort(key=lambda x: x[0])
        return [(lbl, cnt, amt) for _, lbl, cnt, amt in rows]


# --------------------------------------------------------------------------- #
# Sorgu
# --------------------------------------------------------------------------- #
async def fetch_rows(
    session: AsyncSession,
    *,
    start: datetime | None = None,
    end: datetime | None = None,
    receipt_ids: list[int] | None = None,
) -> list[ReportRow]:
    """Onaylanmış gider satırlarını çeker — rapor ve Sheets senkronu ortak kullanır.

    `receipt_ids` verilirse yalnızca o fişler döner (tek kayıt senkronu için).
    Durum filtresi her zaman `approved`: onaylanmamış hiçbir kayıt dışarı çıkmaz.
    """
    rows: list[ReportRow] = []

    uploader = aliased(Personnel, name="uploader")
    approver = aliased(Personnel, name="approver")
    from app.services.effective_dates import expense_date_sql
    eff_date = expense_date_sql()

    stmt = (
        select(
            ExpenseRecord,
            Receipt.note,
            uploader.name,
            approver.name,
            Category.label_tr,
            eff_date.label("eff_date"),
            Supplier.name.label("canonical_supplier"),
        )
        .join(Receipt, ExpenseRecord.receipt_id == Receipt.id)
        .join(uploader, Receipt.uploader_id == uploader.id)
        .outerjoin(approver, ExpenseRecord.approved_by_id == approver.id)
        .outerjoin(Category, ExpenseRecord.category_id == Category.id)
        .outerjoin(Supplier, ExpenseRecord.supplier_id == Supplier.id)
        .where(Receipt.status == ReceiptStatus.approved)
        .order_by(eff_date, ExpenseRecord.receipt_id)
    )
    if start is not None:
        stmt = stmt.where(eff_date >= start, eff_date < end)
    if receipt_ids is not None:
        stmt = stmt.where(ExpenseRecord.receipt_id.in_(receipt_ids))

    for exp, note, up_name, ap_name, cat_label, eff, canonical in (
        await session.execute(stmt)
    ).all():
        # Eski kayıtlarda ara toplam boş olabilir; okuma anında da tamamla ki
        # rapordaki "ara toplam + KDV = genel toplam" dengesi tutsun.
        subtotal, vat, grand = normalize.reconcile_totals(
            exp.subtotal, exp.vat_total, exp.grand_total
        )
        rows.append(
            ReportRow(
                receipt_id=exp.receipt_id,
                doc_date=_as_local(eff if isinstance(eff, datetime) else None),
                # Kanonik ad varsa o kazanır: aynı firmanın farklı yazımları
                # raporda tek satırda ve tek adla görünsün.
                supplier=canonical or exp.supplier_name or "(bilinmiyor)",
                supplier_id=exp.supplier_id,
                document_number=exp.document_number,
                document_type=DOCTYPE_TR.get(exp.document_type, "—"),
                category=cat_label or "(atanmadı)",
                subtotal=subtotal,
                vat=vat,
                total=grand or ZERO,
                payment=PAYMENT_TR.get(exp.payment_method, "Belirsiz"),
                payment_method=exp.payment_method,
                category_id=exp.category_id,
                uploader=up_name,
                approver=ap_name,
                approved_at=_as_local(exp.approved_at),
                note=note,
            )
        )
    return rows


async def build_report(
    session: AsyncSession, period_key: str, now: datetime | None = None
) -> Report:
    start, end, label = period_range(period_key, now)
    rows = await fetch_rows(session, start=start, end=end)
    return Report(period_key=period_key, label=label, start=start, end=end, rows=rows)


async def build_range_report(
    session: AsyncSession,
    *,
    start: datetime | None,
    end: datetime | None,
    label: str,
    period_key: str = "custom",
) -> Report:
    """Serbest tarih aralığı için rapor — dönem anahtarı olmayan karşılaştırmalar.

    `build_report` ile aynı satır kümesinden geçer (`fetch_rows`); ikinci bir
    sorgu yolu açılmıyor ki iki yerden farklı toplam çıkmasın.
    """
    rows = await fetch_rows(session, start=start, end=end)
    return Report(period_key=period_key, label=label, start=start, end=end, rows=rows)


# --------------------------------------------------------------------------- #
# Telegram özeti
# --------------------------------------------------------------------------- #
def money(v: Decimal | None) -> str:
    """1234.5 -> '1.234,50 TL' (TR biçimi)."""
    if v is None:
        return "—"
    s = f"{v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"{s} TL"


def summary_text(report: Report, top_n: int = 5) -> str:
    if not report.rows:
        return (
            f"📊 {report.label}\n\n"
            "Bu dönemde onaylanmış gider kaydı yok."
        )

    lines = [
        f"📊 {report.label}",
        "",
        f"Kayıt: {report.count}",
        f"Ara toplam: {money(report.subtotal)}",
        f"KDV: {money(report.vat)}",
        f"Genel toplam: {money(report.total)}",
        "",
        "Ödeme şekli:",
    ]
    for label, cnt, amt in report.by_payment():
        lines.append(f"• {label} ({cnt}) — {money(amt)}")

    suppliers = report.by_supplier()
    lines += ["", f"En çok harcanan tedarikçi ({min(top_n, len(suppliers))}):"]
    for label, cnt, amt in suppliers[:top_n]:
        lines.append(f"• {label} ({cnt}) — {money(amt)}")
    if len(suppliers) > top_n:
        lines.append(f"… ve {len(suppliers) - top_n} tedarikçi daha")

    return "\n".join(lines)


def business_slug() -> str:
    """İşletme adının dosya adına uygun hâli — ASCII, boşluksuz.

    Tek tanım: muhasebe paketi de bunu kullanıyor. İki işletme ayrı kurulum
    olarak çalıştığı için indirilen dosyanın hangi işletmeye ait olduğunu
    söyleyen tek şey adı; "HAZ_giderler.xlsx" adıyla inen bir Pietra raporu
    iki dosya birbirine karıştığında sessizce yanlış işletmeye mal edilir.
    """
    table = str.maketrans("çğıöşüÇĞİÖŞÜ", "cgiosuCGIOSU")
    ascii_name = settings.business_name.translate(table)
    cleaned = "".join(ch if ch.isalnum() else "_" for ch in ascii_name).strip("_")
    return cleaned or "isletme"


def filename(report: Report) -> str:
    """Telegram'a gidecek dosya adı — ASCII, tarih damgalı."""
    slug = {
        "today": "gunluk",
        "week": "son7gun",
        "this_month": "bu-ay",
        "last_month": "gecen-ay",
        "all": "tum-zamanlar",
    }.get(report.period_key, report.period_key)
    stamp = (report.start or datetime.now(timezone.utc)).astimezone(TZ).strftime("%Y%m%d")
    return f"{business_slug()}_giderler_{slug}_{stamp}.xlsx"


# --------------------------------------------------------------------------- #
# Excel
# --------------------------------------------------------------------------- #
_MONEY_FMT = "#,##0.00"
_DATE_FMT = "DD.MM.YYYY"
_DATETIME_FMT = "DD.MM.YYYY HH:MM"

_HEADERS: list[tuple[str, int]] = [
    ("Fiş No", 8),
    ("Belge Tarihi", 14),
    ("Tedarikçi", 42),
    ("Belge No", 16),
    ("Belge Tipi", 12),
    ("Kategori", 18),
    ("Ara Toplam", 13),
    ("KDV", 12),
    ("Toplam", 13),
    ("Ödeme Şekli", 15),
    ("Personel", 16),
    ("Onaylayan", 16),
    ("Onay Tarihi", 18),
    ("Açıklama", 30),
]


@dataclass
class ExtraSheet:
    """Çalışma kitabına eklenecek ek sayfa.

    Muhasebe paketi manifestosu bu yolla giriyor: "hangi belge PDF'in kaçıncı
    sayfasında" bilgisi Excel'le aynı dosyada olmalı, yoksa muhasebeci iki ayrı
    dosyayı elle eşleştirir. Rapor modülü manifestonun **içeriğini** bilmiyor,
    yalnızca nasıl yazılacağını — muhasebe mantığı buraya sızmasın.
    """

    title: str
    headers: list[tuple[str, int]]  # (başlık, kolon genişliği)
    rows: list[list]
    # 1 tabanlı kolon numaraları — para ve tarih biçimi uygulanacak hücreler
    money_columns: tuple[int, ...] = ()
    date_columns: tuple[int, ...] = ()
    notes: list[str] = field(default_factory=list)


def to_excel(report: Report, *, extra_sheet: ExtraSheet | None = None) -> bytes:
    """Raporu iki sayfalı (.xlsx) çalışma kitabına dönüştürür.

    `extra_sheet` verilirse üçüncü bir sayfa eklenir (bkz. `ExtraSheet`).
    """
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill("solid", fgColor="1F4E5F")
    bold = Font(bold=True)

    wb = Workbook()

    # --- Sayfa 1: Giderler ------------------------------------------------- #
    ws = wb.active
    ws.title = "Giderler"

    for col, (title, width) in enumerate(_HEADERS, start=1):
        cell = ws.cell(row=1, column=col, value=title)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")
        ws.column_dimensions[get_column_letter(col)].width = width
    ws.freeze_panes = "A2"

    for i, r in enumerate(report.rows, start=2):
        # openpyxl tz-aware datetime kabul etmez; yerel saate çevirip tzinfo'yu at.
        # Belge tarihi semantik olarak gün — saat kısmı (UTC gece yarısı → 03:00)
        # hücrede taşınmasın diye date olarak yazılır.
        doc_d = r.doc_date.date() if r.doc_date else None
        app_d = r.approved_at.replace(tzinfo=None) if r.approved_at else None
        values = [
            r.receipt_id, doc_d, r.supplier, r.document_number, r.document_type,
            r.category, r.subtotal, r.vat, r.total, r.payment, r.uploader,
            r.approver, app_d, r.note,
        ]
        for col, val in enumerate(values, start=1):
            ws.cell(row=i, column=col, value=val)
        ws.cell(row=i, column=2).number_format = _DATE_FMT
        for col in (7, 8, 9):
            ws.cell(row=i, column=col).number_format = _MONEY_FMT
        ws.cell(row=i, column=13).number_format = _DATETIME_FMT

    last = len(report.rows) + 1
    if report.rows:
        ws.auto_filter.ref = f"A1:{get_column_letter(len(_HEADERS))}{last}"
        total_row = last + 1
        ws.cell(row=total_row, column=6, value="TOPLAM").font = bold
        for col, val in ((7, report.subtotal), (8, report.vat), (9, report.total)):
            cell = ws.cell(row=total_row, column=col, value=val)
            cell.font = bold
            cell.number_format = _MONEY_FMT

    # --- Sayfa 2: Özet ----------------------------------------------------- #
    ws2 = wb.create_sheet("Özet")
    ws2.column_dimensions["A"].width = 44
    ws2.column_dimensions["B"].width = 10
    ws2.column_dimensions["C"].width = 16

    row = 1

    def write_header(title: str) -> None:
        nonlocal row
        for col, text in enumerate((title, "Adet", "Tutar"), start=1):
            cell = ws2.cell(row=row, column=col, value=text)
            cell.font = header_font
            cell.fill = header_fill
        row += 1

    def write_group(rows: list[tuple[str, int, Decimal]]) -> None:
        nonlocal row
        for label, cnt, amt in rows:
            ws2.cell(row=row, column=1, value=label)
            ws2.cell(row=row, column=2, value=cnt)
            cell = ws2.cell(row=row, column=3, value=amt)
            cell.number_format = _MONEY_FMT
            row += 1
        row += 1  # bölümler arası boşluk

    ws2.cell(
        row=row, column=1, value=f"{settings.business_name} · Gider Raporu"
    ).font = Font(bold=True, size=14)
    row += 1
    for label, value in (
        ("Dönem", report.label),
        ("Kayıt sayısı", report.count),
        ("Ara toplam", report.subtotal),
        ("KDV", report.vat),
        ("Genel toplam", report.total),
    ):
        ws2.cell(row=row, column=1, value=label).font = bold
        cell = ws2.cell(row=row, column=3, value=value)
        if isinstance(value, Decimal):
            cell.number_format = _MONEY_FMT
        row += 1
    row += 1

    for title, data in (
        ("Ödeme Şekline Göre", report.by_payment()),
        ("Tedarikçiye Göre", report.by_supplier()),
        ("Kategoriye Göre", report.by_category()),
        ("Aya Göre", report.by_month()),
    ):
        write_header(title)
        write_group(data)

    # --- Sayfa 3 (opsiyonel): manifest ------------------------------------- #
    if extra_sheet is not None:
        ws3 = wb.create_sheet(extra_sheet.title)
        r = 1
        for note in extra_sheet.notes:
            ws3.cell(row=r, column=1, value=note).font = bold
            r += 1
        if extra_sheet.notes:
            r += 1

        for col, (title, width) in enumerate(extra_sheet.headers, start=1):
            cell = ws3.cell(row=r, column=col, value=title)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = Alignment(horizontal="center", vertical="center")
            ws3.column_dimensions[get_column_letter(col)].width = width
        ws3.freeze_panes = ws3.cell(row=r + 1, column=1).coordinate
        r += 1

        for values in extra_sheet.rows:
            for col, val in enumerate(values, start=1):
                cell = ws3.cell(row=r, column=col, value=val)
                if col in extra_sheet.money_columns:
                    cell.number_format = _MONEY_FMT
                elif col in extra_sheet.date_columns:
                    cell.number_format = _DATE_FMT
            r += 1

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()
