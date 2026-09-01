"""Panelin uçtan uca duman testi — sunucu ayağa kaldırmadan.

Botu/lifespan'i başlatmaz; yalnızca HTTP yüzeyini ve JSON şeklini doğrular.
Çalıştırma:  python scripts/smoke_panel.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# Windows konsolu cp1254; "⚠" gibi işaretler script'i sonda düşürüyordu.
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from fastapi.testclient import TestClient  # noqa: E402

from app.core.enums import Role  # noqa: E402
from app.main import app  # noqa: E402
from app.web import auth  # noqa: E402

client = TestClient(app)
failures: list[str] = []


def check(label: str, condition: bool, detail: str = "") -> None:
    print(("  OK   " if condition else "  HATA ") + label + (f" — {detail}" if detail else ""))
    if not condition:
        failures.append(label)


print("\n1) Oturumsuz erişim")
r = client.get("/panel", follow_redirects=False)
check("GET /panel giriş sayfasına yönlendirir", r.status_code == 303, f"status={r.status_code}")
check("Location doğru", r.headers.get("location") == "/panel/giris", r.headers.get("location", ""))

r = client.get("/panel/api/ozet", follow_redirects=False)
check("GET /panel/api/ozet 401 döner", r.status_code == 401, f"status={r.status_code}")

r = client.get("/panel/api/gosterge", follow_redirects=False)
check("GET /panel/api/gosterge 401 döner", r.status_code == 401, f"status={r.status_code}")

print("\n2) Giriş sayfası")
r = client.get("/panel/giris")
check("200 döner", r.status_code == 200, f"status={r.status_code}")
check("CSP başlığı var", "Content-Security-Policy" in r.headers)
check("Doldurulmamış placeholder yok", "{{" not in r.text)

print("\n3) Statikler")
for path in ("/panel/static/panel.css", "/panel/static/panel.js", "/panel/static/login.js"):
    r = client.get(path)
    check(f"{path} 200", r.status_code == 200, f"status={r.status_code}")

print("\n4) Oturumlu erişim")
user = auth.PanelUser(id=1, telegram_user_id=1, name="Duman Testi", role=Role.admin)
client.cookies.set(auth.COOKIE_NAME, auth.sign_session(user), path="/panel")

r = client.get("/panel")
check("GET /panel 200", r.status_code == 200, f"status={r.status_code}")
check("Kullanıcı adı sayfada", "Duman Testi" in r.text)
check("Doldurulmamış placeholder yok", "{{" not in r.text)

print("\n5) API şekli")
r = client.get("/panel/api/gosterge")
check("gösterge 200", r.status_code == 200, f"status={r.status_code}")
if r.status_code == 200:
    dash = r.json()
    for field in ("today", "month", "change", "counts", "action_center"):
        check(f"'{field}' alanı var", field in dash)
    # Dönem parametresi almıyor: KPI'lar mutlak, aksiyon listesi dönemsiz.
    check(
        "gösterge dönem parametresini yok sayar",
        client.get("/panel/api/gosterge?period=saçma").status_code == 200,
    )
    change = dash.get("change", {})
    check(
        "değişim metni ve sözcüğü birlikte var",
        bool(change.get("text")) and bool(change.get("word")),
        f"{change.get('text')} / {change.get('word')}",
    )
    check("kıyaslanan aralık yazılı", bool(change.get("note")), change.get("note", ""))
    counts = dash.get("counts", {})
    check(
        "KPI sayaçları tam",
        {"pending", "duplicates", "problems"} <= set(counts),
        json.dumps(counts, ensure_ascii=False),
    )
    items = dash.get("action_center", {}).get("items", [])
    check(
        "sıfır kova listelenmiyor",
        all(item["count"] > 0 for item in items),
    )
    check(
        "her aksiyon satırı bir hedef taşıyor",
        all(item.get("tab") or item.get("receipt_ids") for item in items),
    )
    print(
        f"  bugün {dash['today']['total']['text']} · bu ay "
        f"{dash['month']['total']['text']} · {change.get('text')} {change.get('word')}"
    )
    for item in items:
        print(f"    {item['count']:>4} {item['label']}")

r = client.get("/panel/api/ozet?period=this_month")
check("200 döner", r.status_code == 200, f"status={r.status_code} body={r.text[:200]}")
if r.status_code == 200:
    data = r.json()
    for key in (
        "period",
        "totals",
        "by_month",
        "by_supplier",
        "by_payment",
        "by_category",
        "rows",
        "rows_truncated",
    ):
        check(f"'{key}' alanı var", key in data)
    check("dönem etiketi dolu", bool(data["period"]["label"]))
    check("5 dönem seçeneği", len(data["period"]["options"]) == 5)
    check(
        "toplam (sayı, metin) çifti",
        set(data["totals"]["total"]) == {"value", "text"},
        json.dumps(data["totals"]["total"], ensure_ascii=False),
    )
    check(
        "ödeme kalemlerinde renk yuvası var",
        all("slot" in item for item in data["by_payment"]),
    )
    print("\n  Dönem:", data["period"]["label"])
    print("  Kayıt:", data["totals"]["count"], "| Toplam:", data["totals"]["total"]["text"])
    print("  Ödeme kırılımı:", [(i["label"], i["slot"]) for i in data["by_payment"]])

print("\n5b) Tedarikçiler ve Ürünler sekmeleri")
r = client.get("/panel/api/tedarikciler?period=all")
check("tedarikçiler 200", r.status_code == 200, f"status={r.status_code} {r.text[:160]}")
if r.status_code == 200:
    data = r.json()
    for key in ("period", "items", "unlinked", "pending_merges"):
        check(f"'{key}' alanı var", key in data)
    check("tedarikçi listesi dolu", len(data["items"]) > 0, f"{len(data['items'])} kayıt")
    check(
        "hepsi kimliğe bağlı",
        data["unlinked"] == 0,
        f"bağlanmamış: {data['unlinked']}",
    )
    print(f"  {len(data['items'])} tedarikçi, {len(data['pending_merges'])} bekleyen soru")
    for item in data["items"][:3]:
        print(f"    {item['name'][:40]:<40} {item['amount']['text']:>14}  vergi:{item['tax_number']}")

r = client.get("/panel/api/urunler?period=all")
check("ürünler 200", r.status_code == 200, f"status={r.status_code} {r.text[:160]}")
if r.status_code == 200:
    data = r.json()
    for key in ("period", "items", "out_of_period", "unpriced"):
        check(f"'{key}' alanı var", key in data)
    check("ürün listesi dolu", len(data["items"]) > 0, f"{len(data['items'])} kayıt")
    check(
        "kaynak etiketi geçerli",
        all(i["source"] in {"donem", "donem_disi", "yok"} for i in data["items"]),
    )
    print(f"  {len(data['items'])} ürün, fiyatsız: {data['unpriced']}")
    for item in data["items"][:3]:
        print(f"    {item['name'][:40]:<40} {item['price']['text']:>14} / {item['unit']}")

r = client.get("/panel/api/receteler?period=all")
check("reçeteler 200", r.status_code == 200, f"status={r.status_code} {r.text[:160]}")
if r.status_code == 200:
    data = r.json()
    for key in ("period", "items", "incomplete"):
        check(f"'{key}' alanı var", key in data)
    complete = [i for i in data["items"] if i["complete"]]
    check(
        "eksik reçetede tutar gizli",
        all(i["per_portion_excl"]["value"] is None for i in data["items"] if not i["complete"]),
    )
    check(
        "eksik reçetede food cost yok",
        all(i["food_cost"] is None for i in data["items"] if not i["complete"]),
    )
    print(f"  {len(data['items'])} reçete, eksik: {data['incomplete']}")
    for item in data["items"]:
        mark = "" if item["complete"] else "  ⚠ eksik"
        print(
            f"    {item['name'][:28]:<28} {item['type']:<12} "
            f"{item['per_portion_excl']['text']:>12} / {item['per_portion_incl']['text']:>12}{mark}"
        )

print("\n5c) Gelirler sekmesi")
r = client.get("/panel/api/gelirler?period=this_month")
check("gelirler 200", r.status_code == 200, f"status={r.status_code} {r.text[:160]}")
if r.status_code == 200:
    payload = r.json()
    for key in ("period", "summary", "rows", "days", "missing_days"):
        check(f"'{key}' alanı var", key in payload)
    summary = payload["summary"]
    # Ciro yoksa hiçbir sayı gösterilmemeli: "0 TL ciro, -X TL zarar" işletmeyi
    # tam gider kadar zararda gösterir.
    if summary["has_income"]:
        check("ciro dolu", summary["total"]["value"] > 0, summary["total"]["text"])
        check(
            "brüt kâr = ciro − gider",
            abs(
                summary["total"]["value"]
                - summary["expense_total"]["value"]
                - summary["gross_profit"]["value"]
            )
            < 0.01,
        )
        check("kâr/zarar sözcükle de veriliyor", summary["profit_word"] in ("kâr", "zarar"))
        print(
            f"  {len(payload['rows'])} gün sonu · ciro {summary['total']['text']} · "
            f"gider {summary['expense_total']['text']} · "
            f"brüt {summary['profit_word']} {summary['gross_profit']['text']} · "
            f"eksik gün {len(payload['missing_days'])}"
        )
    else:
        check("ciro yoksa oran üretilmiyor", summary["expense_ratio"] is None)
        check("boş durum gerekçesini yazıyor", bool(summary["empty_note"]))

r = client.get("/panel/api/gosterge")
if r.status_code == 200:
    dash = r.json()
    check("göstergede 'income' bloğu var", "income" in dash)
    keys = [item["key"] for item in dash["health"]["items"]]
    print(f"  veri sağlığı kovaları: {keys}")

for endpoint in (
    "/panel/api/tedarikciler",
    "/panel/api/urunler",
    "/panel/api/receteler",
    "/panel/api/gelirler",
):
    r = client.get(f"{endpoint}?period=saçma")
    check(f"{endpoint} geçersiz dönem 400", r.status_code == 400, f"status={r.status_code}")

r = client.get("/panel/api/ozet?period=saçma")
check("geçersiz dönem 400 döner", r.status_code == 400, f"status={r.status_code}")

for period in ("today", "week", "last_month", "all"):
    r = client.get(f"/panel/api/ozet?period={period}")
    check(f"period={period} 200", r.status_code == 200, f"status={r.status_code}")

print("\n6) Geliştirme girişi")
from app.config import settings  # noqa: E402

fresh = TestClient(app)
r = fresh.post("/panel/auth/dev", json={"password": "x"})
check("kapalıyken 404", r.status_code == 404, f"status={r.status_code}")

settings.panel_dev_password = "gizli-sifre"
try:
    r = fresh.post("/panel/auth/dev", json={"password": "yanlis"})
    check("yanlış şifre 401", r.status_code == 401, f"status={r.status_code}")

    r = fresh.post("/panel/auth/dev", json={"password": "gizli-sifre"})
    ok = r.status_code in (200, 409)  # 409: sistemde yönetici tanımlı değil
    check("doğru şifre kabul edildi", ok, f"status={r.status_code} body={r.text[:120]}")
    if r.status_code == 200:
        check("oturum çerezi kuruldu", auth.COOKIE_NAME in fresh.cookies)
        r = fresh.get("/panel")
        check("panel açıldı", r.status_code == 200, f"status={r.status_code}")
    else:
        print("  NOT: sistemde yönetici/admin yok, tam giriş akışı denenemedi.")
finally:
    settings.panel_dev_password = ""

print("\n7) Bozuk çerez")
client.cookies.set(auth.COOKIE_NAME, "sahte.imza", path="/panel")
r = client.get("/panel/api/ozet", follow_redirects=False)
check("bozuk çerez 401", r.status_code == 401, f"status={r.status_code}")

print()
if failures:
    print(f"SONUÇ: {len(failures)} kontrol BAŞARISIZ -> {failures}")
    sys.exit(1)
print("SONUÇ: tüm kontroller geçti.")
