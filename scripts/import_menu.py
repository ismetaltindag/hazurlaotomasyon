"""Mutfak menü Excel'ini sisteme aktarır.

    python scripts/import_menu.py "C:\\yol\\MENU RECIPE1.xlsx"            # kuru
    python scripts/import_menu.py "C:\\yol\\MENU RECIPE1.xlsx" --uygula   # yaz

Kuru çalıştırmada hiçbir şey yazılmaz; ne olacağı ve **neyin eşleşmediği**
raporlanır. Eşleşmeyen malzeme genelde yazım farkıdır (ZEYTİNYAĞ /
ZEYTİNYAĞI); rapor en yakın adayları da gösterir ki Excel düzeltilebilsin.

Yazma mantığı burada değil, `services/menu_import.apply` içinde — panelden
yapılan içe aktarma aynı fonksiyonu çağırıyor. İki yerde iki ayrı içe aktarma,
komut satırından yapılanla panelden yapılanın farklı sonuç vermesi demekti.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from app.db.session import SessionLocal  # noqa: E402
from app.services import menu_import  # noqa: E402


async def main() -> None:
    if len(sys.argv) < 2:
        print(__doc__)
        raise SystemExit(1)
    path = Path(sys.argv[1])
    apply_it = "--uygula" in sys.argv
    if not path.exists():
        print(f"Dosya bulunamadı: {path}")
        raise SystemExit(1)

    data = menu_import.read(path)
    print(f"\nDosya: {path.name}")
    print(
        f"Ana listelerden {len(data.products)} malzeme, "
        f"{len(data.recipes)} reçete okundu."
    )
    for warning in data.warnings:
        print(f"  ! {warning}")

    async with SessionLocal() as session:
        report = await menu_import.apply(session, data, commit=apply_it)

    print(f"\n{report.summary()}")

    if report.quantity_problems:
        print(f"\nMiktarı okunamayan {len(report.quantity_problems)} satır:")
        for problem in report.quantity_problems[:15]:
            print(f"  - {problem}")

    if report.unmatched:
        print(
            f"\nAna listede bulunamayan {len(report.unmatched)} malzeme "
            "(çoğu yazım farkı — Excel'de düzeltilirse eşleşir):"
        )
        for name, (uses, suggestions) in report.unmatched.items():
            hint = f"   ~ {', '.join(suggestions)}" if suggestions else ""
            print(f"  - {name[:32]:<32} ({uses} reçetede){hint}")

    if report.applied:
        print("\nUygulandı.\n")
    else:
        print("\nHiçbir şey yazılmadı. Uygulamak için: --uygula\n")


asyncio.run(main())
