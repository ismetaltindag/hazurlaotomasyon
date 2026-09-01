"""İki işletme ayrımını uçtan uca ölçer — Docker gerekmez.

Compose dosyası doğru render olsa bile asıl soru şu: uygulama **aynı kod**,
farklı env ile iki kez çalıştığında veriler gerçekten ayrı mı kalıyor? Bu
script her işletme için ayrı bir alt süreç açıyor (env değişkenleri gerçek
yoldan, `Settings` üzerinden okunuyor), birer kayıt yazıyor ve karşı tarafın
onu göremediğini doğruluyor.

    python scripts/verify_split.py
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# Alt süreçte çalışan gövde: kendi veritabanını kurar, bir gider kaydı yazar,
# sonra gördüğü her şeyi JSON olarak basar.
CHILD = r'''
import asyncio, json, os, sys
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
from app.core.enums import PaymentMethod, ReceiptStatus, Role
from app.db.models import Base, ExpenseRecord, Personnel, Receipt
from app.services import report as rpt


async def main() -> None:
    engine = create_async_engine(settings.database_url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    async with maker() as session:
        person = await session.scalar(
            rpt.select(Personnel).where(Personnel.telegram_user_id == 1)
        ) if hasattr(rpt, "select") else None
        if person is None:
            person = Personnel(telegram_user_id=1, name="Sahip", role=Role.admin)
            session.add(person)
            await session.flush()

        receipt = Receipt(uploader_id=person.id, status=ReceiptStatus.approved)
        session.add(receipt)
        await session.flush()
        session.add(
            ExpenseRecord(
                receipt_id=receipt.id,
                supplier_name=os.environ["SEED_SUPPLIER"],
                document_date=datetime(2026, 8, 15, 9, 0, tzinfo=timezone.utc),
                grand_total=Decimal(os.environ["SEED_TOTAL"]),
                payment_method=PaymentMethod.cash,
            )
        )
        await session.commit()

        rows = await rpt.fetch_rows(session)
        report = rpt.Report(period_key="all", label="Tüm zamanlar", start=None, end=None)
        report.rows = rows

    await engine.dispose()

    print("RESULT" + json.dumps({
        "business_name": settings.business_name,
        "database_url": settings.database_url,
        "storage_dir": settings.storage_dir,
        "bot_token": settings.telegram_bot_token,
        "panel_base_url": settings.panel_base_url,
        "suppliers": sorted({r.supplier for r in rows}),
        "total": str(report.total),
        "report_filename": rpt.filename(report),
        "excel_bytes": len(rpt.to_excel(report)),
    }, ensure_ascii=False))


asyncio.run(main())
'''


def run(label: str, env_extra: dict[str, str]) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("PANEL_")}
    env.update(
        {
            "PYTHONPATH": str(ROOT),
            "PYTHONIOENCODING": "utf-8",
            # Ekstraksiyon yapılmıyor; anahtar yalnızca import için gerekli.
            "ANTHROPIC_API_KEY": "test",
            "PANEL_ENABLED": "false",
            **env_extra,
        }
    )
    proc = subprocess.run(
        [sys.executable, "-c", CHILD],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        print(f"  {label} ALT SÜREÇ HATASI:\n{proc.stdout[-1500:]}\n{proc.stderr[-1500:]}")
        raise SystemExit(1)
    line = next(l for l in proc.stdout.splitlines() if l.startswith("RESULT"))
    return json.loads(line[len("RESULT"):])


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="split-"))
    failures: list[str] = []

    def check(label: str, condition: bool, detail: str = "") -> None:
        print(("  OK   " if condition else "  HATA ") + label + (f" — {detail}" if detail else ""))
        if not condition:
            failures.append(label)

    print(f"Geçici kök: {tmp}\n")
    businesses = {}
    for name, supplier, total, token in (
        ("HAZ", "GÜRMAR ŞARKÜTERİ", "18450.75", "111:haz-token"),
        ("Pietra", "PIETRA TEDARİK", "9200.00", "222:pietra-token"),
    ):
        slug = name.lower()
        storage = tmp / slug / "storage"
        storage.mkdir(parents=True)
        print(f"{name} çalıştırılıyor…")
        businesses[name] = run(
            name,
            {
                "BUSINESS_NAME": name,
                "DATABASE_URL": f"sqlite+aiosqlite:///{tmp / slug / 'app.db'}",
                "STORAGE_DIR": str(storage),
                "TELEGRAM_BOT_TOKEN": token,
                "PANEL_BASE_URL": f"https://{slug}.ornek.com",
                "SEED_SUPPLIER": supplier,
                "SEED_TOTAL": total,
            },
        )

    haz, pietra = businesses["HAZ"], businesses["Pietra"]

    print("\n1) Kimlik ayrı geliyor")
    for key in ("business_name", "database_url", "storage_dir", "bot_token", "panel_base_url"):
        check(f"{key} ayrışıyor", haz[key] != pietra[key], f"{haz[key]} ≠ {pietra[key]}")

    print("\n2) Veri izolasyonu")
    check("HAZ yalnızca kendi tedarikçisini görüyor",
          haz["suppliers"] == ["GÜRMAR ŞARKÜTERİ"], str(haz["suppliers"]))
    check("Pietra yalnızca kendi tedarikçisini görüyor",
          pietra["suppliers"] == ["PIETRA TEDARİK"], str(pietra["suppliers"]))
    check("toplamlar karışmıyor",
          haz["total"] == "18450.75" and pietra["total"] == "9200.00",
          f"HAZ={haz['total']} Pietra={pietra['total']}")

    print("\n3) Çıktı dosyaları hangi işletmeye ait olduğunu söylüyor")
    check("HAZ raporu HAZ_ ile başlıyor",
          haz["report_filename"].startswith("HAZ_"), haz["report_filename"])
    check("Pietra raporu Pietra_ ile başlıyor",
          pietra["report_filename"].startswith("Pietra_"), pietra["report_filename"])
    check("iki Excel de üretiliyor",
          haz["excel_bytes"] > 4000 and pietra["excel_bytes"] > 4000,
          f"{haz['excel_bytes']} / {pietra['excel_bytes']} bayt")

    print("\n4) Storage kökleri ayrı")
    check("kökler farklı dizin", Path(haz["storage_dir"]) != Path(pietra["storage_dir"]))
    check("biri öbürünün altında değil",
          Path(haz["storage_dir"]) not in Path(pietra["storage_dir"]).parents
          and Path(pietra["storage_dir"]) not in Path(haz["storage_dir"]).parents)

    print()
    if failures:
        print(f"SONUÇ: {len(failures)} kontrol BAŞARISIZ -> {failures}")
        return 1
    print("SONUÇ: iki işletme ayrımı çalışıyor — aynı kod, ayrı veri.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
