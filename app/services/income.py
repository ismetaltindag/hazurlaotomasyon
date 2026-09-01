"""Gün sonu (Z) raporundan gelir kaydı — giderin aynası.

Belge akışı aynı: yükleme → kalite → mükerrer → Claude okuma (+ Opus fallback)
→ yönetici onayı → denetim kaydı. Ayrılan tek şey hangi şemayla okunduğu ve
onaylandığında hangi tabloya yazıldığı.

Tasarımın kuralları:

- **Tip tahmin edilmiyor.** Gelir yolu yalnızca `/gunsonu` ile açılıyor. Bir Z
  raporunu fiş sanmak günün cirosunu gider yazmak, tersi de bir fişi ciro
  saymak demek; ikisi de sessiz ve pahalı.
- **Sessiz düzeltme yok.** Ödeme kırılımının toplamı ciroya eşit değilse ya da
  KDV matematiği tutmuyorsa uyarı verilir, sayı **değiştirilmez**. Panel
  düzeltmesindeki ve maliyet motorundaki aynı kural.
- **Aynı güne ikinci kayıt engellenmiyor**, şüphe olarak bildiriliyor: iki
  yazarkasası olan işletme aynı gün iki Z raporu basar.
- **Ciro üzerinden hesap yalnızca onaylı kayıtlardan.** Gider tarafındaki
  `approved` kuralının aynısı; onaylanmamış bir Z raporu "o gün bu kadar sattım"
  ın kanıtı değil.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.enums import ReceiptKind, ReceiptStatus
from app.db.models import DailyIncome, Personnel, Receipt
from app.services import expense as expense_svc
from app.services import normalize
from app.services import report as rpt
from app.vision.base import ExtractionResult

logger = logging.getLogger(__name__)

TZ = rpt.TZ
ZERO = rpt.ZERO

PAYMENT_FIELDS: tuple[tuple[str, str, str], ...] = (
    ("cash_total", "cash_raw", "Nakit"),
    ("card_total", "card_raw", "Kredi/banka kartı"),
    ("meal_card_total", "meal_card_raw", "Yemek kartı"),
    ("other_total", "other_raw", "Diğer"),
)

# Ödeme kırılımı toplamı ile ciro arasındaki kabul edilebilir sapma. Yazarkasa
# kuruş yuvarlaması yapabiliyor; bunun ötesi okuma hatası ya da eksik satır.
BREAKDOWN_TOLERANCE = Decimal("1.00")


# --------------------------------------------------------------------------- #
# Belge oluşturma
# --------------------------------------------------------------------------- #
async def create_receipt(
    session: AsyncSession, uploader: Personnel, content: bytes, mime_type: str
) -> Receipt:
    """Gün sonu belgesi kaydı — gider yoluyla aynı, yalnızca `kind` farklı."""
    receipt = await expense_svc.create_receipt(session, uploader, content, mime_type)
    receipt.kind = ReceiptKind.income
    await session.commit()
    return receipt


@dataclass
class IncomeDraft:
    """Okunan Z raporundan çıkan taslak + tutmayan hesapların listesi."""

    income: DailyIncome
    warnings: list[str] = field(default_factory=list)
    is_z_report: bool = True


def _breakdown_total(income: DailyIncome) -> Decimal | None:
    """Ödeme kırılımının toplamı; hiçbiri okunmadıysa None."""
    values = [getattr(income, attr) for attr, _, _ in PAYMENT_FIELDS]
    present = [Decimal(str(v)) for v in values if v is not None]
    return sum(present, ZERO) if present else None


def check_consistency(income: DailyIncome) -> list[str]:
    """Tutmayan hesapları **listeler** — hiçbirini düzeltmez.

    İki kontrol var ve ikisi de farklı şeyi yakalıyor: KDV matematiği okuma
    hatasını, ödeme kırılımı ise eksik/fazla okunan ödeme satırını.
    """
    warnings: list[str] = []

    vat_ok = normalize.vat_math_ok(income.subtotal, income.vat_total, income.gross_total)
    if vat_ok is False:
        warnings.append(
            f"KDV hesabı tutmuyor: {rpt.money(income.subtotal)} + "
            f"{rpt.money(income.vat_total)} ≠ {rpt.money(income.gross_total)}."
        )

    breakdown = _breakdown_total(income)
    if breakdown is not None and income.gross_total is not None:
        gross = Decimal(str(income.gross_total))
        if abs(breakdown - gross) > BREAKDOWN_TOLERANCE:
            warnings.append(
                f"Ödeme kırılımı toplamı ({rpt.money(breakdown)}) ciroyla "
                f"({rpt.money(gross)}) uyuşmuyor."
            )
    elif breakdown is None:
        warnings.append("Ödeme türü kırılımı okunamadı (nakit/kart dağılımı yok).")

    return warnings


async def apply_extraction(
    session: AsyncSession, receipt: Receipt, result: ExtractionResult
) -> IncomeDraft:
    """Z raporu çıktısını + deterministik normalizasyonu gelir taslağına yazar."""
    d = result.data
    receipt.raw_extraction = d
    receipt.field_confidence = result.confidence
    receipt.model_used = result.model_used

    report_date = normalize.parse_date(d.get("report_date"))
    subtotal = normalize.parse_money(d.get("subtotal_raw"))
    vat = normalize.parse_money(d.get("vat_total_raw"))
    gross = normalize.parse_money(d.get("gross_total_raw"))
    subtotal, vat, gross = normalize.reconcile_totals(subtotal, vat, gross)

    breakdown = d.get("payment_breakdown") or {}
    amounts = {
        attr: normalize.parse_money(breakdown.get(key))
        for attr, key, _ in PAYMENT_FIELDS
    }

    income = DailyIncome(
        receipt_id=receipt.id,
        report_date=(
            datetime.combine(report_date, time.min, tzinfo=timezone.utc)
            if report_date
            else None
        ),
        z_number=d.get("z_number"),
        subtotal=subtotal,
        vat_total=vat,
        gross_total=gross,
        ticket_count=d.get("ticket_count"),
        **amounts,
    )
    session.add(income)

    warnings = [str(w) for w in (d.get("warnings") or [])]
    is_z = bool(d.get("is_z_report", True))
    if not is_z:
        warnings.insert(0, "Bu belge gün sonu raporuna benzemiyor.")
    warnings += check_consistency(income)

    if report_date is not None:
        same_day = await incomes_on(session, report_date)
        others = [i for i in same_day if i.receipt_id != receipt.id]
        if others:
            warnings.append(
                f"{report_date:%d.%m.%Y} için zaten {len(others)} gelir kaydı var "
                f"(fiş {', '.join('#' + str(i.receipt_id) for i in others)}). "
                "İki yazarkasa varsa normal; yoksa mükerrer."
            )

    # Okunamayan ciro ya da tarih onaya gitmemeli: yönetici neyi onayladığını
    # bilemez. Gider tarafındaki `needs_information` durumunun karşılığı.
    receipt.status = (
        ReceiptStatus.pending_approval
        if (gross is not None and report_date is not None and is_z)
        else ReceiptStatus.needs_information
    )

    await expense_svc.audit(
        session,
        actor_id=receipt.uploader_id,
        action="extract_income",
        receipt_id=receipt.id,
        new={
            "model": result.model_used,
            "confidence": result.confidence,
            "report_date": report_date.isoformat() if report_date else None,
            "gross_total": str(gross) if gross is not None else None,
            "warnings": warnings,
        },
    )
    await session.commit()
    return IncomeDraft(income=income, warnings=warnings, is_z_report=is_z)


async def approve(
    session: AsyncSession, receipt: Receipt, manager: Personnel
) -> DailyIncome | None:
    income = await session.scalar(
        select(DailyIncome).where(DailyIncome.receipt_id == receipt.id)
    )
    if income:
        income.approved_by_id = manager.id
        income.approved_at = datetime.now(timezone.utc)
    receipt.status = ReceiptStatus.approved
    await expense_svc.audit(
        session, actor_id=manager.id, action="approve_income", receipt_id=receipt.id
    )
    await session.commit()
    return income


# --------------------------------------------------------------------------- #
# Sorgular
# --------------------------------------------------------------------------- #
def _bounds(day) -> tuple[datetime, datetime]:
    """Yerel günün UTC sınırları — rapordaki aynı kural."""
    start = datetime.combine(day, time.min, tzinfo=TZ).astimezone(timezone.utc)
    return start, start + timedelta(days=1)


async def incomes_on(session: AsyncSession, day) -> list[DailyIncome]:
    """O güne yazılmış gelir kayıtları (onaylı ve bekleyen).

    Mükerrer şüphesini bildirmek için bekleyenler de gerekiyor: aynı gün iki
    kez fotoğraf atıldıysa ikinci onaydan önce söylenmeli.
    """
    start, end = _bounds(day)
    rows = await session.scalars(
        select(DailyIncome)
        .join(Receipt, Receipt.id == DailyIncome.receipt_id)
        .where(
            DailyIncome.report_date >= start,
            DailyIncome.report_date < end,
            Receipt.status.notin_(
                [ReceiptStatus.rejected, ReceiptStatus.cancelled]
            ),
        )
    )
    return list(rows)


@dataclass
class IncomeRow:
    """Rapor satırı — panel ve özet aynı yerden beslensin."""

    receipt_id: int
    report_date: datetime | None  # yerel saat
    z_number: str | None
    subtotal: Decimal | None
    vat: Decimal | None
    gross: Decimal
    cash: Decimal | None
    card: Decimal | None
    meal_card: Decimal | None
    other: Decimal | None
    ticket_count: int | None
    approver: str | None


async def fetch_rows(
    session: AsyncSession,
    *,
    start: datetime | None = None,
    end: datetime | None = None,
) -> list[IncomeRow]:
    """Onaylanmış gelir satırları — gider tarafındaki `fetch_rows`'un aynısı."""
    approver = aliased(Personnel, name="income_approver")
    stmt = (
        select(DailyIncome, approver.name)
        .join(Receipt, Receipt.id == DailyIncome.receipt_id)
        .outerjoin(approver, DailyIncome.approved_by_id == approver.id)
        .where(Receipt.status == ReceiptStatus.approved)
        .order_by(DailyIncome.report_date, DailyIncome.receipt_id)
    )
    if start is not None:
        stmt = stmt.where(DailyIncome.report_date >= start, DailyIncome.report_date < end)

    def _dec(value) -> Decimal | None:
        return Decimal(str(value)) if value is not None else None

    rows: list[IncomeRow] = []
    for income, approver_name in (await session.execute(stmt)).all():
        rows.append(
            IncomeRow(
                receipt_id=income.receipt_id,
                report_date=rpt.as_local(income.report_date),
                z_number=income.z_number,
                subtotal=_dec(income.subtotal),
                vat=_dec(income.vat_total),
                gross=_dec(income.gross_total) or ZERO,
                cash=_dec(income.cash_total),
                card=_dec(income.card_total),
                meal_card=_dec(income.meal_card_total),
                other=_dec(income.other_total),
                ticket_count=income.ticket_count,
                approver=approver_name,
            )
        )
    return rows


# --------------------------------------------------------------------------- #
# Özet ve kârlılık
# --------------------------------------------------------------------------- #
@dataclass
class IncomeSummary:
    rows: list[IncomeRow] = field(default_factory=list)

    @property
    def count(self) -> int:
        return len(self.rows)

    @property
    def gross(self) -> Decimal:
        return sum((r.gross for r in self.rows), ZERO)

    @property
    def vat(self) -> Decimal:
        return sum((r.vat or ZERO for r in self.rows), ZERO)

    @property
    def net(self) -> Decimal:
        """KDV hariç ciro — gider maliyetiyle aynı tabanda karşılaştırmak için."""
        return sum((r.subtotal or ZERO for r in self.rows), ZERO)

    @property
    def tickets(self) -> int | None:
        """Toplam fiş sayısı; hiçbir satırda okunmadıysa None.

        Sıfır dönmek "hiç müşteri gelmedi" demek olurdu — okunamamış bir alanla
        aynı şey değil.
        """
        counted = [r.ticket_count for r in self.rows if r.ticket_count is not None]
        return sum(counted) if counted else None

    @property
    def average_ticket(self) -> Decimal | None:
        tickets = self.tickets
        if not tickets:
            return None
        return (self.gross / Decimal(tickets)).quantize(Decimal("0.01"))

    def by_payment(self) -> list[tuple[str, Decimal]]:
        """Ödeme türü kırılımı — yalnızca okunmuş olanlar, tutara göre azalan."""
        out: list[tuple[str, Decimal]] = []
        for attr, _, label in PAYMENT_FIELDS:
            field_name = {
                "cash_total": "cash",
                "card_total": "card",
                "meal_card_total": "meal_card",
                "other_total": "other",
            }[attr]
            values = [getattr(r, field_name) for r in self.rows]
            present = [v for v in values if v is not None]
            if present:
                out.append((label, sum(present, ZERO)))
        out.sort(key=lambda x: x[1], reverse=True)
        return out

    def days(self) -> list[tuple[str, Decimal]]:
        """Gün gün ciro — kronolojik."""
        acc: dict[str, Decimal] = {}
        for row in self.rows:
            key = row.report_date.date().isoformat() if row.report_date else "—"
            acc[key] = acc.get(key, ZERO) + row.gross
        return sorted(acc.items())


async def build_summary(
    session: AsyncSession, *, start: datetime | None = None, end: datetime | None = None
) -> IncomeSummary:
    return IncomeSummary(rows=await fetch_rows(session, start=start, end=end))


@dataclass
class Profitability:
    """Ciro ile giderin aynı dönemdeki karşılaştırması.

    Tabanlar bilerek ayrı taşınıyor. Ciro KDV **dahil** (müşterinin ödediği),
    gider kaydı da KDV dahil genel toplam; ikisini bölmek tutarlı. Ama KDV
    hariç taban da veriliyor çünkü food cost hesabı orada yapılıyor ve iki
    tabanı karıştırmak yüzdeyi satış KDV'si kadar yanıltır — reçete
    modülündeki aynı tuzak.
    """

    income_gross: Decimal
    income_net: Decimal
    expense_gross: Decimal
    income_days: int

    @property
    def gross_profit(self) -> Decimal:
        return self.income_gross - self.expense_gross

    @property
    def expense_ratio(self) -> Decimal | None:
        """Gider / ciro yüzdesi. Ciro yoksa **None**.

        Sıfır ciroya bölmek yerine "veri yok" demek zorundayız; gideri olup
        cirosu girilmemiş bir dönemde %∞ göstermek bilgi değil gürültü.
        """
        if self.income_gross <= 0:
            return None
        return (self.expense_gross / self.income_gross * Decimal("100")).quantize(
            Decimal("0.1")
        )

    @property
    def has_income(self) -> bool:
        return self.income_days > 0


async def profitability(
    session: AsyncSession, *, start: datetime | None, end: datetime | None
) -> Profitability:
    """Dönemin ciro/gider karşılaştırması — iki tarafı da tek kaynaktan alır."""
    summary = await build_summary(session, start=start, end=end)
    expense_rows = await rpt.fetch_rows(session, start=start, end=end)
    return Profitability(
        income_gross=summary.gross,
        income_net=summary.net,
        expense_gross=sum((r.total for r in expense_rows), ZERO),
        income_days=len(summary.days()),
    )


async def first_report_date(session: AsyncSession):
    """En eski onaylı gelir kaydının yerel tarihi; hiç yoksa None."""
    earliest = await session.scalar(
        select(func.min(DailyIncome.report_date))
        .join(Receipt, Receipt.id == DailyIncome.receipt_id)
        .where(Receipt.status == ReceiptStatus.approved)
    )
    local = rpt.as_local(earliest)
    return local.date() if local else None


async def missing_days(
    session: AsyncSession, *, start: datetime, end: datetime, today=None
) -> list[str]:
    """Aralıkta gelir kaydı olmayan günler (ISO tarih, kronolojik).

    İki şey bilerek sayılmıyor:

    - **Bugün.** Gün kapanmadığı için Z raporu da basılmamıştır; onu eksik
      göstermek her gün yanlış bir uyarı üretirdi.
    - **İlk gelir kaydından önceki günler.** Sistem gelir toplamaya bir tarihte
      başladı; öncesine "girilmemiş" demek, o gün hiç satış yapılmadığı değil
      *verinin olmadığı* anlamına gelir. "Son 6 ay" grafiğinde boş ayı sıfırla
      doldurmama kuralının aynısı. Hiç gelir kaydı yoksa liste **boş** döner:
      özelliği yeni kullanmaya başlayan birine "30 gün eksik" yazmak,
      kullanılmamış bir modülü hata gibi göstermek olurdu.
    """
    first_record = await first_report_date(session)
    if first_record is None:
        return []

    rows = await fetch_rows(session, start=start, end=end)
    have = {r.report_date.date() for r in rows if r.report_date}

    first = max(start.astimezone(TZ).date(), first_record)
    last = (end.astimezone(TZ) - timedelta(seconds=1)).date()
    cutoff = today or datetime.now(timezone.utc).astimezone(TZ).date()

    out: list[str] = []
    day = first
    while day <= last:
        if day < cutoff and day not in have:
            out.append(day.isoformat())
        day += timedelta(days=1)
    return out


def summary_text(summary: IncomeSummary, label: str) -> str:
    """Telegram özeti."""
    if not summary.rows:
        return f"💰 {label}\n\nBu dönemde onaylanmış gelir kaydı yok."

    lines = [
        f"💰 {label}",
        "",
        f"Gün: {len(summary.days())}",
        f"Ciro (KDV dahil): {rpt.money(summary.gross)}",
        f"KDV: {rpt.money(summary.vat)}",
    ]
    if summary.average_ticket is not None:
        lines.append(
            f"Fiş: {summary.tickets} · ortalama {rpt.money(summary.average_ticket)}"
        )

    breakdown = summary.by_payment()
    if breakdown:
        lines += ["", "Ödeme türü:"]
        lines += [f"• {label_} — {rpt.money(amount)}" for label_, amount in breakdown]
    return "\n".join(lines)


def draft_text(draft: IncomeDraft) -> str:
    """Onaya giden gün sonu taslağının özeti."""
    income = draft.income
    date_text = (
        rpt.as_local(income.report_date).strftime("%d.%m.%Y")
        if income.report_date
        else "okunamadı"
    )
    lines = [
        "🧾 Gün sonu raporu",
        "",
        f"Tarih: {date_text}",
        f"Z no: {income.z_number or '—'}",
        f"Ciro (KDV dahil): {rpt.money(income.gross_total)}",
        f"KDV: {rpt.money(income.vat_total)}",
    ]
    if income.ticket_count:
        lines.append(f"Fiş sayısı: {income.ticket_count}")

    breakdown = [
        (label, getattr(income, attr))
        for attr, _, label in PAYMENT_FIELDS
        if getattr(income, attr) is not None
    ]
    if breakdown:
        lines.append("")
        lines += [f"• {label} — {rpt.money(value)}" for label, value in breakdown]

    if draft.warnings:
        lines += ["", "⚠️ Dikkat:"]
        lines += [f"• {w}" for w in draft.warnings]
    return "\n".join(lines)
