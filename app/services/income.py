"""Gün sonu (Z) raporundan gelir kaydı — giderin aynası.

Belge akışı aynı: yükleme → kalite → mükerrer → Claude okuma (+ Opus fallback)
→ yönetici onayı → denetim kaydı. Ayrılan tek şey hangi şemayla okunduğu ve
onaylandığında hangi tabloya yazıldığı.

Tasarımın kuralları:

- **Tip tahmin edilmiyor.** Gelir yolu /gunsonu veya açık dönüştürme kararıyla açılıyor. Bir Z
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

import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import aliased

from app.core.enums import MergeStatus, ReceiptKind, ReceiptStatus, Role
from app.db.models import (
    DailyIncome,
    ExpenseRecord,
    LineItem,
    Personnel,
    Receipt,
    SupplierMergeSuggestion,
)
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


def cached_z_result(receipt: Receipt) -> ExtractionResult | None:
    """Adapt a sufficiently rich expense extraction into income extraction data."""
    raw = receipt.raw_extraction or {}
    z = raw.get("z_report_data")
    if raw.get("document_type") != "z_report" or not isinstance(z, dict):
        return None
    if not z.get("report_date") or not z.get("gross_total_raw"):
        return None
    data = dict(z)
    data.update({"is_z_report": True, "readability": raw.get("readability", "good"),
                 "warnings": list(raw.get("warnings") or [])})
    return ExtractionResult(data=data, model_used="cached", confidence=receipt.field_confidence or {})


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
    # Belgenin üzerinde okunan başlık ("YÖNETİCİ FİŞİ", "Z RAPORU", "X RAPORU"…).
    # Taslakta gösteriliyor: aynı akış birden çok başlığı kabul ettiği için
    # yöneticinin neyi onayladığını görmesi gerekiyor.
    document_label: str | None = None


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


LOW_CONFIDENCE = 0.70
REQUIRED_INPUT_ORDER = ("report_date", "register_id", "z_number", "gross_total")


def _low_confidence(receipt: Receipt, key: str) -> bool:
    """Alan için güven skoru geldiyse eşiğin altını kullanıcıya sor."""
    confidence = receipt.field_confidence or {}
    score = confidence.get(key)
    if score is None:
        return False
    try:
        return float(score) < LOW_CONFIDENCE
    except (TypeError, ValueError):
        return True


def missing_required_fields(receipt: Receipt, income: DailyIncome) -> list[str]:
    """Z raporunda kullanıcıdan tamamlanması gereken kritik alanlar.

    Yükleme tarihi ASLA report_date yerine kullanılmaz. Eksik/şüpheli tarih
    bilinmiyor olarak kalır ve kullanıcıdan istenir.
    """
    fields: list[str] = []
    if income.report_date is None or _low_confidence(receipt, "report_date"):
        fields.append("report_date")
    if not income.register_id:
        fields.append("register_id")
    if not income.z_number or _low_confidence(receipt, "z_number"):
        fields.append("z_number")
    if income.gross_total is None or _low_confidence(receipt, "gross_total"):
        fields.append("gross_total")
    return fields


def is_daily_report(data: dict) -> bool:
    """Require explicit recognition; an X interim report is not a closed day."""
    label = str(data.get("document_label") or "").upper()
    return data.get("is_z_report") is True and re.search(r"\bX\s*RAPOR", label) is None


async def apply_extraction(
    session: AsyncSession, receipt: Receipt, result: ExtractionResult, *, commit: bool = True
) -> IncomeDraft:
    """Z raporu çıktısını + deterministik normalizasyonu gelir taslağına yazar."""
    receipt = await session.scalar(select(Receipt).where(Receipt.id == receipt.id)
        .with_for_update().execution_options(populate_existing=True))
    if receipt is None or receipt.status in {ReceiptStatus.cancelled, ReceiptStatus.rejected}:
        raise ReclassifyError("İptal edilmiş veya reddedilmiş rapor yeniden işlenemez.")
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
        z_number=identity_text(d.get("z_number"), 32),
        register_id=identity_text(d.get("register_id"), 64),
        subtotal=subtotal,
        vat_total=vat,
        gross_total=gross,
        ticket_count=d.get("ticket_count"),
        **amounts,
    )
    session.add(income)

    warnings = [str(w) for w in (d.get("warnings") or [])]
    is_z = is_daily_report(d)
    if not is_z:
        warnings.insert(0, "Bu belge gün sonu raporuna benzemiyor.")
    warnings += check_consistency(income)
    if not income.register_id or not income.z_number:
        warnings.append("Kasa kimliği ve Z numarası eksik; onaydan önce tamamlayın.")

    if report_date is not None:
        same_day = await incomes_on(session, report_date)
        others = [i for i in same_day if i.receipt_id != receipt.id]
        if others:
            warnings.append(
                f"{report_date:%d.%m.%Y} için zaten {len(others)} gelir kaydı var "
                f"(fiş {', '.join('#' + str(i.receipt_id) for i in others)}). "
                "İki yazarkasa varsa normal; yoksa mükerrer."
            )

    # Eksik veya düşük güvenli kritik alanlar onaya gitmez. Kullanıcının
    # Telegram'da tamamlaması beklenir; yükleme tarihi report_date fallback'i
    # olarak ASLA kullanılmaz.
    missing = missing_required_fields(receipt, income)
    receipt.status = (
        ReceiptStatus.pending_approval
        if (is_z and not missing)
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
    label = str(d.get("document_label") or "").strip() or None
    if commit:
        await session.commit()
    else:
        await session.flush()
    return IncomeDraft(
        income=income, warnings=warnings, is_z_report=is_z, document_label=label
    )


# --------------------------------------------------------------------------- #
# Tip düzeltmesi: fiş olarak okunmuş belgeyi gün sonuna çevirme
# --------------------------------------------------------------------------- #
class ReclassifyError(Exception):
    """Kullanıcıya olduğu gibi gösterilebilecek dönüştürme hatası."""


async def complete_required_field(
    session: AsyncSession,
    receipt: Receipt,
    actor: Personnel,
    field_name: str,
    raw_value: str,
) -> tuple[DailyIncome, list[str]]:
    """Telegram cevabıyla tek eksik Z alanını tamamlar; AI çağırmaz."""
    if receipt.kind is not ReceiptKind.income:
        raise ReclassifyError("Bu belge gün sonu raporu değil.")
    if receipt.status is not ReceiptStatus.needs_information:
        raise ReclassifyError("Bu belge şu anda bilgi beklemiyor.")
    if actor.id != receipt.uploader_id and actor.role not in {Role.admin, Role.manager}:
        raise ReclassifyError("Bu belgeyi tamamlama yetkiniz yok.")
    if field_name not in REQUIRED_INPUT_ORDER:
        raise ReclassifyError("Bilinmeyen alan.")

    record = await session.scalar(
        select(DailyIncome).where(DailyIncome.receipt_id == receipt.id)
    )
    if record is None:
        raise ReclassifyError("Gün sonu kaydı bulunamadı.")

    raw = dict(receipt.raw_extraction or {})
    confidence = dict(receipt.field_confidence or {})
    text = str(raw_value or "").strip()
    old_value = None
    new_value = None

    if field_name == "report_date":
        parsed = normalize.parse_date(text)
        if parsed is None:
            raise ReclassifyError("Tarihi okuyamadım. Örnek: 09.09.2026")
        old_value = record.report_date.isoformat() if record.report_date else None
        record.report_date = datetime.combine(parsed, time.min, tzinfo=timezone.utc)
        raw["report_date"] = parsed.isoformat()
        confidence["report_date"] = 1.0
        new_value = parsed.isoformat()

    elif field_name == "register_id":
        value = identity_text(text, 64)
        if value in {None, "-", "—", "YOK", "BILINMIYOR", "BİLİNMİYOR"}:
            raise ReclassifyError("Kasa kimliğini yazın. Örnek: KASA-1")
        old_value = record.register_id
        record.register_id = value
        raw["register_id"] = value
        new_value = value

    elif field_name == "z_number":
        value = identity_text(text, 32)
        if value in {None, "-", "—", "YOK", "BILINMIYOR", "BİLİNMİYOR"}:
            raise ReclassifyError("Z numarasını yazın. Örnek: 0696")
        old_value = record.z_number
        record.z_number = value
        raw["z_number"] = value
        confidence["z_number"] = 1.0
        new_value = value

    else:  # gross_total
        value = normalize.parse_money(text)
        if value is None or not value.is_finite() or value < 0:
            raise ReclassifyError("Ciroyu sayı olarak yazın. Örnek: 15000,00")
        old_value = str(record.gross_total) if record.gross_total is not None else None
        record.gross_total = value
        raw["gross_total_raw"] = text
        confidence["gross_total"] = 1.0
        new_value = str(value)

    receipt.raw_extraction = raw
    receipt.field_confidence = confidence

    remaining = missing_required_fields(receipt, record)
    receipt.status = (
        ReceiptStatus.pending_approval
        if (is_daily_report(raw) and not remaining)
        else ReceiptStatus.needs_information
    )

    await expense_svc.audit(
        session,
        actor_id=actor.id,
        action="complete_income_field",
        receipt_id=receipt.id,
        old={field_name: old_value},
        new={
            field_name: new_value,
            "remaining_fields": remaining,
            "source": "telegram_user",
        },
    )
    await session.commit()
    return record, remaining


async def reclassify_as_income(
    session: AsyncSession,
    receipt: Receipt,
    actor: Personnel,
    result: ExtractionResult,
) -> IncomeDraft:
    """Gider olarak okunmuş belgeyi gün sonu (gelir) kaydına çevirir.

    Neden gerekli: aynı fotoğrafı `/gunsonu` ile tekrar göndermek İŞE YARAMAZ —
    SHA-256 zaten kayıtlı, mükerrer kontrolü belgeyi reddediyor. Yani yanlış
    tipte okunmuş bir belgenin başka kurtarma yolu yok; bu fonksiyon o yol.

    Sıra bilinçli: **okuma çağrısı bu fonksiyondan ÖNCE** yapılıyor ve sonucu
    parametre olarak geliyor. Önce silip sonra okumaya kalksak, okuma patladığında
    elde ne gider ne gelir kaydı kalırdı — belge sessizce boşalırdı.

    Silinenler ve gerekçeleri:
    - `ExpenseRecord`: dönem toplamı, tedarikçi harcaması ve cari borç hep bu
      satırdan türüyor. Kalırsa günün cirosu gider olarak sayılmaya devam eder.
    - `LineItem`: fiyat havuzunun ve reçete maliyetinin kaynağı. Z raporundaki
      "satırlar" bizim sattığımız tabaklar; onları alış fiyatı sanmak menü
      maliyetini bozar.
    - Bekleyen tedarikçi birleştirme önerisi: kendi işletme adımızla açılmış
      şüpheli bir tedarikçi için soru sormanın anlamı kalmaz. Karara bağlanmış
      öneriler korunuyor (geçmiş silinmez).

    Korunanlar: belge dosyası, `audit_log` ve fişin kendisi. Yeni açılmış
    tedarikçi kartı da **silinmiyor** — başka fişler ona bağlanmış olabilir;
    boş kalan kart fiyat havuzuna hiçbir şey katmıyor.
    """
    if receipt is None or actor is None:
        raise ReclassifyError("Belge veya kullanıcı bulunamadı.")
    receipt_id, actor_id = receipt.id, actor.id
    # Reload after the slow AI call: authorization and status may have changed.
    actor = await session.get(Personnel, actor_id, populate_existing=True)
    receipt = await session.get(Receipt, receipt_id, populate_existing=True)
    if receipt is None or actor is None or not actor.is_active:
        raise ReclassifyError("Belgeye erişim yetkiniz yok.")
    if receipt.kind is ReceiptKind.income:
        raise ReclassifyError("Bu belge zaten gün sonu raporu olarak kayıtlı.")
    if receipt.status in {ReceiptStatus.cancelled, ReceiptStatus.rejected}:
        raise ReclassifyError("İptal veya reddedilmiş belge dönüştürülemez.")
    if actor.role not in {Role.admin, Role.manager} and not (
        actor.role is Role.staff and receipt.uploader_id == actor.id
        and receipt.status is not ReceiptStatus.approved
    ):
        raise ReclassifyError("Bu belgeyi dönüştürme yetkiniz yok.")
    data = result.data
    if not is_daily_report(data):
        raise ReclassifyError("Belge gün sonu raporu olarak doğrulanamadı; gider kaydı değişmedi.")
    gross = normalize.parse_money(data.get("gross_total_raw"))
    if (gross is None or not gross.is_finite() or gross < 0
            or normalize.parse_date(data.get("report_date")) is None
            or data.get("readability") == "unreadable"):
        raise ReclassifyError("Ciro veya rapor tarihi okunamadı; gider kaydı değişmedi.")
    previous_status = receipt.status
    # Conditional UPDATE serializes concurrent conversions in PostgreSQL and SQLite.
    try:
        claim = await session.execute(
            update(Receipt).where(
                Receipt.id == receipt_id, Receipt.kind == ReceiptKind.expense,
                Receipt.status == previous_status,
            ).values(kind=ReceiptKind.income)
            .execution_options(synchronize_session=False)
        )
        if claim.rowcount != 1:
            await session.rollback()
            raise ReclassifyError("Belge başka bir işlemle değişti; yeniden açın.")

        expense = await session.scalar(
            select(ExpenseRecord).where(ExpenseRecord.receipt_id == receipt.id)
        )
        old = {
            "kind": ReceiptKind.expense.value,
            "status": receipt.status.value,
            "supplier_name": expense.supplier_name if expense else None,
            "grand_total": str(expense.grand_total) if expense and expense.grand_total is not None else None,
            "was_approved": receipt.status is ReceiptStatus.approved,
        }

        line_count = await session.scalar(
            select(func.count()).select_from(LineItem).where(LineItem.receipt_id == receipt.id)
        )
        await session.execute(delete(LineItem).where(LineItem.receipt_id == receipt.id))
        await session.execute(
            delete(SupplierMergeSuggestion).where(
                SupplierMergeSuggestion.receipt_id == receipt.id,
                SupplierMergeSuggestion.status == MergeStatus.pending,
            )
        )
        if expense is not None:
            await session.delete(expense)
        # Aynı belge ikinci kez çevrilirse `DailyIncome.receipt_id` tekil kısıtı
        # patlar; önceki gelir taslağı varsa temizlenir.
        await session.execute(delete(DailyIncome).where(DailyIncome.receipt_id == receipt.id))
        await session.flush()

        receipt.kind = ReceiptKind.income
        receipt.status = ReceiptStatus.received
        await expense_svc.audit(
            session,
            actor_id=actor.id,
            action="reclassify_to_income",
            receipt_id=receipt.id,
            old=old,
            new={"kind": ReceiptKind.income.value, "deleted_line_items": line_count or 0,
                 "extraction_source": "cached" if result.model_used == "cached" else "vision_fallback"},
        )
        # Gelir taslağını asıl yazan yer yine `apply_extraction` — ikinci bir
        # okuma/yazma yolu açılmıyor ki iki yerden farklı sonuç çıkmasın.
        draft = await apply_extraction(session, receipt, result, commit=False)
        await session.commit()
        return draft
    except Exception:
        await session.rollback()
        raise


def identity_text(value, limit):
    text = " ".join(str(value or "").split()).upper()
    if len(text) > limit:
        raise ReclassifyError(f"Kasa/Z kimliği en fazla {limit} karakter olabilir.")
    return text or None


def identity_key(record):
    register = identity_text(record.register_id, 64)
    number = identity_text(record.z_number, 32)
    if not record.report_date or not register or not number:
        return None
    if number.isdecimal():
        number = str(int(number))
    payload = [rpt.as_local(record.report_date).date().isoformat(), register, number]
    return hashlib.sha256(json.dumps(payload, ensure_ascii=True).encode()).hexdigest()


async def validate_identity(session, record):
    key = identity_key(record)
    if key is None:
        raise ReclassifyError("Rapor tarihi, kasa kimliği ve Z numarası olmadan onaylanamaz.")
    # Includes legacy approved records which have no stored identity claim yet.
    for other in await incomes_on(session, rpt.as_local(record.report_date).date()):
        if other.receipt_id == record.receipt_id or identity_key(other) != key:
            continue
        status = await session.scalar(select(Receipt.status).where(Receipt.id == other.receipt_id))
        if status == ReceiptStatus.approved:
            raise ReclassifyError(f"Aynı tarih, kasa ve Z numarası #{other.receipt_id} belgesinde onaylı.")


async def apply_identity_edits(session, receipt, actor, changes):
    """Manager corrections; financial changes explicitly require reapproval."""
    if not actor.is_active or actor.role not in {Role.admin, Role.manager}:
        raise ReclassifyError("Gün sonu düzenlemek için yönetici yetkisi gerekiyor.")
    money_fields = {"gross_total", "vat_total", "subtotal", *(field for field, _, _ in PAYMENT_FIELDS)}
    allowed = {"register_id", "z_number", "report_date", "ticket_count"} | money_fields
    if set(changes) - allowed:
        raise ReclassifyError("Desteklenmeyen gün sonu alanı.")
    try:
        async with session.begin_nested():
            receipt = await session.scalar(select(Receipt).where(Receipt.id == receipt.id)
                .with_for_update().execution_options(populate_existing=True))
            if receipt.kind != ReceiptKind.income or receipt.status not in {
                ReceiptStatus.approved, ReceiptStatus.pending_approval, ReceiptStatus.needs_information,
            }:
                raise ReclassifyError("Bu gün sonu raporu düzenlenemez.")
            record = await session.scalar(select(DailyIncome).where(DailyIncome.receipt_id == receipt.id))
            if record is None:
                raise ReclassifyError("Gelir kaydı bulunamadı.")
            old, new = {}, {}
            for field, value in changes.items():
                if field == "report_date":
                    value = expense_svc._parse_form_date(value)
                elif field in money_fields:
                    value = expense_svc.parse_form_money(value)
                elif field == "ticket_count":
                    raw = str(value).strip() if value is not None else ""
                    if raw and (not raw.isascii() or not raw.isdigit() or len(raw) > 9):
                        raise ReclassifyError("Fiş sayısı negatif olmayan bir tam sayı olmalı.")
                    value = int(raw) if raw else None
                else:
                    value = identity_text(value, 64 if field == "register_id" else 32)
                current = getattr(record, field)
                if current != value:
                    old[field] = str(current) if current is not None else None
                    new[field] = str(value) if value is not None else None
                    setattr(record, field, value)
            warnings = []
            financial_change = bool(set(new) & (money_fields | {"ticket_count"}))
            if financial_change and receipt.status == ReceiptStatus.approved:
                old["status"] = receipt.status.value
                receipt.status = ReceiptStatus.pending_approval
                record.approved_identity = None
                record.approved_by_id = None
                record.approved_at = None
                warnings.append("Finansal bilgiler değişti; rapor yeniden onaylanana kadar kesinleşmiş ciroya dahil değildir.")
            if receipt.status == ReceiptStatus.approved:
                await validate_identity(session, record)
                record.approved_identity = identity_key(record)
            elif new:
                receipt.status = (ReceiptStatus.pending_approval
                    if identity_key(record) and record.gross_total is not None
                    and is_daily_report(receipt.raw_extraction or {})
                    else ReceiptStatus.needs_information)
            if "status" in old:
                new["status"] = receipt.status.value
            if new:
                await expense_svc.audit(session, actor_id=actor.id,
                    action="edit_income" if financial_change else "edit_income_identity",
                    receipt_id=receipt.id, old=old, new=new, source="panel")
        await session.commit()
        return new, warnings + check_consistency(record)
    except IntegrityError:
        await session.rollback()
        raise ReclassifyError("Aynı tarih, kasa ve Z numarası zaten onaylı.") from None
    except Exception:
        await session.rollback()
        raise


async def approve(
    session: AsyncSession, receipt: Receipt, manager: Personnel, *, commit: bool = True
) -> DailyIncome | None:
    receipt = await session.scalar(select(Receipt).where(Receipt.id == receipt.id)
        .with_for_update().execution_options(populate_existing=True))
    income = await session.scalar(
        select(DailyIncome).where(DailyIncome.receipt_id == receipt.id)
        .with_for_update().execution_options(populate_existing=True)
    )
    if (receipt.kind is not ReceiptKind.income
            or receipt.status is not ReceiptStatus.pending_approval
            or income is None or income.gross_total is None or income.report_date is None
            or not is_daily_report(receipt.raw_extraction or {})):
        raise ReclassifyError("Bu gün sonu raporu onaya hazır değil.")
    if not manager.is_active or manager.role not in {Role.admin, Role.manager}:
        raise ReclassifyError("Gün sonu onayı için yönetici yetkisi gerekiyor.")
    await validate_identity(session, income)
    income.approved_identity = identity_key(income)
    income.approved_by_id = manager.id
    income.approved_at = datetime.now(timezone.utc)
    receipt.status = ReceiptStatus.approved
    await expense_svc.audit(
        session, actor_id=manager.id, action="approve_income", receipt_id=receipt.id
    )
    try:
        if commit:
            await session.commit()
        else:
            await session.flush()
    except IntegrityError:
        await session.rollback()
        raise ReclassifyError("Aynı tarih, kasa ve Z numarası zaten onaylı.") from None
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
    register_id: str | None = None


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
                register_id=income.register_id,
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
    header = "🧾 Gün sonu raporu"
    if draft.document_label:
        header += f" — belge başlığı: {draft.document_label}"
    lines = [
        header,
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
