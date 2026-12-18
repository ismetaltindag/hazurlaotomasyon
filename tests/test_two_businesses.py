"""İki işletme ayrımı — kod tek, kurulum iki.

Mimari kararı: multi-tenant refactor değil, **ayrı kurulum**. Her işletme kendi
konteyneri, kendi veritabanı ve kendi bot token'ıyla çalışıyor; paylaşılan tek
şey kod imajı. Bu dosya o ayrımın kodda tutulduğunu test ediyor.

Burada sessizce bozulabilecek şey: kullanıcıya görünen bir metne işletme adını
**gömmek**. "HAZ_giderler.xlsx" adıyla inen bir Pietra raporu, iki dosya
birbirine karıştığında sessizce yanlış işletmeye mal edilir — ve bu hata
indirilen dosyada, yani sistemin dışında ortaya çıkar.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path

import pytest

from app.services import bookkeeping
from app.services import report as rpt

APP = Path(__file__).resolve().parent.parent / "app"
# "HAZ" tek başına bir kelime olarak geçerse işletme adıdır; "HAZIR" değildir.
_BUSINESS_NAME = re.compile(r"(?<![A-Za-zÇĞİÖŞÜçğıöşü])HAZ(?![A-Za-zÇĞİÖŞÜçğıöşü])")


@pytest.fixture
def as_pietra(monkeypatch):
    monkeypatch.setattr(rpt.settings, "business_name", "Pietra")
    return "Pietra"


def _report() -> rpt.Report:
    return rpt.Report(
        period_key="this_month",
        label="Ağustos 2026",
        start=datetime(2026, 8, 1, tzinfo=timezone.utc),
        end=None,
    )


def test_report_filename_follows_business(as_pietra):
    assert rpt.filename(_report()).startswith("Pietra_giderler_")


def test_package_filename_follows_business(as_pietra):
    package = bookkeeping.Package(year=2026, month=8, label="x", report=_report())
    assert package.excel_filename() == "Pietra_muhasebe_2026-08.xlsx"
    part = bookkeeping.PackagePart(index=1, total=1, pdf=b"", entries=[])
    assert package.pdf_filename(part) == "Pietra_belgeler_2026-08.pdf"


def test_excel_summary_sheet_names_the_business(as_pietra):
    from openpyxl import load_workbook

    wb = load_workbook(BytesIO(rpt.to_excel(_report())))
    assert wb["Özet"].cell(row=1, column=1).value == "Pietra · Gider Raporu"


def test_slug_is_ascii_and_filesystem_safe(monkeypatch):
    """Türkçe karakterli işletme adı dosya adını bozmuyor."""
    monkeypatch.setattr(rpt.settings, "business_name", "Pietra Şişli/Bar")
    slug = rpt.business_slug()
    assert slug == "Pietra_Sisli_Bar"
    assert slug.isascii()
    # Boş ada düşülürse sessizce boş dosya adı üretmiyoruz
    monkeypatch.setattr(rpt.settings, "business_name", "   ")
    assert rpt.business_slug() == "isletme"


def test_slug_has_one_definition():
    """Muhasebe paketi kendi slug'ını üretmiyor, rapordakini kullanıyor.

    İki kopya çıkarsa aynı ay iki farklı adla iner ve hangisinin hangi
    işletmeye ait olduğu belirsizleşir.
    """
    assert bookkeeping._slug is rpt.business_slug


def test_no_hardcoded_business_name_in_user_facing_code():
    """Kullanıcıya giden metinlerde gömülü işletme adı yok.

    Kontrol **AST** üzerinden: docstring'ler ve yorumlar serbest (mimari
    kararını anlatıyorlar), asıl aranan şey çalışan koddaki string sabitleri.
    Satır bazlı bir arama ikisini ayırt edemiyordu ve dokümanı hata sayıyordu.
    """
    import ast

    offenders: list[str] = []
    for path in APP.rglob("*.py"):
        if path.name == "config.py":   # varsayılan orada durmak zorunda
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))

        docstrings = set()
        for node in ast.walk(tree):
            if isinstance(
                node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
            ) and ast.get_docstring(node) is not None:
                docstrings.add(id(node.body[0].value))

        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and id(node) not in docstrings
                # Kelime sınırı: "HAZIR PAKET" gibi Türkçe kelimeler ad değil.
                and _BUSINESS_NAME.search(node.value)
                and "haz_expense" not in node.value
                and "haz-expense" not in node.value
            ):
                offenders.append(
                    f"{path.relative_to(APP)}:{node.lineno}: {node.value[:60]!r}"
                )

    # Şablonlarda da: HTML yorumları hariç.
    for path in (APP / "web" / "templates").rglob("*.html"):
        body = re.sub(r"<!--.*?-->", "", path.read_text(encoding="utf-8"), flags=re.S)
        if _BUSINESS_NAME.search(body):
            offenders.append(f"{path.relative_to(APP)}: şablonda gömülü ad")

    assert not offenders, "Gömülü işletme adı: " + " | ".join(offenders)


def test_login_and_panel_templates_use_placeholder():
    """Giriş sayfası da işletme adını gösteriyor.

    Pietra'nın giriş ekranında "HAZ" yazması, personelin yanlış panele
    girdiğini sanmasına yol açar.
    """
    for name in ("panel.html", "login.html"):
        html = (APP / "web" / "templates" / name).read_text(encoding="utf-8")
        assert "{{BUSINESS}}" in html, name


def test_dockerignore_keeps_secrets_out_of_shared_image():
    """İki işletme aynı imajı paylaşıyor; sırlar imaja girmemeli.

    `deploy/*.env` ayrıca aranıyor: Docker ignore desenleri dizin ayracını
    geçmediği için (`filepath.Match`) tek başına `*.env` yalnızca kökü eler ve
    işletmelerin gerçek bot token'ları imaja girerdi.
    """
    root = APP.parent
    ignored = (root / ".dockerignore").read_text(encoding="utf-8")
    for needle in (
        ".env",
        "*.env",
        "deploy/*.env",
        "*-credentials.json",
        "storage/",
        "data/",
        "*.db",
    ):
        assert needle in ignored, needle
    # Şablonlar imaja girebilir; onlar sır taşımıyor ve kurulumda örnek oluyor.
    assert "!deploy/*.env.example" in ignored


def test_compose_gives_each_business_its_own_db_and_storage():
    """Ayrı kurulumun üç sınırı compose'da duruyor: env, veritabanı, storage."""
    root = APP.parent
    compose = (root / "docker-compose.yml").read_text(encoding="utf-8")
    assert "deploy/haz.env" in compose
    assert "deploy/pietra.env" in compose
    # Storage kökleri ayrı: /panel/fis/{id}/gorsel kökü doğruladığı için
    # çapraz erişim yapı gereği imkânsız.
    assert "./data/haz/storage:/app/storage" in compose
    assert "./data/pietra/storage:/app/storage" in compose

    haz = (root / "deploy" / "haz.env.example").read_text(encoding="utf-8")
    pietra = (root / "deploy" / "pietra.env.example").read_text(encoding="utf-8")
    assert "/haz_expense" in haz and "/pietra_expense" in pietra
    assert "pietra_expense" in (root / "deploy" / "init-databases.sql").read_text(
        encoding="utf-8"
    )


def test_env_templates_never_share_identity_values():
    """Kimlik alanları iki şablonda AYNI değer taşımıyor.

    En pahalı hata: aynı bot token'ı iki konteynerde çalışırsa Telegram
    güncellemeleri ikisi arasında rastgele dağılır ve fişler yanlış işletmeye
    düşer. Şablonlar boş geliyor ama adres/ad alanları ayrışmak zorunda.
    """
    root = APP.parent

    def values(name: str) -> dict[str, str]:
        out = {}
        for line in (root / "deploy" / name).read_text(encoding="utf-8").splitlines():
            if line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            out[key.strip()] = value.strip()
        return out

    haz, pietra = values("haz.env.example"), values("pietra.env.example")
    for key in (
        "BUSINESS_NAME",
        "TELEGRAM_BOT_USERNAME",
        "TELEGRAM_WEBHOOK_URL",
        "DATABASE_URL",
        "PANEL_BASE_URL",
    ):
        assert haz[key] and pietra[key], key
        assert haz[key] != pietra[key], f"{key} iki işletmede aynı: {haz[key]}"

    # Sır alanları şablonda BOŞ olmalı — örnek değer kopyalanıp prod'a gider.
    for key in ("TELEGRAM_BOT_TOKEN", "PANEL_SESSION_SECRET", "ANTHROPIC_API_KEY",
                "TELEGRAM_WEBHOOK_SECRET", "PANEL_DEV_PASSWORD"):
        assert haz[key] == "" and pietra[key] == "", key
