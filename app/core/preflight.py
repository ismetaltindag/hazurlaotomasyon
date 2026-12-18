"""Açılış öncesi yapılandırma denetimi — eksik/varsayılan sır ile başlamayı reddeder.

Bu dosyanın var olma sebebi somut: `TELEGRAM_WEBHOOK_SECRET` varsayılanı
`change-me` idi ve uygulama bununla **sessizce** açılıyordu. O durumda webhook
adresini tahmin eden herkes bota sahte güncelleme gönderebilir; yani sahte fiş,
sahte onay. Aynı şekilde prod'da dolu kalmış bir `PANEL_DEV_PASSWORD`, Telegram
doğrulamasını tamamen atlayan bir kapı bırakır.

Sessiz uyarı işe yaramıyor: log satırı kimsenin okumadığı yere yazılır ve
sistem çalışmaya devam eder. Bu yüzden prod'da **açılış durur**.

İki kural:

1. **Değer asla mesaja girmez.** Yalnızca değişken adı ve sorunun ne olduğu
   yazılır. Hata mesajları loglara, log toplayıcılara, hatta ekran
   görüntülerine gider.
2. **Prod ile lokal ayrı davranır.** Lokalde aynı sorunlar uyarı olarak
   loglanır; geliştirme makinesinde webhook sırrı olmaması normaldir.

Prod tanımı tahmin değil, gözlemlenebilir bir şey: dışarıya açık bir adres
verilmişse (webhook URL'i ya da https panel kökü) bu kurulum canlıdır.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

# Şablon dosyalarından kopyalanıp doldurulmayı bekleyen değerler. Küçük harfe
# indirilmiş hâliyle aranır; birebir eşitlik yetmez çünkü yer tutucu genelde
# bir URL'in ya da bağlantı dizesinin **içinde** kalır
# (örn. https://haz.ALAN-ADINIZ).
PLACEHOLDERS: tuple[str, ...] = (
    "change-me",
    "changeme",
    "alan-adiniz",
    "postgres_sifresi",
    "sizin@",
    "epostaniz",
    "buraya",
    "your-",
)

# Sır uzunluk alt sınırı. Üretimdeki değerler `openssl rand -hex 32` ile
# üretiliyor (64 karakter); 16 karakter altı bir şey elle yazılmış demektir.
MIN_SECRET_LEN = 16


@dataclass(frozen=True)
class Problem:
    key: str
    message: str
    fatal: bool

    def line(self) -> str:
        return f"{self.key}: {self.message}"


def _placeholder(value: str) -> bool:
    low = (value or "").strip().lower()
    return any(p in low for p in PLACEHOLDERS)


def is_production(settings) -> bool:
    """Bu kurulum dışarıya açık mı?

    Webhook URL'i verilmişse Telegram bu makineye istek atıyor; https panel
    kökü verilmişse tarayıcıdan erişilebiliyor. İkisi de yoksa lokal.
    """
    if settings.telegram_webhook_url.strip():
        return True
    return settings.panel_base_url.strip().startswith("https://")


def _secret_problem(value: str, *, label: str) -> str | None:
    text = (value or "").strip()
    if not text:
        return f"{label} boş. Bu, imza doğrulamasını anlamsız kılar."
    if _placeholder(text):
        return f"{label} hâlâ şablon değeri. Gerçek bir değerle doldurun."
    if len(text) < MIN_SECRET_LEN:
        return (
            f"{label} çok kısa ({len(text)} karakter, en az {MIN_SECRET_LEN} "
            "gerekiyor). Üretmek için: openssl rand -hex 32"
        )
    return None


def problems(settings) -> list[Problem]:
    """Yapılandırmadaki tüm sorunlar — prod'da ölümcül, lokalde uyarı.

    Liste hâlinde döner, ilk sorunda kesmez: üç eksik değer varsa kullanıcı
    üçünü birden görüp bir seferde düzeltir.
    """
    prod = is_production(settings)
    found: list[Problem] = []

    def add(key: str, message: str) -> None:
        """Prod'da ölümcül, lokalde uyarı."""
        found.append(Problem(key=key, message=message, fatal=prod))

    def always(key: str, message: str) -> None:
        """Ortamdan bağımsız ölümcül — bu olmadan uygulama zaten çalışmaz."""
        found.append(Problem(key=key, message=message, fatal=True))

    # --- Her ortamda gerekli ---
    expected_db = getattr(settings, "expected_database_name", "").strip()
    if expected_db:
        from sqlalchemy.engine import make_url

        try:
            actual_db = make_url(settings.database_url).database
        except Exception:
            actual_db = None
        if actual_db != expected_db:
            always("EXPECTED_DATABASE_NAME",
                   "Veritabanı bu işletmeye ayrılan veritabanıyla eşleşmiyor; açılış durduruldu.")

    if not settings.telegram_bot_token.strip():
        always(
            "TELEGRAM_BOT_TOKEN",
            "Boş. Bot token'ı olmadan uygulama hiçbir şey yapamaz.",
        )

    try:
        from zoneinfo import ZoneInfo

        ZoneInfo(settings.timezone)
    except Exception:
        always(
            "TIMEZONE",
            f"'{settings.timezone}' tanınmıyor. Gün sonu, hatırlatma ve rapor "
            "dönemleri bu saat dilimine bağlı.",
        )

    # --- Webhook sırrı ---
    # Yalnızca webhook modunda anlamlı: polling'de dışarıdan gelen istek yok.
    if settings.use_webhook:
        issue = _secret_problem(
            settings.telegram_webhook_secret, label="Webhook sırrı"
        )
        if issue:
            add("TELEGRAM_WEBHOOK_SECRET", issue)
        if _placeholder(settings.telegram_webhook_url):
            add(
                "TELEGRAM_WEBHOOK_URL",
                "Şablon değeri içeriyor; Telegram bu adrese ulaşamaz.",
            )

    # --- Panel ---
    if settings.panel_enabled:
        issue = _secret_problem(
            settings.panel_session_secret, label="Panel oturum anahtarı"
        )
        if issue:
            add("PANEL_SESSION_SECRET", issue)

        if settings.panel_dev_password.strip():
            add(
                "PANEL_DEV_PASSWORD",
                "Dolu. Bu, Telegram doğrulamasını tamamen atlayan şifreli bir "
                "giriş açar. Üretimde boş olmalı.",
            )

        base = settings.panel_base_url.strip()
        if not base:
            add(
                "PANEL_BASE_URL",
                "Boş. Telegram Login Widget geri dönüş adresi kurulamaz, "
                "panele kimse giremez.",
            )
        elif _placeholder(base):
            add("PANEL_BASE_URL", "Şablon değeri içeriyor.")
        elif prod and not base.startswith("https://"):
            add(
                "PANEL_BASE_URL",
                "https değil. Telegram Login Widget yalnızca https ile çalışır "
                "ve oturum çerezi Secure işaretlenemez.",
            )

        if not settings.telegram_bot_username.strip():
            add(
                "TELEGRAM_BOT_USERNAME",
                "Boş. Login Widget bot kullanıcı adı olmadan render edilmez.",
            )
        elif _placeholder(settings.telegram_bot_username):
            add("TELEGRAM_BOT_USERNAME", "Şablon değeri içeriyor.")

    # --- Veritabanı ---
    db = settings.database_url.strip()
    if not db:
        always("DATABASE_URL", "Boş.")
    elif _placeholder(db):
        add(
            "DATABASE_URL",
            "Şablon değeri içeriyor (ör. doldurulmamış şifre alanı).",
        )
    elif prod and db.startswith("sqlite"):
        add(
            "DATABASE_URL",
            "Üretimde SQLite. Eşzamanlı yazımda kilitlenir ve yedek/geri "
            "yükleme akışı Postgres'e göre kurulu.",
        )

    # --- Görüntü okuma ---
    if not settings.anthropic_api_key.strip():
        add(
            "ANTHROPIC_API_KEY",
            "Boş. Fişler okunamaz; her yükleme teknik hatayla biter.",
        )
    elif _placeholder(settings.anthropic_api_key):
        add("ANTHROPIC_API_KEY", "Şablon değeri içeriyor.")

    # --- Depolama ---
    # Yazılamayan bir depo dizini, kullanıcı fiş gönderdiği anda ortaya çıkar;
    # o an belge çoktan Telegram'dan indirilmiş olur. Açılışta öğrenmek daha iyi.
    storage = Path(settings.storage_dir)
    try:
        storage.mkdir(parents=True, exist_ok=True)
        probe = storage / ".yazma_testi"
        probe.write_bytes(b"")
        probe.unlink()
    except OSError as exc:
        add(
            "STORAGE_DIR",
            f"Yazılamıyor ({exc.__class__.__name__}). Belgeler kaydedilemez.",
        )

    return found


def enforce(settings) -> list[Problem]:
    """Sorunları raporlar; ölümcül olan varsa `RuntimeError` atar.

    Dönüş değeri ölümcül **olmayan** (uyarı) listesidir; test bunun üzerinden
    doğrulanıyor.
    """
    found = problems(settings)
    fatal = [p for p in found if p.fatal]
    warnings = [p for p in found if not p.fatal]

    for problem in warnings:
        logger.warning("Yapılandırma uyarısı — %s", problem.line())

    if fatal:
        detail = "\n".join(f"  - {p.line()}" for p in fatal)
        raise RuntimeError(
            "Yapılandırma eksik; uygulama başlatılmadı.\n"
            f"{detail}\n"
            "Bu değerler düzeltilmeden açılmak, sorunu sessizce üretime "
            "taşımak olurdu."
        )
    return warnings
