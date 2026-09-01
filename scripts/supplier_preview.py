"""Mevcut tedarikçi adlarının normalize hâlini ve şüpheli çiftleri gösterir.

Hiçbir şey yazmaz — birleştirmeden önce "ne olacak" sorusunun cevabı.

    python scripts/supplier_preview.py
"""
from __future__ import annotations

import asyncio
import sys
from itertools import combinations
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import select  # noqa: E402

from app.db.models import ExpenseRecord  # noqa: E402
from app.db.session import SessionLocal  # noqa: E402
from app.services.supplier import (  # noqa: E402
    SIMILARITY_THRESHOLD,
    normalize_name,
    similarity,
)


async def main() -> None:
    async with SessionLocal() as session:
        rows = (
            await session.execute(
                select(ExpenseRecord.supplier_name, ExpenseRecord.receipt_id).order_by(
                    ExpenseRecord.receipt_id
                )
            )
        ).all()

    by_normalized: dict[str, list[tuple[str, int]]] = {}
    for name, receipt_id in rows:
        if not name:
            continue
        by_normalized.setdefault(normalize_name(name), []).append((name, receipt_id))

    print(f"\n{len(rows)} kayıt -> {len(by_normalized)} ayrı normalize ad\n")
    print("NORMALİZE AD ile GRUPLANAN (otomatik birleşecek)")
    print("-" * 78)
    for normalized, entries in sorted(by_normalized.items()):
        marker = "  * " if len(entries) > 1 else "    "
        print(f"{marker}{normalized}")
        for raw, receipt_id in entries:
            print(f"        #{receipt_id:<3} {raw}")

    print("\nŞÜPHELİ ÇİFTLER (yöneticiye sorulacak)")
    print("-" * 78)
    flagged = 0
    for (a, _), (b, _) in combinations(by_normalized.items(), 2):
        score = similarity(a, b)
        if score >= SIMILARITY_THRESHOLD:
            flagged += 1
            print(f"  benzerlik {score:.2f}")
            print(f"    A: {a}")
            print(f"    B: {b}")
    if not flagged:
        print("    (yok)")

    print("\nEŞİK ALTINDA KALAN EN YAKIN 5 ÇİFT (elle bakılabilir)")
    print("-" * 78)
    scored = sorted(
        (
            (similarity(a, b), a, b)
            for (a, _), (b, _) in combinations(by_normalized.items(), 2)
        ),
        reverse=True,
    )
    for score, a, b in [s for s in scored if s[0] < SIMILARITY_THRESHOLD][:5]:
        print(f"  {score:.2f}  {a[:32]:<32} | {b[:32]}")
    print()


asyncio.run(main())
