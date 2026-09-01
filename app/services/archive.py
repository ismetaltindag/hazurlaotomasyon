"""Arşivle ve temizle — belgeleri dosya olarak dışarı çıkar, kayıtları sil.

Amaç ay başında defteri sıfırlamak: eski kayıtlar veritabanından çıkıyor ama
**hiçbir şey kaybolmuyor** — belgeler orijinal hâlleriyle bir ZIP'e, kayıtlar
da o ZIP'in içindeki Excel'e yazılıyor.

Tek değişmez kural: **arşiv diske yazılmadan hiçbir şey silinmiyor.** Sıra
tersine dönerse (önce sil, sonra arşivle) arşiv üretimi patladığında kayıtlar
gitmiş olur ve geri dönüşü yoktur. Bu yüzden `archive_and_purge` arşivi
üretip diske yazmayı başaramazsa silme adımına hiç geçmiyor.

Arşivin biçimi bilerek ZIP + orijinal dosyalar (muhasebe paketindeki gibi
birleştirilmiş PDF değil): bu bir teslim değil **yedek**. Orijinal dosya
bozulmadan durmalı ki gerektiğinde yeniden yüklenebilsin. `zipfile` stdlib,
yeni bağımlılık yok.

Silinenler/korunanlar `purge.py`'deki kararla aynı: personel, kategoriler,
tedarikçiler ve denetim kaydı korunuyor; audit satırlarının `receipt_id`'si
NULL'lanıyor ki olmayan fişe işaret etmesin.
"""
from __future__ import annotations

import asyncio
import logging
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
from io import BytesIO
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.enums import ReceiptKind, ReceiptStatus
from app.db.models import DailyIncome, ExpenseRecord, Personnel, Receipt
from app.services import report as rpt

logger = logging.getLogger(__name__)

ARCHIVE_SUBDIR = "arsiv"

STATUS_TR: dict[ReceiptStatus, str] = {
    ReceiptStatus.received: "Alındı",
    ReceiptStatus.quality_check_failed: "Görüntü yetersiz",
    ReceiptStatus.processing: "Okunuyor",
    ReceiptStatus.needs_information: "Bilgi bekliyor",
    ReceiptStatus.duplicate_suspected: "Mükerrer şüphesi",
    ReceiptStatus.pending_approval: "Onay bekliyor",
    ReceiptStatus.approved: "Onaylandı",
    ReceiptStatus.rejected: "Reddedildi",
    ReceiptStatus.processing_failed: "Okunamadı",
    ReceiptStatus.cancelled: "İptal",
}


def _slug(text: str | None, limit: int = 40) -> str:
    """Dosya adına uygun hâl — ASCII, boşluksuz."""
    if not text:
        return "bilinmiyor"
    table = str.maketrans("çğıöşüÇĞİÖŞÜ", "cgiosuCGIOSU")
    ascii_text = text.translate(table)
    cleaned = "".join(ch if ch.isalnum() else "_" for ch in ascii_text)
    return "_".join(filter(None, cleaned.split("_")))[:limit] or "bilinmiyor"


# --------------------------------------------------------------------------- #
# Kapsam
# --------------------------------------------------------------------------- #
@dataclass
class Candidate:
    """Arşive girip silinecek tek bir belge."""

    receipt_id: int
    kind: ReceiptKind
    status: ReceiptStatus
    effective: datetime | None      # yerel saat
    file_path: str | None
    mime_type: str | None
    supplier: str | None = None
    document_number: str | None = None
    total: Decimal | None = None
    z_number: str | None = None
    uploader: str | None = None

    @property
    def is_income(self) -> bool:
        return self.kind is ReceiptKind.income


@dataclass
class Scope:
    """Kesme tarihinden önceki her şey — silmeden önce ekranda gösterilen özet."""

    before: date
    items: list[Candidate] = field(default_factory=list)

    @property
    def count(self) -> int:
        return len(self.items)

    @property
    def expense_count(self) -> int:
        return sum(1 for i in self.items if not i.is_income)

    @property
    def income_count(self) -> int:
        return sum(1 for i in self.items if i.is_income)

    @property
    def files(self) -> int:
        return sum(1 for i in self.items if i.file_path)

    @property
    def approved_total(self) -> Decimal:
        """Yalnızca **onaylı** gider toplamı — raporlardan düşecek tutar.

        Bekleyen/reddedilen kayıtlar zaten toplamlara girmiyordu; onları da
        sayan bir rakam "şu kadar gider siliniyor" derken olduğundan büyük
        görünürdü.
        """
        return sum(
            (
                i.total or rpt.ZERO
                for i in self.items
                if not i.is_income and i.status is ReceiptStatus.approved
            ),
            rpt.ZERO,
        )

    @property
    def approved_income_total(self) -> Decimal:
        return sum(
            (
                i.total or rpt.ZERO
                for i in self.items
                if i.is_income and i.status is ReceiptStatus.approved
            ),
            rpt.ZERO,
        )

    def archive_name(self) -> str:
        stamp = datetime.now(timezone.utc).astimezone(rpt.TZ).strftime("%Y%m%d-%H%M")
        return (
            f"{rpt.business_slug()}_arsiv_{self.before:%Y%m%d}_oncesi_{stamp}.zip"
        )


async def scope(session: AsyncSession, before: date) -> Scope:
    """`before` tarihinden **önceki** tüm belgeler (her durumdan).

    Tarih seçimi Python'da yapılıyor, SQL'de değil: etkin tarih üç kaynaktan
    geliyor (gider belge tarihi → gelir rapor tarihi → yükleme tarihi) ve bunu
    lehçeden bağımsız tek bir `coalesce` zincirine sığdırmak, ay sınırını da
    yerel saatte tutmak zorunda. Kayıt sayısı bu ölçekte küçük.
    """
    rows = (
        await session.execute(
            select(Receipt, ExpenseRecord, DailyIncome, Personnel.name)
            .outerjoin(ExpenseRecord, ExpenseRecord.receipt_id == Receipt.id)
            .outerjoin(DailyIncome, DailyIncome.receipt_id == Receipt.id)
            .outerjoin(Personnel, Personnel.id == Receipt.uploader_id)
            .order_by(Receipt.id)
        )
    ).all()

    items: list[Candidate] = []
    for receipt, expense, income, uploader in rows:
        stamp = None
        if expense is not None and expense.document_date is not None:
            stamp = expense.document_date
        elif income is not None and income.report_date is not None:
            stamp = income.report_date
        else:
            stamp = receipt.created_at
        local = rpt.as_local(stamp)
        if local is None or local.date() >= before:
            continue

        items.append(
            Candidate(
                receipt_id=receipt.id,
                kind=receipt.kind,
                status=receipt.status,
                effective=local,
                file_path=receipt.file_path,
                mime_type=receipt.mime_type,
                supplier=expense.supplier_name if expense else None,
                document_number=expense.document_number if expense else None,
                total=(
                    Decimal(str(expense.grand_total))
                    if expense is not None and expense.grand_total is not None
                    else Decimal(str(income.gross_total))
                    if income is not None and income.gross_total is not None
                    else None
                ),
                z_number=income.z_number if income else None,
                uploader=uploader,
            )
        )
    return Scope(before=before, items=items)


# --------------------------------------------------------------------------- #
# Arşiv üretimi
# --------------------------------------------------------------------------- #
def _member_name(item: Candidate) -> str:
    """ZIP içindeki dosya adı — fiş no önce, ki sıralama kayıt sırası olsun."""
    ext = Path(item.file_path or "").suffix.lower() or ".bin"
    parts = [f"fis-{item.receipt_id:04d}"]
    if item.effective:
        parts.append(item.effective.strftime("%Y-%m-%d"))
    if item.is_income:
        parts.append("gunsonu")
        if item.z_number:
            parts.append(_slug(item.z_number, 16))
    else:
        parts.append(_slug(item.supplier))
    return "belgeler/" + "_".join(parts) + ext


def _workbook(scope_: Scope, members: dict[int, str]) -> bytes:
    """Arşivin Excel'i — silinen her kayıt, durumu ve ZIP içindeki dosyası."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill("solid", fgColor="1F4E5F")
    money_fmt = "#,##0.00"
    date_fmt = "DD.MM.YYYY"

    wb = Workbook()

    def sheet(title: str, columns: list[tuple[str, int]]):
        ws = wb.create_sheet(title) if wb.sheetnames != ["Sheet"] else wb.active
        ws.title = title
        for col, (name, width) in enumerate(columns, start=1):
            cell = ws.cell(row=1, column=col, value=name)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = Alignment(horizontal="center")
            ws.column_dimensions[get_column_letter(col)].width = width
        ws.freeze_panes = "A2"
        return ws

    # --- Giderler ---------------------------------------------------------- #
    ws = sheet(
        "Giderler",
        [
            ("Fiş No", 8), ("Tarih", 13), ("Tedarikçi", 42), ("Belge No", 18),
            ("Tutar", 14), ("Durum", 18), ("Personel", 16), ("Arşivdeki dosya", 52),
        ],
    )
    row = 2
    for item in scope_.items:
        if item.is_income:
            continue
        ws.cell(row=row, column=1, value=item.receipt_id)
        cell = ws.cell(row=row, column=2, value=item.effective.date() if item.effective else None)
        cell.number_format = date_fmt
        ws.cell(row=row, column=3, value=item.supplier)
        ws.cell(row=row, column=4, value=item.document_number)
        cell = ws.cell(row=row, column=5, value=item.total)
        cell.number_format = money_fmt
        ws.cell(row=row, column=6, value=STATUS_TR.get(item.status, item.status.value))
        ws.cell(row=row, column=7, value=item.uploader)
        ws.cell(row=row, column=8, value=members.get(item.receipt_id, "— dosya yok"))
        row += 1

    # --- Gelirler ---------------------------------------------------------- #
    ws2 = sheet(
        "Gelirler",
        [
            ("Fiş No", 8), ("Tarih", 13), ("Z No", 16), ("Ciro", 14),
            ("Durum", 18), ("Personel", 16), ("Arşivdeki dosya", 52),
        ],
    )
    row = 2
    for item in scope_.items:
        if not item.is_income:
            continue
        ws2.cell(row=row, column=1, value=item.receipt_id)
        cell = ws2.cell(row=row, column=2, value=item.effective.date() if item.effective else None)
        cell.number_format = date_fmt
        ws2.cell(row=row, column=3, value=item.z_number)
        cell = ws2.cell(row=row, column=4, value=item.total)
        cell.number_format = money_fmt
        ws2.cell(row=row, column=5, value=STATUS_TR.get(item.status, item.status.value))
        ws2.cell(row=row, column=6, value=item.uploader)
        ws2.cell(row=row, column=7, value=members.get(item.receipt_id, "— dosya yok"))
        row += 1

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _readme(scope_: Scope, actor_name: str, members: dict[int, str]) -> str:
    now = datetime.now(timezone.utc).astimezone(rpt.TZ)
    missing = [i.receipt_id for i in scope_.items if i.file_path and i.receipt_id not in members]
    no_file = [i.receipt_id for i in scope_.items if not i.file_path]
    lines = [
        f"{settings.business_name} — arşiv",
        "",
        f"Oluşturma       : {now:%d.%m.%Y %H:%M} ({settings.timezone})",
        f"Oluşturan       : {actor_name}",
        f"Kesme tarihi    : {scope_.before:%d.%m.%Y} — bu tarihten ÖNCEKİ kayıtlar",
        "",
        f"Kayıt           : {scope_.count} "
        f"({scope_.expense_count} gider, {scope_.income_count} gün sonu)",
        f"Belge dosyası   : {len(members)}",
        f"Onaylı gider    : {rpt.money(scope_.approved_total)}",
        f"Onaylı ciro     : {rpt.money(scope_.approved_income_total)}",
        "",
        "İçerik:",
        "  belgeler/      — fişlerin/faturaların ORİJİNAL dosyaları",
        "  kayitlar.xlsx  — silinen her kayıt, durumu ve arşivdeki dosya adı",
        "",
        "Bu bir yedektir, muhasebeye giden paket değil (onun için /muhasebe).",
        "Dosyalar orijinal hâlleriyle duruyor; gerektiğinde yeniden yüklenebilir.",
    ]
    if no_file:
        lines += [
            "",
            f"NOT: {len(no_file)} kaydın hiç belge dosyası yoktu "
            f"(fiş {', '.join('#' + str(i) for i in no_file)}).",
        ]
    if missing:
        lines += [
            "",
            f"UYARI: {len(missing)} kaydın dosyası diskte bulunamadı, arşive "
            f"girmedi (fiş {', '.join('#' + str(i) for i in missing)}).",
        ]
    return "\n".join(lines) + "\n"


def build_archive(scope_: Scope, actor_name: str) -> tuple[bytes, dict[int, str]]:
    """ZIP'i bellekte üretir. (içerik, fiş_id -> arşivdeki dosya adı)"""
    members: dict[int, str] = {}
    buf = BytesIO()

    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for item in scope_.items:
            if not item.file_path:
                continue
            path = Path(item.file_path)
            if not path.is_file():
                logger.warning(
                    "Arşiv: fiş %s dosyası bulunamadı (%s)", item.receipt_id, path
                )
                continue
            name = _member_name(item)
            zf.write(path, name)
            members[item.receipt_id] = name

        zf.writestr("kayitlar.xlsx", _workbook(scope_, members))
        zf.writestr("ARSIV.txt", _readme(scope_, actor_name, members))

    return buf.getvalue(), members


def archive_dir() -> Path:
    return Path(settings.storage_dir) / ARCHIVE_SUBDIR


def write_archive(content: bytes, name: str) -> Path:
    """Arşivi diske yazar ve **doğrular**.

    Silme adımının ön koşulu bu: dosya diskte ve okunabilir değilse silmeye
    hiç geçilmiyor. Boyut kontrolü ucuz ama gerçek bir güvence — disk dolu
    olduğunda `write_bytes` sessizce eksik yazabiliyor.
    """
    directory = archive_dir()
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / name
    target.write_bytes(content)

    written = target.stat().st_size
    if written != len(content):
        raise OSError(
            f"Arşiv eksik yazıldı: {written}/{len(content)} bayt ({target})"
        )

    # Doğrulama hatası da OSError olarak çıkıyor: `zipfile.BadZipFile`
    # `Exception`dan türüyor, `OSError`dan değil. Onu olduğu gibi bırakmak
    # çağıranın `except OSError` bloğunu sessizce atlatır ve "arşiv yazıldı"
    # sanılıp silmeye geçilir — bu modülün tek değişmezini bozan tam olarak
    # o durum. Sözleşme: `write_archive` her başarısızlıkta OSError atar.
    try:
        with zipfile.ZipFile(target) as zf:
            broken = zf.testzip()
    except zipfile.BadZipFile as exc:
        raise OSError(f"Arşiv geçerli bir ZIP değil ({target}): {exc}") from exc
    if broken is not None:
        raise OSError(f"Arşiv bozuk: {broken} ({target})")
    return target


# --------------------------------------------------------------------------- #
# Arşivle ve temizle
# --------------------------------------------------------------------------- #
@dataclass
class ArchiveResult:
    archive_name: str
    archive_bytes: int
    receipts: int
    expense_count: int
    income_count: int
    files_archived: int
    files_deleted: int
    files_failed: int
    approved_total: Decimal
    approved_income_total: Decimal
    sheets_error: str | None = None
    # Kayıtlar veritabanından silindi mi. Varsayılan **hayır**: bir arşiv
    # sonucuna bakan kodun "demek ki silinmiştir" diye varsaymaması gerekiyor.
    purged: bool = False

    def summary(self) -> str:
        if self.purged:
            head = (
                f"{self.receipts} kayıt arşivlendi ve **silindi** "
                f"({self.expense_count} gider, {self.income_count} gün sonu)"
            )
        else:
            head = (
                f"{self.receipts} kayıt arşivlendi, veritabanında duruyor "
                f"({self.expense_count} gider, {self.income_count} gün sonu)"
            )
        parts = [
            head,
            f"{self.files_archived} belge dosyası arşive girdi",
            f"Arşiv: {self.archive_name} ({self.archive_bytes / 1024 / 1024:.1f} MB)",
        ]
        if self.files_failed:
            parts.append(f"{self.files_failed} dosya diskten silinemedi")
        if self.sheets_error:
            parts.append("Google Sheets güncellenemedi")
        return " · ".join(parts)


async def _build(
    session: AsyncSession, before: date, actor: Personnel
) -> tuple[Scope, bytes, dict[int, str], Path]:
    """Arşivi üretir, diske yazar, doğrular. Hiçbir şey silmez."""
    target = await scope(session, before)
    if target.count == 0:
        raise ValueError(f"{before:%d.%m.%Y} tarihinden önce kayıt yok.")

    content, members = await asyncio.to_thread(build_archive, target, actor.name)
    path = await asyncio.to_thread(write_archive, content, target.archive_name())
    logger.info(
        "Arşiv yazıldı: %s (%s bayt, %s belge)", path, len(content), len(members)
    )
    return target, content, members, path


async def archive_only(
    session: AsyncSession, before: date, actor: Personnel
) -> ArchiveResult:
    """`before` tarihinden önceki kayıtları arşivler — **silmez**.

    Normal aylık işlem bu. Muhasebeciye gidecek paketi üretmek için kaydı
    veritabanından atmak gerekmiyor; tersine, geçmiş veri yıllık fiyat
    değişimi, tedarikçi karşılaştırması ve reçete maliyet geçmişi için
    gerekli. Silme ayrı ve bilinçli bir işlem (`archive_and_purge`).
    """
    target, content, members, path = await _build(session, before, actor)

    # Arşiv alma da denetlenebilir olmalı: "bu ayın paketini kim, ne zaman
    # üretti" sorusunun cevabı silme kadar önemli.
    # Yerel import — bu dosyadaki `purge_svc` ile aynı sebep: modül düzeyinde
    # halka oluşuyor (expense → report → ... ).
    from app.services import expense as expense_svc

    await expense_svc.audit(
        session,
        actor_id=actor.id,
        action="archive_only",
        receipt_id=None,
        old=None,
        new={
            "before": before.isoformat(),
            "archive": path.name,
            "receipts": target.count,
            "files": len(members),
        },
        source="panel",
    )
    await session.commit()

    return ArchiveResult(
        archive_name=path.name,
        archive_bytes=len(content),
        receipts=target.count,
        expense_count=target.expense_count,
        income_count=target.income_count,
        files_archived=len(members),
        files_deleted=0,
        files_failed=0,
        approved_total=target.approved_total,
        approved_income_total=target.approved_income_total,
        purged=False,
    )


async def archive_and_purge(
    session: AsyncSession, before: date, actor: Personnel
) -> ArchiveResult:
    """`before` tarihinden önceki kayıtları arşivleyip **siler**.

    Acil/manuel araç. Normal aylık operasyon `archive_only` kullanıyor —
    geçmiş veriyi silmek yıllık analizleri (fiyat enflasyonu, tedarikçi
    karşılaştırması, reçete maliyet geçmişi) geri dönüşsüz olarak imkânsız
    kılıyor.

    **Sıra pazarlığa açık değil:** arşiv üretilir → diske yazılır → doğrulanır
    → ancak sonra silinir. Bu adımların herhangi biri patlarsa istisna yukarı
    çıkar ve hiçbir kayıt silinmemiş olur. Ters sıra tek bir disk hatasında
    kayıtları geri dönüşsüz kaybettirirdi.

    Yine de arşiv ZIP'i **geri yüklenebilir bir yedek değildir**: içinde
    belgeler ve bir Excel var, veritabanı satırları yok. Gerçek geri dönüş
    yolu günlük pg_dump (bkz. deploy/backup.sh).
    """
    target, content, members, path = await _build(session, before, actor)

    from app.services import purge as purge_svc

    result = await purge_svc.purge_receipts(
        session,
        [i.receipt_id for i in target.items],
        actor,
        reason=f"arsivle_ve_temizle:{before.isoformat()}:{path.name}",
    )

    return ArchiveResult(
        archive_name=path.name,
        archive_bytes=len(content),
        receipts=result.receipts,
        expense_count=target.expense_count,
        income_count=target.income_count,
        files_archived=len(members),
        files_deleted=result.files_deleted,
        files_failed=result.files_failed,
        approved_total=target.approved_total,
        approved_income_total=target.approved_income_total,
        sheets_error=result.sheets_error,
        purged=True,
    )


def resolve_archive(name: str) -> Path:
    """İndirme için arşiv yolunu çözer — dizin dışına çıkışı engeller.

    Ad kullanıcıdan geliyor; `..` ya da mutlak yol denemesi arşiv klasörünün
    dışına çıkmamalı. Fiş görüntüsü servis eden uçtaki aynı kural.
    """
    root = archive_dir().resolve()
    candidate = (root / Path(name).name).resolve()
    if root not in candidate.parents or not candidate.is_file():
        raise FileNotFoundError(name)
    return candidate


def list_archives() -> list[dict]:
    """Diskteki arşivler — en yeni önce."""
    directory = archive_dir()
    if not directory.is_dir():
        return []
    out = []
    for path in directory.glob("*.zip"):
        stat = path.stat()
        out.append(
            {
                "name": path.name,
                "bytes": stat.st_size,
                "created": rpt.as_local(
                    datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)
                ),
            }
        )
    out.sort(key=lambda a: a["created"], reverse=True)
    return out
