"""Finansal çıktıların anlık görüntüsü — ve iki görüntünün kuruş düzeyinde farkı.

    python scripts/finansal_snapshot.py                      # anlık görüntü al
    python scripts/finansal_snapshot.py --cikti onceki.json  # belirli dosyaya
    python scripts/finansal_snapshot.py --karsilastir a.json b.json

Ne işe yarıyor: sonraki fazlarda mükerrer kayıtları hesaptan çıkaracağız ve
fiyat sorgularını toplu SQL'e çevireceğiz. İkisi de `priced_filters()` ve
`fetch_rows()` üzerinden **her** fiyata, her reçete maliyetine ve her food
cost yüzdesine dokunuyor. "Sonuçlar aynı kaldı" iddiasını gözle kontrol etmek
mümkün değil: 155 ürün, 32 reçete, tedarikçi ve kategori kırılımları.

Bu yüzden değişiklikten **önce** bir görüntü alınır, sonra tekrar alınır ve
ikisi karşılaştırılır. Fark bekleniyorsa (mükerrer düzeltmesi) farkın tam
olarak beklenen yerlerde olduğu görülür; fark beklenmiyorsa (performans
iyileştirmesi) çıktı boş olmak zorundadır.

Karşılaştırma sayıları **Decimal olarak** yapıyor: "0" ile "0.00" aynı değer,
ama 0.01 fark yakalanır. Metni karşılaştırmak biçim değişikliğini hata gibi
gösterirdi.

Çıkış kodu: fark varsa 1, yoksa 0 — CI'da kullanılabilir.
"""
from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from app.config import settings  # noqa: E402
from app.db.session import SessionLocal  # noqa: E402
from app.services import income as income_svc  # noqa: E402
from app.services import pricing  # noqa: E402
from app.services import recipe as costing  # noqa: E402
from app.services import report as rpt  # noqa: E402

# Görüntü biçimi sürümü. Alan eklenip çıkarıldığında artırılır; farklı sürümler
# karşılaştırılırsa uyarı verilir çünkü "eksik alan" fark gibi görünür.
FORMAT_VERSION = 1

SNAPSHOT_DIR = Path(__file__).resolve().parent.parent / "snapshots"


def _num(value) -> str | None:
    """Decimal/sayı → metin. None korunur; sıfıra çevirmek veri uydurmak olur."""
    if value is None:
        return None
    return str(value)


def _dialect(url: str) -> str:
    """Bağlantı dizesinin **yalnızca** sürücü kısmı.

    Tam URL şifre içeriyor; anlık görüntü dosyaları paylaşılabilir olmalı.
    """
    return url.split("://", 1)[0] if "://" in url else "bilinmiyor"


def _groups(rows) -> list[list]:
    """(etiket, adet, tutar) üçlülerini JSON'a uygun hâle getirir."""
    return [[label, count, _num(amount)] for label, count, amount in rows]


def _expense_block(report) -> dict:
    return {
        "count": report.count,
        "subtotal": _num(report.subtotal),
        "vat": _num(report.vat),
        "total": _num(report.total),
        "by_category": _groups(report.by_category()),
        "by_supplier": _groups(report.by_supplier()),
        "by_payment": _groups(report.by_payment()),
        "by_month": _groups(report.by_month()),
    }


async def _months_present(session) -> list[tuple[int, int]]:
    """Veride bulunan (yıl, ay) çiftleri — küçükten büyüğe.

    Dönem anahtarı olarak "bu ay" kullanmıyoruz: o, görüntünün alındığı güne
    bağlı olur ve ayın 1'inde aynı veriden farklı bir görüntü çıkardı. Aynı
    hatayı bu projede bir kez yaşadık (tarih bağımlı testler).
    """
    rows = await rpt.fetch_rows(session, start=None, end=None)
    seen = set()
    for row in rows:
        # `doc_date` ve `approved_at` ikisi de yerel saatte geliyor (fetch_rows
        # çeviriyor). Belge tarihi yoksa onay tarihine düşülüyor; ikisi de
        # yoksa bu satır bir aya atanamaz ve atlanır — uydurmuyoruz.
        moment = row.doc_date or row.approved_at
        if moment:
            seen.add((moment.year, moment.month))
    return sorted(seen)


async def build(session) -> dict:
    """Tüm finansal çıktıları tek bir sözlükte toplar."""
    from app.db.init import schema_state

    try:
        current, _heads = await schema_state()
        revision = sorted(current)
    except Exception:
        revision = []

    snapshot: dict = {
        "meta": {
            "format_version": FORMAT_VERSION,
            "business": settings.business_name,
            "database": _dialect(settings.database_url),
            "schema_revision": revision,
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
    }

    # --- Gider raporu: tüm zaman + veride bulunan her ay ---
    expense: dict = {}
    all_rows = await rpt.fetch_rows(session, start=None, end=None)
    expense["all"] = _expense_block(
        rpt.Report(period_key="all", label="Tüm zamanlar", start=None, end=None, rows=all_rows)
    )
    for year, month in await _months_present(session):
        start, end, label = rpt.month_range(year, month)
        report = await rpt.build_range_report(
            session, start=start, end=end, label=label, period_key=f"{year}-{month:02d}"
        )
        expense[f"month:{year}-{month:02d}"] = _expense_block(report)
    snapshot["expense"] = expense

    # --- Ürün fiyatları (tüm zaman) ---
    prices = await pricing.price_list(session, start=None, end=None)
    snapshot["products"] = [
        {
            "id": p.product_id,
            "name": p.name,
            "unit": p.unit,
            "price": _num(p.price),
            "source": p.source,
            "purchases": p.purchases,
            "total_amount": _num(p.total_amount),
            "total_quantity": _num(p.total_quantity),
            "last_price": _num(p.last.unit_price) if p.last else None,
            "last_date": (
                p.last.document_date.isoformat()
                if p.last and p.last.document_date
                else None
            ),
            "last_supplier": p.last.supplier_name if p.last else None,
        }
        for p in prices
    ]

    # --- Reçete maliyetleri (tüm zaman, ara hazırlıklar dahil) ---
    costs = await costing.cost_all(session, start=None, end=None, include_prep=True)
    snapshot["recipes"] = [
        {
            "id": c.recipe_id,
            "name": c.name,
            "type": c.recipe_type.value,
            "portions": _num(c.portions),
            "total_excl": _num(c.total_excl),
            "total_incl": _num(c.total_incl),
            "per_portion_excl": _num(c.per_portion_excl),
            "per_portion_incl": _num(c.per_portion_incl),
            "menu_price": _num(c.menu_price),
            "menu_vat_rate": _num(c.menu_vat_rate),
            "food_cost_percent": _num(c.food_cost_percent()),
            "complete": c.complete,
            # Sorun **sayısı** tutuluyor, metni değil: metin ifade değişikliğiyle
            # oynar, sayı gerçek bir davranış değişikliğinde oynar.
            "problem_count": len(c.problems),
        }
        for c in costs
    ]

    # --- Ciro ve kârlılık (tüm zaman) ---
    summary = await income_svc.build_summary(session, start=None, end=None)
    snapshot["income"] = {
        "count": summary.count,
        "gross": _num(summary.gross),
        "net": _num(summary.net),
        "vat": _num(summary.vat),
        "tickets": summary.tickets,
        "average_ticket": _num(summary.average_ticket),
    }

    profit = await income_svc.profitability(session, start=None, end=None)
    snapshot["profitability"] = {
        "income_gross": _num(profit.income_gross),
        "income_net": _num(profit.income_net),
        "expense_gross": _num(profit.expense_gross),
        "income_days": profit.income_days,
        "gross_profit": _num(profit.gross_profit),
        "expense_ratio": _num(profit.expense_ratio),
    }

    return snapshot


# --------------------------------------------------------------------------- #
# Karşılaştırma
# --------------------------------------------------------------------------- #


def _as_decimal(value):
    """Sayı gibi görünen metni Decimal'e çevirir; değilse None."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return Decimal(str(value))
    if isinstance(value, str):
        try:
            return Decimal(value)
        except InvalidOperation:
            return None
    return None


def _walk(old, new, path: str, out: list[str]) -> None:
    """İki yapıyı karşılaştırır; farkları `out`'a insan okunur satır olarak yazar."""
    if isinstance(old, dict) and isinstance(new, dict):
        for key in sorted(set(old) | set(new)):
            if key not in old:
                out.append(f"{path}.{key}: YOK -> {new[key]!r} (yeni alan)")
            elif key not in new:
                out.append(f"{path}.{key}: {old[key]!r} -> YOK (alan kalktı)")
            else:
                _walk(old[key], new[key], f"{path}.{key}", out)
        return

    if isinstance(old, list) and isinstance(new, list):
        if len(old) != len(new):
            out.append(f"{path}: {len(old)} öğe -> {len(new)} öğe")
        for index in range(min(len(old), len(new))):
            _walk(old[index], new[index], f"{path}[{index}]", out)
        return

    left, right = _as_decimal(old), _as_decimal(new)
    if left is not None and right is not None:
        if left != right:
            delta = right - left
            sign = "+" if delta > 0 else ""
            out.append(f"{path}: {old} -> {new}  ({sign}{delta})")
        return

    if old != new:
        out.append(f"{path}: {old!r} -> {new!r}")


def compare(old: dict, new: dict) -> list[str]:
    """İki anlık görüntü arasındaki farklar. Boş liste = sonuçlar aynı."""
    differences: list[str] = []

    ov = old.get("meta", {}).get("format_version")
    nv = new.get("meta", {}).get("format_version")
    if ov != nv:
        differences.append(
            f"UYARI: görüntü biçimi farklı ({ov} -> {nv}); alan eklenmiş/çıkmış "
            "olabilir, aşağıdaki farkların bir kısmı bundan olabilir."
        )

    # `meta` karşılaştırmadan çıkarılıyor: üretim zamanı her çalıştırmada
    # değişir ve bu bir "sonuç değişikliği" değil.
    for section in ("expense", "products", "recipes", "income", "profitability"):
        _walk(old.get(section), new.get(section), section, differences)

    return differences


# --------------------------------------------------------------------------- #
# Komut satırı
# --------------------------------------------------------------------------- #


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


async def _take(output: Path | None) -> int:
    async with SessionLocal() as session:
        snapshot = await build(session)

    if output is None:
        SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        slug = rpt.business_slug()
        output = SNAPSHOT_DIR / f"{slug}_{stamp}.json"

    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(snapshot, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    expense_all = snapshot["expense"]["all"]
    print(f"\nAnlık görüntü: {output}")
    print(f"  İşletme          : {snapshot['meta']['business']}")
    print(f"  Şema             : {', '.join(snapshot['meta']['schema_revision']) or 'bilinmiyor'}")
    print(f"  Gider kaydı      : {expense_all['count']} · toplam {expense_all['total']}")
    print(f"  Ürün             : {len(snapshot['products'])}")
    print(f"  Reçete           : {len(snapshot['recipes'])}")
    print(f"  Gün sonu kaydı   : {snapshot['income']['count']} · ciro {snapshot['income']['gross']}")
    print(f"  Dönem kırılımı   : {len(snapshot['expense']) - 1} ay\n")
    return 0


def _diff(first: Path, second: Path) -> int:
    differences = compare(_load(first), _load(second))
    print(f"\n{first.name}  ->  {second.name}")
    if not differences:
        print("  Fark yok. Finansal çıktıların tamamı kuruşu kuruşuna aynı.\n")
        return 0
    print(f"  {len(differences)} fark:\n")
    for line in differences:
        print(f"  - {line}")
    print()
    return 1


def main() -> int:
    args = sys.argv[1:]

    if "--karsilastir" in args:
        index = args.index("--karsilastir")
        rest = args[index + 1 :]
        if len(rest) != 2:
            print(__doc__)
            return 2
        return _diff(Path(rest[0]), Path(rest[1]))

    output = None
    if "--cikti" in args:
        index = args.index("--cikti")
        if index + 1 >= len(args):
            print(__doc__)
            return 2
        output = Path(args[index + 1])

    return asyncio.run(_take(output))


if __name__ == "__main__":
    raise SystemExit(main())
