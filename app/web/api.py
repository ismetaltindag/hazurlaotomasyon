"""Panel JSON API — modülden bağımsız okuma katmanı.

Sayfa kabuğu veriye hep buradan ulaşır. Yeni modül (cari, ürün kartı, reçete)
geldiğinde buraya bir endpoint eklenir; HTML ve JS'in şekli değişmez. Panelin
iki kez yazılmaması bu ayrımla sağlanıyor.

Para alanları **iki biçimde** gider: `value` (grafik çizmek için sayı) ve
`text` (ekranda göstermek için TR biçimli metin). Böylece tarayıcının yerel
ayarı tutarı bozamaz ve JS tarafında ondalık ayracı tahmini yapılmaz.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.enums import (
    DocumentType,
    MergeStatus,
    PaymentMethod,
    ReceiptKind,
    ReceiptStatus,
    RecipeType,
)
from app.db.models import (
    AuditLog,
    Category,
    DailyIncome,
    ExpenseRecord,
    LineItem,
    Personnel,
    Product,
    Receipt,
    Recipe,
    RecipeItem,
    Supplier,
    SupplierAlias,
    SupplierMergeSuggestion,
)
from app.services import archive as archive_service
from app.services import curation as curation_service
from app.services import health as health_service
from app.services import income as income_service
from app.services import pricing
from app.services import recipe as recipe_costing
from app.services import report as rpt
from app.services import units

ZERO = Decimal("0.00")

# Grafikte gösterilecek tedarikçi sayısı; kalanı "Diğer"e katlanır.
TOP_SUPPLIERS = 8
# Kayıt tablosuna basılacak azami satır. Aşılırsa arayüzde açıkça söylenir —
# sessizce kesmek "hepsi bu" izlenimi verirdi.
ROW_LIMIT = 500

# Ödeme yöntemi -> kategorik renk yuvası. **Sıraya göre değil, varlığa göre**
# sabit: dönem değişip Nakit ikinci sıraya düşse de rengi değişmez. Etiketler
# report.PAYMENT_TR ile birebir aynı olmalı.
PAYMENT_SLOTS: dict[str, int] = {
    "Nakit": 1,
    "İşletme kartı": 2,
    "Kişisel kart": 3,
    "Havale/EFT": 4,
    "Veresiye": 5,
    "Ödenmedi": 6,
    "Diğer": 7,
    "Belirsiz": 8,
}


def _money(value: Decimal | None, *, dash: bool = False) -> dict:
    """Tutarı (sayı, TR metin) çiftine çevirir. `dash` ise None -> '—'."""
    if value is None and dash:
        return {"value": None, "text": "—"}
    amount = value if value is not None else ZERO
    return {"value": float(amount), "text": rpt.money(amount)}


def _groups(rows: list[tuple[str, int, Decimal]], *, with_slots: bool = False) -> list[dict]:
    total = sum((amount for _, _, amount in rows), ZERO)
    items = []
    for label, count, amount in rows:
        item: dict = {
            "label": label,
            "count": count,
            "amount": _money(amount),
            "share": float(amount / total * 100) if total else 0.0,
        }
        if with_slots:
            # Tanımsız bir etiket gelirse son yuvaya düşer; renk üretmiyoruz.
            item["slot"] = PAYMENT_SLOTS.get(label, 8)
        items.append(item)
    return items


def _fold_tail(
    rows: list[tuple[str, int, Decimal]], limit: int
) -> tuple[list[tuple[str, int, Decimal]], int]:
    """İlk `limit` satırı bırakır, kalanı tek 'Diğer' satırına toplar."""
    if len(rows) <= limit:
        return rows, 0
    head, tail = rows[:limit], rows[limit:]
    folded = (
        f"Diğer ({len(tail)} tedarikçi)",
        sum(count for _, count, _ in tail),
        sum((amount for _, _, amount in tail), ZERO),
    )
    return head + [folded], len(tail)


async def build_suppliers(session: AsyncSession, period_key: str) -> dict:
    """Tedarikçi sekmesi — dönem harcaması + kimlik bilgileri + bekleyen sorular.

    Tutarlar `report`'tan geliyor (onaylı kayıtlar, dönem sınırları aynı);
    kimlik alanları `suppliers` tablosundan. Böylece Giderler sekmesindeki
    tedarikçi kırılımıyla bu sekme birbirini tutmak zorunda.
    """
    report = await rpt.build_report(session, period_key)

    totals: dict[int | None, dict] = {}
    for row in report.rows:
        slot = totals.setdefault(
            row.supplier_id, {"count": 0, "amount": ZERO, "name": row.supplier}
        )
        slot["count"] += 1
        slot["amount"] += row.total

    linked_ids = [sid for sid in totals if sid is not None]
    suppliers = {
        s.id: s
        for s in (
            await session.scalars(select(Supplier).where(Supplier.id.in_(linked_ids)))
        ).all()
    } if linked_ids else {}

    alias_counts = dict(
        (
            await session.execute(
                select(SupplierAlias.supplier_id, func.count(SupplierAlias.id))
                .where(SupplierAlias.supplier_id.in_(linked_ids))
                .group_by(SupplierAlias.supplier_id)
            )
        ).all()
    ) if linked_ids else {}

    grand_total = report.total
    items = []
    for supplier_id, slot in totals.items():
        supplier = suppliers.get(supplier_id) if supplier_id else None
        items.append(
            {
                "id": supplier_id,
                "name": slot["name"],
                "tax_number": supplier.tax_number if supplier else None,
                "aliases": alias_counts.get(supplier_id, 0),
                "linked": supplier_id is not None,
                "count": slot["count"],
                "amount": _money(slot["amount"]),
                "share": float(slot["amount"] / grand_total * 100) if grand_total else 0.0,
            }
        )
    items.sort(key=lambda item: item["amount"]["value"], reverse=True)

    # Bekleyen birleştirme soruları — dönemden bağımsız, karar bekliyorlar.
    pending = []
    rows = (
        await session.execute(
            select(SupplierMergeSuggestion).where(
                SupplierMergeSuggestion.status == MergeStatus.pending
            )
        )
    ).scalars().all()
    for suggestion in rows:
        source = await session.get(Supplier, suggestion.source_supplier_id)
        candidate = await session.get(Supplier, suggestion.candidate_supplier_id)
        if source is None or candidate is None:
            continue
        pending.append(
            {
                "id": suggestion.id,
                "source": source.name,
                "candidate": candidate.name,
                "score": round(float(suggestion.score) * 100),
            }
        )

    return {
        "period": {"key": report.period_key, "label": report.label},
        "items": items,
        "total": _money(report.total),
        "unlinked": sum(1 for item in items if not item["linked"]),
        "pending_merges": pending,
    }


async def build_products(session: AsyncSession, period_key: str) -> dict:
    """Ürün sekmesi — dönem birim fiyatı, alış sayısı, toplam harcama."""
    start, end, label = rpt.period_range(period_key)
    prices = await pricing.price_list(session, start=start, end=end)

    items = [
        {
            "id": price.product_id,
            "name": price.name,
            "unit": price.unit,
            "price": (
                {"value": float(price.price), "text": rpt.money(price.price)}
                if price.price is not None
                else {"value": None, "text": "—"}
            ),
            # "donem" = dönem ortalaması, "donem_disi" = eski fiyata düşüldü,
            # "elle" = hiç belge fiyatı yok, karta elle yazılmış referans
            "source": price.source,
            "purchases": price.purchases,
            "amount": _money(price.total_amount),
            "quantity": units.format_quantity(price.total_quantity, price.unit),
            "last_date": (
                price.last.document_date.date().isoformat()
                if price.last and price.last.document_date
                else None
            ),
            "last_supplier": price.last.supplier_name if price.last else None,
        }
        for price in prices
    ]

    # Elle fiyatın ayrıntısı: hangi tabanda, kim ne zaman girdi. Ekranda
    # "elle" etiketiyle birlikte gösteriliyor — elle girilen bir sayı, kaynağı
    # sorulabilir olmadıkça güvenilmez.
    manual = {
        row.id: {
            "price_text": rpt.money(Decimal(str(row.manual_unit_price))),
            "price_raw": str(Decimal(str(row.manual_unit_price))),
            "unit": row.manual_price_unit,
            "vat_included": row.manual_price_vat_included,
            "vat_percent": (
                float(Decimal(str(row.manual_price_vat_rate)) * 100)
                if row.manual_price_vat_rate is not None
                else None
            ),
            "note": row.manual_price_note,
            "at": _date_text(rpt.as_local(row.manual_price_at)),
            "by": row.by_name,
        }
        for row in (
            await session.execute(
                select(
                    Product.id,
                    Product.manual_unit_price,
                    Product.manual_price_unit,
                    Product.manual_price_vat_included,
                    Product.manual_price_vat_rate,
                    Product.manual_price_note,
                    Product.manual_price_at,
                    Personnel.name.label("by_name"),
                )
                .outerjoin(Personnel, Personnel.id == Product.manual_price_by_id)
                .where(Product.manual_unit_price.is_not(None))
            )
        ).all()
    }
    # Reçetede kaç kez kullanıldığı. Fiyat boşluğu kartının sıralaması buna
    # göre: gerçek veride "TUZ" 18 reçetenin maliyetini bloke ediyordu, 135
    # fiyatsız kartın hepsini eşit göstermek o bilgiyi gizlemek olurdu.
    uses = dict(
        (
            await session.execute(
                select(RecipeItem.product_id, func.count(func.distinct(RecipeItem.recipe_id)))
                .where(RecipeItem.product_id.is_not(None))
                .group_by(RecipeItem.product_id)
            )
        ).all()
    )
    for item in items:
        item["manual"] = manual.get(item["id"])
        item["recipe_uses"] = int(uses.get(item["id"], 0))

    return {
        "period": {"key": period_key, "label": label},
        "items": items,
        "out_of_period": sum(1 for item in items if item["source"] == "donem_disi"),
        "unpriced": sum(1 for item in items if item["source"] == "yok"),
        "manual_count": sum(1 for item in items if item["source"] == "elle"),
        # KDV oranı seçenekleri sunucudan: arayüz kendi listesini uydurmasın.
        "vat_options": [1, 10, 20],
    }


RECIPE_TYPE_TR = {
    RecipeType.dish: "Tabak",
    RecipeType.cocktail: "Kokteyl",
    RecipeType.prep: "Ara hazırlık",
}


async def build_recipes(session: AsyncSession, period_key: str) -> dict:
    """Reçete sekmesi — porsiyon maliyeti (KDV hariç + dahil) ve eksikler.

    Eksik maliyetli reçetelerde tutar gösterilmez: yarım hesaplanmış bir
    porsiyon maliyeti, menü fiyatını olduğundan iyi gösterir.
    """
    start, end, label = rpt.period_range(period_key)
    costs = await recipe_costing.cost_all(session, start=start, end=end, include_prep=True)

    items = []
    for cost in costs:
        # İki taban ayrı ayrı: "food_cost" her yerde KDV **hariç** karşılaştırma
        # (maliyet hariç / menü fiyatı hariç), "food_cost_incl" ise dahil/dahil.
        # Menü fiyatı KDV dahil saklanıyor; ekranda hangi tabanı gösterdiğimizi
        # yazmak zorundayız, yoksa iki yüzdeden hangisi olduğu anlaşılmaz.
        food_cost = cost.food_cost_percent()
        food_cost_incl = cost.food_cost_percent_incl()
        items.append(
            {
                "id": cost.recipe_id,
                "name": cost.name,
                "type": RECIPE_TYPE_TR.get(cost.recipe_type, "—"),
                "portions": float(cost.portions),
                "complete": cost.complete,
                "per_portion_excl": (
                    _money(cost.per_portion_excl) if cost.complete else _money(None, dash=True)
                ),
                "per_portion_incl": (
                    _money(cost.per_portion_incl) if cost.complete else _money(None, dash=True)
                ),
                "menu_price": (
                    _money(cost.menu_price_incl) if cost.menu_price_incl else _money(None, dash=True)
                ),
                "menu_price_excl": (
                    _money(cost.menu_price_excl) if cost.menu_price_excl else _money(None, dash=True)
                ),
                "menu_vat_percent": float(cost.menu_vat_rate * 100),
                "food_cost": float(food_cost) if food_cost is not None else None,
                "food_cost_incl": float(food_cost_incl) if food_cost_incl is not None else None,
                "problems": cost.problems,
                "lines": [
                    {
                        "name": line.name,
                        "quantity": units.format_quantity(line.quantity, line.unit),
                        "waste": float(line.waste_percent),
                        "unit_price": (
                            rpt.money(line.unit_price_excl)
                            if line.unit_price_excl is not None
                            else "—"
                        ),
                        "cost": (
                            rpt.money(line.cost_excl) if line.cost_excl is not None else "—"
                        ),
                        "source": line.price_source,
                        "problem": line.problem,
                    }
                    for line in cost.lines
                ],
            }
        )

    return {
        "period": {"key": period_key, "label": label},
        "items": items,
        "incomplete": sum(1 for item in items if not item["complete"]),
    }


async def build_incomes(session: AsyncSession, period_key: str, *, month: str | None = None) -> dict:
    """Gelirler sekmesi — gün gün ciro, ödeme kırılımı ve eksik günler.

    Dönem seçicisine bağlı (Özet'in aksine): "geçen ay ne sattım" sorusu
    dönemsel. Eksik günler de aynı dönemden hesaplanıyor ki listedeki boşluk
    ile uyarıdaki sayı ayrışmasın.
    """
    if month:
        from app.services.closing import month_bounds
        first, _ = month_bounds(month)
        start, end, label = rpt.month_range(first.year, first.month)
    else:
        start, end, label = rpt.period_range(period_key)
    summary = await income_service.build_summary(session, start=start, end=end)

    missing: list[str] = []
    if start is not None:
        missing = await income_service.missing_days(session, start=start, end=end)

    expense_rows = await rpt.fetch_rows(session, start=start, end=end)
    expense_total = sum((row.total for row in expense_rows), ZERO)
    profit = income_service.Profitability(
        income_gross=summary.gross,
        income_net=summary.net,
        expense_gross=expense_total,
        income_days=len(summary.days()),
    )

    return {
        "period": {"key": period_key, "label": label},
        "summary": _income_block(profit, summary, label),
        "rows": [
            {
                "receipt_id": row.receipt_id,
                "date": _date_text(row.report_date),
                "z_number": row.z_number or "—",
                "register_id": row.register_id or "—",
                "gross": _money(row.gross),
                "vat": _money(row.vat, dash=True),
                "cash": _money(row.cash, dash=True),
                "card": _money(row.card, dash=True),
                "meal_card": _money(row.meal_card, dash=True),
                "other": _money(row.other, dash=True),
                "tickets": row.ticket_count,
                "approver": row.approver or "—",
            }
            for row in summary.rows
        ],
        "days": [
            {"date": day, "amount": _money(amount)} for day, amount in summary.days()
        ],
        "missing_days": missing,
        # Eksik gün sayısı ile listedeki gün sayısı yan yana duruyor: "18 gün
        # girilmiş, 4 gün eksik" tek başına 18'den çok daha bilgilendirici.
        "missing_note": (
            f"{len(missing)} günün gün sonu raporu girilmemiş — o günlerin "
            "cirosu bu toplamda yok."
            if missing
            else ""
        ),
    }


async def build_curation(session: AsyncSession) -> dict:
    """Düzeltme kuyruğu: kategorisiz gruplar + eşleşmeyen malzemeler.

    Her ikisi de **gruba** göre listeleniyor, satıra göre değil: 15 kategorisiz
    kayıt 9 tedarikçiye, 56 bağlanmamış malzeme satırı 32 isme düşüyor. Karar
    sayısını yarıya indiren şey bu gruplama.
    """
    groups = await curation_service.uncategorized_groups(session)
    ingredients = await curation_service.unmatched_ingredients(session)

    return {
        "categories": await _category_options(session),
        "uncategorized": {
            "count": sum(g.count for g in groups),
            "suppliers": len(groups),
            "groups": [
                {
                    "supplier_id": g.supplier_id,
                    "supplier": g.supplier_name,
                    "count": g.count,
                    "total": _money(g.total),
                    "receipt_ids": g.receipt_ids,
                    "default_category_id": g.default_category_id,
                    "has_default": g.has_default,
                    "can_set_default": g.supplier_id is not None,
                }
                for g in groups
            ],
        },
        "ingredients": {
            "rows": sum(i.rows for i in ingredients),
            "names": len(ingredients),
            "items": [
                {
                    "raw_name": i.raw_name,
                    "rows": i.rows,
                    "recipes": i.recipes[:4],
                    "more_recipes": max(0, len(i.recipes) - 4),
                    # Aday yoksa liste boş gelir; arayüz "aday bulunamadı"
                    # yazıp ürün seçici gösteriyor. Zayıf öneri göstermek
                    # yanlış eşleştirmeye davet olurdu.
                    "candidates": [
                        {
                            "product_id": c.product_id,
                            "name": c.name,
                            "score": round(c.score * 100),
                            "has_price": c.has_price,
                        }
                        for c in i.candidates
                    ],
                }
                for i in ingredients
            ],
        },
    }


async def build_cleanup(session: AsyncSession, before: date | None = None) -> dict:
    """Arşivle-ve-temizle kartı: neyin silineceği ve mevcut arşivler.

    Kesme tarihi verilmezse **içinde bulunulan ayın 1'i** varsayılıyor: "ayın
    biri itibariyle yeni kayıtlar kalsın" kullanımının doğal karşılığı.

    Ekranda **onaylı** toplam gösteriliyor; bekleyen/reddedilen kayıtlar zaten
    raporlara girmiyordu, onları da sayan bir rakam "şu kadar gider siliniyor"
    derken olduğundan büyük görünürdü.
    """
    today = datetime.now(timezone.utc).astimezone(rpt.TZ).date()
    cutoff = before or today.replace(day=1)
    target = await archive_service.scope(session, cutoff)

    oldest = min((i.effective for i in target.items if i.effective), default=None)
    newest = max((i.effective for i in target.items if i.effective), default=None)

    return {
        "before": cutoff.isoformat(),
        "count": target.count,
        "expense_count": target.expense_count,
        "income_count": target.income_count,
        "files": target.files,
        "approved_total": _money(target.approved_total),
        "approved_income_total": _money(target.approved_income_total),
        "range": (
            f"{oldest:%d.%m.%Y} – {newest:%d.%m.%Y}" if oldest and newest else ""
        ),
        # Silinecek kayıtların listesi: kullanıcı düğmeye basmadan önce tam
        # olarak neyin gittiğini görebilmeli.
        "items": [
            {
                "receipt_id": item.receipt_id,
                "date": _date_text(item.effective),
                "label": (
                    f"Gün sonu · {item.z_number or '—'}"
                    if item.is_income
                    else (item.supplier or "(tedarikçi okunamadı)")
                ),
                "total": _money(item.total, dash=True),
                "status": archive_service.STATUS_TR.get(
                    item.status, item.status.value
                ),
                "has_file": bool(item.file_path),
                "kind": "income" if item.is_income else "expense",
            }
            for item in target.items
        ],
        "archives": [
            {
                "name": a["name"],
                "size": f"{a['bytes'] / 1024 / 1024:.1f} MB",
                "created": _date_text(a["created"]),
            }
            for a in archive_service.list_archives()
        ],
    }


# --------------------------------------------------------------------------- #
# Onay kuyruğu ve fiş detayı
# --------------------------------------------------------------------------- #
# Kuyrukta görünen durumlar: hepsinin ortak yanı **bir insanın bakmasını
# bekliyor** olmaları. Onaylanmış/reddedilmiş/iptal kayıtlar burada yok.
INBOX_STATUSES: list[ReceiptStatus] = [
    ReceiptStatus.pending_approval,
    ReceiptStatus.needs_information,
    ReceiptStatus.duplicate_suspected,
    ReceiptStatus.quality_check_failed,
    ReceiptStatus.processing_failed,
]

STATUS_TR: dict[ReceiptStatus, str] = {
    ReceiptStatus.received: "Alındı",
    ReceiptStatus.quality_check_failed: "Görüntü kalitesi düşük",
    ReceiptStatus.processing: "Okunuyor",
    ReceiptStatus.needs_information: "Bilgi bekliyor",
    ReceiptStatus.duplicate_suspected: "Mükerrer şüphesi",
    ReceiptStatus.pending_approval: "Onay bekliyor",
    ReceiptStatus.approved: "Onaylandı",
    ReceiptStatus.rejected: "Reddedildi",
    ReceiptStatus.processing_failed: "Okunamadı",
    ReceiptStatus.cancelled: "İptal",
}

# Güven puanı bu eşiğin altındaki alan detayda işaretlenir. Eşik, fallback
# modelini tetikleyen eşikle aynı: orada "yeniden oku" diyorsak, burada da
# "gözle kontrol et" demeliyiz.
LOW_CONFIDENCE = 0.70

AUDIT_TR: dict[str, str] = {
    "assign_product_alias": "Fiş adı ürüne bağlandı",
    "create_product_from_line_item": "Satırdan ürün kartı oluşturuldu",
    "change_line_item_product": "Satırın ürün kartı değiştirildi",
    "edit_expense": "Gider düzeltildi",
    "edit_supplier": "Tedarikçi düzenlendi",
    "add_supplier_payment": "Tedarikçi ödemesi eklendi",
    "manual_supplier_adjustment": "Manuel tedarikçi borcu / düzeltmesi",
    "upload": "Yüklendi",
    "extract": "Okundu",
    "extract_income": "Gün sonu okundu",
    "reclassify_to_income": "Giderden gün sonuna çevrildi",
    "approve_income": "Gün sonu onaylandı",
    "edit_income_identity": "Gün sonu kimliği düzeltildi",
    "edit_income": "Gün sonu bilgileri düzeltildi",
    "cancel_receipt": "Belge iptal edildi",
    "supplier_merge": "Tedarikçi birleştirildi",
    "detect_z_report": "Gün sonu raporu algılandı",
    "edit_payment": "Ödeme şekli değişti",
    "edit_fields": "Alan düzeltildi",
    "approve": "Onaylandı",
    "reject": "Reddedildi",
    "repair_vat": "KDV onarıldı",
    "merge_supplier": "Tedarikçi birleştirildi",
}


def _date_text(value: datetime | None) -> str:
    return f"{value:%d.%m.%Y}" if value else "—"


async def _category_options(session: AsyncSession) -> list[dict]:
    rows = await session.scalars(
        select(Category).where(Category.is_active.is_(True)).order_by(Category.label_tr)
    )
    return [{"id": c.id, "name": c.label_tr} for c in rows]


# Bir belgenin "problemli" sayılması için eksik olması gereken alanlar. Kategori
# bilerek yok: o okuma değil sınıflandırma işi ve fişte yazmıyor.
def _missing_fields(expense: ExpenseRecord | None) -> list[str]:
    if expense is None:
        return ["tutar", "tarih", "ödeme şekli"]
    missing = []
    if expense.grand_total is None:
        missing.append("tutar")
    if expense.document_date is None:
        missing.append("tarih")
    if expense.payment_method is None:
        missing.append("ödeme şekli")
    return missing


def _missing_income_fields(record: DailyIncome | None) -> list[str]:
    """Gün sonu raporunda eksik kritik alanlar — "ödeme şekli" burada yok."""
    if record is None:
        return ["ciro", "rapor tarihi"]
    missing = []
    if record.gross_total is None:
        missing.append("ciro")
    if record.report_date is None:
        missing.append("rapor tarihi")
    return missing


async def build_inbox(session: AsyncSession, *, include_processing: bool = False) -> dict:
    """Karar bekleyen fişler — dönemden bağımsız.

    Dönem filtresine bilerek bağlı değil: "bu ay" seçiliyken geçen ayın
    bekleyen fişi görünmezse sonsuza kadar kuyrukta kalır.
    """
    statuses = list(INBOX_STATUSES)
    if include_processing:
        statuses.extend([ReceiptStatus.received, ReceiptStatus.processing])
    rows = (await session.execute(
        select(Receipt, ExpenseRecord, DailyIncome, Personnel)
        .outerjoin(ExpenseRecord, ExpenseRecord.receipt_id == Receipt.id)
        .outerjoin(DailyIncome, DailyIncome.receipt_id == Receipt.id)
        .outerjoin(Personnel, Personnel.id == Receipt.uploader_id)
        .where(Receipt.status.in_(statuses))
        .order_by(Receipt.created_at.desc())
    )).all()
    items = []
    for receipt, expense, record, uploader in rows:
        is_income = receipt.kind is ReceiptKind.income
        confidence = receipt.field_confidence or {}
        items.append(
            {
                "receipt_id": receipt.id,
                "kind": receipt.kind.value,
                "status": receipt.status.value,
                "status_text": STATUS_TR.get(receipt.status, receipt.status.value),
                "supplier": (
                    "📊 Gün sonu raporu (ciro)"
                    if is_income
                    else (expense.supplier_name if expense else None) or "—"
                ),
                "date_text": _date_text(
                    record.report_date if record is not None
                    else (expense.document_date if expense else None)
                ),
                "total": _money(
                    record.gross_total if record is not None
                    else (expense.grand_total if expense else None),
                    dash=True,
                ),
                "uploader": uploader.name if uploader else "—",
                "uploaded_text": _date_text(receipt.created_at),
                "required_fields": (income_service.missing_required_fields(receipt, record) if record else ["report_date", "register_id", "z_number", "gross_total"]) if is_income else [],
                "low_confidence": sum(
                    1 for v in confidence.values() if isinstance(v, (int, float)) and v < LOW_CONFIDENCE
                ),
                # Ödeme şekli eksikse onaylanamaz — kuyrukta sebebi görünsün.
                # Gün sonunda ödeme şekli diye bir alan yok; onaya hazır olması
                # ciro ve tarihin okunmuş olmasına bağlı (`income` tarafındaki
                # aynı kural).
                "ready": (
                    bool(record and not income_service.missing_required_fields(receipt, record))
                    if is_income
                    else bool(expense and expense.payment_method)
                ),
                # Hangi kritik alan okunamadı. Tek yerde belirleniyor: aksiyon
                # merkezindeki "problemli belge" sayısı da buradan besleniyor,
                # iki yerde iki farklı "problemli" tanımı olmasın.
                "missing": (
                    _missing_income_fields(record) if is_income
                    else _missing_fields(expense)
                ),
            }
        )

    return {"items": items, "count": len(items)}


async def build_detail(session: AsyncSession, receipt_id: int) -> dict | None:
    """Tek fişin tam görünümü — görsel, okunan alanlar, satırlar, geçmiş."""
    receipt = await session.get(Receipt, receipt_id)
    if receipt is None:
        return None

    expense = await session.scalar(
        select(ExpenseRecord).where(ExpenseRecord.receipt_id == receipt.id)
    )
    income_record = await session.scalar(
        select(DailyIncome).where(DailyIncome.receipt_id == receipt.id)
    ) if receipt.kind is ReceiptKind.income else None
    uploader = await session.get(Personnel, receipt.uploader_id)
    supplier = (
        await session.get(Supplier, expense.supplier_id)
        if expense and expense.supplier_id
        else None
    )
    category = (
        await session.get(Category, expense.category_id)
        if expense and expense.category_id
        else None
    )
    approver = (
        await session.get(Personnel, expense.approved_by_id)
        if expense and expense.approved_by_id
        else None
    )

    lines = (
        await session.scalars(
            select(LineItem)
            .where(LineItem.receipt_id == receipt.id)
            .order_by(LineItem.line_no)
        )
    ).all()

    products = {p.id: p for p in await session.scalars(select(Product).where(
        Product.id.in_({line.product_id for line in lines if line.product_id}))) }
    from app.services.product import _unmapped_query
    unmapped_ids = set(await session.scalars(_unmapped_query().where(LineItem.receipt_id == receipt.id).with_only_columns(LineItem.id)))

    history = (
        await session.scalars(
            select(AuditLog)
            .where(AuditLog.receipt_id == receipt.id)
            .order_by(AuditLog.ts.desc())
        )
    ).all()
    actors = {person.id: person for person in await session.scalars(select(Personnel).where(
        Personnel.id.in_({entry.actor_id for entry in history if entry.actor_id}))) }

    confidence = receipt.field_confidence or {}
    category_options = await _category_options(session)
    category_names = {option["id"]: option["name"] for option in category_options}

    def money_field(value) -> dict:
        """Düzenlenebilir tutar: hem gösterim metni hem forma yazılacak ham hâli."""
        if value is None:
            return {"text": "—", "input": ""}
        amount = Decimal(value)
        return {"text": rpt.money(amount), "input": f"{amount:.2f}".replace(".", ",")}

    income_view = None
    if receipt.kind is ReceiptKind.income:
        income_view = {
            "document_label": (receipt.raw_extraction or {}).get("document_label"),
            "report_date": _date_text(income_record.report_date if income_record else None),
            "z_number": income_record.z_number if income_record else None,
            "register_id": income_record.register_id if income_record else None,
            "gross_total": money_field(income_record.gross_total if income_record else None),
            "vat_total": money_field(income_record.vat_total if income_record else None),
            "ticket_count": income_record.ticket_count if income_record else None,
            "payments": [
                {"label": label, "amount": money_field(getattr(income_record, attr) if income_record else None)}
                for attr, _, label in income_service.PAYMENT_FIELDS
            ],
            "warnings": list((receipt.raw_extraction or {}).get("warnings") or [])
                + (income_service.check_consistency(income_record) if income_record else [])
                + (["Kasa kimliği ve Z numarası tamamlanmadan onaylanamaz."]
                   if income_record and not income_service.identity_key(income_record) else []),
        }
        if income_record and income_record.approved_by_id:
            approver = await session.get(Personnel, income_record.approved_by_id)

    return {
        "receipt_id": receipt.id,
        "income": income_view,
        "status": receipt.status.value,
        "status_text": STATUS_TR.get(receipt.status, receipt.status.value),
        # Gün sonuna çevirme düğmesi yalnızca gider belgelerinde anlamlı.
        "kind": receipt.kind.value,
        "editable": receipt.status in {ReceiptStatus.approved, ReceiptStatus.pending_approval, ReceiptStatus.needs_information},
        "decidable": receipt.status == ReceiptStatus.pending_approval,
        "cancellable": receipt.status != ReceiptStatus.cancelled,
        "uploader": uploader.name if uploader else "—",
        "uploaded_text": _date_text(receipt.created_at),
        "note": receipt.note,
        "model_used": receipt.model_used,
        "has_image": bool(receipt.file_path),
        "is_pdf": receipt.mime_type == "application/pdf",
        "image_url": f"/panel/fis/{receipt.id}/gorsel" if receipt.file_path else None,
        "approved_by": approver.name if approver else None,
        "supplier_linked": supplier.name if supplier else None,
        "date_fallback": bool(expense and expense.document_date is None),
        "effective_date": _date_text(expense.document_date or expense.created_at) if expense else None,
        "fields": {
            "register_id": (income_record.register_id if income_record else None) or "",
            "z_number": (income_record.z_number if income_record else None) or "",
            "report_date": income_record.report_date.date().isoformat() if income_record and income_record.report_date else "",
            "supplier_id": expense.supplier_id if expense else None,
            "supplier_name": (expense.supplier_name if expense else None) or "",
            "document_number": (expense.document_number if expense else None) or "",
            "document_date": (
                expense.document_date.date().isoformat()
                if expense and expense.document_date
                else ""
            ),
            "document_type": expense.document_type.value if expense else "receipt",
            "payment_method": (
                expense.payment_method.value if expense and expense.payment_method else ""
            ),
            "category_id": expense.category_id if expense else None,
            "subtotal": money_field(income_record.subtotal if income_record else expense.subtotal if expense else None),
            "vat_total": money_field(income_record.vat_total if income_record else expense.vat_total if expense else None),
            "grand_total": money_field(expense.grand_total if expense else None),
            "gross_total": money_field(income_record.gross_total if income_record else None),
            "ticket_count": income_record.ticket_count if income_record and income_record.ticket_count is not None else "",
            **{field: money_field(getattr(income_record, field) if income_record else None)
               for field, _, _ in income_service.PAYMENT_FIELDS},
        },
        "labels": {
            "category": category.label_tr if category else "(atanmadı)",
            "payment": (
                rpt.PAYMENT_TR.get(expense.payment_method, "Belirsiz")
                if expense
                else "Belirsiz"
            ),
        },
        # Hangi alanı gözle kontrol etmeli — modelin kendi beyanı.
        "low_confidence": sorted(
            key
            for key, value in confidence.items()
            if isinstance(value, (int, float)) and value < LOW_CONFIDENCE
        ),
        "options": {
            "suppliers": [{"value": row.id, "label": row.name} for row in await session.scalars(
                select(Supplier).where(Supplier.merged_into_id.is_(None)).order_by(Supplier.name))],
            "categories": category_options,
            "payments": [
                {"value": m.value, "label": rpt.PAYMENT_TR[m]} for m in PaymentMethod
            ],
            "document_types": [
                {"value": t.value, "label": rpt.DOCTYPE_TR[t]}
                for t in (DocumentType.receipt, DocumentType.invoice, DocumentType.undocumented)
            ],
        },
        "lines": [
            {
                "line_item_id": line.id,
                "product_id": line.product_id,
                "product_name": products[line.product_id].name if line.product_id in products else None,
                "unmapped": line.id in unmapped_ids,
                "name": line.raw_name,
                "quantity_raw": line.quantity_raw,
                "unit": line.unit,
                "quantity": units.format_quantity(line.quantity, line.unit)
                if line.quantity is not None
                else (line.quantity_raw or "—"),
                "amount": rpt.money(Decimal(line.amount)) if line.amount is not None else "—",
            }
            for line in lines
        ],
        "history": [
            {
                "action": AUDIT_TR.get(entry.action, entry.action),
                "actor": (actors.get(entry.actor_id).name if actors.get(entry.actor_id) else "—"),
                "source": entry.source,
                "when": f"{entry.ts:%d.%m.%Y %H:%M}" if entry.ts else "—",
                "detail": _history_detail(entry, category_names),
            }
            for entry in history
        ],
    }


# Denetim kaydındaki teknik alan adları, formdaki etiketlere eşlenir. Geçmişi
# okuyan kişi "category_id" değil "Kategori" görmeli.
FIELD_TR: dict[str, str] = {
    "supplier_id": "Kayıtlı tedarikçi",
    "register_id": "Kasa kimliği",
    "z_number": "Z numarası",
    "report_date": "Rapor tarihi",
    "status": "Belge durumu",
    "supplier_name": "Tedarikçi",
    "document_number": "Belge no",
    "document_date": "Belge tarihi",
    "document_type": "Belge tipi",
    "category_id": "Kategori",
    "payment_method": "Ödeme şekli",
    "subtotal": "Ara toplam",
    "vat_total": "KDV",
    "grand_total": "Genel toplam",
    "gross_total": "Günlük ciro",
    "cash_total": "Nakit",
    "card_total": "Kredi/banka kartı",
    "meal_card_total": "Yemek kartı",
    "other_total": "Diğer ödeme",
    "ticket_count": "Fiş sayısı",
}


def _history_detail(entry: AuditLog, categories: dict[int, str]) -> str:
    """Alan düzeltmesini 'eski → yeni' biçiminde tek satıra indirger."""
    if entry.action == "cancel_receipt":
        return str((entry.new_value or {}).get("reason", ""))
    if entry.action in {"assign_product_alias", "create_product_from_line_item", "change_line_item_product"} and entry.new_value:
        values = entry.new_value
        return f"{values.get('raw_name', '')} → Ürün #{values.get('product_id')} · {values.get('affected_line_item_count', 0)} satır"
    if entry.action not in {"edit_fields", "edit_income_identity", "edit_income", "edit_expense"} or not entry.new_value:
        return ""
    old = entry.old_value or {}

    def show(field: str, value) -> str:
        if value in (None, ""):
            return "—"
        if field == "category_id":
            # Denetim kaydında id duruyor; ekranda adı okunur olmalı.
            try:
                return categories.get(int(value), f"#{value}")
            except (TypeError, ValueError):
                return str(value)
        if field == "document_date":
            return str(value)[:10]
        if field in ("subtotal", "vat_total", "grand_total"):
            try:
                return rpt.money(Decimal(str(value)))
            except (ArithmeticError, ValueError):
                return str(value)
        return str(value)

    parts = [
        f"{FIELD_TR.get(field, field)}: {show(field, old.get(field))} → {show(field, value)}"
        for field, value in entry.new_value.items()
    ]
    return "; ".join(parts)


async def build_summary(session: AsyncSession, period_key: str) -> dict:
    """Panelin tek okuma çağrısı — /rapor ile birebir aynı veriyi kullanır."""
    report = await rpt.build_report(session, period_key)

    suppliers, folded_count = _fold_tail(report.by_supplier(), TOP_SUPPLIERS)
    all_suppliers = report.by_supplier()

    average = (
        (report.total / report.count).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if report.count
        else ZERO
    )

    rows = [
        {
            "receipt_id": r.receipt_id,
            "date_iso": r.doc_date.date().isoformat() if r.doc_date else None,
            "date_text": f"{r.doc_date:%d.%m.%Y}" if r.doc_date else "—",
            "supplier": r.supplier,
            "document_number": r.document_number or "—",
            "document_type": r.document_type,
            "category": r.category,
            "subtotal": _money(r.subtotal, dash=True),
            "vat": _money(r.vat, dash=True),
            "total": _money(r.total),
            "payment": r.payment,
            "uploader": r.uploader,
        }
        for r in report.rows[:ROW_LIMIT]
    ]

    return {
        "period": {
            "key": report.period_key,
            "label": report.label,
            "options": [{"key": k, "label": v} for k, v in rpt.PERIOD_LABELS.items()],
        },
        "totals": {
            "count": report.count,
            "subtotal": _money(report.subtotal),
            "vat": _money(report.vat),
            "total": _money(report.total),
            "average": _money(average),
            "supplier_count": len(all_suppliers),
        },
        "by_month": _groups(report.by_month()),
        "by_supplier": {"items": _groups(suppliers), "folded": folded_count},
        "by_payment": _groups(report.by_payment(), with_slots=True),
        "by_category": _groups(report.by_category()),
        "rows": rows,
        "rows_truncated": max(0, report.count - ROW_LIMIT),
    }


# --------------------------------------------------------------------------- #
# Aksiyon merkezi ve yönetici dashboard'u
# --------------------------------------------------------------------------- #
# Kovalar bir **bölümleme değil, mercek**: düşük güvenli alanı olan bir fiş
# aynı zamanda onay bekliyor olabilir. Bu yüzden KPI'daki "problemli belge"
# sayısı kovaların toplamı değil, **tekil fiş** sayısı olarak hesaplanıyor —
# yoksa aynı fiş üç kez sayılıp olduğundan büyük bir yığın gösterirdi.
#
# Sıra ekrandaki sıra: en pahalı gecikme üstte. Onay bekleyen bir fiş para
# akışını durdurur; eşleşmemiş bir reçete malzemesi yalnızca maliyeti eksik
# bırakır.
def _receipt_buckets(items: list[dict]) -> list[dict]:
    """Kuyruktaki fişleri aksiyon kovalarına ayırır."""

    def pick(predicate) -> list[int]:
        return [item["receipt_id"] for item in items if predicate(item)]

    unreadable = {"processing_failed", "quality_check_failed"}
    return [
        {
            "key": "pending_approval",
            "label": "fiş onay bekliyor",
            "receipt_ids": pick(
                lambda i: i["status"] == "pending_approval" and i["ready"]
            ),
        },
        {
            "key": "payment_missing",
            "label": "fişte ödeme şekli eksik",
            "receipt_ids": pick(lambda i: "ödeme şekli" in i["missing"]),
        },
        {
            "key": "duplicate_suspected",
            "label": "fişte mükerrer şüphesi var",
            "receipt_ids": pick(lambda i: i["status"] == "duplicate_suspected"),
        },
        {
            "key": "unreadable",
            "label": "belge okunamadı",
            "receipt_ids": pick(lambda i: i["status"] in unreadable),
        },
        {
            "key": "amount_or_date_missing",
            "label": "fişin tutarı ya da tarihi okunamadı",
            "receipt_ids": pick(
                lambda i: "tutar" in i["missing"] or "tarih" in i["missing"]
            ),
        },
        {
            "key": "low_confidence",
            "label": "belgede düşük güvenli alan var",
            "receipt_ids": pick(lambda i: i["low_confidence"] > 0),
        },
    ]


async def _unmatched_recipe_items(session: AsyncSession) -> int:
    """Ürün kartına da alt reçeteye de bağlanmamış reçete malzemesi sayısı.

    Bu satırlar maliyete girmiyor ve reçeteyi "eksik" yapıyor; kullanıcının
    yapması gereken iş ya ürün kartı açmak ya malzeme adını düzeltmek.
    """
    return int(
        await session.scalar(
            select(func.count(RecipeItem.id))
            .join(Recipe, Recipe.id == RecipeItem.recipe_id)
            .where(
                RecipeItem.product_id.is_(None),
                RecipeItem.sub_recipe_id.is_(None),
                Recipe.is_active.is_(True),
            )
        )
        or 0
    )


async def build_action_center(session: AsyncSession) -> dict:
    """Müdahale gereken her şey — **dönemden bağımsız**.

    Dönem filtresine bağlanamaz: "bu ay" seçiliyken geçen ayın bekleyen fişi
    gizlenirse ona bir daha kimse bakmaz. Kuyruk verisi `build_inbox` ile aynı
    kaynaktan geliyor, ikinci bir sorgu açılmıyor.
    """
    inbox = await build_inbox(session)
    items = inbox["items"]

    buckets = [
        {**bucket, "count": len(bucket["receipt_ids"]), "tab": "expenses"}
        for bucket in _receipt_buckets(items)
    ]

    pending_merges = int(
        await session.scalar(
            select(func.count(SupplierMergeSuggestion.id)).where(
                SupplierMergeSuggestion.status == MergeStatus.pending
            )
        )
        or 0
    )
    buckets.append(
        {
            "key": "supplier_merges",
            "label": "tedarikçi birleştirme kararı bekliyor",
            "count": pending_merges,
            "receipt_ids": [],
            "tab": "suppliers",
        }
    )
    buckets.append(
        {
            "key": "unmatched_ingredients",
            "label": "reçete malzemesi ürün kartına bağlanmadı",
            "count": await _unmatched_recipe_items(session),
            "receipt_ids": [],
            "tab": "recipes",
        }
    )

    # Reçete maliyeti tüm zamanlar üzerinden soruluyor: "hiç fiyat bulunamıyor
    # mu" sorusunun cevabı dönem seçimine göre değişmemeli.
    costs = await recipe_costing.cost_all(session, include_prep=True)
    buckets.append(
        {
            "key": "incomplete_recipes",
            "label": "reçetenin maliyeti hesaplanamıyor",
            "count": sum(1 for cost in costs if not cost.complete),
            "receipt_ids": [],
            "tab": "recipes",
        }
    )

    # KPI sayaçları da buradan türetiliyor ki dashboard ile liste ayrışmasın.
    problem_ids = {
        receipt_id
        for bucket in buckets
        if bucket["key"] in {"unreadable", "amount_or_date_missing", "payment_missing"}
        for receipt_id in bucket["receipt_ids"]
    }

    return {
        "items": [bucket for bucket in buckets if bucket["count"]],
        "count": sum(1 for bucket in buckets if bucket["count"]),
        "queue_count": inbox["count"],
        "counts": {
            "pending": sum(1 for item in items if item["status"] == "pending_approval"),
            "duplicates": sum(
                1 for item in items if item["status"] == "duplicate_suspected"
            ),
            # Kovaların toplamı değil, tekil fiş sayısı.
            "problems": len(problem_ids),
        },
    }


def _change_block(
    current: Decimal, previous: Decimal, comparison: rpt.Comparison
) -> dict:
    """Yüzde değişim + hangi aralığın kıyaslandığının açık anlatımı.

    Renk tek başına anlam taşımaz: `text` ve `word` her zaman dolu.
    """
    percent = rpt.change_percent(current, previous)

    if percent is None:
        direction, word, text = "unknown", "kıyas yok", "—"
        note = f"{comparison.previous_label} aralığında onaylanmış kayıt yok."
    else:
        if percent > 0:
            direction, word = "up", "artış"
        elif percent < 0:
            direction, word = "down", "azalış"
        else:
            direction, word = "flat", "değişim yok"
        text = ("+" if percent > 0 else "") + f"%{percent}".replace(".", ",")
        note = f"{comparison.current_label} ile {comparison.previous_label} kıyaslandı."

    if comparison.truncated:
        # 31 Mart ↔ 28 Şubat: kıyas penceresi kısa olanla sınırlandı. Söylemek
        # zorundayız, yoksa "bu ay" toplamıyla yüzdenin tabanı sessizce ayrışır.
        note += (
            f" Geçen ay {comparison.days} gün olduğu için kıyas ilk "
            f"{comparison.days} güne göre yapıldı."
        )

    return {
        "percent": float(percent) if percent is not None else None,
        "text": text,
        "word": word,
        "direction": direction,
        "current": _money(current),
        "previous": _money(previous),
        "current_label": comparison.current_label,
        "previous_label": comparison.previous_label,
        "note": note,
    }


async def build_dashboard(session: AsyncSession) -> dict:
    """Yönetici dashboard'u — dönem seçicisine bağlı DEĞİL.

    Üç soruya cevap verir: bugün ne harcandı, bu ay ne harcandı, geçen aya göre
    ne oldu. Ardından müdahale gereken iş listesi. Sayılar `report`'tan geliyor
    (Telegram `/rapor` ile aynı satır kümesi), kendi sorgusu yok.
    """
    today = await rpt.build_report(session, "today")
    comparison = rpt.month_to_date_comparison()

    month = await rpt.build_range_report(
        session,
        start=comparison.current_start,
        end=comparison.current_end,
        label="Bu ay",
        period_key="this_month",
    )
    # Kıyas penceresi kırpılmadıysa ayın tamamı zaten o pencere; ikinci sorgu
    # açmıyoruz.
    if comparison.truncated:
        window = await rpt.build_range_report(
            session,
            start=comparison.current_start,
            end=comparison.compare_end,
            label=comparison.current_label,
        )
    else:
        window = month
    previous = await rpt.build_range_report(
        session,
        start=comparison.previous_start,
        end=comparison.previous_end,
        label=comparison.previous_label,
    )

    action = await build_action_center(session)

    # Eğilim şeridi kısmi ay hizalaması KULLANMAZ: geçmiş ayların tamamı
    # görünmeli. İçinde bulunulan ay eksik ve son sütun olarak duruyor.
    trend_start, trend_end, trend_label = rpt.trailing_months_range(6)
    trend = await rpt.build_range_report(
        session, start=trend_start, end=trend_end, label=trend_label
    )

    health = await health_service.data_health(session)

    # Gelir tarafı: ciro/gider oranı ve brüt kâr aynı pencereden (ayın tamamı,
    # bugüne kadar) — KPI'daki gider toplamıyla aynı taban.
    profit = await income_service.profitability(
        session, start=comparison.current_start, end=comparison.current_end
    )
    income_summary = await income_service.build_summary(
        session, start=comparison.current_start, end=comparison.current_end
    )
    missing_income = await income_service.missing_days(
        session, start=comparison.current_start, end=comparison.current_end
    )

    return {
        "today": {
            "label": today.label,
            "total": _money(today.total),
            "count": today.count,
            # 0,00 TL gerçek bir sıfır gibi okunuyor; "hiç fiş yok" başka şey.
            "empty": today.count == 0,
        },
        "month": {
            "label": rpt.period_range("this_month")[2],
            "total": _money(month.total),
            "count": month.count,
        },
        "change": _change_block(window.total, previous.total, comparison),
        "breakdown": {
            "categories": _diff_block(
                window.by_category(), previous.by_category(), kind="kategori"
            ),
            "suppliers": _diff_block(
                window.by_supplier(), previous.by_supplier(), kind="tedarikçi"
            ),
            "current_label": comparison.current_label,
            "previous_label": comparison.previous_label,
        },
        "income": _income_block(profit, income_summary, comparison.current_label),
        "credit": _credit_block(month, comparison.current_label),
        "trend": _trend_block(trend, trend_label, months=6),
        "health": _health_block(health, missing_income),
        "counts": action["counts"],
        "action_center": {"items": action["items"], "count": action["count"]},
    }


# --------------------------------------------------------------------------- #
# Dashboard blokları
# --------------------------------------------------------------------------- #
def _signed(amount: Decimal) -> str:
    """Farkı işaretiyle yazar: +1.200,00 TL / -800,00 TL."""
    return ("+" if amount > 0 else "") + rpt.money(amount)


def _diff_block(
    current: list[tuple[str, int, Decimal]],
    previous: list[tuple[str, int, Decimal]],
    *,
    kind: str,
    limit: int = 5,
) -> dict:
    """"Artış nereden geldi" — iki dönemin kırılım farkı.

    Toplam değişim tek başına eyleme dönüşmüyor: "+%12,4" görmek bir şey
    yapmayı gerektirmiyor, "Et ve tavuk +8.400 TL" gerektiriyor. Fark aynı
    iki rapordan hesaplanıyor, ek sorgu yok.

    Sıralama farkın **büyüklüğüne** göre (işaretine değil): en büyük düşüş de
    en büyük artış kadar bilgi taşır.
    """
    cur = {label: amount for label, _, amount in current}
    prev = {label: amount for label, _, amount in previous}

    items = []
    for label in set(cur) | set(prev):
        before = prev.get(label, ZERO)
        after = cur.get(label, ZERO)
        delta = after - before
        if delta == 0:
            continue
        items.append(
            {
                "label": label,
                "current": _money(after),
                "previous": _money(before),
                "delta": {"value": float(delta), "text": _signed(delta)},
                "direction": "up" if delta > 0 else "down",
                # Yeni kalem mi, tamamen kaybolan mı — yüzde yerine sözcük.
                "state": "yeni" if before == 0 else ("kayboldu" if after == 0 else ""),
            }
        )
    items.sort(key=lambda item: abs(item["delta"]["value"]), reverse=True)

    head, tail = items[:limit], items[limit:]
    folded = None
    if tail:
        # Sessiz kesme yok: kalan kalemlerin toplamı da söylenir.
        rest = sum((Decimal(str(item["delta"]["value"])) for item in tail), ZERO)
        folded = {"count": len(tail), "delta": {"text": _signed(rest)}}

    note = ""
    if not items:
        note = f"Bu iki dönemde {kind} bazında fark yok."
    elif len(cur) <= 1 and "(atanmadı)" in cur:
        # Kategori hiç atanmamışsa kırılım tek satıra düşer ve işe yaramaz.
        note = "Kayıtlara kategori atanmadığı için kırılım tek satırda."

    return {"items": head, "folded": folded, "note": note}


def _trend_block(report: rpt.Report, label: str, *, months: int) -> dict:
    """Son N ayın eğilimi.

    Kayıt olmayan ay **sıfırla doldurulmuyor**: sistem Temmuz 2026'da veri
    toplamaya başladı, öncesine 0 TL yazmak "o ay hiç harcama yapılmadı"
    demek olurdu — doğrusu "o ayın verisi yok". Fark ekranda söyleniyor,
    yoksa iki komşu sütun arada boşluk yokmuş gibi okunur.
    """
    items = _groups(report.by_month())
    note = ""
    if len(items) < months:
        note = (
            f"Son {months} ayın {len(items)} ayında kayıt var; kayıt bulunmayan "
            "aylar grafikte yok (sıfır olarak gösterilmiyor)."
        )
    return {
        "label": label,
        "items": items,
        "months_requested": months,
        "months_with_data": len(items),
        "note": note,
    }


def _credit_block(report: rpt.Report, label: str) -> dict:
    """Veresiye alımlar — tedarikçi kırılımıyla.

    **Bu bir bakiye DEĞİL.** Ödemeler sistemde tutulmuyor (İsmet'in kâğıt
    defterinde), dolayısıyla "borç" diyemeyiz: elimizde yalnızca veresiye
    *alım* toplamı var. Kartın işi defterle karşılaştırma yapılabilmesi —
    "THE KASAP'a bu ay ne kadar veresiye aldım" sorusunun cevabı.

    Cari defteri geldiğinde bu kart yerinde kalır, yanına ödenen/kalan gelir.
    """
    rows = [row for row in report.rows if row.payment_method is PaymentMethod.credit]
    total = sum((row.total for row in rows), ZERO)

    per_supplier: dict[str, dict] = {}
    for row in rows:
        key = f"id:{row.supplier_id}" if row.supplier_id else row.supplier
        slot = per_supplier.setdefault(
            key, {"label": row.supplier, "count": 0, "amount": ZERO}
        )
        slot["count"] += 1
        slot["amount"] += row.total

    items = sorted(per_supplier.values(), key=lambda s: s["amount"], reverse=True)
    share = (total / report.total * 100) if report.total else Decimal("0")

    return {
        "label": label,
        "total": _money(total),
        "count": len(rows),
        "share": float(share),
        "items": [
            {
                "label": item["label"],
                "count": item["count"],
                "amount": _money(item["amount"]),
            }
            for item in items
        ],
        # Etiket kodda sabit: ekranda "borç" yazma riskini kaynağında kesiyor.
        "note": (
            "Ödeme kayıtları sistemde tutulmuyor; bu bir bakiye değil, dönemde "
            "veresiye alınan tutar."
        ),
    }


def _income_block(
    profit: income_service.Profitability,
    summary: income_service.IncomeSummary,
    label: str,
) -> dict:
    """Ciro, gider/ciro oranı ve brüt kâr.

    **Gelir kaydı yoksa hiçbir sayı üretilmiyor** (`has_income` false). Ciro
    girilmemiş bir dönemde brüt kârı "0 − gider" diye göstermek işletmeyi tam
    gider kadar zararda gibi gösterir; bu sayı yanlış değil, *anlamsız*.
    Arayüz o durumda kartı sayı yerine "gün sonu girilmemiş" diye çiziyor.

    Taban karışmasın diye ciro iki kez veriliyor: `total` KDV **dahil**
    (müşterinin ödediği, gider kaydıyla aynı taban), `net` KDV hariç. Brüt kâr
    KDV dahil tabanda — iki tarafı da aynı yerden alıyor.
    """
    ratio = profit.expense_ratio
    # Ciro yoksa tutarlar **None** olarak gidiyor, sıfır olarak değil: `_money`
    # sıfırı "0,00 TL" diye biçimlendirir ve payload "0 TL ciro, -5.000 TL brüt
    # zarar" der. Arayüz bunu gizlese bile veriyi okuyan (duman testi, ileride
    # bir export) yanlış sayıyı görürdü.
    empty = not profit.has_income
    return {
        "label": label,
        "has_income": profit.has_income,
        "total": _money(None if empty else profit.income_gross, dash=True),
        "net": _money(None if empty else profit.income_net, dash=True),
        "expense_total": _money(profit.expense_gross),
        "gross_profit": _money(None if empty else profit.gross_profit, dash=True),
        "profit_positive": profit.gross_profit >= 0,
        "expense_ratio": float(ratio) if ratio is not None else None,
        # Yön hem renkle hem sözcükle: renk tek kanal olamaz.
        "profit_word": "kâr" if profit.gross_profit >= 0 else "zarar",
        "days": profit.income_days,
        "tickets": summary.tickets,
        "average_ticket": (
            _money(summary.average_ticket)
            if summary.average_ticket is not None
            else None
        ),
        "payments": [
            {"label": label_, "amount": _money(amount)}
            for label_, amount in summary.by_payment()
        ],
        "empty_note": (
            "Bu dönemde onaylanmış gün sonu raporu yok; ciro ve kâr "
            "hesaplanamıyor. Telegram'dan /gunsonu ile girilir."
        ),
    }


def _health_block(
    health: health_service.DataHealth, missing_income_days: list[str] | None = None
) -> dict:
    """Veri sağlığı — "bu sayılara ne kadar güvenebilirim".

    Panel doğru hesaplasa da altındaki veri eksikse sonuç yanlış olur ve
    hiçbir uyarı çıkmaz. Sessiz sıfır kuralının dashboard'daki karşılığı bu.
    """
    items = []
    if health.uncategorized:
        items.append(
            {
                "key": "uncategorized",
                "count": health.uncategorized,
                "label": "onaylı kayıt kategorisiz — kategori kırılımı eksik kalıyor",
                "tab": "expenses",
            }
        )
    if health.duplicate_receipts:
        share = health.duplicate_share
        # Etikette tam sayı yeterli: "%35,0'ı" okunurluk katmıyor, TR ondalık
        # ayracını da metne taşımak gerekiyordu.
        detail = (
            f" — harcama toplamının %{share.quantize(Decimal('1'))}'i"
            if share is not None
            else ""
        )
        items.append(
            {
                "key": "duplicates",
                "count": health.duplicate_receipts,
                "label": f"fiş mükerrer şüpheli (aynı tedarikçi/gün/tutar){detail}",
                "tab": "expenses",
            }
        )
    if health.unpriced_products:
        items.append(
            {
                "key": "unpriced",
                "count": health.unpriced_products,
                "label": "ürün kartında hiç fiyat yok — maliyet hesaplanamıyor",
                "tab": "products",
            }
        )
    if missing_income_days:
        # Liste ilk gelir kaydından sonrasını sayıyor; özelliği hiç
        # kullanmayanda boş gelir (bkz. income.missing_days).
        items.append(
            {
                "key": "missing_income",
                "count": len(missing_income_days),
                "label": (
                    "günün gün sonu raporu girilmemiş — o günlerin cirosu "
                    "kâr hesabında eksik"
                ),
                "tab": "incomes",
            }
        )
    return {"items": items, "count": len(items)}


# --------------------------------------------------------------------------- #
# Cari hesap
# --------------------------------------------------------------------------- #


def _ledger_row(row) -> dict:
    return {
        "supplier_id": row.supplier_id,
        "name": row.name,
        "opening": _money(row.opening, dash=True),
        "opening_date": row.opening_date.strftime("%Y-%m-%d") if row.opening_date else None,
        "purchases": _money(row.purchases),
        "purchase_count": row.purchase_count,
        "manual_debt": _money(row.manual_debt),
        "debt_total": _money(row.purchases + row.manual_debt),
        "paid": _money(row.paid),
        "payment_count": row.payment_count,
        "balance": _money(row.balance),
        "settled": _money(row.settled_purchases),
        "last_payment_on": (
            row.last_payment_on.strftime("%d.%m.%Y") if row.last_payment_on else None
        ),
        "last_purchase_on": (
            row.last_purchase_on.strftime("%d.%m.%Y") if row.last_purchase_on else None
        ),
        # Bakiyenin yaninda tasinan uyari: kullanici neyi bilmedigini bilmeli.
        "note": row.confidence_note,
        "opening_missing": row.opening_missing,
        "never_paid": row.never_paid,
        "stale": row.is_stale(),
        "duplicate_suspects": row.duplicate_suspects,
    }


async def build_ledger(session: AsyncSession) -> dict:
    """Cari sekmesi — tedarikci borclari, borca gore azalan."""
    from app.services import ledger

    summary = await ledger.summary(session)
    return {
        "total_debt": _money(summary.total_debt),
        "total_credit": _money(summary.total_credit),
        "suppliers_with_debt": summary.suppliers_with_debt,
        "opening_missing_count": summary.opening_missing_count,
        "never_paid_count": summary.never_paid_count,
        "stale_count": len(summary.stale()),
        "rows": [_ledger_row(r) for r in summary.rows],
    }


async def build_ledger_detail(session: AsyncSession, supplier_id: int) -> dict:
    """Tek tedarikcinin ekstresi: bakiye + veresiye alislar + odemeler."""
    from app.services import ledger

    balance, purchases, payments = await ledger.detail(session, supplier_id)
    debts = await ledger.manual_debt_rows(session, supplier_id)
    statement = ledger.movement_rows(balance, purchases, payments, debts)
    start, end, _ = rpt.period_range("this_month")
    monthly = [row for row in await rpt.fetch_rows(session, start=start, end=end) if row.supplier_id == supplier_id]
    currencies = list(await session.scalars(select(ExpenseRecord.currency).where(ExpenseRecord.receipt_id.in_([row.receipt_id for row in monthly]))))
    monthly_payments = await ledger.period_payments(session, start=start, end=end)
    supplier = await session.get(Supplier, supplier_id)
    return {
        "supplier": {"name": supplier.name, "tax_number": supplier.tax_number},
        "month": {"purchases": _money(sum((row.total for row in monthly), ZERO)) if all(currency == "TRY" for currency in currencies) else _money(None, dash=True),
                  "payments": _money(monthly_payments.get(supplier_id, ZERO))},
        "statement": [{**row, "date": _date_text(row["date"]),
                       "debit": _money(row["debit"]), "credit": _money(row["credit"]),
                       "balance": _money(row["balance"])} for row in statement],
        "balance": _ledger_row(balance),
        "debts": [
            {**d, "date": d["date"].strftime("%d.%m.%Y"), "amount": _money(d["amount"])}
            for d in debts
        ],
        "purchases": [
            {
                "receipt_id": p.receipt_id,
                "date": p.doc_date.strftime("%d.%m.%Y") if p.doc_date else "—",
                "document_number": p.document_number,
                "total": _money(p.total),
            }
            for p in purchases
        ],
        "payments": [
            {
                "id": p.id,
                "date": p.paid_on.strftime("%d.%m.%Y") if p.paid_on else "—",
                "amount": _money(p.amount),
                "method": rpt.PAYMENT_TR.get(p.method, "—") if p.method else "—",
                "note": p.note,
                "entered_by": p.entered_by,
            }
            for p in payments
        ],
    }


async def build_control_dashboard(session: AsyncSession, *, now=None) -> dict:
    """Actionable view composed from existing financial truth services."""
    from app.services import management_report, product, normalize
    now = now or datetime.now(timezone.utc)
    summary = await management_report.build_summary(session, now=now)
    inbox = await build_inbox(session, include_processing=True)
    unmapped = await product.unmapped(session)
    pending_records = list(await session.scalars(select(ExpenseRecord).join(Receipt)
        .where(Receipt.status.notin_([ReceiptStatus.approved, ReceiptStatus.rejected, ReceiptStatus.cancelled]))))
    pending_total = Decimal(0)
    incomplete = False
    for record in pending_records:
        _, _, total = normalize.reconcile_totals(record.subtotal, record.vat_total, record.grand_total)
        if record.currency != "TRY" or total is None:
            incomplete = True
        else:
            pending_total += total
    pending_expenses = [row for row in inbox["items"] if row["kind"] == "expense"]
    pending_income = [row for row in inbox["items"] if row["kind"] == "income"]
    missing_days = summary["data_quality"]["missing_income_days"]
    z_alerts = [a for a in summary["alerts"] if a["type"] in
                {"missing_z_identity", "income_data_quality", "duplicate_z_report"}]
    supplier_alert_ids = {a["entity_id"] for a in summary["alerts"] if a["entity_type"] == "supplier"}
    issues = [a for a in summary["alerts"] if a["type"] not in
              {"pending_document", "missing_income_days"}]
    return {
        "generated_at": summary["generated_at"], "period": summary["period"],
        "finance": {
            "approved_expenses": summary["kpis"]["expenses"],
            "revenue": summary["kpis"]["revenue"],
            "supplier_balance": summary["kpis"]["supplier_debt"],
            "pending_expenses": {"amount": None if incomplete else str(pending_total),
                "currency": "TRY", "count": len(pending_records), "scope": "all_time_unapproved",
                "quality_status": "unavailable" if incomplete else "complete"},
            "pending_document_count": inbox["count"],
        },
        "today": [
            {"section": "pending", "label": "Onay bekleyen belge",
             "count": sum(r["status"] == "pending_approval" for r in inbox["items"])},
            {"section": "unmapped", "label": "Tanıtılmamış ürün", "count": unmapped["count"]},
            {"section": "prices", "label": "Kontrol gerektiren fiyat değişimi",
             "count": summary["section_status"]["price_changes"]["total"]},
            {"section": "income", "label": "Eksik / bekleyen gün sonu",
             "count": len(missing_days) + len({r["receipt_id"] for r in pending_income}
                                            | {a["entity_id"] for a in z_alerts})},
            {"section": "suppliers", "label": "Kontrol gerektiren tedarikçi hesabı",
             "count": len(supplier_alert_ids)},
        ],
        "pending": {"count": len(pending_expenses), "items": pending_expenses[:25]},
        "unmapped": unmapped,
        "prices": {"items": summary["price_changes"],
                   "count": summary["section_status"]["price_changes"]["total"],
                   "excluded_pairs": summary["section_status"]["price_changes"]["excluded_pairs"]},
        "suppliers": {"items": summary["supplier_summary"], "alerts": [
            a for a in summary["alerts"] if a["entity_type"] == "supplier"]},
        "income": {"items": pending_income[:25], "count": len(pending_income),
                   "missing_days": missing_days, "alerts": z_alerts,
                   "quality": summary["data_quality"]["revenue_quality"]},
        "issues": {"count": len(issues), "items": issues[:30]},
    }
