"""Uygulama ayarları — .env'den okunur (pydantic-settings)."""
from __future__ import annotations

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    # Telegram
    telegram_bot_token: str = ""
    telegram_webhook_url: str = ""
    telegram_webhook_secret: str = "change-me"

    # Anthropic / vision
    anthropic_api_key: str = ""
    vision_model: str = "claude-sonnet-5"
    vision_fallback_model: str = "claude-opus-4-8"
    vision_fallback_confidence: float = 0.70

    # DB
    database_url: str = "postgresql+asyncpg://haz:haz@localhost:5432/haz_expense"
    expected_database_name: str = ""

    # Optional SaaS control plane. Empty values preserve standalone installations.
    platform_control_url: str = ""
    platform_tenant_slug: str = ""
    platform_tenant_key: str = ""

    # Maliyet ve fiyat politikası — eşikler koda gömülmez, tek yerden yönetilir.
    # Bir ürünün dönem fiyatı önceki döneme göre bu yüzdeden fazla arttıysa
    # "fiyat alarmı" sayılır.
    price_alert_percent: float = 10.0
    # Hedef food cost — menü fiyatı önerisi bundan geriye doğru hesaplanır.
    # Karşılaştırma KDV **hariç** tabanda yapılır (bkz. services/recipe.py).
    target_food_cost_percent: float = 30.0
    # Satış (menü) KDV oranları. Menü fiyatı müşterinin gördüğü **KDV dahil**
    # fiyattır; food cost'u aynı tabanda karşılaştırmak için oran şart.
    # Tek global oran yetmiyor: yiyecek-içecek hizmetiyle alkollü içeceğin
    # satış KDV'si aynı değil. Reçete türüne göre varsayılan, gerekirse
    # reçete özelinde `recipes.menu_vat_rate` ile ezilir.
    menu_vat_rate_dish: float = 0.10
    menu_vat_rate_cocktail: float = 0.20

    # Google Sheets canlı senkron (opsiyonel)
    google_sheets_enabled: bool = False
    google_credentials_file: str = "./google-credentials.json"
    google_spreadsheet_id: str = ""
    google_worksheet_name: str = "Giderler"

    # Web paneli (v1: okuma. Cari/ürün/reçete modülleri geldikçe genişler.)
    panel_enabled: bool = True
    # Public HTTPS kökü — Telegram Login Widget'ın data-auth-url'ü buradan kurulur
    panel_base_url: str = ""
    # Oturum çerezi imza anahtarı. Boş/"change-me" ise bot token'ından türetilir.
    panel_session_secret: str = "change-me"
    panel_session_hours: int = 12
    # BotFather'daki bot kullanıcı adı, @ olmadan — Login Widget için zorunlu
    telegram_bot_username: str = ""
    # SADECE lokal geliştirme: doluysa şifreyle giriş açılır (Telegram domaini
    # gerektirmez). Prod'da boş bırakılmalı — açılışta uyarı loglanır.
    panel_dev_password: str = ""

    # Gün sonu (Z) raporu hatırlatması. "HH:MM" yerel saat; boş bırakılırsa
    # hatırlatma kapalı. Bot önce o gün için gelir kaydı var mı diye bakar,
    # varsa susar — girdiği hâlde hatırlatma alan kullanıcı bildirimleri kapatır.
    income_reminder_hour: str = "23:30"

    # Muhasebe paketi (/muhasebe)
    # Telegram bot API'sinin dosya yükleme sınırı. Aşan paket sessizce
    # kırpılmaz, belge sınırında bölünüp "1/2, 2/2" olarak gönderilir.
    telegram_max_upload_bytes: int = 50 * 1024 * 1024
    # Belge sayfalarının uzun kenarı bu değere ölçeklenir (150 dpi A4).
    # Küçültmek paketi küçültür, okunabilirliği düşürür.
    package_page_dpi: int = 150

    # Depolama / uygulama
    storage_dir: str = "./storage"
    # İşletme adı — paket kapağında, panel başlığında ve export'ta görünür.
    # İki işletme ayrı kurulum olarak çalıştığı için (ortak DB yok) ekranda
    # hangi işletmeye bakıldığını söyleyen tek şey bu.
    business_name: str = "HAZ"
    bootstrap_admin_ids: str = ""
    timezone: str = "Europe/Istanbul"
    log_level: str = "INFO"

    @property
    def admin_ids(self) -> list[int]:
        return [
            int(x) for x in self.bootstrap_admin_ids.split(",") if x.strip().isdigit()
        ]

    @property
    def use_webhook(self) -> bool:
        return bool(self.telegram_webhook_url)

    @property
    def panel_cookie_secure(self) -> bool:
        """Çerez yalnızca HTTPS'te Secure işaretlenir; lokalde http kullanılıyor."""
        return self.panel_base_url.startswith("https://")

    @property
    def panel_auth_url(self) -> str:
        """Telegram Login Widget'ın çağıracağı geri dönüş adresi."""
        if not self.panel_base_url:
            return ""
        return self.panel_base_url.rstrip("/") + "/panel/auth/telegram"


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
