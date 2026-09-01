"""Google Sheets canlı senkronu — onaylanan gider satır satır tabloya yazılır.

Tasarım kararları:

- **Tek doğruluk kaynağı DB'dir.** Sheets bir *yansımadır*; çakışma olursa
  `resync_all()` tabloyu DB'den baştan kurar.
- **Upsert, append değil.** Satırlar "Fiş No" sütunundan bulunur. Aynı fiş iki
  kez senkronlanırsa satır güncellenir, ikinci satır açılmaz. Fiş onaydan
  çıkarsa (red/iptal/düzeltme) satır silinir. Bu sayede tekrar çalıştırmak
  güvenlidir.
- **Senkron hatası akışı bozmaz.** gspread ağ çağrısı yapar; Telegram onayı
  Sheets yüzünden başarısız olmamalı. Çağıran katman hatayı yakalar, kullanıcıya
  uyarı düşer, kayıt DB'de zaten durur.
- gspread **senkron** bir kütüphane; her çağrı `asyncio.to_thread` ile
  event loop dışına alınır, yoksa bot tüm istek boyunca donar.
"""
from __future__ import annotations

import asyncio
import logging
import os
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.services import report as rpt

logger = logging.getLogger(__name__)

# Excel'deki "Giderler" sayfasıyla aynı sütun düzeni
HEADERS: list[str] = [
    "Fiş No", "Belge Tarihi", "Tedarikçi", "Belge No", "Belge Tipi", "Kategori",
    "Ara Toplam", "KDV", "Toplam", "Ödeme Şekli", "Personel", "Onaylayan",
    "Onay Tarihi", "Açıklama",
]

_ID_COL = 1  # "Fiş No" sütunu (A)


class SheetsError(RuntimeError):
    """Senkron başarısız — çağıran katman kullanıcıyı uyarsın diye ayrı tip."""


def is_enabled() -> bool:
    return bool(
        settings.google_sheets_enabled
        and settings.google_spreadsheet_id
        and settings.google_credentials_file
    )


def config_problem() -> str | None:
    """Kurulum eksikse insan okur bir açıklama döner, yoksa None."""
    if not settings.google_sheets_enabled:
        return "Google Sheets kapalı (.env → GOOGLE_SHEETS_ENABLED=true)."
    if not settings.google_spreadsheet_id:
        return "GOOGLE_SPREADSHEET_ID tanımlı değil."
    if not settings.google_credentials_file:
        return "GOOGLE_CREDENTIALS_FILE tanımlı değil."
    if not os.path.exists(settings.google_credentials_file):
        return f"Servis hesabı dosyası bulunamadı: {settings.google_credentials_file}"
    return None


# --------------------------------------------------------------------------- #
# Senkron (blocking) katman — hepsi to_thread içinden çağrılır
# --------------------------------------------------------------------------- #
_worksheet_cache = None


def _get_worksheet():
    """Çalışma sayfasını döndürür; yoksa başlık satırıyla birlikte oluşturur."""
    global _worksheet_cache
    if _worksheet_cache is not None:
        return _worksheet_cache

    import gspread

    client = gspread.service_account(filename=settings.google_credentials_file)
    spreadsheet = client.open_by_key(settings.google_spreadsheet_id)
    title = settings.google_worksheet_name

    try:
        ws = spreadsheet.worksheet(title)
    except gspread.WorksheetNotFound:
        ws = spreadsheet.add_worksheet(title=title, rows=1000, cols=len(HEADERS))

    # Başlık satırı eksik ya da farklıysa düzelt
    existing = ws.row_values(1)
    if existing != HEADERS:
        ws.update(range_name=f"A1:{_col_letter(len(HEADERS))}1", values=[HEADERS])
        ws.freeze(rows=1)
        ws.format(
            f"A1:{_col_letter(len(HEADERS))}1",
            {
                "textFormat": {"bold": True, "foregroundColor": {"red": 1, "green": 1, "blue": 1}},
                "backgroundColor": {"red": 0.12, "green": 0.31, "blue": 0.37},
            },
        )

    _worksheet_cache = ws
    return ws


def _col_letter(n: int) -> str:
    """1 -> A, 27 -> AA."""
    out = ""
    while n:
        n, rem = divmod(n - 1, 26)
        out = chr(65 + rem) + out
    return out


def _num(v: Decimal | None) -> float | str:
    """Sheets toplayabilsin diye para alanları sayı olarak gider."""
    return float(v) if v is not None else ""


def _row_values(r: rpt.ReportRow) -> list:
    """ReportRow -> tablo satırı. Tarihler ISO: Sheets yerel ayardan bağımsız okur."""
    return [
        r.receipt_id,
        r.doc_date.strftime("%Y-%m-%d") if r.doc_date else "",
        r.supplier,
        r.document_number or "",
        r.document_type,
        r.category,
        _num(r.subtotal),
        _num(r.vat),
        _num(r.total),
        r.payment,
        r.uploader,
        r.approver or "",
        r.approved_at.strftime("%Y-%m-%d %H:%M") if r.approved_at else "",
        r.note or "",
    ]


def _find_row_index(ws, receipt_id: int) -> int | None:
    """Fiş No sütununda satır numarasını bulur (1 tabanlı, başlık dahil)."""
    ids = ws.col_values(_ID_COL)
    target = str(receipt_id)
    for idx, value in enumerate(ids[1:], start=2):  # başlığı atla
        if value.strip() == target:
            return idx
    return None


def _blocking_upsert(row: list) -> None:
    ws = _get_worksheet()
    idx = _find_row_index(ws, int(row[0]))
    span = f"A{{r}}:{_col_letter(len(HEADERS))}{{r}}"
    if idx is None:
        ws.append_row(row, value_input_option="USER_ENTERED")
    else:
        ws.update(range_name=span.format(r=idx), values=[row], value_input_option="USER_ENTERED")


def _blocking_remove(receipt_id: int) -> bool:
    ws = _get_worksheet()
    idx = _find_row_index(ws, receipt_id)
    if idx is None:
        return False
    ws.delete_rows(idx)
    return True


def _blocking_replace_all(rows: list[list]) -> None:
    """Tabloyu baştan kurar — DB ile Sheets ayrıştığında kullanılan kaçış yolu."""
    ws = _get_worksheet()
    ws.clear()
    payload = [HEADERS] + rows
    ws.update(
        range_name=f"A1:{_col_letter(len(HEADERS))}{len(payload)}",
        values=payload,
        value_input_option="USER_ENTERED",
    )
    ws.freeze(rows=1)


# --------------------------------------------------------------------------- #
# Async API — handler'lar bunları çağırır
# --------------------------------------------------------------------------- #
async def sync_receipt(session: AsyncSession, receipt_id: int) -> str:
    """Tek fişi tabloyla eşitler.

    Fiş onaylıysa satırı yazar/günceller; onaylı değilse (red, iptal, taslak)
    satırı siler. Böylece aynı fonksiyon hem onay hem red akışında çalışır.

    Dönüş: "yazıldı" | "silindi" | "yok" — loglama/uyarı için.
    """
    if not is_enabled():
        return "kapalı"

    rows = await rpt.fetch_rows(session, receipt_ids=[receipt_id])
    try:
        if rows:
            await asyncio.to_thread(_blocking_upsert, _row_values(rows[0]))
            return "yazıldı"
        removed = await asyncio.to_thread(_blocking_remove, receipt_id)
        return "silindi" if removed else "yok"
    except Exception as exc:  # noqa: BLE001 — ağ/yetki hatalarının hepsi
        logger.exception("Sheets senkronu başarısız (fiş #%s)", receipt_id)
        raise SheetsError(str(exc)) from exc


async def resync_all(session: AsyncSession) -> int:
    """Tabloyu DB'deki tüm onaylı kayıtlarla baştan kurar. Satır sayısını döner."""
    if not is_enabled():
        raise SheetsError(config_problem() or "Google Sheets kapalı.")

    rows = await rpt.fetch_rows(session)
    try:
        await asyncio.to_thread(_blocking_replace_all, [_row_values(r) for r in rows])
    except Exception as exc:  # noqa: BLE001
        logger.exception("Sheets tam senkronu başarısız")
        raise SheetsError(str(exc)) from exc
    return len(rows)


async def check_connection() -> str:
    """Kurulumu doğrular; tablo başlığını yazar ve tablo adını döner."""
    problem = config_problem()
    if problem:
        raise SheetsError(problem)
    try:
        ws = await asyncio.to_thread(_get_worksheet)
        return ws.spreadsheet.title
    except Exception as exc:  # noqa: BLE001
        logger.exception("Sheets bağlantı kontrolü başarısız")
        raise SheetsError(str(exc)) from exc


def reset_cache() -> None:
    """Ayar değişince önbellekteki çalışma sayfasını unut (testler + /sheets)."""
    global _worksheet_cache
    _worksheet_cache = None
