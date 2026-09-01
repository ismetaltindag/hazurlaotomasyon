"""Google Sheets senkron mantığı — ağ olmadan, sahte çalışma sayfasıyla.

Buradaki kritik davranış **upsert**: aynı fiş iki kez senkronlanırsa ikinci
satır açılmamalı. Onay mesajı yeniden gönderilirse ya da /senkronize üst üste
çalışırsa tablo çoğalmasın diye.
"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal

import pytest

from app.services import sheets
from app.services.report import ReportRow

D = Decimal


class FakeWorksheet:
    """gspread Worksheet'in testte kullanılan yüzeyi."""

    def __init__(self, rows: list[list] | None = None):
        self.rows: list[list] = rows if rows is not None else [list(sheets.HEADERS)]
        self.frozen = 0
        self.cleared = False

    def col_values(self, col: int) -> list[str]:
        return [str(r[col - 1]) if len(r) >= col else "" for r in self.rows]

    def row_values(self, row: int) -> list:
        return self.rows[row - 1] if len(self.rows) >= row else []

    def append_row(self, values, value_input_option=None) -> None:
        self.rows.append(list(values))

    def update(self, range_name=None, values=None, value_input_option=None) -> None:
        # "A3:N3" -> 3. satırı değiştir; çok satırlıysa baştan yaz
        start = int("".join(ch for ch in range_name.split(":")[0] if ch.isdigit()))
        for offset, row in enumerate(values):
            idx = start - 1 + offset
            while len(self.rows) <= idx:
                self.rows.append([])
            self.rows[idx] = list(row)

    def delete_rows(self, idx: int) -> None:
        del self.rows[idx - 1]

    def clear(self) -> None:
        self.rows = []
        self.cleared = True

    def freeze(self, rows: int = 0) -> None:
        self.frozen = rows

    def format(self, *_args, **_kwargs) -> None:
        pass


@pytest.fixture
def ws(monkeypatch):
    sheet = FakeWorksheet()
    monkeypatch.setattr(sheets, "_get_worksheet", lambda: sheet)
    sheets.reset_cache()
    return sheet


def make_row(receipt_id: int, supplier: str = "A101", total: str = "105.85") -> ReportRow:
    return ReportRow(
        receipt_id=receipt_id,
        doc_date=datetime(2026, 7, 25, 3, 0),
        supplier=supplier,
        document_number="613800",
        document_type="Fiş",
        category="(atanmadı)",
        subtotal=D("104.64"),
        vat=D("1.21"),
        total=D(total),
        payment="İşletme kartı",
        uploader="Ismet",
        approver="Ismet",
        approved_at=datetime(2026, 7, 30, 20, 15),
        note=None,
    )


# --------------------------------------------------------------------------- #
def test_col_letter():
    assert sheets._col_letter(1) == "A"
    assert sheets._col_letter(14) == "N"
    assert sheets._col_letter(26) == "Z"
    assert sheets._col_letter(27) == "AA"


def test_row_values_shape_matches_headers():
    values = sheets._row_values(make_row(1))
    assert len(values) == len(sheets.HEADERS)


def test_money_fields_are_numeric_so_sheets_can_sum():
    values = sheets._row_values(make_row(1))
    subtotal, vat, total = values[6], values[7], values[8]
    assert isinstance(subtotal, float) and isinstance(vat, float)
    assert total == 105.85


def test_missing_money_becomes_blank_not_zero():
    row = make_row(1)
    row.subtotal = None
    assert sheets._row_values(row)[6] == ""


def test_dates_are_iso_so_locale_cannot_misread_them():
    values = sheets._row_values(make_row(1))
    assert values[1] == "2026-07-25"
    assert values[12] == "2026-07-30 20:15"


# --------------------------------------------------------------------------- #
def test_upsert_appends_new_receipt(ws):
    sheets._blocking_upsert(sheets._row_values(make_row(7)))
    assert len(ws.rows) == 2
    assert ws.rows[1][0] == 7


def test_upsert_twice_updates_instead_of_duplicating(ws):
    sheets._blocking_upsert(sheets._row_values(make_row(7, total="105.85")))
    sheets._blocking_upsert(sheets._row_values(make_row(7, total="999.00")))
    assert len(ws.rows) == 2, "aynı fiş ikinci satır açmamalı"
    assert ws.rows[1][8] == 999.0


def test_upsert_updates_correct_row_among_many(ws):
    for rid in (1, 2, 3):
        sheets._blocking_upsert(sheets._row_values(make_row(rid)))
    sheets._blocking_upsert(sheets._row_values(make_row(2, supplier="Gürmar")))
    assert len(ws.rows) == 4
    assert [r[0] for r in ws.rows[1:]] == [1, 2, 3]
    assert ws.rows[2][2] == "Gürmar"


def test_remove_deletes_matching_row(ws):
    for rid in (1, 2, 3):
        sheets._blocking_upsert(sheets._row_values(make_row(rid)))
    assert sheets._blocking_remove(2) is True
    assert [r[0] for r in ws.rows[1:]] == [1, 3]


def test_remove_missing_receipt_is_noop(ws):
    sheets._blocking_upsert(sheets._row_values(make_row(1)))
    assert sheets._blocking_remove(42) is False
    assert len(ws.rows) == 2


def test_id_10_does_not_match_id_1(ws):
    """Substring eşleşmesi olmamalı — tam eşitlik aranır."""
    sheets._blocking_upsert(sheets._row_values(make_row(1)))
    sheets._blocking_upsert(sheets._row_values(make_row(10)))
    assert len(ws.rows) == 3
    assert sheets._blocking_remove(1) is True
    assert [r[0] for r in ws.rows[1:]] == [10]


def test_replace_all_rebuilds_with_header(ws):
    sheets._blocking_upsert(sheets._row_values(make_row(99)))
    rows = [sheets._row_values(make_row(r)) for r in (1, 2)]
    sheets._blocking_replace_all(rows)
    assert ws.cleared is True
    assert ws.rows[0] == sheets.HEADERS
    assert [r[0] for r in ws.rows[1:]] == [1, 2]
    assert ws.frozen == 1


def test_replace_all_with_no_rows_keeps_header(ws):
    sheets._blocking_replace_all([])
    assert ws.rows == [sheets.HEADERS]


# --------------------------------------------------------------------------- #
def test_disabled_by_default(monkeypatch):
    monkeypatch.setattr(sheets.settings, "google_sheets_enabled", False)
    assert sheets.is_enabled() is False
    assert "kapalı" in sheets.config_problem()


def test_config_problem_reports_missing_spreadsheet_id(monkeypatch):
    monkeypatch.setattr(sheets.settings, "google_sheets_enabled", True)
    monkeypatch.setattr(sheets.settings, "google_spreadsheet_id", "")
    assert "GOOGLE_SPREADSHEET_ID" in sheets.config_problem()


def test_config_problem_reports_missing_credentials_file(monkeypatch):
    monkeypatch.setattr(sheets.settings, "google_sheets_enabled", True)
    monkeypatch.setattr(sheets.settings, "google_spreadsheet_id", "abc123")
    monkeypatch.setattr(sheets.settings, "google_credentials_file", "./yok.json")
    assert "bulunamadı" in sheets.config_problem()


@pytest.mark.asyncio
async def test_sync_receipt_is_noop_when_disabled(monkeypatch):
    monkeypatch.setattr(sheets.settings, "google_sheets_enabled", False)
    assert await sheets.sync_receipt(None, 1) == "kapalı"
