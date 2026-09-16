"""Gelir kaydı, Z raporu okuma ve kârlılık.

Burada sessizce bozulabilecek ve bozulduğunda yönetici yanlış karar veren
şeyler:

- **Kümülatif toplam.** Z raporu cihazın ilk kullanımından beri biriken toplamı
  da basıyor; onu günün cirosu sanmak bir günü milyonlarca liralık gelir gibi
  gösterir. Şema/prompt bunu yasaklıyor, burada da sözleşmenin durduğu test
  ediliyor.
- **Sıfıra bölme ve sıfır ciro.** Ciro girilmemiş dönemde gider/ciro oranı
  ve brüt kâr üretmek "tam gider kadar zarardasınız" demek olur.
- **Eksik gün.** İlk kayıttan önceki günleri eksik saymak, özelliği yeni
  kullanana kullanılmamış bir modülü hata gibi gösterir.
- **Tutmayan hesap sessiz düzeltilmiyor.** Ödeme kırılımı ciroya eşit değilse
  uyarılır, sayı değişmez.
"""
from __future__ import annotations

from datetime import date, datetime, time, timezone
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.enums import PaymentMethod, ReceiptKind, ReceiptStatus, Role
from app.db.models import Base, DailyIncome, ExpenseRecord, Personnel, Receipt
from app.services import income
from app.services import report as rpt
from app.services import reminder
from app.vision.base import ExtractionResult
from app.vision.schema_income import INCOME_JSON_SCHEMA, INCOME_PROFILE, INCOME_SYSTEM_PROMPT

TZ = rpt.TZ


@pytest_asyncio.fixture
async def session(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path/'inc.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        s.add(Personnel(telegram_user_id=1, name="İsmet", role=Role.admin))
        await s.flush()
        yield s
    await engine.dispose()


def _utc_midnight(day: date) -> datetime:
    return datetime.combine(day, time.min, tzinfo=timezone.utc)


async def _income(
    session,
    *,
    day: date,
    gross: str,
    vat: str | None = None,
    cash: str | None = None,
    card: str | None = None,
    tickets: int | None = None,
    status: ReceiptStatus = ReceiptStatus.approved,
) -> DailyIncome:
    receipt = Receipt(uploader_id=1, status=status, kind=ReceiptKind.income)
    session.add(receipt)
    await session.flush()
    record = DailyIncome(
        receipt_id=receipt.id,
        report_date=_utc_midnight(day),
        z_number="0042",
        gross_total=Decimal(gross),
        vat_total=Decimal(vat) if vat else None,
        cash_total=Decimal(cash) if cash else None,
        card_total=Decimal(card) if card else None,
        ticket_count=tickets,
    )
    session.add(record)
    await session.flush()
    return record


async def _expense(session, *, day: date, total: str) -> None:
    receipt = Receipt(uploader_id=1, status=ReceiptStatus.approved)
    session.add(receipt)
    await session.flush()
    session.add(
        ExpenseRecord(
            receipt_id=receipt.id,
            supplier_name="MIGROS",
            document_date=datetime.combine(day, time(12), tzinfo=TZ).astimezone(
                timezone.utc
            ),
            grand_total=Decimal(total),
            payment_method=PaymentMethod.cash,
        )
    )
    await session.flush()


def _result(data: dict) -> ExtractionResult:
    return ExtractionResult(
        data=data,
        model_used="test-model",
        confidence=data.get("field_confidence", {}),
        critical_fields=INCOME_PROFILE.critical_fields,
    )


# --------------------------------------------------------------------------- #
# Sözleşme
# --------------------------------------------------------------------------- #
def test_prompt_forbids_cumulative_totals():
    """Kümülatif toplam yasağı promptta AÇIKÇA duruyor.

    Bu tek satırlık kontrol bir davranışı değil, bir sözleşmeyi koruyor: yasak
    promptan düşerse model "GENEL TOPLAM"ı okur ve bir günün cirosu cihazın
    ömrü boyunca yaptığı satış olur. Sayı o kadar büyük ki grafiği bozar ama
    onu üreten satır hiçbir testte görünmez.
    """
    for needle in ("KÜMÜLATİF", "GENEL TOPLAM", "KUM. TOPLAM"):
        assert needle in INCOME_SYSTEM_PROMPT
    assert "BUNLARI KULLANMA" in INCOME_SYSTEM_PROMPT


def test_income_profile_criticals_exclude_supplier():
    """Fallback kararı Z raporunda olmayan bir alana bakmıyor.

    Gider profilinde `supplier_name` kritik; Z raporunda tedarikçi diye bir
    alan yok. Eksik alanın güveni 0 sayılıp her rapor Opus'a gönderilseydi
    maliyet iki katına çıkardı.
    """
    assert INCOME_PROFILE.critical_fields == ("gross_total", "report_date")
    assert "supplier_name" not in INCOME_JSON_SCHEMA["properties"]


def test_min_critical_confidence_uses_profile_fields():
    result = _result(
        {
            "field_confidence": {
                "gross_total": 0.9,
                "report_date": 0.55,
                "vat_total": 0.2,
                "z_number": 0.1,
            }
        }
    )
    # vat_total/z_number kritik değil; en düşük kritik 0.55
    assert result.min_critical_confidence == pytest.approx(0.55)


# --------------------------------------------------------------------------- #
# Okuma
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_apply_extraction_normalizes_and_reconciles(session):
    receipt = Receipt(uploader_id=1, status=ReceiptStatus.processing, kind=ReceiptKind.income)
    session.add(receipt)
    await session.flush()

    draft = await income.apply_extraction(
        session,
        receipt,
        _result(
            {
                "is_z_report": True,
                "readability": "good",
                "report_date": "2026-08-29",
                "z_number": "0137",
                "register_id": "KASA-1",
                # Ara toplam basılı değil: aritmetikle türetilmeli, tahminle değil
                "gross_total_raw": "18.450,75",
                "vat_total_raw": "1.677,34",
                "payment_breakdown": {
                    "cash_raw": "6.200,00",
                    "card_raw": "11.050,75",
                    "meal_card_raw": "1.200,00",
                },
                "ticket_count": 143,
                "field_confidence": {
                    "report_date": 0.95, "gross_total": 0.93,
                    "vat_total": 0.9, "z_number": 0.88,
                },
                "warnings": [],
            }
        ),
    )

    record = draft.income
    assert record.gross_total == Decimal("18450.75")
    assert record.vat_total == Decimal("1677.34")
    assert record.subtotal == Decimal("16773.41")   # türetildi
    assert record.cash_total == Decimal("6200.00")
    assert record.ticket_count == 143
    assert rpt.as_local(record.report_date).date() == date(2026, 8, 29)
    assert receipt.status is ReceiptStatus.pending_approval
    # Kırılım toplamı ciroya eşit -> uyarı yok
    assert draft.warnings == []


@pytest.mark.asyncio
async def test_breakdown_mismatch_warns_without_changing_numbers(session):
    receipt = Receipt(uploader_id=1, status=ReceiptStatus.processing, kind=ReceiptKind.income)
    session.add(receipt)
    await session.flush()

    draft = await income.apply_extraction(
        session,
        receipt,
        _result(
            {
                "is_z_report": True,
                "readability": "good",
                "report_date": "2026-08-29",
                "gross_total_raw": "10.000,00",
                "vat_total_raw": "900,00",
                # Kart satırı okunmamış: toplam 6.000, ciro 10.000
                "payment_breakdown": {"cash_raw": "6.000,00"},
                "field_confidence": {
                    "report_date": 0.9, "gross_total": 0.9,
                    "vat_total": 0.9, "z_number": 0.5,
                },
                "warnings": [],
            }
        ),
    )

    assert any("Ödeme kırılımı" in w for w in draft.warnings)
    # Sessiz düzeltme yok: ciro da kırılım da olduğu gibi duruyor
    assert draft.income.gross_total == Decimal("10000.00")
    assert draft.income.cash_total == Decimal("6000.00")
    assert draft.income.card_total is None


@pytest.mark.asyncio
async def test_unreadable_total_cannot_go_to_approval(session):
    """Ciro okunamadıysa onay düğmesi verilmiyor.

    Yönetici neyi onayladığını bilmeden onaylamamalı; gider tarafındaki
    `needs_information` durumunun karşılığı.
    """
    receipt = Receipt(uploader_id=1, status=ReceiptStatus.processing, kind=ReceiptKind.income)
    session.add(receipt)
    await session.flush()

    await income.apply_extraction(
        session,
        receipt,
        _result(
            {
                "is_z_report": True,
                "readability": "poor",
                "report_date": "2026-08-29",
                "gross_total_raw": None,
                "field_confidence": {
                    "report_date": 0.8, "gross_total": 0.1,
                    "vat_total": 0.1, "z_number": 0.1,
                },
                "warnings": ["Günlük toplam ile kümülatif toplam ayırt edilemedi"],
            }
        ),
    )
    assert receipt.status is ReceiptStatus.needs_information


@pytest.mark.asyncio
async def test_non_z_report_is_flagged_and_blocked(session):
    receipt = Receipt(uploader_id=1, status=ReceiptStatus.processing, kind=ReceiptKind.income)
    session.add(receipt)
    await session.flush()

    draft = await income.apply_extraction(
        session,
        receipt,
        _result(
            {
                "is_z_report": False,
                "readability": "good",
                "report_date": "2026-08-29",
                "gross_total_raw": "120,00",
                "field_confidence": {
                    "report_date": 0.9, "gross_total": 0.9,
                    "vat_total": 0.9, "z_number": 0.2,
                },
                "warnings": ["Bu bir satış fişi"],
            }
        ),
    )
    assert draft.is_z_report is False
    assert receipt.status is ReceiptStatus.needs_information
    assert any("gün sonu raporuna benzemiyor" in w for w in draft.warnings)


@pytest.mark.asyncio
async def test_second_report_same_day_is_suspected_not_blocked(session):
    """Aynı güne ikinci Z raporu engellenmiyor, şüphe olarak bildiriliyor.

    İki yazarkasası olan işletme aynı gün iki rapor basar; kısıt koymak ikinci
    kasayı sisteme sokulamaz hâle getirirdi.
    """
    first = await _income(session, day=date(2026, 8, 29), gross="5000")

    receipt = Receipt(uploader_id=1, status=ReceiptStatus.processing, kind=ReceiptKind.income)
    session.add(receipt)
    await session.flush()
    draft = await income.apply_extraction(
        session,
        receipt,
        _result(
            {
                "is_z_report": True,
                "readability": "good",
                "report_date": "2026-08-29",
                "gross_total_raw": "3.000,00",
                "register_id": "KASA-2",
                "z_number": "0042",
                "field_confidence": {
                    "report_date": 0.9, "gross_total": 0.9,
                    "vat_total": 0.9, "z_number": 0.9,
                },
                "warnings": [],
            }
        ),
    )

    assert receipt.status is ReceiptStatus.pending_approval   # engellenmedi
    note = next(w for w in draft.warnings if "zaten" in w)
    assert f"#{first.receipt_id}" in note


# --------------------------------------------------------------------------- #
# Sorgular ve kârlılık
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_only_approved_incomes_are_counted(session):
    await _income(session, day=date(2026, 8, 10), gross="1000")
    await _income(
        session, day=date(2026, 8, 11), gross="9999",
        status=ReceiptStatus.pending_approval,
    )
    start, end, _ = rpt.month_range(2026, 8)
    summary = await income.build_summary(session, start=start, end=end)
    assert summary.gross == Decimal("1000")
    assert summary.count == 1


@pytest.mark.asyncio
async def test_profitability_without_income_returns_no_ratio(session):
    """Ciro yoksa oran ve kâr üretilmiyor.

    "0 TL ciro, -5.000 TL brüt zarar" teknik olarak doğru ama işletmeyi tam
    gider kadar zararda gösterir; ciro bilinmiyor olmakla sıfır olmak aynı
    şey değil.
    """
    await _expense(session, day=date(2026, 8, 10), total="5000")
    start, end, _ = rpt.month_range(2026, 8)

    profit = await income.profitability(session, start=start, end=end)
    assert profit.has_income is False
    assert profit.expense_ratio is None
    assert profit.expense_gross == Decimal("5000")


@pytest.mark.asyncio
async def test_profitability_with_income(session):
    await _income(session, day=date(2026, 8, 10), gross="10000", vat="900")
    await _expense(session, day=date(2026, 8, 10), total="4000")
    start, end, _ = rpt.month_range(2026, 8)

    profit = await income.profitability(session, start=start, end=end)
    assert profit.income_gross == Decimal("10000")
    assert profit.gross_profit == Decimal("6000")
    assert profit.expense_ratio == Decimal("40.0")
    assert profit.has_income is True


@pytest.mark.asyncio
async def test_average_ticket_none_when_counts_unread(session):
    """Fiş sayısı okunmadıysa ortalama sepet üretilmiyor (sıfır değil)."""
    await _income(session, day=date(2026, 8, 10), gross="10000")
    start, end, _ = rpt.month_range(2026, 8)
    summary = await income.build_summary(session, start=start, end=end)
    assert summary.tickets is None
    assert summary.average_ticket is None


@pytest.mark.asyncio
async def test_average_ticket_when_counted(session):
    await _income(session, day=date(2026, 8, 10), gross="10000", tickets=100)
    start, end, _ = rpt.month_range(2026, 8)
    summary = await income.build_summary(session, start=start, end=end)
    assert summary.tickets == 100
    assert summary.average_ticket == Decimal("100.00")


@pytest.mark.asyncio
async def test_payment_breakdown_skips_unread_types(session):
    await _income(session, day=date(2026, 8, 10), gross="10000", cash="4000", card="6000")
    start, end, _ = rpt.month_range(2026, 8)
    summary = await income.build_summary(session, start=start, end=end)
    labels = [label for label, _ in summary.by_payment()]
    assert labels == ["Kredi/banka kartı", "Nakit"]   # tutara göre azalan
    assert "Yemek kartı" not in labels                # hiç okunmadı, sıfır yazmıyoruz


# --------------------------------------------------------------------------- #
# Eksik günler
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_missing_days_empty_when_feature_unused(session):
    """Hiç gelir kaydı yoksa eksik gün listesi boş.

    Özelliği yeni kullanmaya başlayan birine "30 gün eksik" yazmak,
    kullanılmamış bir modülü hata gibi göstermek olurdu.
    """
    await _expense(session, day=date(2026, 8, 5), total="100")
    start, end, _ = rpt.month_range(2026, 8)
    assert await income.missing_days(session, start=start, end=end) == []


@pytest.mark.asyncio
async def test_missing_days_starts_at_first_record_and_skips_today(session):
    await _income(session, day=date(2026, 8, 10), gross="1000")
    await _income(session, day=date(2026, 8, 13), gross="1000")
    start, end, _ = rpt.month_range(2026, 8)

    missing = await income.missing_days(
        session, start=start, end=end, today=date(2026, 8, 15)
    )
    # 1–9 Ağustos sayılmıyor (ilk kayıttan önce), 15'i sayılmıyor (bugün)
    assert missing == ["2026-08-11", "2026-08-12", "2026-08-14"]


# --------------------------------------------------------------------------- #
# Hatırlatma
# --------------------------------------------------------------------------- #
def test_parse_hour_disables_on_garbage():
    assert reminder.parse_hour("23:30") == time(23, 30)
    assert reminder.parse_hour("") is None
    assert reminder.parse_hour("   ") is None
    # Bozuk değerde varsayılana DÜŞMÜYOR: yanlış saatte hatırlatmak, hiç
    # hatırlatmamaktan kötü.
    assert reminder.parse_hour("yirmiüç") is None
    assert reminder.parse_hour("23-30") is None


def test_seconds_until_rolls_to_tomorrow():
    now = datetime(2026, 8, 30, 23, 45, tzinfo=TZ)
    # 23:30 geçmiş -> yarının 23:30'u (23 saat 45 dakika)
    assert reminder.seconds_until(time(23, 30), now) == pytest.approx(23 * 3600 + 45 * 60)
    # 23:50 henüz gelmedi -> 5 dakika
    assert reminder.seconds_until(time(23, 50), now) == pytest.approx(300)


@pytest.mark.asyncio
async def test_reminder_silent_when_income_entered(session):
    """O gün girilmişse hatırlatma gönderilmiyor.

    Girdiği hâlde hatırlatma alan kullanıcı bildirimleri kapatır, sonra
    gerçekten gerekli olanı da görmez.
    """
    day = date(2026, 8, 29)
    await _income(session, day=day, gross="1000")
    assert await reminder.needs_reminder(session, day) is False
    assert await reminder.needs_reminder(session, date(2026, 8, 28)) is True


@pytest.mark.asyncio
async def test_rejected_income_does_not_count_as_entered(session):
    day = date(2026, 8, 29)
    await _income(session, day=day, gross="1000", status=ReceiptStatus.rejected)
    assert await reminder.needs_reminder(session, day) is True


# --------------------------------------------------------------------------- #
# Panel bloğu
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_panel_income_block_hides_numbers_without_income(session):
    """Ciro yoksa panel sayı yerine gerekçe gösteriyor."""
    from app.web import api

    await _expense(session, day=date(2026, 8, 10), total="5000")
    # Dönem "all": testler bugünün hangi ay olduğuna bağlı OLMAMALI.
    # İlk hâlleri "this_month" kullanıyordu ve 31 Ağustos'ta geçip 1 Eylül'de
    # kırıldılar — Ağustos verisi artık "bu ay" değildi. Tarihe bağımlı test,
    # kod bozulmadan kırmızıya döner ve güveni yok eder.
    payload = await api.build_incomes(session, "all")

    summary = payload["summary"]
    assert summary["has_income"] is False
    assert summary["total"]["text"] == "—"
    assert summary["gross_profit"]["text"] == "—"
    assert summary["expense_ratio"] is None
    assert summary["empty_note"]


@pytest.mark.asyncio
async def test_panel_income_block_reports_profit(session):
    from app.web import api

    await _income(
        session, day=date(2026, 8, 10), gross="10000", vat="900",
        cash="4000", card="6000", tickets=80,
    )
    await _expense(session, day=date(2026, 8, 10), total="4000")
    # Dönem "all": testler bugünün hangi ay olduğuna bağlı OLMAMALI.
    # İlk hâlleri "this_month" kullanıyordu ve 31 Ağustos'ta geçip 1 Eylül'de
    # kırıldılar — Ağustos verisi artık "bu ay" değildi. Tarihe bağımlı test,
    # kod bozulmadan kırmızıya döner ve güveni yok eder.
    payload = await api.build_incomes(session, "all")

    summary = payload["summary"]
    assert summary["has_income"] is True
    assert summary["total"]["value"] == 10000.0
    assert summary["gross_profit"]["value"] == 6000.0
    assert summary["profit_positive"] is True
    # Yön sözcükle de veriliyor: renk tek kanal olamaz.
    assert summary["profit_word"] == "kâr"
    assert summary["expense_ratio"] == 40.0
    assert [p["label"] for p in summary["payments"]] == ["Kredi/banka kartı", "Nakit"]
    assert len(payload["rows"]) == 1
    assert payload["days"] == [{"date": "2026-08-10", "amount": payload["days"][0]["amount"]}]


@pytest.mark.asyncio
async def test_panel_income_block_marks_loss_with_word(session):
    """Gider ciroyu aşınca 'zarar' sözcüğü ve negatif işaret birlikte gidiyor."""
    from app.web import api

    await _income(session, day=date(2026, 8, 10), gross="1000")
    await _expense(session, day=date(2026, 8, 10), total="4000")
    # Dönem "all": testler bugünün hangi ay olduğuna bağlı OLMAMALI.
    # İlk hâlleri "this_month" kullanıyordu ve 31 Ağustos'ta geçip 1 Eylül'de
    # kırıldılar — Ağustos verisi artık "bu ay" değildi. Tarihe bağımlı test,
    # kod bozulmadan kırmızıya döner ve güveni yok eder.
    payload = await api.build_incomes(session, "all")

    summary = payload["summary"]
    assert summary["profit_positive"] is False
    assert summary["profit_word"] == "zarar"
    assert summary["gross_profit"]["value"] == -3000.0


@pytest.mark.asyncio
async def test_dashboard_health_lists_missing_income_days(session):
    from app.web import api

    await _income(session, day=date(2026, 8, 10), gross="1000")
    # Dönem "all": testler bugünün hangi ay olduğuna bağlı OLMAMALI.
    # İlk hâlleri "this_month" kullanıyordu ve 31 Ağustos'ta geçip 1 Eylül'de
    # kırıldılar — Ağustos verisi artık "bu ay" değildi. Tarihe bağımlı test,
    # kod bozulmadan kırmızıya döner ve güveni yok eder.
    payload = await api.build_incomes(session, "all")
    # Dönem içinde ilk kayıttan sonra bugüne kadarki günler eksik sayılıyor;
    # sayı ile not ayrışmamalı.
    if payload["missing_days"]:
        assert str(len(payload["missing_days"])) in payload["missing_note"]
    else:
        assert payload["missing_note"] == ""
