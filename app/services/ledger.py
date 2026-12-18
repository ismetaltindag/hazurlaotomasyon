"""Cari hesap — tedarikçi borcu, ödemeler, bakiye.

Aylardır ertelenen modül. Erteleme gerekçesi teknik değildi: **ödeme takibi
tamamen kâğıt defterde.** Ağustos'ta alımların %98,3'ü veresiye ve sisteme
hiçbir ödeme girilmiyordu. Girilmeyen ödeme, bakiyeyi yanlış ama güvenilir
görünümlü yapar — bu yüzden buradaki her fonksiyon "ne kadar biliyorum"u
tutarla birlikte taşıyor.

Hesap:

    bakiye = açılış bakiyesi + veresiye alışlar + elle girilen borç − ödemeler

Üç kural pazarlığa açık değil:

1. **Açılış tarihinden önceki hareket iki kez sayılmaz.** Açılış bakiyesi
   "şu tarihte şu kadar borcum vardı" demek; o tarihten önceki faturaları ve
   ödemeleri de eklemek borcu iki katına çıkarır.
2. **`None` ile `0` aynı şey değil.** Açılış bakiyesi girilmemiş bir
   tedarikçide "borcu yoktu" varsayılmıyor; bakiye "eksik" olarak
   işaretleniyor ve ekranda öyle görünüyor.
3. **Belge borcu tek kaynaktan okunuyor** (`report.fetch_rows`). Bu bilinçli:
   mükerrer fatura modeli (Faz 2) o kaynağı kanonik-farkındalıklı yapacak ve
   cari kendiliğinden düzelecek. Ayrı bir sorgu yazmak, cariyi düzeltilmesi
   gereken ikinci bir yer yapardı.

Ölçülmüş risk: mükerrer fatura cariyi şişiriyor. 30 Ağustos yedeğinde
57.207,60 TL'nin 18.052,40'ı (%31,6) fazlalıktı ve fazlalık fişlerin **üçü de
onaydan geçmişti**. Rapor hatası burada ödeme hatasına dönüşüyor (aynı
faturayı iki kez ödemek), bu yüzden `SupplierBalance.duplicate_suspects`
uyarıyı bakiyenin yanında taşıyor.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.enums import PaymentMethod
from app.db.models import Payment, Personnel, Supplier, SupplierDebt
from app.services import report as rpt

logger = logging.getLogger(__name__)

ZERO = Decimal("0.00")

# Borç yaratan ödeme şekilleri. Nakit/kart/havale alımı kasadan çıkmış,
# tedarikçiye borç doğurmuyor. `unpaid` ("henüz ödenmedi") veresiyeden ayrı
# bir etiket ama cari açısından aynı şey: para hâlâ tedarikçide değil.
DEBT_METHODS: frozenset[PaymentMethod] = frozenset(
    {PaymentMethod.credit, PaymentMethod.unpaid}
)

# Ödeme girişi bu kadar gün yapılmadıysa bakiye "eski" sayılır. Rakamın kendisi
# önemli değil, ekranda bir uyarı çıkması önemli: bu modülün başarısızlık
# biçimi çökmek değil, sessizce güncelliğini yitirmek.
STALE_DAYS = 14


def _local_day(value: datetime | None) -> str | None:
    """UTC datetime → "YYYY-AA-GG" (yerel gün). None korunur.

    Doğrudan `value.date()` yazmak **bir gün kaydırıyor**: 12 Ağustos yerel
    gece yarısı UTC'de 11 Ağustos 21:00. Denetim kaydına o hâliyle yazıldığında
    "12.08'de ödedim" diyen kullanıcı defterde 11.08 görüyor ve mutabakat
    tutmuyor. Testler bunu yakaladı.
    """
    local = rpt.as_local(value)
    return local.date().isoformat() if local else None


def _to_utc(value) -> datetime | None:
    """`date` ya da `datetime` → UTC datetime. None korunur."""
    if value is None:
        return None
    if isinstance(value, datetime):
        moment = value
    else:
        moment = datetime.combine(value, datetime.min.time())
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=rpt.TZ)
    return moment.astimezone(rpt.timezone.utc)


@dataclass
class PaymentRow:
    id: int
    amount: Decimal
    paid_on: datetime | None  # yerel saat
    method: PaymentMethod | None
    note: str | None
    entered_by: str | None


@dataclass
class PurchaseRow:
    receipt_id: int
    doc_date: datetime | None  # yerel saat
    document_number: str | None
    total: Decimal


@dataclass
class SupplierBalance:
    """Tek tedarikçinin cari durumu — ve o durumun ne kadar güvenilir olduğu."""

    supplier_id: int
    name: str

    opening: Decimal | None          # None = hiç girilmedi
    opening_date: datetime | None
    purchases: Decimal               # açılış tarihinden sonraki veresiye alışlar
    purchase_count: int
    paid: Decimal                    # açılış tarihinden sonraki ödemeler
    payment_count: int
    last_payment_on: datetime | None
    last_purchase_on: datetime | None
    duplicate_suspects: int = 0
    settled_purchases: Decimal = ZERO   # nakit/kart/havale — borç değil, bilgi

    manual_debt: Decimal = ZERO

    @property
    def balance(self) -> Decimal:
        """Borç. Açılış girilmemişse yalnızca sistemdeki hareketi yansıtır."""
        return (self.opening or ZERO) + self.purchases + self.manual_debt - self.paid

    @property
    def opening_missing(self) -> bool:
        """Açılış bakiyesi hiç girilmemiş mi?

        Girilmemişse `balance` "sistemden sonraki borç"tur, gerçek borç değil.
        Ekran bunu söylemek zorunda.
        """
        return self.opening is None

    @property
    def never_paid(self) -> bool:
        """Bu tedarikçiye hiç ödeme girilmemiş mi?

        Borcu olan ama hiç ödemesi olmayan bir tedarikçi ya gerçekten
        ödenmemiştir ya da ödemeler kâğıtta kalmıştır. İkisi çok farklı ve
        ayırt etmenin tek yolu sormak — bu yüzden bayrak.
        """
        return self.payment_count == 0

    def is_stale(self, today: date | None = None) -> bool:
        """Bakiye güncelliğini yitirmiş mi (uzun süre ödeme girilmemiş)?"""
        if self.balance <= ZERO:
            return False
        if self.last_payment_on is None:
            return True
        reference = today or datetime.now(rpt.TZ).date()
        return (reference - self.last_payment_on.date()).days > STALE_DAYS

    @property
    def confidence_note(self) -> str | None:
        """Bakiyenin yanında gösterilecek uyarı — yoksa None.

        Tek bir cümle: kullanıcı bakiyeye bakarken neyi bilmediğini bilmeli.
        """
        parts: list[str] = []
        if self.opening_missing:
            parts.append("açılış bakiyesi girilmedi")
        if self.never_paid and self.balance > ZERO:
            parts.append("hiç ödeme girilmedi")
        if self.duplicate_suspects:
            parts.append(f"{self.duplicate_suspects} mükerrer şüphesi")
        return " · ".join(parts) if parts else None


@dataclass
class LedgerSummary:
    """Tüm tedarikçilerin toplu görünümü."""

    rows: list[SupplierBalance] = field(default_factory=list)

    @property
    def total_debt(self) -> Decimal:
        return sum((r.balance for r in self.rows if r.balance > ZERO), ZERO)

    @property
    def total_credit(self) -> Decimal:
        """Fazla ödeme (alacak) — eksi bakiyelerin toplamı, pozitif olarak.

        Ayrı taşınıyor çünkü borçla netleştirmek gerçek durumu saklar: bir
        tedarikçiye fazla ödeyip diğerine borçlu olmak, "borcum yok" demek
        değil.
        """
        return -sum((r.balance for r in self.rows if r.balance < ZERO), ZERO)

    @property
    def suppliers_with_debt(self) -> int:
        return sum(1 for r in self.rows if r.balance > ZERO)

    @property
    def opening_missing_count(self) -> int:
        return sum(1 for r in self.rows if r.opening_missing)

    @property
    def never_paid_count(self) -> int:
        return sum(1 for r in self.rows if r.never_paid and r.balance > ZERO)

    def stale(self, today: date | None = None) -> list[SupplierBalance]:
        return [r for r in self.rows if r.is_stale(today)]


# --------------------------------------------------------------------------- #
# Okuma
# --------------------------------------------------------------------------- #


async def period_payments(
    session: AsyncSession, *, start: datetime, end: datetime
) -> dict[int, Decimal]:
    """Payment totals by paid_on in [start, end), independent of opening cutoff.

    This is turnover information, not a new ledger balance calculation.
    Payment has no currency column; amounts use the existing ledger currency.
    """
    rows = await session.execute(
        select(Payment.supplier_id, func.sum(Payment.amount))
        .where(Payment.paid_on >= start, Payment.paid_on < end)
        .group_by(Payment.supplier_id)
    )
    return {supplier_id: Decimal(amount) for supplier_id, amount in rows}


async def _payments_by_supplier(
    session: AsyncSession,
) -> dict[int, list[PaymentRow]]:
    """Tüm ödemeler, tedarikçiye göre gruplu — tek sorguda.

    Tedarikçi başına ayrı sorgu **bilerek yapılmıyor**: fiyat listesinde aynı
    kalıp 155 ürün için 311 sorguya çıkmıştı ve paneli yavaşlatıyor.
    """
    entered = await session.execute(
        select(Payment, Personnel.name)
        .outerjoin(Personnel, Payment.entered_by_id == Personnel.id)
        .order_by(Payment.paid_on.desc(), Payment.id.desc())
    )
    grouped: dict[int, list[PaymentRow]] = {}
    for payment, person_name in entered.all():
        grouped.setdefault(payment.supplier_id, []).append(
            PaymentRow(
                id=payment.id,
                amount=Decimal(payment.amount or 0),
                paid_on=rpt.as_local(payment.paid_on),
                method=payment.method,
                note=payment.note,
                entered_by=person_name,
            )
        )
    return grouped


async def _duplicate_counts(session: AsyncSession) -> dict[int, int]:
    """Tedarikçi başına mükerrer şüphesi sayısı.

    Mevcut (kaba) tespiti yeniden kullanıyor: `health.duplicate_groups`.
    Faz 2'de gerçek mükerrer modeli gelince buradaki çağrı da onunla
    değişecek; iki ayrı mükerrer tanımı üretmiyoruz.
    """
    from app.services import health

    counts: dict[int, int] = {}
    try:
        groups = await health.duplicate_groups(session)
    except Exception:
        # Uyarı bilgilendirme amaçlı; hesaplanamazsa bakiye yine doğru.
        logger.warning("Mükerrer şüphesi sayılamadı", exc_info=True)
        return counts

    for group in groups:
        supplier_id = getattr(group, "supplier_id", None)
        if supplier_id is None:
            continue
        extras = max(len(getattr(group, "receipt_ids", []) or []) - 1, 0)
        if extras:
            counts[supplier_id] = counts.get(supplier_id, 0) + extras
    return counts


async def summary(session: AsyncSession) -> LedgerSummary:
    """Tüm tedarikçilerin cari durumu — borca göre azalan.

    Borcu ve hareketi olmayan tedarikçiler listeye girmiyor: 40 tedarikçinin
    30'u nakit çalışıyorsa cari ekranı onları göstermemeli, aksi hâlde gerçek
    borçlar gürültüde kaybolur.
    """
    suppliers = (
        await session.scalars(
            select(Supplier).where(Supplier.merged_into_id.is_(None))
        )
    ).all()
    by_id = {s.id: s for s in suppliers}

    # Borç tek kaynaktan: onaylı gider satırları (bkz. modül açıklaması).
    rows = await rpt.fetch_rows(session, start=None, end=None)
    payments = await _payments_by_supplier(session)
    debts = await session.scalars(select(SupplierDebt))
    debts_by_supplier: dict[int, list[SupplierDebt]] = {}
    for debt in debts:
        debts_by_supplier.setdefault(debt.supplier_id, []).append(debt)
    duplicates = await _duplicate_counts(session)

    acc: dict[int, dict] = {}

    def slot(supplier_id: int) -> dict:
        return acc.setdefault(
            supplier_id,
            {
                "purchases": ZERO,
                "count": 0,
                "settled": ZERO,
                "last_purchase": None,
            },
        )

    for row in rows:
        if row.supplier_id is None or row.supplier_id not in by_id:
            continue
        supplier = by_id[row.supplier_id]
        cutoff = supplier.opening_balance_date
        moment = row.doc_date
        # Açılış tarihinden önceki alış, açılış bakiyesinin içinde sayılır.
        if cutoff is not None and moment is not None:
            if moment < rpt.as_local(cutoff):
                continue

        bucket = slot(row.supplier_id)
        if row.payment_method in DEBT_METHODS:
            bucket["purchases"] += row.total
            bucket["count"] += 1
            if moment and (
                bucket["last_purchase"] is None or moment > bucket["last_purchase"]
            ):
                bucket["last_purchase"] = moment
        else:
            bucket["settled"] += row.total

    result: list[SupplierBalance] = []
    for supplier_id, supplier in by_id.items():
        bucket = acc.get(supplier_id)
        supplier_payments = payments.get(supplier_id, [])
        cutoff_local = rpt.as_local(supplier.opening_balance_date)

        # Açılış tarihinden önceki ödemeler de bakiyenin içinde.
        counted = [
            p
            for p in supplier_payments
            if cutoff_local is None or p.paid_on is None or p.paid_on >= cutoff_local
        ]
        paid = sum((p.amount for p in counted), ZERO)
        manual_debt = sum(
            (d.amount for d in debts_by_supplier.get(supplier_id, [])
             if cutoff_local is None or rpt.as_local(d.incurred_on) >= cutoff_local),
            ZERO,
        )

        opening = (
            Decimal(supplier.opening_balance)
            if supplier.opening_balance is not None
            else None
        )

        if bucket is None and not counted and not manual_debt and opening in (None, ZERO):
            continue  # hiç hareketi yok, listeye girmiyor

        result.append(
            SupplierBalance(
                supplier_id=supplier_id,
                name=supplier.name,
                opening=opening,
                opening_date=cutoff_local,
                purchases=bucket["purchases"] if bucket else ZERO,
                purchase_count=bucket["count"] if bucket else 0,
                paid=paid,
                payment_count=len(counted),
                last_payment_on=counted[0].paid_on if counted else None,
                last_purchase_on=bucket["last_purchase"] if bucket else None,
                duplicate_suspects=duplicates.get(supplier_id, 0),
                settled_purchases=bucket["settled"] if bucket else ZERO,
                manual_debt=manual_debt,
            )
        )

    result.sort(key=lambda r: (r.balance, r.purchases), reverse=True)
    return LedgerSummary(rows=result)


async def detail(
    session: AsyncSession, supplier_id: int
) -> tuple[SupplierBalance, list[PurchaseRow], list[PaymentRow]]:
    """Tek tedarikçinin bakiyesi + veresiye alışları + ödemeleri.

    Ekstre ekranı bu: bakiyenin nasıl oluştuğu görülmeden ödeme yapılmamalı.
    """
    supplier = await session.get(Supplier, supplier_id)
    if supplier is None:
        raise ValueError("Tedarikçi bulunamadı.")

    full = await summary(session)
    balance = next(
        (r for r in full.rows if r.supplier_id == supplier_id),
        SupplierBalance(
            supplier_id=supplier_id,
            name=supplier.name,
            opening=(
                Decimal(supplier.opening_balance)
                if supplier.opening_balance is not None
                else None
            ),
            opening_date=rpt.as_local(supplier.opening_balance_date),
            purchases=ZERO,
            purchase_count=0,
            paid=ZERO,
            payment_count=0,
            last_payment_on=None,
            last_purchase_on=None,
        ),
    )

    cutoff_local = rpt.as_local(supplier.opening_balance_date)
    rows = await rpt.fetch_rows(session, start=None, end=None)
    purchases = [
        PurchaseRow(
            receipt_id=row.receipt_id,
            doc_date=row.doc_date,
            document_number=row.document_number,
            total=row.total,
        )
        for row in rows
        if row.supplier_id == supplier_id
        and row.payment_method in DEBT_METHODS
        and (cutoff_local is None or row.doc_date is None or row.doc_date >= cutoff_local)
    ]
    purchases.sort(key=lambda p: (p.doc_date or datetime.min.replace(tzinfo=rpt.TZ)))

    payments = (await _payments_by_supplier(session)).get(supplier_id, [])
    payments = [
        p
        for p in payments
        if cutoff_local is None or p.paid_on is None or p.paid_on >= cutoff_local
    ]
    return balance, purchases, payments


# --------------------------------------------------------------------------- #
# Yazma
# --------------------------------------------------------------------------- #


def parse_amount(raw) -> Decimal:
    """Kullanıcının yazdığı tutarı okur — form/komut girişi için.

    Fiş metnini ayrıştıran `normalize.parse_money` DEĞİL: orada "1.430,41 TL"
    gibi bir belge metni var (birden çok tutarı toplamak gibi işleri de var),
    burada insanın elle yazdığı tek bir sayı. Panel düzeltmesinde bu ayrım
    zaten yapılmıştı; cari de aynı ayrıştırıcıyı kullanıyor ki "5000" her
    yerde aynı şeyi ifade etsin.
    """
    from app.services.expense import EditError, parse_form_money

    try:
        value = parse_form_money(raw)
    except EditError as exc:
        raise ValueError(str(exc)) from None
    if value is None:
        raise ValueError("Tutar okunamadı. Örnek: 5000 ya da 5.000,50")
    if value <= 0:
        raise ValueError("Tutar sıfırdan büyük olmalı.")
    return value


def parse_day(raw, *, today: date | None = None) -> datetime:
    """"GG.AA.YYYY" / "YYYY-AA-GG" / boş → ödeme tarihi.

    Boş bırakılırsa **bugün**. Gelecek tarih reddediliyor: ileri tarihli bir
    ödeme bakiyeyi bugünden düşürür ve o para henüz çıkmamıştır.
    """
    text = str(raw or "").strip()
    reference = today or datetime.now(rpt.TZ).date()
    if not text:
        chosen = reference
    else:
        chosen = None
        for fmt in ("%d.%m.%Y", "%Y-%m-%d", "%d/%m/%Y", "%d.%m.%y"):
            try:
                chosen = datetime.strptime(text, fmt).date()
                break
            except ValueError:
                continue
        if chosen is None:
            raise ValueError("Tarih okunamadı. Örnek: 02.09.2026")
    if chosen > reference:
        raise ValueError("İleri tarihli ödeme girilemez.")
    return _to_utc(chosen)


async def add_payment(
    session: AsyncSession,
    *,
    supplier_id: int,
    amount,
    actor: Personnel,
    paid_on=None,
    method: PaymentMethod | None = None,
    note: str | None = None,
) -> Payment:
    """Ödeme kaydeder. Bakiyeyi **yazmıyor** — bakiye her zaman türetiliyor.

    Saklanan bir bakiye ile hareketlerden hesaplanan bakiye bir gün ayrışır ve
    hangisinin doğru olduğu bilinmez. Tek gerçek hareketlerdir.
    """
    supplier = await session.get(Supplier, supplier_id)
    if supplier is None:
        raise ValueError("Tedarikçi bulunamadı.")
    if supplier.merged_into_id is not None:
        raise ValueError(
            f"{supplier.name} başka bir tedarikçiyle birleştirilmiş; "
            "ödeme birleştirilen karta girilmeli."
        )

    value = amount if isinstance(amount, Decimal) else parse_amount(amount)
    when = paid_on if isinstance(paid_on, datetime) else parse_day(paid_on)

    if method in DEBT_METHODS:
        # "Veresiye ödeme" diye bir şey yok; bunu kabul etmek bakiyeyi
        # düşürürken borcu da artırırdı.
        raise ValueError("Ödeme şekli veresiye/ödenmedi olamaz.")

    payment = Payment(
        supplier_id=supplier_id,
        amount=value,
        paid_on=when,
        method=method,
        note=(note or "").strip()[:255] or None,
        entered_by_id=actor.id,
    )
    session.add(payment)
    await session.flush()

    from app.services import expense as expense_svc

    await expense_svc.audit(
        session,
        actor_id=actor.id,
        action="payment_add",
        receipt_id=None,
        old=None,
        new={
            "payment_id": payment.id,
            "supplier_id": supplier_id,
            "supplier": supplier.name,
            "amount": str(value),
            "paid_on": _local_day(when),
            "method": method.value if method else None,
        },
        source="panel",
    )
    await expense_svc.audit(session, actor_id=actor.id, action="add_supplier_payment",
        new={"payment_id": payment.id, "supplier_id": supplier_id, "amount": str(value),
             "paid_on": _local_day(when), "method": method.value if method else None}, source="panel")
    await session.commit()
    logger.warning(
        "Ödeme girildi (%s): %s → %s TL", actor.name, supplier.name, value
    )
    return payment


async def delete_payment(
    session: AsyncSession, payment_id: int, *, actor: Personnel
) -> str:
    """Yanlış girilen ödemeyi siler — denetim kaydına eski değeri yazarak.

    Satır gerçekten siliniyor (iptal bayrağı değil) çünkü bakiye hareketlerden
    hesaplanıyor ve "iptal edilmiş ödeme" her hesaba ayrıca dışlama koşulu
    eklemek demekti. Kaybolan bilgi yok: denetim kaydı silinen ödemenin
    tamamını `old_value` içinde taşıyor.
    """
    payment = await session.get(Payment, payment_id)
    if payment is None:
        raise ValueError("Ödeme bulunamadı.")
    supplier = await session.get(Supplier, payment.supplier_id)

    snapshot = {
        "payment_id": payment.id,
        "supplier_id": payment.supplier_id,
        "supplier": supplier.name if supplier else None,
        "amount": str(Decimal(payment.amount or 0)),
        "paid_on": _local_day(payment.paid_on),
        "method": payment.method.value if payment.method else None,
        "note": payment.note,
    }

    from app.services import expense as expense_svc

    await expense_svc.audit(
        session,
        actor_id=actor.id,
        action="payment_delete",
        receipt_id=None,
        old=snapshot,
        new=None,
        source="panel",
    )
    await session.delete(payment)
    await session.commit()
    logger.warning(
        "Ödeme silindi (%s): %s TL / %s",
        actor.name, snapshot["amount"], snapshot["supplier"],
    )
    return f"{snapshot['amount']} TL ödeme silindi ({snapshot['supplier']})."


async def set_opening_balance(
    session: AsyncSession,
    supplier_id: int,
    *,
    amount,
    actor: Personnel,
    as_of=None,
    note: str | None = None,
) -> SupplierBalance:
    """Açılış bakiyesi yazar: "şu tarihte şu kadar borcum vardı".

    Tarih zorunlu ve hesabın merkezinde: o tarihten önceki fatura ve ödemeler
    bakiyenin içinde sayılıp tekrar toplanmıyor. Tarih olmadan aynı borç iki
    kez görünürdü.

    Sıfır kabul ediliyor ve `None`'dan farklı: "borcu yoktu" bir bilgidir,
    "girilmedi" bilgi yokluğudur.
    """
    supplier = await session.get(Supplier, supplier_id)
    if supplier is None:
        raise ValueError("Tedarikçi bulunamadı.")

    text = str(amount).strip() if amount is not None else ""
    if text == "":
        raise ValueError("Açılış bakiyesi boş olamaz. Borç yoksa 0 yazın.")

    from app.services.expense import EditError, parse_form_money

    try:
        value = parse_form_money(text)
    except EditError as exc:
        raise ValueError(str(exc)) from None
    if value is None:
        raise ValueError("Tutar okunamadı. Örnek: 12500 ya da 12.500,75")
    if value < 0:
        raise ValueError("Açılış bakiyesi eksi olamaz.")

    when = as_of if isinstance(as_of, datetime) else parse_day(as_of)

    old = {
        "opening_balance": (
            str(Decimal(supplier.opening_balance))
            if supplier.opening_balance is not None
            else None
        ),
        "opening_balance_date": _local_day(supplier.opening_balance_date),
    }

    supplier.opening_balance = value
    supplier.opening_balance_date = when
    supplier.opening_balance_by_id = actor.id
    supplier.opening_balance_at = datetime.now(rpt.timezone.utc)
    supplier.opening_balance_note = (note or "").strip()[:255] or None

    from app.services import expense as expense_svc

    await expense_svc.audit(
        session,
        actor_id=actor.id,
        action="opening_balance_set",
        receipt_id=None,
        old=old,
        new={
            "supplier_id": supplier_id,
            "supplier": supplier.name,
            "opening_balance": str(value),
            "opening_balance_date": _local_day(when),
        },
        source="panel",
    )
    await session.commit()
    logger.warning(
        "Açılış bakiyesi (%s): %s → %s TL / %s",
        actor.name, supplier.name, value, _local_day(when),
    )

    full = await summary(session)
    return next(
        (r for r in full.rows if r.supplier_id == supplier_id),
        SupplierBalance(
            supplier_id=supplier_id,
            name=supplier.name,
            opening=value,
            opening_date=rpt.as_local(when),
            purchases=ZERO,
            purchase_count=0,
            paid=ZERO,
            payment_count=0,
            last_payment_on=None,
            last_purchase_on=None,
        ),
    )


# --------------------------------------------------------------------------- #
# Telegram metni
# --------------------------------------------------------------------------- #


def balance_text(balance: SupplierBalance) -> str:
    """Tek tedarikçinin bakiyesi — bot cevabı.

    Bakiye tek başına yazılmıyor: neyin toplandığı ve neyin bilinmediği
    aynı mesajda. "12.500 TL borç" demek, açılış bakiyesi girilmemişse
    yanlış bilgi vermek olur.
    """
    lines = [f"*{balance.name}*"]
    if balance.opening is not None:
        lines.append(
            f"Açılış ({balance.opening_date:%d.%m.%Y}): {rpt.money(balance.opening)}"
        )
    lines.append(
        f"Veresiye alış ({balance.purchase_count}): {rpt.money(balance.purchases)}"
    )
    if balance.manual_debt:
        lines.append(f"Elle girilen borç: {rpt.money(balance.manual_debt)}")
    lines.append(f"Ödeme ({balance.payment_count}): {rpt.money(balance.paid)}")
    lines.append(f"*Bakiye: {rpt.money(balance.balance)}*")

    if balance.last_payment_on:
        lines.append(f"Son ödeme: {balance.last_payment_on:%d.%m.%Y}")

    note = balance.confidence_note
    if note:
        lines.append(f"\n⚠️ {note}")
    if balance.opening_missing:
        lines.append(
            "Bu tutar yalnızca sisteme girmiş alışları yansıtıyor; "
            "sistemden önceki borç dahil değil."
        )
    return "\n".join(lines)


def summary_text(ledger: LedgerSummary, top_n: int = 10) -> str:
    """Tüm cari — bot cevabı. Borçlular önce."""
    if not ledger.rows:
        return (
            "Cari hesapta hareket yok. Veresiye alış girildiğinde ve ödeme "
            "kaydedildiğinde burada görünecek."
        )

    lines = [
        f"*Cari toplam borç: {rpt.money(ledger.total_debt)}*",
        f"{ledger.suppliers_with_debt} tedarikçi",
    ]
    if ledger.total_credit > ZERO:
        lines.append(f"Fazla ödeme (alacak): {rpt.money(ledger.total_credit)}")
    lines.append("")

    for row in ledger.rows[:top_n]:
        mark = " ⚠️" if row.confidence_note else ""
        lines.append(f"{row.name[:28]} — {rpt.money(row.balance)}{mark}")

    if len(ledger.rows) > top_n:
        lines.append(f"… ve {len(ledger.rows) - top_n} tedarikçi daha")

    uyarilar = []
    if ledger.opening_missing_count:
        uyarilar.append(
            f"{ledger.opening_missing_count} tedarikçide açılış bakiyesi girilmedi"
        )
    if ledger.never_paid_count:
        uyarilar.append(f"{ledger.never_paid_count} tedarikçide hiç ödeme girilmedi")
    if uyarilar:
        lines.append("\n⚠️ " + " · ".join(uyarilar))
        lines.append("Bu tedarikçilerin bakiyesi gerçek borcu göstermiyor olabilir.")

    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Tedarikçi çözümleme (Telegram komutu için)
# --------------------------------------------------------------------------- #


@dataclass
class Match:
    """`/odeme GÜRMAR 5000` yazıldığında hangi tedarikçi kastedildi?"""

    exact: Supplier | None = None
    candidates: list[Supplier] = field(default_factory=list)


async def find_supplier(session: AsyncSession, text: str) -> Match:
    """Yazılan adı tedarikçi kartına eşler — **tahmin etmeden**.

    Tek aday varsa onu döner. Birden fazla aday varsa hiçbirini seçmez,
    listeyi döner ve kullanıcı seçer: yanlış tedarikçiye girilen ödeme iki
    bakiyeyi birden bozar (birinde eksik, diğerinde fazla) ve fark edilmesi
    aylar sürer.

    Eşleşme sırası, tedarikçi kaydındaki mevcut mantıkla aynı: tam ad →
    normalize edilmiş ad → parça içerme. Yeni bir benzerlik ölçütü
    uydurulmuyor.
    """
    from app.services import supplier as supplier_svc

    query = (text or "").strip()
    if len(query) < 2:
        raise ValueError("Tedarikçi adı en az 2 harf olmalı.")

    alive = await session.scalars(
        select(Supplier).where(Supplier.merged_into_id.is_(None))
    )
    suppliers = list(alive)
    normalized = supplier_svc.normalize_name(query)

    # 1) Normalize edilmiş ad birebir aynı
    for supplier in suppliers:
        if supplier.normalized_name and supplier.normalized_name == normalized:
            return Match(exact=supplier)

    # 2) Yazılan metin adın içinde geçiyor (kullanıcı kısa yazar: "GÜRMAR")
    folded = supplier_svc.fold(query)
    contains = [
        s for s in suppliers if folded and folded in supplier_svc.fold(s.name)
    ]
    if len(contains) == 1:
        return Match(exact=contains[0])
    if contains:
        return Match(candidates=sorted(contains, key=lambda s: s.name)[:8])

    # 3) Bulanık benzerlik — yalnızca aday olarak, asla otomatik seçim değil
    scored = [
        (supplier_svc.similarity(normalized, s.normalized_name or ""), s)
        for s in suppliers
    ]
    close = [s for score, s in sorted(scored, reverse=True, key=lambda x: x[0]) if score >= 0.55]
    return Match(candidates=close[:8])


async def manual_debt_rows(session: AsyncSession, supplier_id: int) -> list[dict]:
    """Account entries, with the same opening cutoff as the ledger balance."""
    supplier = await session.get(Supplier, supplier_id)
    if supplier is None:
        raise ValueError("Tedarikçi bulunamadı.")
    cutoff = rpt.as_local(supplier.opening_balance_date)
    result = await session.execute(
        select(SupplierDebt, Personnel.name)
        .outerjoin(Personnel, SupplierDebt.entered_by_id == Personnel.id)
        .where(SupplierDebt.supplier_id == supplier_id)
        .order_by(SupplierDebt.incurred_on, SupplierDebt.id)
    )
    return [
        {"id": debt.id, "date": rpt.as_local(debt.incurred_on),
         "amount": debt.amount, "note": debt.note, "entered_by": name}
        for debt, name in result
        if cutoff is None or rpt.as_local(debt.incurred_on) >= cutoff
    ]


async def add_debt(
    session: AsyncSession, *, supplier_id: int, amount, actor: Personnel,
    incurred_on=None, note: str | None = None,
) -> SupplierDebt:
    """Record an explicit manual debt without creating an expense document."""
    supplier = await session.get(Supplier, supplier_id)
    if supplier is None:
        raise ValueError("Tedarikçi bulunamadı.")
    if supplier.merged_into_id is not None:
        raise ValueError("Bu tedarikçi birleştirilmiş; kalan hesaba borç girin.")
    from decimal import InvalidOperation
    try:
        value = parse_amount(amount)
    except (InvalidOperation, TypeError):
        raise ValueError("Geçerli bir tutar girin.") from None
    if not value.is_finite():
        raise ValueError("Geçerli bir tutar girin.")
    when = parse_day(incurred_on)
    debt = SupplierDebt(
        supplier_id=supplier_id, amount=value, incurred_on=when,
        note=(note or "").strip()[:255] or None, entered_by_id=actor.id,
    )
    session.add(debt)
    await session.flush()
    from app.services.expense import audit
    await audit(
        session, actor_id=actor.id, action="supplier_debt_add", receipt_id=None,
        old=None,
        new={"debt_id": debt.id, "supplier_id": supplier_id, "amount": str(value),
             "incurred_on": _local_day(when), "note": debt.note},
        source="panel",
    )
    await audit(session, actor_id=actor.id, action="manual_supplier_adjustment",
        new={"debt_id": debt.id, "supplier_id": supplier_id, "amount": str(value),
             "incurred_on": _local_day(when), "note": debt.note}, source="panel")
    await session.commit()
    return debt


async def delete_debt(session: AsyncSession, debt_id: int, *, actor: Personnel) -> int:
    """Remove an incorrect manual entry, preserving its audit snapshot."""
    debt = await session.get(SupplierDebt, debt_id)
    if debt is None:
        raise ValueError("Borç kaydı bulunamadı.")
    supplier_id = debt.supplier_id
    from app.services.expense import audit
    await audit(
        session, actor_id=actor.id, action="supplier_debt_delete", receipt_id=None,
        old={"debt_id": debt.id, "supplier_id": supplier_id, "amount": str(debt.amount),
             "incurred_on": _local_day(debt.incurred_on), "note": debt.note},
        new=None, source="panel",
    )
    await session.delete(debt)
    await session.commit()
    return supplier_id


def movement_rows(balance, purchases, payments, debts):
    """Running balance is a presentation of the ledger's already-scoped facts."""
    events = []
    for p in purchases:
        events.append(dict(date=p.doc_date, order=1, id=p.receipt_id, kind="Fatura / alış",
            debit=p.total, credit=ZERO, receipt_id=p.receipt_id, note=p.document_number))
    for p in payments:
        events.append(dict(date=p.paid_on, order=2, id=p.id, kind="Ödeme",
            debit=ZERO, credit=p.amount, receipt_id=None, note=p.note))
    for d in debts:
        events.append(dict(date=d["date"], order=3, id=d["id"], kind="Manuel borç / düzeltme",
            debit=d["amount"], credit=ZERO, receipt_id=None, note=d["note"]))
    events.sort(key=lambda row: (row["date"] or datetime.min.replace(tzinfo=rpt.TZ),
                                  row["order"], row["id"]))
    running = balance.opening or ZERO
    rows = []
    if balance.opening is not None:
        rows.append(dict(date=balance.opening_date, kind="Açılış bakiyesi",
            debit=max(running, ZERO), credit=max(-running, ZERO), balance=running,
            receipt_id=None, note="Önceki dönemden devir"))
    for row in events:
        running += row["debit"] - row["credit"]
        rows.append(dict(row, balance=running))
    return rows
