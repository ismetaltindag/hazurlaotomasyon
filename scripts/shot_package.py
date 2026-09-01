"""Muhasebe paketini gerçek veritabanından üretip gözle doğrular.

Testler sayfa numarasının tutarlılığını ölçüyor ama "muhasebeci bu sayfaya
bakınca ne görüyor" sorusunu ölçemiyor. Bu script paketi üretip kapağı ve
birkaç belge sayfasını PNG'ye çeviriyor.

    python scripts/shot_package.py 2026 8
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# Windows konsolu cp1254; emoji ve bazı Türkçe karakterler yoksa script
# üretimi bitirdikten sonra yazdırmada patlıyordu.
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from app.db.session import SessionLocal  # noqa: E402
from app.services import bookkeeping  # noqa: E402

OUT = Path("run_package")


async def main(year: int, month: int) -> None:
    OUT.mkdir(exist_ok=True)
    async with SessionLocal() as session:
        months = await bookkeeping.available_months(session)
        print("Kayıtlı aylar:")
        for option in months:
            print(f"  {option.label:<16} {option.count:>3} belge  {option.total}")

        groups = await bookkeeping.duplicate_extras(session, year, month)
        print(f"\nMükerrer grup: {len(groups)}")
        for group in groups:
            print(f"  tedarikçi={group.supplier_id} gün={group.day} "
                  f"tutar={group.grand_total} fişler={group.receipt_ids}")

        package = await bookkeeping.build_package(session, year, month)

    print("\n" + bookkeeping.summary_text(package))
    print(f"\nExcel: {len(package.excel):,} bayt → {package.excel_filename()}")

    print("\nManifest:")
    for entry in package.manifest:
        date = entry.doc_date.strftime("%d.%m.%Y") if entry.doc_date else "—"
        print(
            f"  #{entry.receipt_id:<4} {date}  {entry.supplier[:34]:<34} "
            f"bölüm={entry.part} sayfa={entry.page_text()}"
        )

    (OUT / package.excel_filename()).write_bytes(package.excel)
    for part in package.parts:
        name = package.pdf_filename(part)
        (OUT / name).write_bytes(part.pdf)
        print(f"\nPDF: {name} — {len(part.pdf):,} bayt")
        _to_png(OUT / name, part.index)


def _to_png(pdf_path: Path, index: int) -> None:
    """Kapak ve ilk iki belge sayfasını PNG olarak kaydeder.

    pypdf sayfayı raster'a çevirmiyor; sayfada gömülü olan görüntüyü çıkarıyoruz
    (fotoğraf sayfaları tek gömülü JPEG olduğu için bu yeterli).
    """
    from pypdf import PdfReader

    reader = PdfReader(str(pdf_path))
    print(f"  sayfa sayısı: {len(reader.pages)}")
    saved = 0
    for page_no, page in enumerate(reader.pages, start=1):
        for image in page.images:
            target = OUT / f"bolum{index}_sayfa{page_no}.png"
            target.write_bytes(image.data)
            saved += 1
            break
        if saved >= 3:
            break


if __name__ == "__main__":
    year = int(sys.argv[1]) if len(sys.argv) > 1 else 2026
    month = int(sys.argv[2]) if len(sys.argv) > 2 else 8
    asyncio.run(main(year, month))
