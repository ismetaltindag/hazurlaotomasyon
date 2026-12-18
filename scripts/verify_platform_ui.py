"""Browser smoke check against an isolated, disposable platform database."""
from __future__ import annotations

import asyncio
import secrets
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

import uvicorn
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.platform.app import create_app
from app.platform.config import PlatformSettings
from app.platform.database import connect, initialize
from app.platform.models import Operator
from app.platform.security import hash_password


def run():
    output = ROOT / "data" / "platform-review"
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output) as temporary:
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        origin = f"http://127.0.0.1:{port}"
        cfg = PlatformSettings(_env_file=None, database_url="sqlite+aiosqlite:///" + str(Path(temporary)/"review.db"), base_url=origin)
        password = secrets.token_urlsafe(24)

        async def seed():
            engine, sessions = connect(cfg.database_url)
            try:
                await initialize(engine, sessions)
                async with sessions() as session:
                    session.add(Operator(email="review@example.com", name="Platform sahibi", password_hash=hash_password(password)))
                    await session.commit()
            finally:
                await engine.dispose()

        asyncio.run(seed())
        server = uvicorn.Server(uvicorn.Config(create_app(cfg), log_level="error"))
        thread = threading.Thread(target=server.run, kwargs={"sockets":[sock]}, daemon=True)
        thread.start()
        try:
            for _ in range(100):
                if server.started:
                    break
                time.sleep(.05)
            assert server.started, "Review server did not start"
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch()
                try:
                    page = browser.new_page(viewport={"width":1366,"height":900}, device_scale_factor=1)
                    errors = []
                    page.on("pageerror", lambda error: errors.append(str(error)))
                    page.goto(origin+"/platform")
                    page.locator("#login").wait_for(state="visible")
                    page.screenshot(path=str(output/"login-desktop.png"), full_page=True)
                    page.locator('#login-form [name="email"]').fill("review@example.com")
                    page.locator('#login-form [name="password"]').fill(password)
                    page.get_by_role("button", name="Giriş yap").click()
                    page.get_by_text("İlk işletmeni ekle", exact=True).first.wait_for()
                    page.screenshot(path=str(output/"overview-empty.png"), full_page=True)
                    for slug, name in (("ornek-urla","Örnek Urla"),("ornek-sisli","Örnek Şişli")):
                        page.locator('#view-overview [data-create]').first.click()
                        form=page.locator("#business-form")
                        form.locator('[name="name"]').fill(name)
                        form.locator('[name="slug"]').fill(slug)
                        form.locator('[name="owner_name"]').fill("Örnek İşletme Sahibi")
                        form.locator('[name="owner_email"]').fill(slug+"@example.com")
                        form.locator('[name="panel_url"]').fill("https://"+slug+".example.com")
                        form.get_by_role("button",name="Kaydet",exact=True).click()
                        page.locator("#business-dialog").wait_for(state="hidden")
                        page.locator("#recent").get_by_text(name,exact=True).wait_for()
                    page.screenshot(path=str(output/"overview-desktop.png"), full_page=True)
                    page.locator('[data-view="businesses"]').click()
                    page.locator("#search").fill("urla")
                    assert page.locator("#business-list tbody tr").count()==1
                    page.locator('#business-list [data-edit]').click()
                    page.locator('[data-detail-action="basic"]').click()
                    page.locator('#business-form [name="status"]').select_option("suspended")
                    page.locator('#business-form button[type="submit"]').click()
                    page.locator("#business-dialog").wait_for(state="hidden")
                    page.locator('[data-view="businesses"]').click()
                    page.locator("#business-list").get_by_text("Askıda",exact=True).wait_for()
                    page.locator("#search").fill("")
                    page.locator('#business-list [data-edit]').first.click()
                    form=page.locator('#brand-form')
                    form.locator('[name="display_name"]').fill('Müşterinin Markası')
                    form.locator('[name="accent"]').fill('#70432b')
                    form.locator('[name="theme"]').select_option('dark')
                    from PIL import Image
                    logo=Path(temporary)/'logo.png'
                    Image.new('RGBA',(128,96),(36,88,68,255)).save(logo)
                    form.locator('[name="logo"]').set_input_files(logo)
                    page.screenshot(path=str(output/'brand-preview-desktop.png'),full_page=True)
                    form.get_by_role('button',name='Görünümü kaydet').click()
                    page.locator('#detail-message').get_by_text('Marka ve görünüm kaydedildi.',exact=False).wait_for()
                    page.locator('[data-detail-tab="dashboard"]').click()
                    page.locator('#dashboard-form input[value="finance"]').uncheck()
                    page.locator('#dashboard-form select[name="default_page"]').select_option('products')
                    page.locator('#dashboard-form button[type="submit"]').click()
                    page.locator('#detail-message').get_by_text('Dashboard düzeni kaydedildi.',exact=False).wait_for()
                    page.locator('[data-detail-tab="modules"]').click()
                    page.locator('#modules-form input[name="inherit"]').uncheck()
                    page.locator('#modules-form input[value="finance"]').uncheck()
                    page.locator('#modules-form button[type="submit"]').click()
                    page.locator('#detail-message').get_by_text('Modül erişimleri kaydedildi.',exact=False).wait_for()
                    page.locator('[data-detail-tab="support"]').click()
                    page.locator('#entry-form [name="title"]').fill('Örnek destek kaydı')
                    page.locator('#entry-form [name="body"]').fill('Yalnızca test için oluşturulan iç not.')
                    page.locator('#entry-form button[type="submit"]').click()
                    page.locator('.support-entry').get_by_text('Örnek destek kaydı',exact=True).wait_for()
                    page.locator('[data-detail-tab="security"]').click()
                    page.get_by_text('Yedek durumu henüz bildirilmedi',exact=True).wait_for()
                    page.locator('[data-detail-tab="brand"]').click()
                    page.set_viewport_size({'width':390,'height':844})
                    page.screenshot(path=str(output/'brand-mobile.png'),full_page=True)
                    assert page.evaluate('document.documentElement.scrollWidth<=innerWidth'),'Brand page mobile overflow'
                    page.set_viewport_size({'width':1366,'height':900})
                    page.locator('[data-view="plans"]').click()
                    page.locator('[data-plan="starter"]').click()
                    page.locator('#plan-form [name="price"]').fill("990")
                    page.locator('#plan-form button[type="submit"]').click()
                    page.locator("#plan-dialog").wait_for(state="hidden")
                    page.get_by_text("₺990,00 / ay",exact=False).wait_for()
                    page.locator('[data-plan-policy="starter"]').click()
                    page.locator('#package-policy-form [name="user_limit"]').fill('5')
                    page.locator('#package-policy-form button[type="submit"]').click()
                    page.locator('#policy-dialog').wait_for(state='hidden')
                    page.locator('[data-view="audit"]').click()
                    page.locator("#audit-list").get_by_text("Paket güncellendi",exact=True).wait_for()
                    page.locator('[data-view="businesses"]').click()
                    page.set_viewport_size({"width":390,"height":844})
                    page.screenshot(path=str(output/"businesses-mobile.png"), full_page=True)
                    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), page.evaluate("Array.from(document.querySelectorAll('body *')).filter(e=>e.getBoundingClientRect().right>innerWidth).slice(0,8).map(e=>[e.tagName,e.className,e.getBoundingClientRect().right])")
                    page.locator('#view-businesses [data-create]').click()
                    page.screenshot(path=str(output/"create-mobile.png"), full_page=True)
                    page.keyboard.press("Escape")
                    page.set_viewport_size({"width":1366,"height":900})
                    page.locator("#logout").click()
                    page.locator("#login").wait_for(state="visible")
                    assert not errors, errors
                    print("PASS: login, create, search, suspend, logo/preview, dashboard, modules, support, security, plan quotas, audit, mobile, logout; no JS errors")
                    print("Screenshots: " + str(output))
                finally:
                    browser.close()
        finally:
            server.should_exit=True
            thread.join(timeout=10)
            sock.close()


if __name__ == "__main__":
    run()
