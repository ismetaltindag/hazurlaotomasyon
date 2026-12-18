"""Gider/fiş orkestrasyonu — durum makinesini (PRD §17) yürüten servis katmanı.

Handler'lar (Telegram) ince kalsın diye iş mantığı burada. DB oturumu dışarıdan
verilir (dependency injection kolaylığı + test).
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.enums import DocumentType, PaymentMethod, ReceiptKind, ReceiptStatus, Role
from app.db.models import AuditLog, Category, DailyIncome, ExpenseRecord, LineItem, Personnel, Receipt, Supplier
from app.services.effective_dates import expense_date
from app.services import duplicate, line_items, normalize
from app.services import supplier as normalize_supplier
from app.services import supplier_registry
from app.vision.base import ExtractionResult


async def get_active_personnel(
    session: AsyncSession, telegram_user_id: int
) -> Personnel | None:
    p = await session.scalar(
        select(Personnel).where(Personnel.telegram_user_id == telegram_user_id)
    )
    return p if (p and p.is_active) else None


async def save_file(content: bytes, receipt_id: int, mime_type: str) -> str:
    ext = {"application/pdf": "pdf", "image/jpeg": "jpg", "image/png": "png"}.get(
        mime_type, "bin"
    )
    os.makedirs(settings.storage_dir, exist_ok=True)
    path = os.path.join(settings.storage_dir, f"receipt_{receipt_id}.{ext}")
    with open(path, "wb") as f:
        f.write(content)
    return path


def stored_file(receipt: Receipt) -> tuple[bytes, str] | None:
    """Belgenin diskteki hâlini okur; dosya yoksa None.

    Tip düzeltmesi (fiş → gün sonu) belgeyi **yeniden okumak** zorunda ve
    Telegram'dan tekrar indirme yolu yok: kullanıcı fotoğrafı tekrar
    gönderemez, SHA-256 mükerrer kontrolüne takılır. Tek kaynak disk.

    Yol, kayıtta mutlak (eski kayıtlar) ya da depo köküne göreli olabiliyor;
    ikisi de denenir — `scripts/fis_tekrar_oku.py` aynı ikili denemeyi
    yapıyordu, kural tek yerde olsun.
    """
    if not receipt.file_path:
        return None
    root = Path(settings.storage_dir).resolve()
    candidates = [Path(receipt.file_path), root / receipt.file_path, root / Path(receipt.file_path).name]
    for candidate in candidates:
        try:
            path = candidate.resolve()
            if path.is_relative_to(root) and path.is_file():
                return path.read_bytes(), receipt.mime_type or "application/octet-stream"
        except OSError:
            continue
    return None


async def find_duplicate(
    session: AsyncSession, file_sha: str, phash: str | None, *, include_failed: bool = False
) -> Receipt | None:
    """Search only this company's session; visual matches are advisory.

    Failed or cancelled uploads must not prevent a fresh submission.
    """
    excluded = [ReceiptStatus.cancelled, ReceiptStatus.rejected]
    if not include_failed:
        excluded += [ReceiptStatus.processing_failed, ReceiptStatus.quality_check_failed]
    active = Receipt.status.not_in(excluded)
    exact = await session.scalar(
        select(Receipt).where(Receipt.file_sha256 == file_sha, active)
        .order_by(Receipt.id.desc())
    )
    if exact:
        return exact
    if phash:
        candidates = await session.scalars(
            select(Receipt).where(Receipt.perceptual_hash.is_not(None), active)
        )
        for c in candidates:
            dist = duplicate.hamming_distance(phash, c.perceptual_hash)
            if dist is not None and dist <= 8:
                return c
    return None


@dataclass
class DocumentDuplicate:
    """Okunan alanlara göre aynı belgenin daha önce kaydedildiği şüphesi.

    `reason`:
      - "document_number": aynı tedarikçi + aynı belge no — neredeyse kesin.
      - "day_total": aynı tedarikçi + aynı gün + aynı genel toplam — güçlü
        şüphe ama karar değil: aynı gün aynı tutarda iki gerçek fatura olabiliyor
        (gerçek veride META faturalarından bazıları gerçekten ayrıydı).
    """

    receipt_id: int
    reason: str
    supplier_name: str | None
    document_date: datetime | None
    grand_total: Decimal | None
    approved: bool

    def as_dict(self) -> dict:
        return {
            "receipt_id": self.receipt_id,
            "reason": self.reason,
            "supplier_name": self.supplier_name,
            "document_date": self.document_date.date().isoformat() if self.document_date else None,
            "grand_total": str(self.grand_total) if self.grand_total is not None else None,
            "approved": self.approved,
        }


async def find_document_duplicate(
    session: AsyncSession, expense: ExpenseRecord
) -> DocumentDuplicate | None:
    """Aynı belgenin başka bir fişte kayıtlı olup olmadığına bakar.

    Dosya hash'i değil **okunan alanlar** karşılaştırılır; aynı fişin yeniden
    çekilmiş fotoğrafı da yakalanır. Tedarikçi bilinmiyorsa (kimlik yok)
    karşılaştırma yapılmaz: "adı okunamayan iki fiş aynı tutarda" bir kanıt
    değil. İptal/reddedilmiş fişler karar verilmiş kayıtlardır, sayılmaz.
    Belge no eşleşmesi, gün+tutar eşleşmesinden önce gelir.
    """
    supplier_filter = None
    if expense.supplier_id is not None:
        supplier_filter = ExpenseRecord.supplier_id == expense.supplier_id
    elif expense.tax_number:
        supplier_filter = ExpenseRecord.tax_number == expense.tax_number
    if supplier_filter is None:
        return None

    rows = (
        await session.execute(
            select(ExpenseRecord, Receipt.status)
            .join(Receipt, Receipt.id == ExpenseRecord.receipt_id)
            .where(
                supplier_filter,
                ExpenseRecord.receipt_id != expense.receipt_id,
                Receipt.kind == ReceiptKind.expense,
                Receipt.status.not_in([ReceiptStatus.cancelled, ReceiptStatus.rejected]),
            )
            .order_by(ExpenseRecord.receipt_id)
        )
    ).all()
    if not rows:
        return None

    def found(other: ExpenseRecord, status: ReceiptStatus, reason: str) -> DocumentDuplicate:
        return DocumentDuplicate(
            receipt_id=other.receipt_id,
            reason=reason,
            supplier_name=other.supplier_name,
            document_date=other.document_date,
            grand_total=Decimal(str(other.grand_total)) if other.grand_total is not None else None,
            approved=status == ReceiptStatus.approved,
        )

    number = duplicate.normalize_document_number(expense.document_number)
    if number:
        for other, status in rows:
            if duplicate.normalize_document_number(other.document_number) == number:
                return found(other, status, "document_number")

    key = duplicate.day_total_key(expense.supplier_id, expense.document_date, expense.grand_total)
    if key[1] is not None and key[2] is not None:
        for other, status in rows:
            other_number = duplicate.normalize_document_number(other.document_number)
            if number and other_number and other_number != number:
                # İkisinin de numarası okunmuş ve farklı: ayrı belgeler.
                continue
            other_key = duplicate.day_total_key(
                expense.supplier_id, other.document_date, other.grand_total
            )
            if other_key[1:] == key[1:]:
                return found(other, status, "day_total")
    return None


def duplicate_notice(raw_extraction: dict | None) -> str:
    """Fişin okuma kaydındaki mükerrer şüphesini Telegram metnine çevirir."""
    info = (raw_extraction or {}).get("duplicate_of")
    if not info:
        return ""
    parts = [info.get("supplier_name") or "?"]
    if info.get("document_date"):
        parts.append(datetime.fromisoformat(info["document_date"]).strftime("%d.%m.%Y"))
    if info.get("grand_total"):
        parts.append(_tr_money(Decimal(info["grand_total"])))
    where = " · ".join(parts)
    state = "onaylanmış" if info.get("approved") else "kayıtlı"
    if info.get("reason") == "document_number":
        head = f"⚠️ MÜKERRER: Bu belge numarası #{info['receipt_id']} olarak zaten {state}"
    else:
        head = (
            f"⚠️ Mükerrer olabilir: #{info['receipt_id']} ile aynı tedarikçi, "
            f"aynı gün ve aynı tutar ({state})"
        )
    return f"\n\n{head}\n({where})"


async def audit(
    session: AsyncSession,
    *,
    actor_id: int | None,
    action: str,
    receipt_id: int | None = None,
    old: dict | None = None,
    new: dict | None = None,
    source: str = "telegram",
) -> None:
    session.add(
        AuditLog(
            actor_id=actor_id,
            action=action,
            receipt_id=receipt_id,
            old_value=old,
            new_value=new,
            source=source,
        )
    )


async def create_receipt(
    session: AsyncSession, uploader: Personnel, content: bytes, mime_type: str
) -> Receipt:
    receipt = Receipt(
        uploader_id=uploader.id,
        status=ReceiptStatus.received,
        mime_type=mime_type,
        file_sha256=duplicate.sha256(content),
        perceptual_hash=duplicate.perceptual_hash(content),
    )
    session.add(receipt)
    await session.flush()  # id almak için
    receipt.file_path = await save_file(content, receipt.id, mime_type)
    await audit(session, actor_id=uploader.id, action="upload", receipt_id=receipt.id)
    await session.commit()
    return receipt


class IncomeDocumentDetected(ValueError):
    """A sales summary must never create expense or supplier records."""


async def apply_extraction(
    session: AsyncSession, receipt: Receipt, result: ExtractionResult
) -> ExpenseRecord:
    """AI çıktısını + deterministik normalizasyonu gider taslağına yaz."""
    receipt = await session.scalar(select(Receipt).where(Receipt.id == receipt.id)
        .with_for_update().execution_options(populate_existing=True))
    if receipt is None or receipt.status in {ReceiptStatus.cancelled, ReceiptStatus.rejected}:
        raise EditError("İptal edilmiş veya reddedilmiş belge yeniden işlenemez.")
    d = result.data
    if d.get("document_type") == "z_report" or receipt.kind.value == "income":
        raise IncomeDocumentDetected("Gün sonu raporu gider olarak kaydedilemez.")
    receipt.raw_extraction = d
    receipt.field_confidence = result.confidence
    receipt.model_used = result.model_used

    doc_date = normalize.parse_date(d.get("document_date"))
    subtotal = normalize.parse_money(d.get("subtotal_raw"))
    vat = normalize.parse_money(d.get("vat_total_raw"))
    grand = normalize.parse_money(d.get("grand_total_raw"))
    subtotal, vat, grand = normalize.reconcile_totals(subtotal, vat, grand)

    payment_raw = d.get("payment_method")
    payment = None
    if payment_raw in PaymentMethod._value2member_map_:
        payment = PaymentMethod(payment_raw)

    doc_datetime = (
        datetime.combine(doc_date, datetime.min.time(), tzinfo=timezone.utc)
        if doc_date
        else None
    )
    # Tedarikçiyi kimliğe bağla. Bulanık eşleşme çıkarsa yeni tedarikçi açılır
    # ve öneri kaydı düşer; kararı onay adımında yönetici verir.
    resolution = await supplier_registry.resolve(
        session,
        raw_name=d.get("supplier_name"),
        tax_number=d.get("tax_number"),
        document_date=doc_datetime,
        receipt_id=receipt.id,
    )

    # Tedarikçinin varsayılan kategorisi varsa kayıt kendiliğinden
    # kategorileniyor. Bu, panelden yapılan tek bir seçimin (bkz.
    # `curation.assign_category`) gelecekteki her fişe yayılma yolu — 15
    # kaydın 15'i kategorisiz kalmasının sebebi bu alanın hiç kullanılmıyor
    # oluşuydu. **Modelin önerisine değil** yöneticinin daha önce verdiği
    # karara güveniyoruz; AI'ın `suggested_category` çıktısı hâlâ
    # kullanılmıyor, çünkü yanlış kategori boş kategoriden kötü.
    category_id = (
        resolution.supplier.default_category_id if resolution.supplier else None
    )

    expense = ExpenseRecord(
        receipt_id=receipt.id,
        supplier_id=resolution.supplier.id if resolution.supplier else None,
        supplier_name=d.get("supplier_name"),
        tax_number=normalize_supplier.normalize_tax_number(d.get("tax_number")),
        document_number=d.get("document_number"),
        document_date=doc_datetime,
        category_id=category_id,
        subtotal=subtotal,
        vat_total=vat,
        grand_total=grand,
        payment_method=payment,
    )
    session.add(expense)

    await session.flush()
    # Ürün satırlarını tabloya al — fiyat geçmişi ve reçete maliyetinin kaynağı.
    await line_items.store(
        session,
        receipt_id=receipt.id,
        raw_extraction=d,
        supplier_id=resolution.supplier.id if resolution.supplier else None,
        document_date=expense_date(expense),
        subtotal=subtotal,
        vat_total=vat,
        grand_total=grand,
    )

    # Ödeme yöntemi eksikse personele sorulacak; değilse onaya hazır
    receipt.status = (
        ReceiptStatus.pending_approval if payment else ReceiptStatus.needs_information
    )

    # Belge kimliğine göre mükerrer şüphesi. Kayıt engellenmez — karar
    # personelin/yöneticinin — ama okuma kaydına yazılır: Telegram özeti,
    # yönetici bildirimi ve panel aynı bilgiyi buradan okur. Yeni dict
    # atanıyor; JSON kolonundaki yerinde değişiklik ORM'e görünmezdi.
    doc_dup = await find_document_duplicate(session, expense)
    if doc_dup is not None:
        receipt.raw_extraction = {**d, "duplicate_of": doc_dup.as_dict()}
        await audit(
            session,
            actor_id=receipt.uploader_id,
            action="duplicate_suspected",
            receipt_id=receipt.id,
            new=doc_dup.as_dict(),
        )

    await audit(
        session,
        actor_id=receipt.uploader_id,
        action="extract",
        receipt_id=receipt.id,
        new={
            "model": result.model_used,
            "confidence": result.confidence,
            "supplier_match": resolution.matched_by,
            "supplier_id": resolution.supplier.id if resolution.supplier else None,
            "category_from_supplier_default": category_id,
        },
    )
    await session.commit()
    return expense


async def set_payment_method(
    session: AsyncSession, receipt: Receipt, method: PaymentMethod
) -> None:
    expense = await session.scalar(
        select(ExpenseRecord).where(ExpenseRecord.receipt_id == receipt.id)
    )
    if expense:
        old = expense.payment_method.value if expense.payment_method else None
        expense.payment_method = method
        await audit(
            session,
            actor_id=receipt.uploader_id,
            action="edit_payment",
            receipt_id=receipt.id,
            old={"payment_method": old},
            new={"payment_method": method.value},
        )
    receipt.status = ReceiptStatus.pending_approval
    await session.commit()


# --------------------------------------------------------------------------- #
# Alan bazlı düzeltme (panel)
# --------------------------------------------------------------------------- #
class EditError(Exception):
    """Kullanıcıya olduğu gibi gösterilebilecek doğrulama hatası."""


# Panelden düzeltilebilen alanlar bilerek dar tutuldu. Tedarikçi *kimliği*,
# satır kalemleri ve ürün eşleşmeleri burada yok: onlar kendi servislerinden
# türetiliyor, elle yazılırsa aynı gerçeğin iki farklı sürümü oluşur.
MONEY_FIELDS = ("subtotal", "vat_total", "grand_total")
TEXT_FIELDS = ("supplier_name", "document_number")

_MAX_AMOUNT = Decimal("1000000000")  # 1 milyar TL — üstü yazım hatasıdır


def _tr_money(value: Decimal) -> str:
    """TR biçimli tutar. `report.money` ile aynı çıktı; oradan import etmiyoruz
    çünkü rapor katmanı servis katmanına bağımlı, tersi olursa döngü olur."""
    return f"{value:,.2f} TL".replace(",", "X").replace(".", ",").replace("X", ".")


def parse_form_money(text: str | None) -> Decimal | None:
    """Form alanından gelen tutarı Decimal'e çevirir.

    `normalize.parse_money` fişten okunan *serbest metin* için yazıldı (birden
    çok tutarı toplamak, para birimini atmak gibi işleri var). Burada girdi tek
    bir sayı ve kaynağı insan; kural bu yüzden ayrı ve katı:

      "1.234,56" -> 1234.56    (nokta binlik, virgül ondalık — TR)
      "1234,56"  -> 1234.56
      "1234.56"  -> 1234.56    (tek nokta + 1-2 hane: ondalık)
      "1.234"    -> 1234       (tek nokta + 3 hane: binlik, TR yazımı)
    """
    if text is None:
        return None
    raw = str(text).strip().replace(" ", "").replace(" ", "")
    for symbol in ("TL", "tl", "₺", "TRY"):
        raw = raw.replace(symbol, "")
    if not raw:
        return None

    if "," in raw:
        raw = raw.replace(".", "").replace(",", ".")
    elif raw.count(".") == 1:
        whole, _, frac = raw.partition(".")
        if len(frac) == 3 and whole.isdigit():
            raw = whole + frac  # binlik ayracı
    else:
        raw = raw.replace(".", "")

    try:
        amount = Decimal(raw)
    except (InvalidOperation, ValueError):
        raise EditError(f"“{text}” bir tutar olarak okunamadı.") from None
    if not amount.is_finite():
        raise EditError("Geçerli bir tutar girin.")
    if amount < 0:
        raise EditError("Tutar negatif olamaz.")
    if amount > _MAX_AMOUNT:
        raise EditError("Tutar fazla büyük — yazım hatası olabilir.")
    return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _parse_form_date(text: str | None) -> datetime | None:
    """Formdan gelen tarihi okur. `<input type=date>` ISO gönderir; elle
    yazılmış TR biçimi (gg.aa.yyyy) de kabul edilir."""
    if not text:
        return None
    raw = str(text).strip()
    for fmt in ("%Y-%m-%d", "%d.%m.%Y"):
        try:
            parsed = datetime.strptime(raw, fmt)
        except ValueError:
            continue
        return parsed.replace(tzinfo=timezone.utc)
    raise EditError(f"“{text}” bir tarih olarak okunamadı (gg.aa.yyyy bekleniyor).")


async def correct_receipt(
    session: AsyncSession,
    receipt: Receipt,
    actor: Personnel,
    changes: dict,
    *,
    source: str = "panel",
) -> tuple[dict, list[str]]:
    """Gider kaydının alanlarını düzeltir; (değişenler, uyarılar) döner.

    Yalnızca **gerçekten değişen** alanlar audit'e yazılır — her kaydetmede
    tüm alanları loglamak, denetim kaydını okunmaz hale getirirdi.
    """
    receipt = await session.scalar(select(Receipt).where(Receipt.id == receipt.id)
        .with_for_update().execution_options(populate_existing=True))
    if receipt.kind != ReceiptKind.expense or receipt.status in {
        ReceiptStatus.rejected, ReceiptStatus.cancelled,
    }:
        raise EditError("Bu belge düzenlenemez.")
    expense = await session.scalar(select(ExpenseRecord)
        .where(ExpenseRecord.receipt_id == receipt.id).with_for_update()
        .execution_options(populate_existing=True))
    if expense is None:
        raise EditError("Bu fişin gider kaydı yok; önce belgenin okunması gerekiyor.")

    old: dict = {}
    new: dict = {}

    def track(field: str, value) -> None:
        current = getattr(expense, field)
        if current == value:
            return
        old[field] = str(current) if current is not None else None
        new[field] = str(value) if value is not None else None
        setattr(expense, field, value)

    for field in TEXT_FIELDS:
        if field in changes:
            value = (changes[field] or "").strip() or None
            track(field, value)

    for field in MONEY_FIELDS:
        if field in changes:
            track(field, parse_form_money(changes[field]))

    if "document_date" in changes:
        track("document_date", _parse_form_date(changes["document_date"]))

    if "payment_method" in changes:
        value = changes["payment_method"] or None
        if value is not None and value not in PaymentMethod._value2member_map_:
            raise EditError("Bilinmeyen ödeme şekli.")
        track("payment_method", PaymentMethod(value) if value else None)

    if "document_type" in changes:
        value = changes["document_type"]
        if value not in DocumentType._value2member_map_:
            raise EditError("Bilinmeyen belge tipi.")
        track("document_type", DocumentType(value))

    if "category_id" in changes:
        raw = changes["category_id"]
        category_id = int(raw) if raw not in (None, "", "null") else None
        if category_id is not None:
            category = await session.get(Category, category_id)
            if category is None:
                raise EditError("Seçilen kategori bulunamadı.")
        track("category_id", category_id)

    if "supplier_id" in changes:
        try:
            supplier_id = int(changes["supplier_id"])
        except (ValueError, TypeError):
            raise EditError("Kayıtlı bir tedarikçi seçin.") from None
        supplier = await session.scalar(select(Supplier).where(Supplier.id == supplier_id)
            .with_for_update().execution_options(populate_existing=True))
        if supplier is None or supplier.merged_into_id is not None:
            raise EditError("Seçilen tedarikçi bulunamadı veya birleştirilmiş.")
        track("supplier_id", supplier.id)

    warnings: list[str] = []
    if not new:
        return {}, warnings

    if expense.payment_method is None and receipt.status == ReceiptStatus.approved:
        old["status"] = receipt.status.value
        receipt.status = ReceiptStatus.needs_information
        new["status"] = receipt.status.value
        expense.approved_by_id = None
        expense.approved_at = None
        warnings.append("Ödeme şekli kaldırıldı; belge bilgi bekliyor ve yeniden onaylanmalı.")
    elif expense.payment_method is not None and receipt.status == ReceiptStatus.needs_information:
        old["status"] = receipt.status.value
        receipt.status = ReceiptStatus.pending_approval
        new["status"] = receipt.status.value

    await session.flush()
    await session.execute(update(LineItem).where(LineItem.receipt_id == receipt.id)
        .values(document_date=expense_date(expense), supplier_id=expense.supplier_id))
    if "supplier_id" in new:
        supplier_ids = {int(value) for value in (old.get("supplier_id"), new["supplier_id"]) if value is not None}
        for supplier in await session.scalars(select(Supplier).where(Supplier.id.in_(supplier_ids))):
            supplier.transaction_count = await session.scalar(select(func.count()).select_from(ExpenseRecord)
                .where(ExpenseRecord.supplier_id == supplier.id))
    if any(field in new for field in MONEY_FIELDS):
        items = list(await session.scalars(select(LineItem).where(LineItem.receipt_id == receipt.id)))
        if items:
            complete = all(item.amount is not None for item in items)
            basis = line_items.detect_vat_basis(
                sum((Decimal(item.amount) for item in items), Decimal(0)) if complete else Decimal(-1),
                expense.subtotal, expense.vat_total, expense.grand_total,
            )
            total = sum((Decimal(item.amount) for item in items if item.amount is not None), Decimal(0))
            matched = complete and any(value is not None and abs(total-Decimal(value)) <= Decimal("0.02")
                                       for value in (expense.subtotal, expense.grand_total))
            for item in items:
                item.vat_included = basis.included if matched else None
                item.vat_rate = basis.rate if matched else None
            warnings.append("Belge toplamları değişti; ürün tutarları değiştirilmedi. Ürün satırlarını kontrol edin.")

    # Toplamlar tutmuyorsa **düzeltmiyoruz**: burada yazan kişi belgeye bakıyor,
    # onun girdiği sayı bizim aritmetiğimizden daha yetkili. Sadece söylüyoruz.
    sub, vat, grand = expense.subtotal, expense.vat_total, expense.grand_total
    if sub is not None and vat is not None and grand is not None:
        diff = (Decimal(sub) + Decimal(vat) - Decimal(grand)).copy_abs()
        if diff > Decimal("0.02"):
            warnings.append(
                f"Ara toplam + KDV = {_tr_money(Decimal(sub) + Decimal(vat))}, "
                f"genel toplam {_tr_money(Decimal(grand))} — "
                f"{_tr_money(diff)} fark var."
            )

    await audit(
        session,
        actor_id=actor.id,
        action="edit_fields",
        receipt_id=receipt.id,
        old=old,
        new=new,
        source=source,
    )
    if source == "panel":
        await audit(session, actor_id=actor.id, action="edit_expense", receipt_id=receipt.id,
                    old=old, new=new, source=source)
    return new, warnings


async def apply_edits(
    session: AsyncSession, receipt: Receipt, actor: Personnel, changes: dict,
    *, source: str = "panel",
) -> tuple[dict, list[str]]:
    """Atomic entry point shared by all receipt correction callers."""
    try:
        async with session.begin_nested():
            result = await correct_receipt(session, receipt, actor, changes, source=source)
        await session.commit()
        return result
    except Exception:
        await session.rollback()
        raise


async def approve(
    session: AsyncSession, receipt: Receipt, manager: Personnel
) -> None:
    receipt = await session.scalar(select(Receipt).where(Receipt.id == receipt.id)
        .with_for_update().execution_options(populate_existing=True))
    if receipt is None or receipt.status != ReceiptStatus.pending_approval:
        raise EditError("Belge artık onay beklemiyor; güncel durumu kontrol edin.")
    expense = await session.scalar(
        select(ExpenseRecord).where(ExpenseRecord.receipt_id == receipt.id)
        .with_for_update().execution_options(populate_existing=True)
    )
    if expense is None or expense.payment_method is None:
        raise EditError("Ödeme şekli seçilmeden onaylanamaz.")
    # Aynı tedarikçinin aynı numaralı belgesi zaten ONAYLIYSA ikinci kopya
    # onaylanamaz: bu bir şüphe değil, aynı faturayı iki kez gidere yazmak.
    # Kontrol onay anında tekrar yapılır; okuma anındaki sonuç eskimiş olabilir
    # (diğer kopya o sırada henüz onaylanmamıştı).
    doc_dup = await find_document_duplicate(session, expense)
    if doc_dup is not None and doc_dup.reason == "document_number" and doc_dup.approved:
        raise EditError(
            f"Bu belge #{doc_dup.receipt_id} olarak zaten onaylanmış (aynı tedarikçi, "
            "aynı belge numarası). Mükerrer kopya onaylanamaz; reddedin."
        )
    if expense:
        expense.approved_by_id = manager.id
        expense.approved_at = datetime.now(timezone.utc)
    receipt.status = ReceiptStatus.approved
    await audit(session, actor_id=manager.id, action="approve", receipt_id=receipt.id)
    await session.commit()


async def reject(session: AsyncSession, receipt: Receipt, manager: Personnel) -> None:
    receipt.status = ReceiptStatus.rejected
    if receipt.kind == ReceiptKind.income:
        await session.execute(update(DailyIncome).where(DailyIncome.receipt_id == receipt.id)
                              .values(approved_identity=None))
    await audit(session, actor_id=manager.id, action="reject", receipt_id=receipt.id)
    await session.commit()


async def managers(session: AsyncSession) -> list[Personnel]:
    rows = await session.scalars(
        select(Personnel).where(
            Personnel.is_active.is_(True),
            Personnel.role.in_([Role.admin, Role.manager]),
        )
    )
    return list(rows)


async def get_first_panel_user(session: AsyncSession) -> Personnel | None:
    """Panele girebilecek ilk aktif kullanıcı — admin önce, sonra yönetici.

    Yalnızca geliştirme girişi (PANEL_DEV_PASSWORD) kullanır; prod girişi
    Telegram kimliğiyle kişiyi doğrudan bulur.
    """
    people = await managers(session)
    if not people:
        return None
    people.sort(key=lambda p: (p.role is not Role.admin, p.id))
    return people[0]


def summary_text(expense: ExpenseRecord, confidence: dict | None = None) -> str:
    """Kullanıcıya gösterilecek özet — PRD örnek çıktı formatı."""
    def money(v: Decimal | None) -> str:
        return f"{v:,.2f} TL".replace(",", "X").replace(".", ",").replace("X", ".") if v else "—"

    date_str = (
        expense.document_date.strftime("%d.%m.%Y") if expense.document_date else "—"
    )
    pay = expense.payment_method.value if expense.payment_method else "Belirlenemedi"
    return (
        "Fiş okundu.\n\n"
        f"Tedarikçi: {expense.supplier_name or '—'}\n"
        f"Tarih: {date_str}\n"
        f"Toplam: {money(expense.grand_total)}\n"
        f"KDV: {money(expense.vat_total)}\n"
        f"Ödeme: {pay}"
    )


def line_items_text(raw: dict | None, limit: int = 30) -> str:
    """AI'nın okuduğu ürün/malzeme satırlarını özete eklemek için formatlar."""
    items = (raw or {}).get("line_items") or []
    if not items:
        return ""
    lines = ["", f"Ürünler ({len(items)}):"]
    for it in items[:limit]:
        name = it.get("name", "?")
        qty = it.get("quantity")
        amt = it.get("amount_raw")
        row = f"• {name}"
        if qty:
            row += f" ({qty})"
        if amt:
            row += f" — {amt}"
        lines.append(row)
    if len(items) > limit:
        lines.append(f"… ve {len(items) - limit} satır daha")
    return "\n".join(lines)
