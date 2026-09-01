"""Dashboard KPI'ları, dönem karşılaştırması ve aksiyon merkezi.

Üç şey burada sessizce bozulur ve bozulduğunda yönetici yanlış karar verir:

- **Kısmi ay karşılaştırması.** Ayın 12'sinde 12 günü 31 güne kıyaslamak her
  ay başı "işletme çöküyor" gösterir. Kıyas aynı gün aralığı üzerinden.
- **Sıfıra bölme.** Geçen ay kayıt yoksa yüzde yok; "+%100" uydurmak olur.
- **Problemli belge sayısı.** Kovalar mercek, bölümleme değil: aynı fiş üç
  kovada görünebilir ama KPI'da bir kez sayılmalı.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.enums import PaymentMethod, ReceiptStatus, Role
from app.db.models import Base, Category, ExpenseRecord, Personnel, Receipt
from app.services import health
from app.services import report as rpt
from app.web import api

TZ = rpt.TZ


@pytest_asyncio.fixture
async def session(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path/'dash.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        s.add(
            Personnel(telegram_user_id=1, name="İsmet", role=Role.admin, is_active=True)
        )
        s.add(Category(code="market", label_tr="Market", is_active=True))
        await s.flush()
        yield s
    await engine.dispose()


async def _expense(
    session,
    *,
    total,
    when,
    status=ReceiptStatus.approved,
    payment=PaymentMethod.cash,
    confidence=None,
    supplier="MIGROS",
):
    """Belge + gider kaydı. `when` yerel tarih (datetime.date ya da datetime)."""
    receipt = Receipt(
        uploader_id=1,
        status=status,
        mime_type="image/jpeg",
        field_confidence=confidence,
    )
    session.add(receipt)
    await session.flush()
    moment = when if isinstance(when, datetime) else datetime(
        when.year, when.month, when.day, 9, 0, tzinfo=TZ
    )
    session.add(
        ExpenseRecord(
            receipt_id=receipt.id,
            supplier_name=supplier,
            document_date=moment.astimezone(timezone.utc),
            grand_total=Decimal(total) if total is not None else None,
            payment_method=payment,
        )
    )
    await session.flush()
    return receipt


# --------------------------------------------------------------------------- #
# Dönem karşılaştırması
# --------------------------------------------------------------------------- #
def _at(iso: str) -> datetime:
    """Yerel saatle bir an — dönem sınırları yerel takvime göre hesaplanıyor."""
    return datetime.fromisoformat(iso).replace(tzinfo=TZ)


def test_comparison_aligns_same_day_span():
    """Ayın 12'si: 1–12 Ağustos ile 1–12 Temmuz kıyaslanır."""
    c = rpt.month_to_date_comparison(_at("2026-08-12T15:00:00"))
    assert (c.days, c.month_days, c.truncated) == (12, 12, False)
    assert c.current_label == "1–12 Ağustos"
    assert c.previous_label == "1–12 Temmuz"
    # Kıyas penceresi kırpılmadıysa ayın tamamıyla aynı sınır — ikinci sorgu yok.
    assert c.compare_end == c.current_end
    # Yarı açık aralık: 12 Ağustos'un kayıtları içeride.
    assert c.current_end == rpt._to_utc_bound(_at("2026-08-13T00:00:00").date())


def test_comparison_truncates_when_previous_month_is_shorter():
    """31 Mart ↔ Şubat: kıyas 28 güne iner, 'bu ay' toplamı kırpılmaz."""
    c = rpt.month_to_date_comparison(_at("2026-03-31T10:00:00"))
    assert (c.days, c.month_days, c.truncated) == (28, 31, True)
    assert c.current_label == "1–28 Mart"
    assert c.previous_label == "1–28 Şubat"
    # Ayın tamamı 31 Mart'ı kapsar ama kıyas penceresi 28 Mart'ta biter.
    assert c.current_end > c.compare_end


def test_comparison_crosses_year_and_writes_the_year():
    """Ocak ↔ Aralık: yıl ayrışınca etikete yazılır, yoksa yazılmaz."""
    c = rpt.month_to_date_comparison(_at("2026-01-05T10:00:00"))
    assert c.current_label == "1–5 Ocak 2026"
    assert c.previous_label == "1–5 Aralık 2025"
    assert c.previous_start == rpt._to_utc_bound(_at("2025-12-01T00:00:00").date())


def test_comparison_on_first_day_of_month():
    """Ayın 1'inde tek gün kıyaslanır; '1–1' yazmıyoruz."""
    c = rpt.month_to_date_comparison(_at("2026-03-01T10:00:00"))
    assert (c.days, c.truncated) == (1, False)
    assert c.current_label == "1 Mart"
    assert c.previous_label == "1 Şubat"


@pytest.mark.parametrize(
    "current,previous,expected",
    [
        ("112", "100", Decimal("12.0")),
        ("88", "100", Decimal("-12.0")),
        ("100", "100", Decimal("0.0")),
    ],
)
def test_change_percent(current, previous, expected):
    assert rpt.change_percent(Decimal(current), Decimal(previous)) == expected


def test_change_percent_is_none_when_previous_is_zero():
    """Sıfırdan artışın yüzdesi yok — '+%100' uydurmak olurdu."""
    assert rpt.change_percent(Decimal("500"), Decimal("0")) is None
    assert rpt.change_percent(Decimal("0"), Decimal("0")) is None


# --------------------------------------------------------------------------- #
# Dashboard toplamları
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_dashboard_totals_use_the_same_rows_as_report(session):
    """`build_range_report` ile `fetch_rows` aynı satır kümesinden geçer."""
    now = _at("2026-08-12T15:00:00")
    await _expense(session, total="100.00", when=_at("2026-08-03T09:00:00"))
    await _expense(session, total="50.00", when=_at("2026-08-11T09:00:00"))

    c = rpt.month_to_date_comparison(now)
    report = await rpt.build_range_report(
        session, start=c.current_start, end=c.current_end, label="Bu ay"
    )
    rows = await rpt.fetch_rows(session, start=c.current_start, end=c.current_end)
    assert report.total == Decimal("150.00")
    assert [r.receipt_id for r in report.rows] == [r.receipt_id for r in rows]


@pytest.mark.asyncio
async def test_dashboard_change_ignores_days_after_the_window(session):
    """Geçen ayın 12'sinden sonraki kayıtlar kıyasa girmez.

    Temmuz'un tamamı 900 TL ama ilk 12 günü 100 TL. Ağustos'un ilk 12 günü
    120 TL. Tam ay kıyası %-87 gösterirdi; doğru cevap %+20.
    """
    await _expense(session, total="120.00", when=_at("2026-08-05T09:00:00"))
    await _expense(session, total="100.00", when=_at("2026-07-05T09:00:00"))
    await _expense(session, total="800.00", when=_at("2026-07-28T09:00:00"))

    c = rpt.month_to_date_comparison(_at("2026-08-12T15:00:00"))
    window = await rpt.build_range_report(
        session, start=c.current_start, end=c.compare_end, label="x"
    )
    previous = await rpt.build_range_report(
        session, start=c.previous_start, end=c.previous_end, label="y"
    )
    assert window.total == Decimal("120.00")
    assert previous.total == Decimal("100.00")

    block = api._change_block(window.total, previous.total, c)
    assert block["percent"] == 20.0
    assert block["text"] == "+%20,0"
    assert block["word"] == "artış"
    assert block["direction"] == "up"


@pytest.mark.asyncio
async def test_change_block_explains_truncated_window(session):
    """Kırpılan kıyas penceresi kullanıcıya yazılır."""
    c = rpt.month_to_date_comparison(_at("2026-03-31T10:00:00"))
    block = api._change_block(Decimal("100"), Decimal("100"), c)
    assert block["word"] == "değişim yok"
    assert "ilk 28 güne göre" in block["note"]


@pytest.mark.asyncio
async def test_change_block_says_so_when_previous_period_is_empty(session):
    c = rpt.month_to_date_comparison(_at("2026-08-12T15:00:00"))
    block = api._change_block(Decimal("500"), Decimal("0"), c)
    assert block["percent"] is None
    assert block["text"] == "—"
    assert block["word"] == "kıyas yok"
    assert "kayıt yok" in block["note"]


@pytest.mark.asyncio
async def test_dashboard_only_counts_approved(session):
    """Onaylanmamış fiş toplamı şişirmez — rapor kuralı burada da geçerli."""
    today = datetime.now(TZ)
    await _expense(session, total="100.00", when=today)
    await _expense(
        session, total="900.00", when=today, status=ReceiptStatus.pending_approval
    )

    data = await api.build_dashboard(session)
    assert data["today"]["total"]["value"] == 100.0
    assert data["today"]["count"] == 1


# --------------------------------------------------------------------------- #
# Aksiyon merkezi
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_action_center_empty_when_nothing_waits(session):
    await _expense(session, total="100.00", when=datetime.now(TZ))

    action = await api.build_action_center(session)
    assert action["items"] == []
    assert action["count"] == 0
    assert action["counts"] == {"pending": 0, "duplicates": 0, "problems": 0}


@pytest.mark.asyncio
async def test_action_center_buckets_carry_receipt_ids(session):
    """Her kova ilgili fişlere iniş için id taşır."""
    today = datetime.now(TZ)
    ready = await _expense(
        session, total="100.00", when=today, status=ReceiptStatus.pending_approval
    )
    no_payment = await _expense(
        session,
        total="100.00",
        when=today,
        status=ReceiptStatus.needs_information,
        payment=None,
    )
    duplicate = await _expense(
        session, total="100.00", when=today, status=ReceiptStatus.duplicate_suspected
    )

    action = await api.build_action_center(session)
    buckets = {item["key"]: item for item in action["items"]}

    assert buckets["pending_approval"]["receipt_ids"] == [ready.id]
    assert buckets["payment_missing"]["receipt_ids"] == [no_payment.id]
    assert buckets["duplicate_suspected"]["receipt_ids"] == [duplicate.id]
    # Kuyrukta olmayan kovalar listede hiç görünmez.
    assert "unreadable" not in buckets


@pytest.mark.asyncio
async def test_problem_count_is_distinct_receipts_not_bucket_sum(session):
    """Aynı fiş birden çok kovada görünür ama KPI'da bir kez sayılır.

    Ödeme şekli yok + tutar yok: iki kovada da var. Kovaların toplamı 2,
    problemli belge sayısı 1.
    """
    receipt = await _expense(
        session,
        total=None,
        when=datetime.now(TZ),
        status=ReceiptStatus.needs_information,
        payment=None,
    )

    action = await api.build_action_center(session)
    buckets = {item["key"]: item["count"] for item in action["items"]}
    assert buckets["payment_missing"] == 1
    assert buckets["amount_or_date_missing"] == 1
    assert action["counts"]["problems"] == 1
    assert action["items"][0]["receipt_ids"] != []
    assert receipt.id in action["items"][0]["receipt_ids"]


@pytest.mark.asyncio
async def test_action_center_ignores_the_period_filter(session):
    """Sekiz ay önceki bekleyen fiş de listede: bekleyen iş dönemle solmaz."""
    old = datetime.now(TZ) - timedelta(days=240)
    await _expense(
        session, total="100.00", when=old, status=ReceiptStatus.pending_approval
    )

    action = await api.build_action_center(session)
    buckets = {item["key"]: item["count"] for item in action["items"]}
    assert buckets["pending_approval"] == 1
    assert action["counts"]["pending"] == 1


@pytest.mark.asyncio
async def test_low_confidence_bucket_uses_the_same_threshold(session):
    """Şüpheli alan eşiği fallback eşiğiyle aynı olmalı (0,70)."""
    await _expense(
        session,
        total="100.00",
        when=datetime.now(TZ),
        status=ReceiptStatus.pending_approval,
        confidence={"grand_total": 0.55, "supplier_name": 0.95},
    )

    action = await api.build_action_center(session)
    buckets = {item["key"]: item["count"] for item in action["items"]}
    assert buckets["low_confidence"] == 1
    assert api.LOW_CONFIDENCE == 0.70


@pytest.mark.asyncio
async def test_dashboard_counts_match_action_center(session):
    """KPI sayaçları ile liste aynı kaynaktan gelir; ayrışmaları imkânsız."""
    today = datetime.now(TZ)
    await _expense(
        session, total="100.00", when=today, status=ReceiptStatus.pending_approval
    )
    await _expense(
        session, total="100.00", when=today, status=ReceiptStatus.duplicate_suspected
    )

    data = await api.build_dashboard(session)
    action = await api.build_action_center(session)
    assert data["counts"] == action["counts"]
    assert data["counts"]["pending"] == 1
    assert data["counts"]["duplicates"] == 1


# --------------------------------------------------------------------------- #
# Değişim kırılımı
# --------------------------------------------------------------------------- #
def _group(*pairs):
    """(etiket, adet, tutar) üçlüleri — Report.by_* çıktısının şekli."""
    return [(label, 1, Decimal(amount)) for label, amount in pairs]


def test_diff_block_sorts_by_magnitude_not_sign():
    """En büyük düşüş de en büyük artış kadar bilgi taşır."""
    block = api._diff_block(
        _group(("Et", "1000"), ("Alkol", "100")),
        _group(("Et", "900"), ("Alkol", "900")),
        kind="kategori",
    )
    labels = [item["label"] for item in block["items"]]
    assert labels == ["Alkol", "Et"]  # -800 önce, +100 sonra
    assert block["items"][0]["delta"]["text"] == "-800,00 TL"
    assert block["items"][1]["delta"]["text"] == "+100,00 TL"
    assert block["items"][0]["direction"] == "down"


def test_diff_block_marks_new_and_vanished_instead_of_percent():
    """Sıfırdan yüzde üretmek yerine sözcük: 'yeni' / 'kayboldu'."""
    block = api._diff_block(
        _group(("Yeni tedarikçi", "500")),
        _group(("Eski tedarikçi", "300")),
        kind="tedarikçi",
    )
    states = {item["label"]: item["state"] for item in block["items"]}
    assert states["Yeni tedarikçi"] == "yeni"
    assert states["Eski tedarikçi"] == "kayboldu"


def test_diff_block_folds_tail_without_hiding_it():
    """Sessiz kesme yok: kalan kalemlerin toplamı söylenir."""
    current = _group(*[(f"K{i}", str(100 * (10 - i))) for i in range(8)])
    block = api._diff_block(current, [], kind="kategori", limit=5)
    assert len(block["items"]) == 5
    assert block["folded"]["count"] == 3
    # İlk beş: 1000..600. Kalan üç kalem: 500 + 400 + 300 = 1200
    assert block["folded"]["delta"]["text"] == "+1.200,00 TL"


def test_diff_block_explains_missing_categories():
    """Kategori atanmamışsa kırılım tek satıra düşer; gerekçesi yazılır."""
    block = api._diff_block(
        _group(("(atanmadı)", "1000")), _group(("(atanmadı)", "400")), kind="kategori"
    )
    assert "kategori atanmadığı" in block["note"]


def test_diff_block_says_nothing_changed():
    block = api._diff_block(
        _group(("Et", "500")), _group(("Et", "500")), kind="kategori"
    )
    assert block["items"] == []
    assert "fark yok" in block["note"]


# --------------------------------------------------------------------------- #
# Veresiye alımlar
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_credit_block_groups_by_supplier_and_is_not_a_balance(session):
    """Veresiye kartı bakiye değil: ödemeler sistemde tutulmuyor."""
    today = datetime.now(TZ)
    await _expense(
        session, total="1000.00", when=today, payment=PaymentMethod.credit,
        supplier="THE KASAP",
    )
    await _expense(
        session, total="500.00", when=today, payment=PaymentMethod.credit,
        supplier="THE KASAP",
    )
    await _expense(
        session, total="500.00", when=today, payment=PaymentMethod.cash,
        supplier="MIGROS",
    )

    report = await rpt.build_report(session, "this_month")
    block = api._credit_block(report, "1–28 Ağustos")

    assert block["total"]["value"] == 1500.0
    assert block["count"] == 2
    assert block["items"][0]["label"] == "THE KASAP"
    assert block["items"][0]["count"] == 2
    assert round(block["share"]) == 75  # 1500 / 2000
    # Etiket koddan geliyor: ekranda "borç" yazma riski kaynağında kesiliyor.
    assert "bakiye değil" in block["note"]
    assert "borç" not in block["note"]


@pytest.mark.asyncio
async def test_credit_block_filters_on_enum_not_localized_label(session):
    """Filtre `payment_method` enum'u üzerinden; TR etiket değişse de çalışır."""
    today = datetime.now(TZ)
    await _expense(
        session, total="100.00", when=today, payment=PaymentMethod.credit
    )
    report = await rpt.build_report(session, "this_month")
    assert report.rows[0].payment_method is PaymentMethod.credit
    assert api._credit_block(report, "x")["count"] == 1


# --------------------------------------------------------------------------- #
# Eğilim ve veri sağlığı
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_by_month_is_chronological_not_alphabetical(session):
    """Regresyon: aylar etikete göre sıralanınca Ağustos Temmuz'un önüne geçiyordu.

    Tek aylı veride görünmeyen, iki aylı veride eğilim grafiğini ters çeviren
    bir hataydı: "Ağustos 2026" < "Temmuz 2026" alfabetik olarak doğru.
    """
    await _expense(session, total="100.00", when=_at("2026-07-10T09:00:00"))
    await _expense(session, total="900.00", when=_at("2026-08-10T09:00:00"))
    await _expense(session, total="500.00", when=_at("2026-12-10T09:00:00"))

    report = await rpt.build_report(session, "all")
    labels = [label for label, _, _ in report.by_month()]
    assert labels == ["Temmuz 2026", "Ağustos 2026", "Aralık 2026"]


@pytest.mark.asyncio
async def test_undated_record_falls_into_its_upload_month(session):
    """Belge tarihi okunamamış kayıt yükleme tarihinin ayına düşer.

    `fetch_rows` bunu `coalesce(document_date, created_at)` ile yapıyor;
    amaç hiçbir onaylı kaydın rapor dışında kalmaması. Yani "Tarihsiz"
    grubu pratikte hiç oluşmuyor — kayıt bir aya mutlaka giriyor.
    """
    receipt = Receipt(
        uploader_id=1, status=ReceiptStatus.approved, mime_type="image/jpeg"
    )
    session.add(receipt)
    await session.flush()
    session.add(ExpenseRecord(receipt_id=receipt.id, grand_total=Decimal("50.00")))
    await session.flush()

    report = await rpt.build_report(session, "all")
    labels = [label for label, _, _ in report.by_month()]
    assert labels != ["Tarihsiz"]
    assert len(labels) == 1
    # Yükleme ayı = bugünün ayı
    now = datetime.now(TZ)
    assert labels[0] == f"{rpt.TR_MONTHS[now.month]} {now.year}"


def test_trend_block_says_which_months_are_missing():
    """Kayıt olmayan ay sıfırla doldurulmuyor; fark söyleniyor."""
    report = rpt.Report(period_key="custom", label="x", start=None, end=None, rows=[])
    block = api._trend_block(report, "Mart – Ağustos", months=6)
    assert block["items"] == []
    assert "Son 6 ayın 0 ayında" in block["note"]


@pytest.mark.asyncio
async def test_health_counts_uncategorized_only_for_approved(session):
    """Bekleyen fişin kategorisi kuyrukta atanacak; sayaç onaylıları sayar."""
    today = datetime.now(TZ)
    await _expense(session, total="100.00", when=today)
    await _expense(
        session, total="100.00", when=today, status=ReceiptStatus.pending_approval
    )

    result = await health.data_health(session)
    assert result.uncategorized == 1


@pytest.mark.asyncio
async def test_health_duplicate_group_keeps_lowest_id_as_original(session):
    """Aynı tedarikçi + gün + tutar: fazlalıklar en küçük id dışındakiler."""
    day = datetime(2026, 7, 20, 9, 0, tzinfo=TZ)
    first = await _expense(session, total="841.67", when=day)
    second = await _expense(session, total="841.67", when=day)
    third = await _expense(session, total="841.67", when=day)
    await _expense(session, total="99.00", when=day)  # tek başına, grup değil

    result = await health.data_health(session)
    assert len(result.duplicate_groups) == 1
    group = result.duplicate_groups[0]
    assert group.receipt_ids == sorted([first.id, second.id, third.id])
    assert group.extra_ids == sorted([second.id, third.id])
    assert result.duplicate_receipts == 2
    assert result.duplicate_amount == Decimal("1683.34")
    # 841,67 x 3 + 99 = 2624,01 -> fazlalığın payı %64,2
    assert result.duplicate_share == Decimal("64.2")


@pytest.mark.asyncio
async def test_health_share_is_none_without_records(session):
    result = await health.data_health(session)
    assert result.duplicate_share is None
    assert result.duplicate_receipts == 0
