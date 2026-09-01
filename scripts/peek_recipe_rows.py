"""REÇETE sayfasının ham satırlarını dökümler."""
from __future__ import annotations

import sys
from pathlib import Path

from openpyxl import load_workbook

path = Path(sys.argv[1])
sheet = sys.argv[2] if len(sys.argv) > 2 else "REÇETE"
wb = load_workbook(path, data_only=True)
ws = wb[sheet]

NL = chr(10)
for index, row in enumerate(ws.iter_rows(values_only=True), 1):
    values = [("" if c is None else str(c).strip()) for c in row]
    if not any(values):
        continue
    menu = values[2] if len(values) > 2 else ""
    gram = values[3] if len(values) > 3 else ""
    body = values[4] if len(values) > 4 else ""
    print(f"{index:>3} | {menu[:40]:<40} | {gram[:10]:<10} | {body.replace(NL, '  ~  ')}")
