"""Reçete Excel dosyasının yapısını dökümler — içe aktarma yazmadan önce görmek için.

    python scripts/peek_recipe_xlsx.py "C:\\yol\\dosya.xlsx"
"""
from __future__ import annotations

import sys
from pathlib import Path

from openpyxl import load_workbook

path = Path(sys.argv[1]) if len(sys.argv) > 1 else None
if path is None or not path.exists():
    print(f"Dosya bulunamadı: {path}")
    raise SystemExit(1)

wb = load_workbook(path, data_only=True)
print(f"\nDosya: {path.name}")
print(f"Sayfalar ({len(wb.sheetnames)}): {', '.join(wb.sheetnames)}\n")

for name in wb.sheetnames:
    ws = wb[name]
    print("=" * 78)
    print(f"SAYFA: {name}   ({ws.max_row} satır × {ws.max_column} sütun)")
    print("=" * 78)
    shown = 0
    for row in ws.iter_rows(min_row=1, max_row=min(ws.max_row, 60), values_only=True):
        cells = ["" if c is None else str(c).strip() for c in row]
        if not any(cells):
            continue
        shown += 1
        print(" | ".join(c[:26] for c in cells).rstrip(" |"))
    if ws.max_row > 60:
        print(f"… ve {ws.max_row - 60} satır daha")
    print()
