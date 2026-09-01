"""Okunamamış fişleri diskteki dosyadan yeniden okur.

    python scripts/fis_tekrar_oku.py            # neyin okunacağını göster (kuru)
    python scripts/fis_tekrar_oku.py --uygula    # gerçekten oku ve kaydet
    python scripts/fis_tekrar_oku.py --uygula 3 7   # yalnızca #3 ve #7

Neden gerekli: 1 Eylül 2026'da üretimde `anthropic` pini eski olduğu için
(`requirements.txt` 0.42.0, kod yeni SDK'nın `thinking`/`output_config`
parametrelerini gönderiyor) **her fiş** okunamadı. Kullanıcı yalnızca
"teknik bir hata oluştu" gördü.

Aynı fotoğrafı Telegram'dan tekrar göndermek işe YARAMAZ: fişin SHA-256'sı
veritabanında zaten var, mükerrer kontrolü belgeyi reddeder ve hiçbir kayıt
oluşmaz. Belge dosyası ise diskte duruyor — yani veri kaybı yok, yalnızca
okuma adımı tekrarlanmalı.

Bot'un fotoğraf akışıyla **aynı servisleri** çağırıyor (`_provider.extract`
→ `expense.apply_extraction`), ikinci bir okuma yolu açmıyor: iki yerden
farklı sonuç çıkmasın. Telegram bildirimi göndermiyor; sonuçlar panelin karar
kuyruğunda görünür.

Kuru çalıştırma hiçbir şey yazmaz ve **hiç API çağrısı yapmaz** — neyin
okunacağını görmek bedava olmalı.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from sqlalchemy import select  # noqa: E402

from app.config import settings  # noqa: E402
from app.core.enums import ReceiptStatus  # noqa: E402
from app.db.models import Receipt  # noqa: E402
from app.db.session import SessionLocal  # noqa: E402
from app.services import expense as svc  # noqa: E402

# Yeniden okunabilecek durumlar. `received` listede çünkü okuma patladığında
# fiş bu durumda TAKILI KALIYOR (handler durum güncellemeden dönüyor) —
# gerçek arızada gözlenen durum tam olarak buydu.
YENIDEN_OKUNABILIR = {
    ReceiptStatus.received,
    ReceiptStatus.processing,
    ReceiptStatus.processing_failed,
}


def _dosya(receipt: Receipt) -> Path | None:
    """Belgenin diskteki yolu; bulunamazsa None.

    Kayıttaki yol mutlak olabilir (eski kayıtlar) ya da depo köküne göreli
    olabilir; ikisi de denenir. Bulunamayan dosya için okuma denemiyoruz —
    API'ye boş istek atmak para harcayıp hiçbir şey öğretmez.
    """
    if not receipt.file_path:
        return None
    aday = Path(receipt.file_path)
    if aday.exists():
        return aday
    ikinci = Path(settings.storage_dir) / aday.name
    return ikinci if ikinci.exists() else None


async def main() -> int:
    args = sys.argv[1:]
    uygula = "--uygula" in args
    istenen = {int(a) for a in args if a.isdigit()}

    async with SessionLocal() as session:
        rows = (
            await session.scalars(
                select(Receipt)
                .where(Receipt.status.in_(list(YENIDEN_OKUNABILIR)))
                .order_by(Receipt.id)
            )
        ).all()

    hedef = [r for r in rows if not istenen or r.id in istenen]
    print(f"\nİşletme: {settings.business_name}")
    print(f"Yeniden okunabilir durumda {len(rows)} fiş var"
          + (f", istenen {len(hedef)} tanesi" if istenen else "") + ".")

    if not hedef:
        print("Yapılacak bir şey yok.\n")
        return 0

    plan: list[tuple[Receipt, Path]] = []
    for r in hedef:
        yol = _dosya(r)
        durum = r.status.value
        if yol is None:
            print(f"  #{r.id:<4} {durum:<20} ATLANDI — belge dosyası bulunamadı")
            continue
        print(f"  #{r.id:<4} {durum:<20} {yol.name} ({yol.stat().st_size // 1024} KB)")
        plan.append((r, yol))

    if not uygula:
        print(f"\nHiçbir şey yazılmadı, API çağrısı yapılmadı. "
              f"{len(plan)} fişi okumak için: --uygula\n")
        return 0

    # Sağlayıcı yalnızca gerçekten okuyacaksak kuruluyor: kuru çalıştırmanın
    # API anahtarı gerektirmemesi gerekiyor.
    from app.vision.claude_provider import ClaudeVisionProvider

    provider = ClaudeVisionProvider()

    print()
    basarili = basarisiz = 0
    for receipt, yol in plan:
        content = yol.read_bytes()
        try:
            result = await provider.extract(
                content=content, mime_type=receipt.mime_type or "image/jpeg", note=None
            )
        except Exception as exc:
            print(f"  #{receipt.id}: OKUNAMADI — {exc.__class__.__name__}: {exc}")
            basarisiz += 1
            continue

        if not result.data.get("is_supported_document", False):
            uyari = "; ".join(result.data.get("warnings") or []) or "desteklenmeyen belge"
            print(f"  #{receipt.id}: belge işlenemedi — {uyari}")
            basarisiz += 1
            continue

        async with SessionLocal() as session:
            fresh = await session.get(Receipt, receipt.id)
            expense = await svc.apply_extraction(session, fresh, result)
            await session.commit()
            yeni_durum = fresh.status.value
            tedarikci = expense.supplier_name or "?"
            toplam = expense.grand_total

        print(f"  #{receipt.id}: {tedarikci} · {toplam} · {result.model_used} "
              f"→ {yeni_durum}")
        basarili += 1

    print(f"\n{basarili} fiş okundu, {basarisiz} başarısız.")
    if basarili:
        print("Sonuçlar panelin karar kuyruğunda; onay bekliyor.\n")
    return 0 if not basarisiz else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
