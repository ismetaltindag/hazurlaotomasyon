"""Paneli gerçek tarayıcıda açar, ekran görüntüsü alır ve konsol hatalarını basar.

Arayüz hatalarının çoğu sunucu tarafında görünmez: JSON doğru gider, JS onu
render ederken patlar ve ekranda boş bir kutu kalır. Bu script o boşluğu
kapatır — panelin *gerçekten* nasıl göründüğünü tek komutla verir.

    python scripts/shot_panel.py                 # panel + fiş detayı
    python scripts/shot_panel.py --url http://... --sifre xxx

Çıktılar `scripts/_shots/` altına yazılır (git'e girmez).
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# Windows konsolu cp1254; "→" gibi işaretler script'i ilk yazdırmada düşürüyor.
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from playwright.async_api import async_playwright  # noqa: E402

from app.config import settings  # noqa: E402

OUT = Path(__file__).parent / "_shots"


# Kartından taşan her eleman. "Çakışma" şikâyetlerinin çoğu bu: bir sayı ya da
# etiket kabının dışına çıkıp kırpılıyor, ekran görüntüsüne bakmadan görülmüyor.
OVERFLOW_JS = """
() => {
  const bad = [];
  document.querySelectorAll('.card, .tile, .drawer').forEach((box) => {
    if (box.hidden || !box.getClientRects().length) return;
    const outer = box.getBoundingClientRect();
    box.querySelectorAll('*').forEach((el) => {
      if (!el.getClientRects().length) return;
      const r = el.getBoundingClientRect();
      if (r.width === 0) return;
      const over = Math.round(Math.max(r.right - outer.right, outer.left - r.left));
      if (over > 2) {
        bad.push(
          (el.className || el.tagName) + ' → ' +
          (box.dataset.card || box.className.split(' ')[0]) +
          ' kartından ' + over + 'px taşıyor: ' +
          (el.textContent || '').trim().slice(0, 40)
        );
      }
    });
  });
  return bad;
}
"""


async def find_overflows(page, where: str) -> list[str]:
    rows = await page.evaluate(OVERFLOW_JS)
    return [f"[TAŞMA/{where}] {line}" for line in dict.fromkeys(rows)]


def check_js_syntax() -> list[str]:
    """panel.js'i tarayıcıya vermeden önce ayrıştırılabilirliğini doğrular.

    Bir kez yaşandı: tek tırnaklı bir metnin içinde kaçışlanmamış kesme
    işareti ("ZIP'i") dosyayı bozdu ve **panelin tamamı** çalışmadı — sunucu
    200 dönüyor, HTML geliyor, JS sessizce ayrıştırılamıyor. Tarayıcı
    açmadan yakalanabilecek bir hataydı.
    """
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        return ["[ATLANDI] node yok, JS sözdizimi kontrol edilemedi"]

    out = []
    for name in ("panel.js", "login.js"):
        path = Path(__file__).resolve().parent.parent / "app" / "web" / "static" / name
        result = subprocess.run([node, "--check", str(path)], capture_output=True, text=True)
        if result.returncode != 0:
            first = (result.stderr or "").strip().splitlines()
            out.append(f"[JS SÖZDİZİMİ] {name}: " + " | ".join(first[:3]))
    return out


async def main(base: str, password: str, receipt_id: int, width: int, height: int) -> int:
    OUT.mkdir(exist_ok=True)
    problems: list[str] = check_js_syntax()
    if any("SÖZDİZİMİ" in p for p in problems):
        print("JS ayrıştırılamıyor — tarayıcı açmaya gerek yok:")
        for line in problems:
            print(" ", line)
        return 1

    async with async_playwright() as p:
        browser = await p.chromium.launch()
        context = await browser.new_context(
            viewport={"width": width, "height": height},
            color_scheme="dark",
            locale="tr-TR",
        )
        page = await context.new_page()

        page.on("console", lambda m: problems.append(f"[konsol:{m.type}] {m.text}")
                if m.type in ("error", "warning") else None)
        page.on("pageerror", lambda e: problems.append(f"[JS HATASI] {e}"))
        page.on(
            "response",
            lambda r: problems.append(f"[HTTP {r.status}] {r.url}")
            if r.status >= 400
            else None,
        )

        # Giriş
        await page.goto(f"{base}/panel/giris", wait_until="networkidle")
        await page.fill("#dev-password", password)
        await page.press("#dev-password", "Enter")
        await page.wait_for_url(f"{base}/panel", timeout=10_000)
        await page.wait_for_load_state("networkidle")
        await page.screenshot(path=OUT / "01-panel.png", full_page=True)
        print(f"→ {OUT / '01-panel.png'}")

        problems += await find_overflows(page, "ana sayfa")

        # Özet sekmesi: KPI şeridi ve aksiyon merkezi gerçekten doldu mu?
        # JSON doğru gitse de render patlarsa geriye "—" dolu bir şerit kalır.
        # "—" meşru bir değer (bugün hiç fiş yoksa). Render'ın çalıştığının
        # kanıtı **notun** dolu olması: şablonda boş geliyor, renderDashboard
        # her durumda yazıyor. Değeri "—" diye elemek gerçek boşluğu kaçırırdı.
        for kpi in ("today", "month", "change"):
            value = await page.locator(f"#kpi-{kpi}").inner_text()
            note = await page.locator(f"#kpi-{kpi}-note").inner_text()
            if not value.strip():
                problems.append(f"[BOŞ] Özet KPI değeri yok: #kpi-{kpi}")
            if not note.strip():
                problems.append(f"[BOŞ] Özet KPI render edilmedi: #kpi-{kpi}-note")
        if await page.locator(".filters").is_visible():
            problems.append("[FİLTRE] Özet sekmesinde dönem çubuğu görünüyor.")

        # Giderler sekmesine geç: onay kuyruğu ve kayıt tablosu orada.
        await page.click('.tab[data-tab="expenses"]')
        await page.wait_for_timeout(900)
        await page.screenshot(path=OUT / "02-giderler.png", full_page=True)
        print(f"→ {OUT / '02-giderler.png'}")
        if not await page.locator(".filters").is_visible():
            problems.append("[FİLTRE] Giderler sekmesinde dönem çubuğu gizli kaldı.")
        problems += await find_overflows(page, "giderler")

        # Fiş detayı (yan panel). Kuyruk boşsa (her şey onaylıysa) kayıt
        # tablosundan açılır — yan panelin render'ı her iki yoldan da aynı ve
        # bu ekran testin asıl konusu.
        row = page.locator(".inbox-row").first
        if not await row.count():
            print("  (onay kuyruğu boş — yan panel kayıt tablosundan açılıyor)")
            row = page.locator('[data-card="records"] tbody tr').first
        if await row.count():
            await row.click()
            await page.wait_for_timeout(1200)
            await page.screenshot(path=OUT / "03-detay.png")
            print(f"→ {OUT / '03-detay.png'}")

            body = await page.locator("#drawer-body").inner_text()
            if len(body.strip()) < 40:
                problems.append(f"[BOŞ] Yan panel gövdesi neredeyse boş: {body!r}")
            title_box = await page.locator("#drawer-title").bounding_box()
            if title_box and title_box["width"] < 40:
                problems.append(f"[KIRPIK] Başlık genişliği {title_box['width']:.0f}px")
            problems += await find_overflows(page, "yan panel")
        else:
            problems.append("[YOK] Ne kuyrukta ne kayıt tablosunda satır var.")

        # Yan panel açık kaldıysa arka perdesi sekme tıklamasını yiyor.
        await page.keyboard.press("Escape")
        await page.wait_for_timeout(400)

        # Arşivle-ve-temizle kartı: admin'de görünür olmalı ve silinecek
        # kayıtları listelemeli. Kart boş görünürse yetki ya da render bozuk.
        cleanup = page.locator('[data-card="cleanup"]')
        if await cleanup.count() and not await cleanup.is_hidden():
            await cleanup.scroll_into_view_if_needed()
            await page.wait_for_timeout(400)
            await page.screenshot(path=OUT / "05-temizlik.png")
            print(f"→ {OUT / '05-temizlik.png'}")
            text = await cleanup.inner_text()
            if "kayıt" not in text:
                problems.append(f"[BOŞ] Temizlik kartı özet yazmıyor: {text[:120]!r}")
            rows = await page.locator('[data-card="cleanup"] tbody tr').count()
            if rows == 0:
                problems.append("[BOŞ] Temizlik kartı silinecek kaydı listelemiyor.")
            else:
                print(f"  temizlik kartı {rows} kayıt listeliyor")
            problems += await find_overflows(page, "temizlik")
        else:
            problems.append("[YOK] Temizlik kartı admin'e görünmüyor.")


        # Kategorisiz kayıtlar kartı (Giderler sekmesi)
        cat = page.locator('[data-card="categorize"]')
        if await cat.count() and not await cat.is_hidden():
            await cat.scroll_into_view_if_needed()
            await page.wait_for_timeout(300)
            await page.screenshot(path=OUT / "06-kategori.png")
            print(f"→ {OUT / '06-kategori.png'}")
            rows = await page.locator('[data-card="categorize"] .curation-row').count()
            selects = await page.locator('[data-card="categorize"] select').count()
            print(f"  kategori kartı: {rows} tedarikçi grubu, {selects} seçici")
            if rows == 0:
                problems.append("[BOŞ] Kategori kartı grup listelemiyor.")
            problems += await find_overflows(page, "kategori")

        # Ürünler sekmesi: fiyat boşlukları kartı
        await page.click('.tab[data-tab="products"]')
        await page.wait_for_timeout(1200)
        gaps = page.locator('[data-card="pricing-gaps"]')
        if await gaps.count() and not await gaps.is_hidden():
            await gaps.scroll_into_view_if_needed()
            await page.wait_for_timeout(300)
            await page.screenshot(path=OUT / "09-fiyat.png")
            print(f"→ {OUT / '09-fiyat.png'}")
            rows = await page.locator('[data-card="pricing-gaps"] .curation-row').count()
            inputs = await page.locator('[data-card="pricing-gaps"] input').count()
            print(f"  fiyat kartı: {rows} ürün, {inputs} giriş alanı")
            if rows == 0:
                problems.append("[BOŞ] Fiyat kartı ürün listelemiyor.")
            problems += await find_overflows(page, "fiyat")
        else:
            problems.append("[YOK] Fiyat boşlukları kartı görünmüyor.")

        # Reçeteler sekmesi: eşleşmeyen malzemeler
        await page.click('.tab[data-tab="recipes"]')
        await page.wait_for_timeout(1100)
        ing = page.locator('[data-card="ingredients"]')
        if await ing.count() and not await ing.is_hidden():
            await ing.scroll_into_view_if_needed()
            await page.wait_for_timeout(300)
            await page.screenshot(path=OUT / "07-malzeme.png")
            print(f"→ {OUT / '07-malzeme.png'}")
            rows = await page.locator('[data-card="ingredients"] .curation-row').count()
            print(f"  malzeme kartı: {rows} isim listeliyor")
            if rows == 0:
                problems.append("[BOŞ] Malzeme kartı isim listelemiyor.")
            problems += await find_overflows(page, "malzeme")
        else:
            problems.append("[YOK] Eşleşmeyen malzeme kartı görünmüyor.")

        # Reçete içe aktarma kartı: dosya seçip önizleme
        imp = page.locator('[data-card="recipe-import"]')
        if await imp.count() and not await imp.is_hidden():
            import os
            xlsx = os.path.abspath("_menu_tmp.xlsx")
            if os.path.exists(xlsx):
                await page.set_input_files("#import-file", xlsx)
                await page.click("#import-preview")
                await page.wait_for_timeout(4000)
                await imp.scroll_into_view_if_needed()
                await page.screenshot(path=OUT / "10-ice-aktar.png")
                print(f"→ {OUT / '10-ice-aktar.png'}")
                txt = await imp.inner_text()
                if "ÖNİZLEME" not in txt and "Uygulandı" not in txt:
                    problems.append(f"[BOŞ] İçe aktarma raporu yok: {txt[:120]!r}")
                else:
                    rows = await page.locator('[data-card="recipe-import"] tbody tr').count()
                    print(f"  içe aktarma: rapor geldi, {rows} eşleşmeyen malzeme listeli")
                applied = await page.locator("#import-apply").is_disabled()
                if applied:
                    problems.append("[KİLİT] Önizlemeden sonra Uygula hâlâ kapalı.")
                problems += await find_overflows(page, "içe aktarma")
        else:
            problems.append("[YOK] İçe aktarma kartı görünmüyor.")

        # Tedarikçiler sekmesi: birleştirme kararı düğmeleri
        await page.click('.tab[data-tab="suppliers"]')
        await page.wait_for_timeout(1100)
        merge = page.locator('[data-card="merge-queue"]')
        if await merge.count() and not await merge.is_hidden():
            await merge.scroll_into_view_if_needed()
            await page.wait_for_timeout(300)
            await page.screenshot(path=OUT / "08-tedarikci.png")
            print(f"→ {OUT / '08-tedarikci.png'}")
            buttons = await page.locator('[data-card="merge-queue"] button').count()
            print(f"  birleştirme kartı: {buttons} düğme")
            if buttons == 0:
                problems.append("[YOK] Birleştirme kararı düğmeleri yok.")
            problems += await find_overflows(page, "tedarikçi")

        # Gelirler sekmesi. Kartın "gün sonu girilmemiş" demesi meşru bir
        # durum; render'ın çalıştığının kanıtı kartın BİR ŞEY yazması —
        # sayı ya da gerekçe. İkisi de yoksa JS patlamış demektir.
        await page.click('.tab[data-tab="incomes"]')
        await page.wait_for_timeout(900)
        await page.screenshot(path=OUT / "04-gelirler.png", full_page=True)
        print(f"→ {OUT / '04-gelirler.png'}")

        block = await page.locator('[data-card="income-summary"] [data-slot="list"]').inner_text()
        if len(block.strip()) < 10:
            problems.append(f"[BOŞ] Ciro özeti render edilmedi: {block!r}")
        problems += await find_overflows(page, "gelirler")

        # Özet'e dönüp gelir kartını da doğrula (aynı blok, farklı kart).
        await page.click('.tab[data-tab="dashboard"]')
        await page.wait_for_timeout(700)
        card = await page.locator('[data-card="income"] [data-slot="list"]').inner_text()
        if len(card.strip()) < 10:
            problems.append(f"[BOŞ] Özet'teki ciro kartı render edilmedi: {card!r}")

        await browser.close()

    if problems:
        print("\nSORUNLAR:")
        for line in dict.fromkeys(problems):
            print(" ", line)
        return 1
    print("\nSorun bulunamadı.")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--sifre", default=settings.panel_dev_password)
    parser.add_argument("--fis", type=int, default=6)
    parser.add_argument("--genislik", type=int, default=1600)
    parser.add_argument("--yukseklik", type=int, default=1000)
    args = parser.parse_args()
    raise SystemExit(
        asyncio.run(main(args.url, args.sifre, args.fis, args.genislik, args.yukseklik))
    )
