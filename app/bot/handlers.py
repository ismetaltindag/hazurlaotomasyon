"""Telegram handler'ları — ince tutulur; iş mantığı services/expense.py'de."""
from __future__ import annotations

import logging
from io import BytesIO

from sqlalchemy import select
from telegram import Update
from telegram.ext import (
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from app.bot import keyboards
from app.bot import net
from app.core.enums import (
    MergeStatus,
    PaymentMethod,
    ReceiptKind,
    ReceiptStatus,
    Role,
)
from app.db.models import (
    DailyIncome,
    ExpenseRecord,
    Personnel,
    Receipt,
    Supplier,
    SupplierMergeSuggestion,
)
from app.db.session import SessionLocal
from app.services import bookkeeping
from app.services import expense as svc
from app.services import income
from app.services import ledger
from app.services import recipe as costing
from app.services import recipe_input
from app.services import supplier_registry as registry
from app.services import quality
from app.services import report as rpt
from app.services import purge
from app.services import sheets
from app.config import settings
from app.vision.claude_provider import ClaudeVisionProvider
from app.vision.schema_income import INCOME_PROFILE

logger = logging.getLogger(__name__)

UNAUTHORIZED = "Bu botu kullanma yetkiniz bulunmuyor."
ONLY_MANAGERS = "Bu komut yalnızca yönetici ve işletme sahibi içindir."
ONLY_ADMIN = "Bu komut yalnızca işletme sahibi (admin) içindir."
_provider = ClaudeVisionProvider()


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    async with SessionLocal() as session:
        person = await svc.get_active_personnel(session, uid)
    if not person:
        await update.message.reply_text(
            f"{UNAUTHORIZED}\n\nTelegram ID'niz: {uid}\n"
            "Yetki almak için bu numarayı yöneticiye iletin."
        )
        return
    text = f"Merhaba {person.name}. Fiş/fatura fotoğrafı veya PDF gönderebilirsiniz."
    text += (
        "\n\n/gunsonu — gün sonu raporu gönder"
        "\n     (Z raporu, yönetici fişi, mali rapor — hepsi olur)"
    )
    if person.role in {Role.admin, Role.manager}:
        text += "\n\n/rapor — onaylanmış giderlerin özeti ve Excel dosyası."
        text += "\n/muhasebe — muhasebeciye gidecek aylık paket (PDF + Excel)"
        text += "\n/cari — tedarikçi borçları ve bakiyeler"
        text += "\n/odeme — ödeme kaydet, ör. /odeme GÜRMAR 5000"
        text += "\n/tedarikci — karar bekleyen tedarikçi soruları"
        text += "\n/recete — tabak ve kokteyl maliyetleri"
        text += "\n/receteekle — reçete gir veya güncelle"
        if sheets.is_enabled():
            text += (
                "\n/tablo — canlı Google Sheets bağlantısı"
                "\n/senkronize — tabloyu veritabanından yeniden kur"
            )
    if person.role is Role.admin:
        text += "\n/temizle — tüm kayıtları sil (geri alınamaz)"
    await update.message.reply_text(text)


async def rapor(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Dönem seçimi sorar; asıl raporu `rep:` callback'i üretir."""
    async with SessionLocal() as session:
        person = await svc.get_active_personnel(session, update.effective_user.id)
    if not person:
        await update.message.reply_text(UNAUTHORIZED)
        return
    if person.role not in {Role.admin, Role.manager}:
        await update.message.reply_text(ONLY_MANAGERS)
        return
    await update.message.reply_text(
        "Hangi dönemin raporunu istersiniz?",
        reply_markup=keyboards.report_period_kb(),
    )


async def _send_report(update: Update, context: ContextTypes.DEFAULT_TYPE, period: str) -> None:
    query = update.callback_query
    async with SessionLocal() as session:
        person = await svc.get_active_personnel(session, update.effective_user.id)
        if not person:
            await query.edit_message_text(UNAUTHORIZED)
            return
        if person.role not in {Role.admin, Role.manager}:
            await query.edit_message_text(ONLY_MANAGERS)
            return
        try:
            report = await rpt.build_report(session, period)
        except ValueError:
            await query.edit_message_text("Geçersiz dönem seçimi.")
            return

    await query.edit_message_text(rpt.summary_text(report))
    if not report.rows:
        return

    try:
        content = rpt.to_excel(report)
    except Exception:
        logger.exception("Excel üretilemedi")
        await query.message.reply_text(
            "Özet yukarıda; Excel dosyası oluşturulurken hata oluştu."
        )
        return

    await query.message.reply_document(
        document=BytesIO(content),
        filename=rpt.filename(report),
        caption=f"{report.label} — {report.count} kayıt, {rpt.money(report.total)}",
    )


async def muhasebe(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Ay seçimi sorar; paketi `acc:` / `accgo:` callback'leri üretir."""
    async with SessionLocal() as session:
        person = await svc.get_active_personnel(session, update.effective_user.id)
        if not person:
            await update.message.reply_text(UNAUTHORIZED)
            return
        if person.role not in {Role.admin, Role.manager}:
            await update.message.reply_text(ONLY_MANAGERS)
            return
        months = await bookkeeping.available_months(session)

    if not months:
        await update.message.reply_text(
            "Onaylanmış gider kaydı yok; paketlenecek belge bulunmuyor."
        )
        return

    await update.message.reply_text(
        "Hangi ayın muhasebe paketini istersiniz?\n"
        "Paket: belge görüntüleri tek PDF + gider Excel'i + manifest.",
        reply_markup=keyboards.bookkeeping_month_kb(months),
    )


def _parse_month(key: str) -> tuple[int, int]:
    year, month = key.split("-")
    return int(year), int(month)


async def _bookkeeping_choose(update: Update, key: str) -> None:
    """Ay seçildi: mükerrer şüphesi varsa önce onu sorar."""
    query = update.callback_query
    try:
        year, month = _parse_month(key)
    except ValueError:
        await query.edit_message_text("Geçersiz ay seçimi.")
        return

    async with SessionLocal() as session:
        person = await svc.get_active_personnel(session, update.effective_user.id)
        if not person or person.role not in {Role.admin, Role.manager}:
            await query.edit_message_text(ONLY_MANAGERS)
            return
        groups = await bookkeeping.duplicate_extras(session, year, month)

    if not groups:
        await _send_package(update, year, month, skip_duplicate_extras=False)
        return

    extras = sorted({rid for g in groups for rid in g.extra_ids})
    await query.edit_message_text(
        f"⚠️ Bu ayda {len(groups)} mükerrer şüphesi var: "
        f"{len(extras)} fazlalık fiş (#{', #'.join(str(i) for i in extras)}).\n\n"
        "Fazlalıkları çıkarırsam aynı fatura muhasebeye bir kez gider, ama "
        "yanlış kopyayı çıkarma riski var — hangisinin doğru olduğunu sistem "
        "bilmiyor.\n\nNe yapalım?",
        reply_markup=keyboards.bookkeeping_duplicate_kb(key),
    )


async def _send_package(
    update: Update, year: int, month: int, *, skip_duplicate_extras: bool
) -> None:
    query = update.callback_query
    await query.edit_message_text("Paket hazırlanıyor, bu biraz sürebilir…")

    async with SessionLocal() as session:
        person = await svc.get_active_personnel(session, update.effective_user.id)
        if not person or person.role not in {Role.admin, Role.manager}:
            await query.edit_message_text(ONLY_MANAGERS)
            return
        try:
            package = await bookkeeping.build_package(
                session, year, month, skip_duplicate_extras=skip_duplicate_extras
            )
        except Exception:
            logger.exception("Muhasebe paketi üretilemedi: %s-%s", year, month)
            await query.edit_message_text(
                "Paket hazırlanırken hata oluştu. Kayıtlara bakılması gerekiyor."
            )
            return

    if not package.report.rows:
        await query.edit_message_text(
            f"{package.label} ayında onaylanmış gider kaydı yok."
        )
        return

    await query.edit_message_text(bookkeeping.summary_text(package))

    await query.message.reply_document(
        document=BytesIO(package.excel),
        filename=package.excel_filename(),
        caption=f"{package.label} — gider tablosu ve manifest",
    )
    for part in package.parts:
        caption = f"{package.label} — belgeler"
        if part.total > 1:
            caption += f" (bölüm {part.label})"
        caption += f", {len(part.entries)} belge"
        await query.message.reply_document(
            document=BytesIO(part.pdf),
            filename=package.pdf_filename(part),
            caption=caption,
        )


AWAITING_INCOME = "awaiting_income"
AWAITING_INCOME_FIELD = "awaiting_income_field"

INCOME_FIELD_PROMPTS = {
    "report_date": (
        "📅 Z raporunun tarihini okuyamadım veya bu alanda güvenim düşük.\n"
        "Belgenin ÜZERİNDE yazan rapor tarihini yazın.\n"
        "Örnek: 09.09.2026\n\n"
        "Not: Fotoğrafın Telegram'a yüklendiği tarih kullanılmaz."
    ),
    "register_id": (
        "🏧 Kasa kimliği okunamadı. Hangi yazarkasaya ait?\n"
        "Örnek: KASA-1, KASA-2 veya cihazda kullandığınız kısa isim."
    ),
    "z_number": (
        "🧾 Z numarasını okuyamadım veya bu alanda güvenim düşük.\n"
        "Belgedeki Z No'yu yazın. Örnek: 0696"
    ),
    "gross_total": (
        "💰 Günlük ciroyu güvenle okuyamadım.\n"
        "Belgedeki KDV dahil GÜNLÜK toplamı yazın.\n"
        "Örnek: 15000,00\n"
        "Kümülatif/genel toplamı yazmayın."
    ),
}


async def gunsonu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Sıradaki fotoğrafın gün sonu raporu olduğunu işaretler.

    Tipi hâlâ **kullanıcı söylüyor**: bir gün sonu raporunu fiş sanmak günün
    cirosunu gider yazmak, bir fişi gün sonu sanmak da o günün cirosunu tek
    fişe indirmek demek. İkisi de sessiz ve pahalı.

    Değişen şey: `/gunsonu` demeyi unutmak artık sessizce gidere yazılmakla
    sonuçlanmıyor — gider okuması gün sonu raporunu tanıyıp reddediyor ve
    düzeltme düğmesi sunuyor (bkz. `_reclassify_to_income`).
    """
    async with SessionLocal() as session:
        person = await svc.get_active_personnel(session, update.effective_user.id)
    if not person:
        await update.message.reply_text(UNAUTHORIZED)
        return

    context.user_data[AWAITING_INCOME] = True
    await update.message.reply_text(
        "Gün sonu raporunun fotoğrafını gönderin.\n\n"
        "Yazarkasanızın hangi çıktısı olursa olsun kabul ediyorum: "
        "Z raporu, yönetici fişi, mali rapor, gün sonu bilgi fişi.\n"
        "Önemli olan başlığı değil, günün satış toplamını basıyor olması.\n\n"
        "Vazgeçmek için /iptal yazın."
    )


async def iptal(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Bekleyen gün sonu fotoğrafını veya eksik alan sorusunu temizler."""
    waiting_photo = context.user_data.pop(AWAITING_INCOME, None)
    waiting_field = context.user_data.pop(AWAITING_INCOME_FIELD, None)
    if waiting_photo or waiting_field:
        await update.message.reply_text(
            "Bekleyen gün sonu işlemi iptal edildi. Bundan sonraki fotoğraflar "
            "normal belge akışına döner."
        )
        return
    await update.message.reply_text("İptal edilecek bekleyen bir işlem yok.")


async def on_document_or_photo(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    tg_user = update.effective_user
    msg = update.message

    async with SessionLocal() as session:
        person = await svc.get_active_personnel(session, tg_user.id)
    if not person:
        await msg.reply_text(
            f"{UNAUTHORIZED}\n\nTelegram ID'niz: {tg_user.id}\n"
            "Yetki almak için bu numarayı yöneticiye iletin."
        )
        return

    person_id = person.id

    if context.user_data.get(AWAITING_INCOME_FIELD):
        await msg.reply_text(
            "Önce gün sonu raporu için sorduğum bilgiyi yazın "
            "veya /iptal ile bu tamamlamayı iptal edin."
        )
        return

    # İşaret **burada** tüketiliyor: akışın ilerisinde bir hata olsa bile
    # bayrak asılı kalmasın, yoksa kullanıcının bir sonraki fişi sessizce
    # ciro olarak okunur.
    if context.user_data.pop(AWAITING_INCOME, False):
        await _handle_income_document(update, context, person_id=person_id)
        return

    # Dosyayı indir — geçici ağ hatasında yeniden dener (bkz. app/bot/net.py).
    # Burada tek bir zaman aşımı iki fişi sessizce kaybettirmişti.
    try:
        content, mime_type = await net.download(msg)
    except net.TransferFailed:
        logger.exception("Belge indirilemedi")
        await msg.reply_text(
            "Belgeye ulaşamadım — Telegram'a bağlanırken sorun oldu ve "
            "birkaç deneme de yetmedi.\n\n"
            "**Fiş kaydedilmedi.** Lütfen aynı fotoğrafı tekrar gönderin; "
            "bu bir bağlantı sorunu, fişte değil."
        )
        return

    note = msg.caption

    # Kalite kontrolü (yalnızca görüntüde)
    if mime_type.startswith("image/"):
        report = quality.check_image(content)
        if not report.ok:
            await msg.reply_text(
                f"{report.reason}\nBelgeyi düz zeminde, tamamı kadrajda ve "
                "gölge olmadan yeniden çekin."
            )
            return

    await msg.reply_text("Fiş alındı, okunuyor…")

    async with SessionLocal() as session:
        person = await svc.get_active_personnel(session, tg_user.id)

        # Mükerrer kontrolü
        from app.services import duplicate

        dup = await svc.find_duplicate(
            session, duplicate.sha256(content), duplicate.perceptual_hash(content)
        )
        if dup and dup.file_sha256 == duplicate.sha256(content):
            await msg.reply_text(
                f"Bu dosya {settings.business_name} işletmesinde zaten kayıtlı (#{dup.id}). "
                "Yeni kayıt açılmadı. Yönetici panelinden mevcut belgeyi kontrol edebilir "
                "veya iptal edebilirsiniz."
            )
            return

        if dup:
            await msg.reply_text(
                f"{settings.business_name} içinde #{dup.id} belgesine görsel benzerlik var. "
                "Aynı dosya olmadığı için yüklemeyi sürdürüyorum; onay öncesinde karşılaştırın."
            )
        receipt = await svc.create_receipt(session, person, content, mime_type)

    # AI ekstraksiyonu (Sonnet 5 + Opus fallback)
    try:
        result = await _provider.extract(
            content=content, mime_type=mime_type, note=note
        )
    except Exception as exc:
        # Log the original provider error before best-effort failure persistence.
        logger.exception("Ekstraksiyon hatası")
        try:
            async with SessionLocal() as failure_session:
                failed_receipt = await failure_session.scalar(select(Receipt).where(Receipt.id == receipt.id)
                    .with_for_update())
                if failed_receipt is not None and failed_receipt.status not in {ReceiptStatus.cancelled, ReceiptStatus.rejected}:
                    old_status = failed_receipt.status
                    failed_receipt.status = ReceiptStatus.processing_failed
                    await svc.audit(
                        failure_session,
                        actor_id=person_id,
                        action="extraction_failed",
                        receipt_id=failed_receipt.id,
                        old={"status": old_status.value},
                        new={
                            "status": ReceiptStatus.processing_failed.value,
                            "error_type": type(exc).__name__,
                            "stage": "provider.extract",
                        },
                        source="telegram",
                    )
                    await failure_session.commit()
        except Exception:
            # A DB failure must not replace the original extraction diagnostic
            # or prevent the existing user-facing error response.
            logger.exception(
                "Ekstraksiyon hata durumu kaydedilemedi (fiş %s); "
                "asıl ekstraksiyon hatası yukarıda",
                receipt.id,
            )
        await msg.reply_text("Belge okunamadı, teknik bir hata oluştu. Tekrar deneyin.")
        return

    if dup:
        result.data.setdefault("warnings", []).append(
            f"{settings.business_name} içinde #{dup.id} belgesine görsel olarak benziyor; "
            "aynı dosya değil. Onaylamadan önce karşılaştırın."
        )

    # Gün sonu raporu: gider kaydı OLUŞTURULMUYOR. Kaydedilirse işletmenin o
    # günkü cirosu gider yazılır — `/gunsonu` demeyi unutmanın bedeli buydu.
    if result.data.get("document_type") == "z_report":
        await _offer_income_conversion(msg, receipt.id, result, person_id=person_id)
        return

    if not result.data.get("is_supported_document", False):
        warns = "; ".join(result.data.get("warnings", [])) or "Desteklenmeyen belge."
        # Durumu YAZIYORUZ: eskiden bu dal durumu güncellemeden dönüyordu ve
        # fiş `received`ta takılı kalıyordu — ne panelde görünüyor ne de
        # yeniden okuma listesinden çıkıyordu.
        await _mark_unread(receipt.id, result, status=ReceiptStatus.needs_information)
        await msg.reply_text(f"Bu belge işlenemedi: {warns}")
        return

    async with SessionLocal() as session:
        receipt = await session.get(Receipt, receipt.id)
        expense = await svc.apply_extraction(session, receipt, result)
        text = svc.summary_text(expense, result.confidence)
        text += svc.line_items_text(result.data)
        dup_text = svc.duplicate_notice(receipt.raw_extraction)
        status = receipt.status

    # Mükerrer şüphesi varsa uyarı en sonda, butonların hemen üstünde durur ve
    # klavyenin ilk satırı "aynı fiş, iptal et" olur: personelin en kolay
    # yapacağı şey doğru olan şey olsun.
    duplicate_suspected = bool(dup_text)
    if status == ReceiptStatus.needs_information:
        await msg.reply_text(
            text + dup_text + "\n\nÖdeme şeklini seçin:",
            reply_markup=keyboards.payment_method_kb(receipt.id, duplicate=duplicate_suspected),
        )
    else:
        await msg.reply_text(
            text + dup_text + "\n\nGöndermek için onaylayın:",
            reply_markup=keyboards.staff_confirm_kb(receipt.id, duplicate=duplicate_suspected),
        )


async def _mark_unread(
    receipt_id: int, result, *, status: ReceiptStatus
) -> None:
    """İşlenemeyen belgenin okuma çıktısını ve durumunu yazar.

    Okuma çıktısını saklamak boşa değil: panelde "neden işlenemedi" sorusunun
    tek cevabı `raw_extraction` içindeki uyarılar.
    """
    async with SessionLocal() as session:
        receipt = await session.scalar(select(Receipt).where(Receipt.id == receipt_id).with_for_update())
        if receipt is None or receipt.status in {ReceiptStatus.cancelled, ReceiptStatus.rejected}:
            return
        receipt.raw_extraction = result.data
        receipt.field_confidence = result.confidence
        receipt.model_used = result.model_used
        receipt.status = status
        await session.commit()


async def _offer_income_conversion(msg, receipt_id: int, result, *, person_id: int) -> None:
    """Gün sonu raporu tanındığında: gider yazma, düzeltme düğmesi sun."""
    await _mark_unread(receipt_id, result, status=ReceiptStatus.needs_information)
    async with SessionLocal() as session:
        await svc.audit(
            session,
            actor_id=person_id,
            action="detect_z_report",
            receipt_id=receipt_id,
            new={"warnings": [str(w) for w in (result.data.get("warnings") or [])]},
        )
        await session.commit()

    seen = "; ".join(str(w) for w in (result.data.get("warnings") or []))
    text = (
        "📊 Bu belge bir **gün sonu raporu** gibi görünüyor (Z raporu / "
        "yönetici fişi), gider belgesi değil.\n\n"
        "**Gider olarak kaydetmedim.** Kaydetsem bugünün cironuz gider "
        "yazılırdı.\n\n"
    )
    if seen:
        text += f"Okuduğum: {seen}\n\n"
    text += (
        "Gün sonu raporu olarak okumam için düğmeye basın. Gerçekten bir "
        "alış belgesiyse daha net bir fotoğraf gönderin."
    )
    await msg.reply_text(text, reply_markup=keyboards.z_report_offer_kb(receipt_id))


async def _download(msg) -> tuple[bytes, str]:
    """Tek indirme yolu — `net.download` yeniden denemeyi de yapıyor.

    Bu sarmalayıcı duruyor çünkü gelir akışı (`/gunsonu`) onu çağırıyor; iki
    yerde iki ayrı indirme mantığı, birinde yeniden deneme olup diğerinde
    olmaması demekti (tam olarak bu durumdaydık).
    """
    return await net.download(msg)


async def _prompt_income_missing_field(
    msg, context: ContextTypes.DEFAULT_TYPE, receipt_id: int
) -> None:
    """Eksik Z alanlarını kullanıcıya birer birer sor; AI'yi tekrar çağırma."""
    async with SessionLocal() as session:
        receipt = await session.get(Receipt, receipt_id)
        record = await session.scalar(
            select(DailyIncome).where(DailyIncome.receipt_id == receipt_id)
        )
        if receipt is None or record is None:
            context.user_data.pop(AWAITING_INCOME_FIELD, None)
            await msg.reply_text("Gün sonu kaydı bulunamadı.")
            return

        if not income.is_daily_report(receipt.raw_extraction or {}):
            context.user_data.pop(AWAITING_INCOME_FIELD, None)
            await msg.reply_text(
                "Belge geçerli bir gün sonu raporu olarak doğrulanamadı. "
                "Daha net bir fotoğrafla /gunsonu tekrar deneyin."
            )
            return

        missing = income.missing_required_fields(receipt, record)
        if not missing:
            context.user_data.pop(AWAITING_INCOME_FIELD, None)
            draft = income.IncomeDraft(
                income=record,
                warnings=[
                    *[str(w) for w in ((receipt.raw_extraction or {}).get("warnings") or [])],
                    *income.check_consistency(record),
                ],
                is_z_report=True,
                document_label=str(
                    (receipt.raw_extraction or {}).get("document_label") or ""
                ).strip() or None,
            )
            await msg.reply_text(
                "✅ Eksik kritik bilgiler tamamlandı.\n\n"
                + income.draft_text(draft)
                + "\n\nOnaya göndermek için:",
                reply_markup=keyboards.income_confirm_kb(receipt_id),
            )
            return

        field_name = missing[0]
        context.user_data[AWAITING_INCOME_FIELD] = {
            "receipt_id": receipt_id,
            "field": field_name,
        }

    await msg.reply_text(
        INCOME_FIELD_PROMPTS[field_name]
        + "\n\nVazgeçmek için /iptal yazın."
    )


async def on_income_missing_text(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Botun sorduğu eksik Z alanına verilen metin cevabını işle."""
    state = context.user_data.get(AWAITING_INCOME_FIELD)
    if not state:
        return

    msg = update.message
    receipt_id = int(state["receipt_id"])
    field_name = str(state["field"])

    async with SessionLocal() as session:
        person = await svc.get_active_personnel(session, update.effective_user.id)
        receipt = await session.get(Receipt, receipt_id)
        if person is None or receipt is None:
            context.user_data.pop(AWAITING_INCOME_FIELD, None)
            await msg.reply_text("Bekleyen kayıt bulunamadı.")
            return

        try:
            await income.complete_required_field(
                session, receipt, person, field_name, msg.text
            )
        except income.ReclassifyError as exc:
            await msg.reply_text(
                f"⚠️ {exc}\n\n{INCOME_FIELD_PROMPTS[field_name]}"
            )
            return

    await _prompt_income_missing_field(msg, context, receipt_id)


async def _handle_income_document(
    update: Update, context: ContextTypes.DEFAULT_TYPE, *, person_id: int
) -> None:
    """Gün sonu raporunu okuyup gelir taslağına çevirir."""
    msg = update.message
    try:
        content, mime_type = await _download(msg)
    except net.TransferFailed:
        logger.exception("Z raporu indirilemedi")
        await msg.reply_text(
            "Z raporuna ulaşamadım — Telegram'a bağlanırken sorun oldu.\n\n"
            "**Gün sonu kaydedilmedi.** /gunsonu yazıp fotoğrafı tekrar "
            "gönderin."
        )
        return

    if mime_type.startswith("image/"):
        report = quality.check_image(content)
        if not report.ok:
            await msg.reply_text(
                f"{report.reason}\nZ raporunu düz zeminde, tamamı kadrajda ve "
                "gölge olmadan yeniden çekin. Sonra tekrar /gunsonu yazın."
            )
            return

    await msg.reply_text("Gün sonu raporu alındı, okunuyor…")

    async with SessionLocal() as session:
        person = await session.get(Personnel, person_id)
        from app.services import duplicate
        existing = await svc.find_duplicate(session, duplicate.sha256(content), None)
        if existing:
            if existing.kind is ReceiptKind.expense:
                await msg.reply_text(
                    "Bu belge daha önce fiş olarak yüklenmiş. Yeni kayıt açmadan gün sonuna çevirebilirsiniz.",
                    reply_markup=keyboards.z_report_offer_kb(existing.id),
                )
            else:
                await msg.reply_text("Bu gün sonu belgesi zaten kayıtlı. Yeni bir gelir kaydı oluşturmadım.")
            return
        receipt = await income.create_receipt(session, person, content, mime_type)
        receipt_id = receipt.id

    try:
        result = await _provider.extract(
            content=content,
            mime_type=mime_type,
            note=msg.caption,
            profile=INCOME_PROFILE,
        )
    except Exception as exc:
        logger.exception("Gün sonu ekstraksiyonu başarısız")
        try:
            async with SessionLocal() as failed_session:
                failed = await failed_session.scalar(select(Receipt).where(Receipt.id == receipt_id).with_for_update())
                if failed is not None and failed.status not in {ReceiptStatus.cancelled, ReceiptStatus.rejected}:
                    previous = failed.status.value
                    failed.status = ReceiptStatus.processing_failed
                    await svc.audit(failed_session, actor_id=person_id, action="extraction_failed",
                        receipt_id=receipt_id, old={"status": previous},
                        new={"status": "processing_failed", "error_type": type(exc).__name__, "stage": "income.extract"})
                    await failed_session.commit()
        except Exception:
            logger.exception("Gün sonu hata durumu kaydedilemedi (belge %s)", receipt_id)
        await msg.reply_text(
            "Rapor okunamadı, teknik bir hata oluştu. Tekrar /gunsonu deneyin."
        )
        return

    async with SessionLocal() as session:
        receipt = await session.get(Receipt, receipt_id)
        draft = await income.apply_extraction(session, receipt, result)
        text = income.draft_text(draft)
        status = receipt.status

    if status == ReceiptStatus.pending_approval:
        await msg.reply_text(
            text + "\n\nOnaya göndermek için:",
            reply_markup=keyboards.income_confirm_kb(receipt_id),
        )
        return

    # Eksik/düşük güvenli alanları tekrar AI'ye göndermek yerine kullanıcıya
    # soruyoruz. Böylece maliyet artmaz ve upload tarihi gibi sahte fallback
    # üretmeyiz.
    await msg.reply_text(text)
    await _prompt_income_missing_field(msg, context, receipt_id)


async def _reclassify_to_income(update: Update, receipt_id: int) -> None:
    """"Bu bir gün sonu raporu" düğmesi (callback `toinc`).

    Yetki kuralı: yönetici/işletme sahibi her belgeyi çevirebilir; personel
    yalnızca **kendi yüklediği ve henüz onaylanmamış** belgeyi çevirebilir.
    Onaylı bir gideri personelin silebilmesi, bu düğmeyi gider silme yoluna
    çevirirdi.

    Okuma **önce**, silme **sonra**: okuma patlarsa hiçbir kayıt değişmez ve
    düğme yerinde kalır.
    """
    query = update.callback_query
    async with SessionLocal() as session:
        person = await svc.get_active_personnel(session, update.effective_user.id)
        if not person:
            await query.edit_message_text(UNAUTHORIZED)
            return
        receipt = await session.get(Receipt, receipt_id)
        if receipt is None:
            await query.edit_message_text("Kayıt bulunamadı.")
            return
        if receipt.kind is ReceiptKind.income:
            await query.edit_message_text(
                "Bu belge zaten gün sonu raporu olarak kayıtlı."
            )
            return

        is_manager = person.role in {Role.admin, Role.manager}
        owns_draft = (
            receipt.uploader_id == person.id
            and receipt.status is not ReceiptStatus.approved
        )
        if not (is_manager or owns_draft):
            await query.edit_message_text(ONLY_MANAGERS)
            return

        person_id = person.id
        stored = svc.stored_file(receipt)

    async with SessionLocal() as cache_session:
        cached = income.cached_z_result(await cache_session.get(Receipt, receipt_id))
    if stored is None and cached is None:
        await query.edit_message_text(
            "Belgenin dosyası diskte bulunamadı, gün sonu olarak okuyamıyorum.\n"
            "Raporu yeniden fotoğraflayıp /gunsonu ile gönderin."
        )
        return

    if cached is not None:
        result = cached
    else:
        content, mime_type = stored
    await query.edit_message_text("Gün sonu raporu olarak okunuyor…")

    try:
        if cached is None:
            result = await _provider.extract(
                content=content, mime_type=mime_type, note=None, profile=INCOME_PROFILE
            )
    except Exception:
        logger.exception("Gün sonu dönüştürmesinde okuma başarısız (fiş %s)", receipt_id)
        await query.message.reply_text(
            "Rapor okunamadı, teknik bir hata oluştu. **Hiçbir kayıt "
            "değişmedi**; tekrar deneyebilirsiniz.",
            reply_markup=keyboards.z_report_offer_kb(receipt_id),
        )
        return

    async with SessionLocal() as session:
        receipt = await session.get(Receipt, receipt_id)
        person = await session.get(Personnel, person_id)
        try:
            draft = await income.reclassify_as_income(session, receipt, person, result)
        except income.ReclassifyError as exc:
            await query.message.reply_text(str(exc))
            return
        text = income.draft_text(draft)
        status = receipt.status
        # Gider kaydı silindi: tabloda kalan satır artık var olmayan bir gideri
        # gösteriyor olurdu.
        note = await _sync_sheets(session, receipt_id)

    head = "✅ Belge gün sonu raporuna çevrildi, gider kaydı silindi.\n\n"
    if status == ReceiptStatus.pending_approval:
        await query.message.reply_text(
            head + text + "\n\nGün sonu kaydı için karar verin:" + note,
            reply_markup=(keyboards.income_decision_kb(receipt_id)
                          if person.role in {Role.admin, Role.manager}
                          else keyboards.income_confirm_kb(receipt_id)),
        )
        return

    await query.message.reply_text(
        head + text + "\n\nKritik alanlar (ciro/tarih) okunamadı; bu rapor "
        "onaya gönderilemez. Daha net bir fotoğrafla /gunsonu deneyin." + note
    )


async def _sync_sheets(session, receipt_id: int) -> str:
    """Fişi Google Sheets ile eşitler; onay mesajına eklenecek eki döner.

    Sheets hatası onayı geçersiz kılmaz — kayıt DB'de kesinleşmiştir. Kullanıcıya
    yalnızca tablonun geride kaldığı bildirilir.
    """
    if not sheets.is_enabled():
        return ""
    try:
        result = await sheets.sync_receipt(session, receipt_id)
    except sheets.SheetsError:
        return "\n\n⚠️ Google Sheets'e yazılamadı. Kayıt güvende; /senkronize ile tabloyu yenileyin."
    return {
        "yazıldı": "\n📗 Google Sheets'e işlendi.",
        "silindi": "\n📗 Google Sheets'ten kaldırıldı.",
    }.get(result, "")


async def tablo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Google Sheets kurulumunu doğrular ve tablo bağlantısını verir."""
    async with SessionLocal() as session:
        person = await svc.get_active_personnel(session, update.effective_user.id)
    if not person:
        await update.message.reply_text(UNAUTHORIZED)
        return
    if person.role not in {Role.admin, Role.manager}:
        await update.message.reply_text(ONLY_MANAGERS)
        return

    try:
        title = await sheets.check_connection()
    except sheets.SheetsError as exc:
        await update.message.reply_text(f"❌ Google Sheets bağlantısı yok.\n\n{exc}")
        return
    url = (
        "https://docs.google.com/spreadsheets/d/"
        f"{settings.google_spreadsheet_id}"
    )
    await update.message.reply_text(f"📗 Bağlı tablo: {title}\n{url}")


async def senkronize(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Tabloyu DB'deki tüm onaylı kayıtlarla baştan kurar."""
    async with SessionLocal() as session:
        person = await svc.get_active_personnel(session, update.effective_user.id)
        if not person:
            await update.message.reply_text(UNAUTHORIZED)
            return
        if person.role not in {Role.admin, Role.manager}:
            await update.message.reply_text(ONLY_MANAGERS)
            return

        await update.message.reply_text("Tablo yeniden kuruluyor…")
        try:
            count = await sheets.resync_all(session)
        except sheets.SheetsError as exc:
            await update.message.reply_text(f"❌ Senkron başarısız.\n\n{exc}")
            return
    await update.message.reply_text(f"✅ Tablo yenilendi — {count} onaylı kayıt yazıldı.")


async def temizle(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Tüm kayıtları silme — uyarı + onay butonu. Yalnızca admin."""
    async with SessionLocal() as session:
        person = await svc.get_active_personnel(session, update.effective_user.id)
        if not person:
            await update.message.reply_text(UNAUTHORIZED)
            return
        if person.role is not Role.admin:
            await update.message.reply_text(ONLY_ADMIN)
            return

        c = await purge.counts(session)

    if c.is_empty:
        await update.message.reply_text("Silinecek kayıt yok — veritabanı zaten boş.")
        return

    warning = (
        "⚠️ *TÜM KAYITLAR SİLİNECEK*\n\n"
        f"• {c.receipts} fiş\n"
        f"• {c.expenses} gider kaydı\n"
        "• Diskteki fiş görüntüleri\n"
    )
    if sheets.is_enabled():
        warning += "• Google Sheets satırları\n"
    warning += (
        "\nPersonel, kategoriler ve denetim kaydı korunur.\n\n"
        "*Bu işlem geri alınamaz.*"
    )
    await update.message.reply_text(
        warning, parse_mode="Markdown", reply_markup=keyboards.purge_confirm_kb(c.receipts)
    )


async def _do_purge(update: Update, expected: int) -> None:
    query = update.callback_query
    async with SessionLocal() as session:
        person = await svc.get_active_personnel(session, update.effective_user.id)
        if not person:
            await query.edit_message_text(UNAUTHORIZED)
            return
        if person.role is not Role.admin:
            await query.edit_message_text(ONLY_ADMIN)
            return

        # Onay ekranı gösterildikten sonra yeni fiş geldiyse silme
        current = await purge.counts(session)
        if current.receipts != expected:
            await query.edit_message_text(
                "İşlem iptal edildi: onay beklerken kayıt sayısı değişti "
                f"({expected} → {current.receipts}). /temizle ile tekrar deneyin."
            )
            return

        await query.edit_message_text("Siliniyor…")
        result = await purge.purge_all(session, person)

    text = (
        "🗑 Silindi.\n\n"
        f"• {result.receipts} fiş\n"
        f"• {result.expenses} gider kaydı\n"
        f"• {result.files_deleted} görüntü dosyası"
    )
    if result.files_failed:
        text += f" ({result.files_failed} dosya silinemedi)"
    if result.sheets_cleared:
        text += "\n• Google Sheets boşaltıldı"
    elif result.sheets_error:
        text += f"\n\n⚠️ Google Sheets temizlenemedi: {result.sheets_error}"
    await query.edit_message_text(text)


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    parts = query.data.split(":")
    action = parts[0]

    # Bu callback'lerde parts[1] fiş id'si değil — int ayrıştırmasından önce ele al
    if action == "rep":
        await _send_report(update, context, parts[1])
        return
    if action == "acc":
        await _bookkeeping_choose(update, parts[1])
        return
    if action == "accgo":
        await _send_package(
            update, *_parse_month(parts[1]), skip_duplicate_extras=parts[2] == "1"
        )
        return
    if action == "purge":
        await _do_purge(update, int(parts[1]))
        return
    if action == "purgeno":
        await query.edit_message_text("İptal edildi. Hiçbir kayıt silinmedi.")
        return
    if action == "mrg":
        # parts[1] öneri id'si — fiş id'si değil
        await _decide_merge(update, int(parts[1]), accept=parts[2] == "1")
        return
    if action == "toinc":
        # Ayrı ele alınıyor: AI okuması saniyeler sürüyor, aşağıdaki ortak blok
        # bu süre boyunca DB oturumunu açık tutardı.
        await _reclassify_to_income(update, int(parts[1]))
        return

    receipt_id = int(parts[1])

    async with SessionLocal() as session:
        person = await svc.get_active_personnel(session, update.effective_user.id)
        if not person:
            await query.edit_message_text(UNAUTHORIZED)
            return
        receipt = await session.get(Receipt, receipt_id)
        if not receipt:
            await query.edit_message_text("Kayıt bulunamadı.")
            return

        # Old Telegram buttons remain clickable after reclassification.
        expense_actions = {"pay", "submit", "approve", "reject", "edit", "medit"}
        income_actions = {"incsub", "inccan", "incok", "incno"}
        if ((action in expense_actions and receipt.kind is ReceiptKind.income)
                or (action in income_actions and receipt.kind is not ReceiptKind.income)):
            await query.edit_message_text("Belgenin türü değişti; güncel kayıt üzerinden işlem yapın.")
            return
        if action == "incsub" and receipt.status is not ReceiptStatus.pending_approval:
            await query.edit_message_text("Bu gün sonu raporu onaya hazır değil.")
            return

        if action == "pay":
            method = PaymentMethod(parts[2])
            await svc.set_payment_method(session, receipt, method)
            mgrs = await svc.managers(session)
            await query.edit_message_text("Kayıt yönetici onayına gönderildi.")
            await _notify_managers(context, session, receipt, mgrs)

        elif action == "submit":
            receipt.status = ReceiptStatus.pending_approval
            await session.commit()
            mgrs = await svc.managers(session)
            await query.edit_message_text("Kayıt yönetici onayına gönderildi.")
            await _notify_managers(context, session, receipt, mgrs)

        elif action == "cancel":
            receipt.status = ReceiptStatus.cancelled
            await session.commit()
            await query.edit_message_text("Taslak iptal edildi.")

        elif action == "approve":
            # Rol kontrolü: aktif personel olmak yetmez, yoksa personel kendi
            # fişini onaylayabilir.
            if person.role not in {Role.admin, Role.manager}:
                await query.edit_message_text(ONLY_MANAGERS)
                return
            try:
                await svc.approve(session, receipt, person)
            except svc.EditError as exc:
                await query.edit_message_text(str(exc))
                return
            note = await _sync_sheets(session, receipt_id)
            await query.edit_message_text("✅ Gider onaylandı ve kesinleşti." + note)
            await _notify_uploader(context, session, receipt, "Fişiniz onaylandı. ✅")

        elif action == "reject":
            if person.role not in {Role.admin, Role.manager}:
                await query.edit_message_text(ONLY_MANAGERS)
                return
            await svc.reject(session, receipt, person)
            # Daha önce onaylanıp tabloya yazılmışsa satırı geri al
            note = await _sync_sheets(session, receipt_id)
            await query.edit_message_text("❌ Gider reddedildi." + note)
            await _notify_uploader(context, session, receipt, "Fişiniz reddedildi. ❌")

        elif action == "incsub":
            receipt.status = ReceiptStatus.pending_approval
            await session.commit()
            mgrs = await svc.managers(session)
            await query.edit_message_text("Gün sonu raporu yönetici onayına gönderildi.")
            await _notify_managers_income(context, session, receipt, mgrs)

        elif action == "inccan":
            receipt.status = ReceiptStatus.cancelled
            await svc.audit(
                session, actor_id=person.id, action="cancel_income",
                receipt_id=receipt.id,
            )
            await session.commit()
            await query.edit_message_text("Gün sonu raporu iptal edildi.")

        elif action == "incok":
            if person.role not in {Role.admin, Role.manager}:
                await query.edit_message_text(ONLY_MANAGERS)
                return
            try:
                record = await income.approve(session, receipt, person)
            except income.ReclassifyError as exc:
                await query.edit_message_text(str(exc))
                return
            # Ciro Google Sheets'e yazılmıyor: tablonun sütun düzeni gider
            # satırı için kurulu, gelir satırı oraya sığmıyor. Karıştırmak
            # tablodaki toplamı anlamsız yapardı.
            await query.edit_message_text(
                "✅ Gün sonu onaylandı: "
                + rpt.money(record.gross_total if record else None)
            )
            await _notify_uploader(
                context, session, receipt, "Gün sonu raporunuz onaylandı. ✅"
            )

        elif action == "incno":
            if person.role not in {Role.admin, Role.manager}:
                await query.edit_message_text(ONLY_MANAGERS)
                return
            await svc.reject(session, receipt, person)
            await query.edit_message_text("❌ Gün sonu raporu reddedildi.")
            await _notify_uploader(
                context, session, receipt, "Gün sonu raporunuz reddedildi. ❌"
            )

        elif action in {"edit", "medit"}:
            # TODO: alan bazlı düzeltme akışı (conversation) — v1.1
            await query.edit_message_text(
                "Düzeltme akışı henüz eklenmedi (yol haritasında)."
            )


async def _decide_merge(update: Update, suggestion_id: int, *, accept: bool) -> None:
    """Yöneticinin 'aynı firma mı?' kararını uygular."""
    query = update.callback_query
    async with SessionLocal() as session:
        person = await svc.get_active_personnel(session, update.effective_user.id)
        if not person:
            await query.edit_message_text(UNAUTHORIZED)
            return
        if person.role not in {Role.admin, Role.manager}:
            await query.edit_message_text(ONLY_MANAGERS)
            return

        suggestion = await session.get(SupplierMergeSuggestion, suggestion_id)
        if suggestion is None:
            await query.edit_message_text("Tedarikçi önerisi bulunamadı.")
            return
        if suggestion.status is not MergeStatus.pending:
            # İki yönetici aynı anda basmış olabilir; ikincisi sessizce ezmesin.
            await query.edit_message_text(
                "Bu tedarikçi sorusu daha önce karara bağlanmış."
            )
            return

        if accept:
            try:
                target, source_name = await registry.accept_merge(session, suggestion, person)
            except ValueError as exc:
                await query.edit_message_text(str(exc))
                return
            text = f"🔗 Birleştirildi: “{source_name}” → “{target.name}”"
        else:
            await registry.reject_merge(session, suggestion, person)
            text = "🔀 Ayrı firma olarak tutuldu. Bu çift bir daha sorulmayacak."

    # Onay butonları duruyor olabilir; yalnızca klavyeyi kaldırıp not düşüyoruz.
    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except Exception:  # noqa: BLE001
        pass
    await query.message.reply_text(text)


async def _merge_question(session, receipt_id: int) -> tuple[str, int | None]:
    """Bekleyen tedarikçi önerisi varsa mesaja eklenecek metni üretir."""
    suggestion = await registry.pending_suggestion(session, receipt_id)
    if suggestion is None:
        return "", None
    source = await session.get(Supplier, suggestion.source_supplier_id)
    candidate = await session.get(Supplier, suggestion.candidate_supplier_id)
    if source is None or candidate is None:
        return "", None
    percent = round(float(suggestion.score) * 100)
    return (
        "\n\n🔗 Tedarikçi kontrolü\n"
        f"“{source.name}” adı, kayıtlı “{candidate.name}” ile %{percent} benziyor.\n"
        "Aynı firma mı?"
    ), suggestion.id


async def _notify_managers(context, session, receipt, managers) -> None:
    expense = await session.scalar(
        select(ExpenseRecord).where(ExpenseRecord.receipt_id == receipt.id)
    )
    uploader = receipt.uploader
    merge_text, suggestion_id = await _merge_question(session, receipt.id)
    text = (
        "🧾 Yeni gider kaydı\n\n"
        f"Personel: {uploader.name}\n" + svc.summary_text(expense)
        + svc.duplicate_notice(receipt.raw_extraction) + merge_text
    )
    for m in managers:
        try:
            await context.bot.send_message(
                chat_id=m.telegram_user_id,
                text=text,
                reply_markup=keyboards.manager_review_kb(receipt.id, suggestion_id),
            )
        except Exception:  # noqa: BLE001
            logger.warning("Yöneticiye mesaj gönderilemedi: %s", m.telegram_user_id)


async def _notify_managers_income(context, session, receipt, managers) -> None:
    record = await session.scalar(
        select(DailyIncome).where(DailyIncome.receipt_id == receipt.id)
    )
    if record is None:
        return
    draft = income.IncomeDraft(
        income=record, warnings=income.check_consistency(record)
    )
    text = f"💰 Yeni gün sonu raporu\n\nPersonel: {receipt.uploader.name}\n\n" + (
        income.draft_text(draft)
    )
    for m in managers:
        try:
            await context.bot.send_message(
                chat_id=m.telegram_user_id,
                text=text,
                reply_markup=keyboards.income_decision_kb(receipt.id),
            )
        except Exception:  # noqa: BLE001
            logger.warning("Yöneticiye mesaj gönderilemedi: %s", m.telegram_user_id)


async def _notify_uploader(context, session, receipt, text) -> None:
    uploader = receipt.uploader
    try:
        await context.bot.send_message(chat_id=uploader.telegram_user_id, text=text)
    except Exception:  # noqa: BLE001
        logger.warning("Personele mesaj gönderilemedi")


def _supplier_choice_text(query: str, match) -> str:
    """Tedarikçi seçilemedi — tahmin etmek yerine adayları yaz.

    Yanlış tedarikçiye girilen ödeme **iki** bakiyeyi bozar (birinde eksik,
    diğerinde fazla) ve fark edilmesi aylar sürer. Bu yüzden belirsizlikte
    hiçbir şey kaydedilmiyor.
    """
    if not match.candidates:
        return (
            f"'{query}' ile eşleşen tedarikçi bulunamadı.\n"
            "Tam adı panelden Tedarikçiler sekmesinde görebilirsiniz."
        )
    lines = [f"'{query}' birden fazla tedarikçiyle eşleşiyor — hangisi?"]
    for supplier in match.candidates:
        lines.append(f"  • {supplier.name}")
    lines.append("\nDaha uzun yazın, ör. adın ilk iki kelimesi.")
    return "\n".join(lines)


async def cari(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Cari durum: `/cari` (tümü) ya da `/cari <tedarikçi>` (tek ekstre)."""
    async with SessionLocal() as session:
        person = await svc.get_active_personnel(session, update.effective_user.id)
        if not person:
            await update.message.reply_text(UNAUTHORIZED)
            return
        if person.role not in {Role.admin, Role.manager}:
            await update.message.reply_text(ONLY_MANAGERS)
            return

        query = " ".join(context.args or []).strip()
        if not query:
            summary = await ledger.summary(session)
            await update.message.reply_text(
                ledger.summary_text(summary), parse_mode="Markdown"
            )
            return

        try:
            match = await ledger.find_supplier(session, query)
        except ValueError as exc:
            await update.message.reply_text(str(exc))
            return

        if match.exact is None:
            await update.message.reply_text(_supplier_choice_text(query, match))
            return

        balance, _purchases, payments = await ledger.detail(session, match.exact.id)
        text = ledger.balance_text(balance)
        if payments:
            text += "\n\nSon ödemeler:"
            for row in payments[:5]:
                gun = f"{row.paid_on:%d.%m.%Y}" if row.paid_on else "?"
                text += f"\n  {gun} — {rpt.money(row.amount)}"
        await update.message.reply_text(text, parse_mode="Markdown")


async def odeme(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Tedarikçiye yapılan ödemeyi kaydeder.

        /odeme GÜRMAR 5000
        /odeme GÜRMAR 5000 12.08.2026

    Tek satır olması bilinçli: bu modülün gerçek riski kod değil, **ödemeyi
    girme alışkanlığı**. Adım adım soran bir akış akşam servisinde terk edilir
    ve girilmeyen ödeme bakiyeyi yanlış ama güvenilir görünümlü yapar.
    """
    async with SessionLocal() as session:
        person = await svc.get_active_personnel(session, update.effective_user.id)
        if not person:
            await update.message.reply_text(UNAUTHORIZED)
            return
        if person.role not in {Role.admin, Role.manager}:
            await update.message.reply_text(ONLY_MANAGERS)
            return

        args = list(context.args or [])
        if len(args) < 2:
            await update.message.reply_text(
                "Kullanım: /odeme <tedarikçi> <tutar> [tarih]\n"
                "Örnek: /odeme GÜRMAR 5000\n"
                "Örnek: /odeme GÜRMAR 5000 12.08.2026\n\n"
                "Bakiyeler için: /cari"
            )
            return

        # Son parça tarih gibi görünüyorsa tarih say, değilse adın parçası.
        gun = None
        if len(args) >= 3 and any(ch in args[-1] for ch in ".-/"):
            gun = args[-1]
            args = args[:-1]

        amount_text = args[-1]
        name = " ".join(args[:-1]).strip()

        try:
            match = await ledger.find_supplier(session, name)
        except ValueError as exc:
            await update.message.reply_text(str(exc))
            return
        if match.exact is None:
            await update.message.reply_text(_supplier_choice_text(name, match))
            return

        try:
            await ledger.add_payment(
                session,
                supplier_id=match.exact.id,
                amount=amount_text,
                actor=person,
                paid_on=gun,
            )
        except ValueError as exc:
            await update.message.reply_text(f"Ödeme kaydedilmedi: {exc}")
            return

        balance, _purchases, _payments = await ledger.detail(session, match.exact.id)
        await update.message.reply_text(
            "Ödeme kaydedildi.\n\n" + ledger.balance_text(balance),
            parse_mode="Markdown",
        )


async def tedarikci(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Karar bekleyen tedarikçi sorularını listeler.

    Neden ayrı komut: birleştirme düğmeleri normalde yeni fişin onay mesajında
    çıkıyor. Geriye dönük doldurmadan (`scripts/backfill_suppliers.py`) gelen
    sorular ise hiçbir mesaja bağlı değil — bu komut olmasa karara
    bağlanamazlardı.
    """
    async with SessionLocal() as session:
        person = await svc.get_active_personnel(session, update.effective_user.id)
        if not person:
            await update.message.reply_text(UNAUTHORIZED)
            return
        if person.role not in {Role.admin, Role.manager}:
            await update.message.reply_text(ONLY_MANAGERS)
            return

        pending = (
            await session.scalars(
                select(SupplierMergeSuggestion)
                .where(SupplierMergeSuggestion.status == MergeStatus.pending)
                .order_by(SupplierMergeSuggestion.score.desc())
            )
        ).all()

        if not pending:
            await update.message.reply_text(
                "Karar bekleyen tedarikçi sorusu yok. ✅"
            )
            return

        await update.message.reply_text(
            f"{len(pending)} tedarikçi sorusu karar bekliyor:"
        )
        for suggestion in pending:
            source = await session.get(Supplier, suggestion.source_supplier_id)
            candidate = await session.get(Supplier, suggestion.candidate_supplier_id)
            if source is None or candidate is None:
                continue
            percent = round(float(suggestion.score) * 100)
            await update.message.reply_text(
                f"🔗 %{percent} benzerlik\n\n"
                f"A: {source.name}\n"
                f"B: {candidate.name}\n\n"
                "Aynı firma mı?",
                reply_markup=keyboards.merge_only_kb(suggestion.id),
            )


RECIPE_HELP = (
    "Reçete eklemek için /receteekle komutunun altına satır satır yazın:\n\n"
    "<code>/receteekle\n"
    "Menemen | 4 porsiyon | menü 180\n"
    "yumurta | 6 adet\n"
    "domates | 400 gr | fire 10\n"
    "yeşil biber | 150 gr</code>\n\n"
    "• İlk satır reçete adı; <code>tip: kokteyl</code> ya da "
    "<code>tip: hazırlık</code> yazılabilir.\n"
    "• <code>fire 10</code> zayiat yüzdesi (kabuk, kayıp).\n"
    "• Aynı adı yeniden gönderirseniz reçete güncellenir."
)


async def recete(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Reçetelerin porsiyon maliyetini listeler (tüm zamanların ortalamasıyla)."""
    async with SessionLocal() as session:
        person = await svc.get_active_personnel(session, update.effective_user.id)
        if not person:
            await update.message.reply_text(UNAUTHORIZED)
            return
        if person.role not in {Role.admin, Role.manager}:
            await update.message.reply_text(ONLY_MANAGERS)
            return

        costs = await costing.cost_all(session, include_prep=True)

    if not costs:
        await update.message.reply_text(
            "Henüz reçete yok.\n\n" + RECIPE_HELP, parse_mode="HTML"
        )
        return

    lines = ["🍽 Porsiyon maliyetleri (tüm zamanların ortalaması)", ""]
    for item in costs:
        if item.complete:
            lines.append(
                f"• {item.name} — {rpt.money(item.per_portion_excl)} "
                f"(KDV dahil {rpt.money(item.per_portion_incl)})"
            )
            fc = item.food_cost_percent()
            if fc is not None:
                # Tabanı yazmak şart: menü fiyatı KDV dahil saklanıyor, bu
                # yüzde ise KDV hariç maliyet / KDV hariç fiyat.
                lines.append(f"    food cost %{fc} (KDV hariç taban)")
        else:
            lines.append(f"• {item.name} — ⚠️ maliyet eksik")
            for problem in item.problems[:3]:
                lines.append(f"    {problem}")

    lines += ["", "Ayrıntı ve dönem seçimi: panelin Reçeteler sekmesi."]
    await update.message.reply_text("\n".join(lines))


async def receteekle(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Çok satırlı metinden reçete oluşturur/günceller."""
    async with SessionLocal() as session:
        person = await svc.get_active_personnel(session, update.effective_user.id)
        if not person:
            await update.message.reply_text(UNAUTHORIZED)
            return
        if person.role not in {Role.admin, Role.manager}:
            await update.message.reply_text(ONLY_MANAGERS)
            return

        # Komut satırının kendisi atılır, kalanı reçete metnidir.
        raw = update.message.text or ""
        body = raw.split("\n", 1)[1] if "\n" in raw else ""
        if not body.strip():
            await update.message.reply_text(RECIPE_HELP, parse_mode="HTML")
            return

        parsed = recipe_input.parse(body)
        if parsed.errors:
            await update.message.reply_text(
                "Reçete kaydedilmedi:\n\n"
                + "\n".join(f"• {error}" for error in parsed.errors)
            )
            return

        recipe, unmatched = await recipe_input.save(session, parsed)
        await svc.audit(
            session,
            actor_id=person.id,
            action="recipe_save",
            new={"recipe": recipe.name, "items": len(parsed.items)},
        )
        await session.commit()

        result = await costing.cost(session, recipe)

    text = [f"✅ “{recipe.name}” kaydedildi ({len(parsed.items)} malzeme)."]
    if unmatched:
        text += [
            "",
            "⚠️ Şu malzemeler ürün kartıyla eşleşmedi, maliyete girmiyor:",
        ]
        text += [f"• {name}" for name in unmatched]
        text += [
            "",
            "Bu ürünlerden en az bir fiş girildiğinde otomatik eşleşecekler.",
        ]

    if result.complete:
        text += [
            "",
            f"Porsiyon maliyeti: {rpt.money(result.per_portion_excl)} (KDV hariç)",
            f"                   {rpt.money(result.per_portion_incl)} (KDV dahil)",
        ]
        if result.menu_price_incl is not None:
            text += [
                f"Menü fiyatı:       {rpt.money(result.menu_price_incl)} (KDV dahil)",
                f"                   {rpt.money(result.menu_price_excl)} (KDV hariç)",
            ]
        fc = result.food_cost_percent()
        if fc is not None:
            # Aynı taban karşılaştırılıyor: KDV hariç maliyet / KDV hariç fiyat.
            text.append(f"Food cost: %{fc} (KDV hariç maliyet / KDV hariç fiyat)")
    else:
        text += ["", "⚠️ Maliyet henüz tam hesaplanamıyor:"]
        text += [f"• {problem}" for problem in result.problems[:5]]

    await update.message.reply_text("\n".join(text))


async def on_error(update, context) -> None:
    """Yakalanmayan her istisna buraya düşer.

    Bunun kaydı yoktu ve sonucu şuydu: 2 Eylül'de indirme zaman aşımına
    uğradığında python-telegram-bot "No error handlers are registered" yazıp
    istisnayı yuttu, kullanıcı **hiçbir cevap almadı**. Fişini gönderip
    sessizlikle karşılaşan biri, sistemin çalıştığını mı sanacağını yoksa
    tekrar mı göndereceğini bilemez.

    Kullanıcıya teknik ayrıntı verilmiyor (yığın izi kimseye yardım etmez) ama
    **iki şey mutlaka söyleniyor**: kaydın oluşmadığı ve ne yapması gerektiği.
    """
    logger.exception(
        "Yakalanmayan handler hatası", exc_info=context.error
    )

    message = getattr(update, "effective_message", None)
    if message is None:
        return  # bildirim gönderilecek bir sohbet yok (ör. callback dışı olay)

    try:
        await message.reply_text(
            "Beklenmeyen bir hata oldu ve işlem yarıda kaldı.\n\n"
            "**Kayıt oluşmadıysa** tekrar göndermeniz gerekiyor. Sorun "
            "tekrarlarsa panelden kontrol edin: kayıt görünüyorsa gitmiştir."
        )
    except Exception:
        # Bildirimin kendisi de patlayabilir (ağ hâlâ bozuksa). Sessiz kalmak
        # burada kabul edilebilir; log satırı zaten yazıldı.
        logger.warning("Hata bildirimi kullanıcıya iletilemedi")


def register(application) -> None:
    application.add_error_handler(on_error)
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("rapor", rapor))
    application.add_handler(CommandHandler("muhasebe", muhasebe))
    application.add_handler(CommandHandler("gunsonu", gunsonu))
    application.add_handler(CommandHandler("iptal", iptal))
    application.add_handler(CommandHandler("cari", cari))
    application.add_handler(CommandHandler("odeme", odeme))
    application.add_handler(CommandHandler("tedarikci", tedarikci))
    application.add_handler(CommandHandler("recete", recete))
    application.add_handler(CommandHandler("receteekle", receteekle))
    application.add_handler(CommandHandler("tablo", tablo))
    application.add_handler(CommandHandler("senkronize", senkronize))
    application.add_handler(CommandHandler("temizle", temizle))
    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, on_income_missing_text)
    )
    application.add_handler(
        MessageHandler(filters.PHOTO | filters.Document.ALL, on_document_or_photo)
    )
    application.add_handler(CallbackQueryHandler(on_callback))
