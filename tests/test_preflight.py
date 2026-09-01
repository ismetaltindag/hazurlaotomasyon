"""Açılış öncesi yapılandırma denetimi.

Bu modülün varlık sebebi bir güvenlik açığı: `TELEGRAM_WEBHOOK_SECRET`
varsayılanı `change-me` idi ve uygulama bununla sessizce açılıyordu. Webhook
adresini bilen herkes bota sahte güncelleme gönderebilirdi — sahte fiş, sahte
onay.

Testlerin ayırdığı üç şey:

1. **Prod'da durur, lokalde durmaz.** Geliştirme makinesinde webhook sırrı
   olmaması normaldir; aynı eksiklik canlıda açığın kendisidir. Ayrımın
   yanlış tarafa kaymasi ya geliştirmeyi imkânsız kılar ya açığı geri getirir.
2. **Değer mesaja girmez.** Hata metni loglara, ekran görüntülerine, hata
   toplayıcılara gider. Token'ı oraya yazmak, korumaya çalıştığımız şeyi
   sızdırmak olur.
3. **Tüm sorunlar birden bildirilir.** İlk sorunda kesip çıkmak, üç eksik
   değeri üç ayrı yeniden başlatmayla öğrenmek demekti.
"""
from __future__ import annotations

import logging

import pytest

from app.config import Settings
from app.core import preflight


def _settings(**overrides) -> Settings:
    """Testte kullanılabilir taban yapılandırma.

    `Settings` .env dosyasını okuyor; testin geliştiricinin makinesindeki
    .env'e göre sonuç değiştirmemesi için her alan açıkça veriliyor.
    """
    base = dict(
        telegram_bot_token="123456:AAAA-gercek-gorunumlu-token",
        telegram_webhook_url="",
        telegram_webhook_secret="",
        anthropic_api_key="sk-ant-test-anahtar",
        database_url="postgresql+asyncpg://haz:sifre@db:5432/haz_expense",
        panel_enabled=True,
        panel_base_url="",
        panel_session_secret="",
        panel_dev_password="",
        telegram_bot_username="",
        timezone="Europe/Istanbul",
    )
    base.update(overrides)
    return Settings(**base)


def _prod(**overrides) -> Settings:
    """Canlı görünen kurulum: webhook + https panel + dolu sırlar."""
    base = dict(
        telegram_webhook_url="https://haz.hazmeyhane.com.tr",
        telegram_webhook_secret="a" * 64,
        panel_base_url="https://haz.hazmeyhane.com.tr",
        panel_session_secret="b" * 64,
        telegram_bot_username="Hazurla_bot",
    )
    base.update(overrides)
    return _settings(**base)


def _keys(problems) -> set[str]:
    return {p.key for p in problems}


def _fatal_keys(problems) -> set[str]:
    return {p.key for p in problems if p.fatal}


# --------------------------------------------------------------------------- #
# Prod tanımı
# --------------------------------------------------------------------------- #


def test_webhook_url_prod_isareti():
    assert preflight.is_production(_settings(telegram_webhook_url="https://x.com"))


def test_https_panel_prod_isareti():
    assert preflight.is_production(_settings(panel_base_url="https://x.com"))


def test_bos_yapilandirma_lokal():
    """Ne webhook ne https panel → lokal geliştirme."""
    assert not preflight.is_production(_settings())


def test_http_panel_lokal_sayilir():
    """`http://localhost:8000` canlı değil; burada uyarı bile fazla."""
    assert not preflight.is_production(_settings(panel_base_url="http://localhost:8000"))


# --------------------------------------------------------------------------- #
# Prod'da açılış durur
# --------------------------------------------------------------------------- #


def test_prod_change_me_webhook_sirri_acilisi_durdurur():
    with pytest.raises(RuntimeError) as exc:
        preflight.enforce(_prod(telegram_webhook_secret="change-me"))
    assert "TELEGRAM_WEBHOOK_SECRET" in str(exc.value)


def test_prod_bos_webhook_sirri_acilisi_durdurur():
    with pytest.raises(RuntimeError):
        preflight.enforce(_prod(telegram_webhook_secret=""))


def test_prod_kisa_sir_acilisi_durdurur():
    """15 karakter geçmez, 16 geçer — sınır bilerek test ediliyor."""
    with pytest.raises(RuntimeError):
        preflight.enforce(_prod(telegram_webhook_secret="k" * 15))
    preflight.enforce(_prod(telegram_webhook_secret="k" * 16))


def test_prod_dev_sifresi_acilisi_durdurur():
    """En tehlikelisi: Telegram doğrulamasını tamamen atlayan kapı."""
    with pytest.raises(RuntimeError) as exc:
        preflight.enforce(_prod(panel_dev_password="gizli"))
    assert "PANEL_DEV_PASSWORD" in str(exc.value)


def test_prod_change_me_oturum_anahtari_durdurur():
    with pytest.raises(RuntimeError) as exc:
        preflight.enforce(_prod(panel_session_secret="change-me"))
    assert "PANEL_SESSION_SECRET" in str(exc.value)


def test_prod_yer_tutucu_alan_adi_durdurur():
    """Şablondan kopyalanıp doldurulmamış URL — bir kez gerçekten yaşandı."""
    with pytest.raises(RuntimeError) as exc:
        preflight.enforce(_prod(telegram_webhook_url="https://haz.ALAN-ADINIZ"))
    assert "TELEGRAM_WEBHOOK_URL" in str(exc.value)


def test_prod_yer_tutucu_veritabani_sifresi_durdurur():
    with pytest.raises(RuntimeError) as exc:
        preflight.enforce(
            _prod(database_url="postgresql+asyncpg://haz:POSTGRES_SIFRESI@db:5432/haz")
        )
    assert "DATABASE_URL" in str(exc.value)


def test_prod_bos_anthropic_anahtari_durdurur():
    """Anahtarsız kurulumda her fiş teknik hatayla biter; sessiz kalmamalı."""
    with pytest.raises(RuntimeError) as exc:
        preflight.enforce(_prod(anthropic_api_key=""))
    assert "ANTHROPIC_API_KEY" in str(exc.value)


def test_prod_bos_bot_kullanici_adi_durdurur():
    with pytest.raises(RuntimeError) as exc:
        preflight.enforce(_prod(telegram_bot_username=""))
    assert "TELEGRAM_BOT_USERNAME" in str(exc.value)


def test_prod_http_panel_kokU_durdurur():
    """Webhook var (yani canlı) ama panel http — çerez Secure olamaz."""
    with pytest.raises(RuntimeError) as exc:
        preflight.enforce(_prod(panel_base_url="http://haz.hazmeyhane.com.tr"))
    assert "PANEL_BASE_URL" in str(exc.value)


def test_prod_saglikli_yapilandirma_gecer():
    """Sunucudaki gerçek yapılandırmanın şekli: hiçbir sorun çıkmamalı."""
    assert preflight.enforce(_prod()) == []


# --------------------------------------------------------------------------- #
# Lokalde uyarı, hata değil
# --------------------------------------------------------------------------- #


def test_lokalde_eksik_sirlar_acilisi_durdurmaz(caplog):
    with caplog.at_level(logging.WARNING):
        warnings = preflight.enforce(
            _settings(panel_base_url="http://localhost:8000", panel_dev_password="test")
        )
    assert warnings, "lokalde de sorunlar bildirilmeli"
    assert "PANEL_DEV_PASSWORD" in _keys(warnings)
    # Uyarı loglanıyor: sessizce geçmek de doğru değil.
    assert any("Yapılandırma uyarısı" in r.message for r in caplog.records)


def test_lokalde_dev_sifresi_calisir():
    """Lokal geliştirmenin tek panel giriş yolu bu; engellemek işi durdurur."""
    preflight.enforce(_settings(panel_dev_password="test123"))


def test_bot_tokeni_her_ortamda_olumcul():
    """Token yoksa bot hiç kurulamaz; lokalde de anlamı yok."""
    with pytest.raises(RuntimeError) as exc:
        preflight.enforce(_settings(telegram_bot_token=""))
    assert "TELEGRAM_BOT_TOKEN" in str(exc.value)


def test_gecersiz_saat_dilimi_her_ortamda_olumcul():
    """Gün sonu, hatırlatma ve rapor dönemleri buna bağlı."""
    with pytest.raises(RuntimeError) as exc:
        preflight.enforce(_settings(timezone="Europe/Istanbulll"))
    assert "TIMEZONE" in str(exc.value)


# --------------------------------------------------------------------------- #
# Sır değeri sızmıyor
# --------------------------------------------------------------------------- #


def test_hata_mesaji_sir_degerini_icermez():
    """Mesajlar loglara ve ekran görüntülerine gidiyor."""
    # Gerçek bir token'ın **şekli**, kendisi değil. Bir sırrın gerçeğini teste
    # yazmak, onu repoya (ve oradan her klona) kalıcı olarak gömmek olur.
    token = "1234567890:AAFake-Token-Sadece-Test-Icin-000000000"
    key = "sk-ant-api03-sahte-anahtar-sadece-test"
    with pytest.raises(RuntimeError) as exc:
        preflight.enforce(
            _prod(
                telegram_bot_token=token,
                anthropic_api_key=key,
                panel_dev_password="sifrem123",
                telegram_webhook_secret="change-me",
            )
        )
    text = str(exc.value)
    assert token not in text
    assert key not in text
    assert "sifrem123" not in text
    # Ama hangi değişkenin sorunlu olduğu yazıyor — düzeltilebilir olmalı.
    assert "PANEL_DEV_PASSWORD" in text
    assert "TELEGRAM_WEBHOOK_SECRET" in text


def test_kisa_sir_mesajinda_uzunluk_var_deger_yok():
    problems = preflight.problems(_prod(telegram_webhook_secret="kisa-sir"))
    message = next(p.message for p in problems if p.key == "TELEGRAM_WEBHOOK_SECRET")
    assert "8 karakter" in message
    assert "kisa-sir" not in message


# --------------------------------------------------------------------------- #
# Tüm sorunlar birden
# --------------------------------------------------------------------------- #


def test_tum_sorunlar_tek_seferde_bildirilir():
    """Üç eksik değeri üç yeniden başlatmayla öğrenmek istemiyoruz."""
    problems = preflight.problems(
        _prod(
            telegram_webhook_secret="change-me",
            panel_session_secret="",
            panel_dev_password="acik",
            anthropic_api_key="",
        )
    )
    assert _fatal_keys(problems) >= {
        "TELEGRAM_WEBHOOK_SECRET",
        "PANEL_SESSION_SECRET",
        "PANEL_DEV_PASSWORD",
        "ANTHROPIC_API_KEY",
    }


def test_polling_modunda_webhook_sirri_sorulmaz():
    """Webhook yoksa dışarıdan istek gelmiyor; sırrın olmaması sorun değil.

    Not: `panel_base_url` https olduğu için bu kurulum yine prod sayılıyor —
    yani kontrol "prod mu" değil, "webhook kullanılıyor mu" sorusuna bağlı.
    """
    problems = preflight.problems(
        _settings(
            panel_base_url="https://haz.hazmeyhane.com.tr",
            panel_session_secret="b" * 64,
            telegram_bot_username="Hazurla_bot",
            telegram_webhook_url="",
            telegram_webhook_secret="",
        )
    )
    assert "TELEGRAM_WEBHOOK_SECRET" not in _keys(problems)


def test_panel_kapaliysa_panel_sirlari_sorulmaz():
    problems = preflight.problems(
        _settings(
            panel_enabled=False,
            panel_base_url="",
            panel_session_secret="",
            telegram_webhook_url="https://haz.hazmeyhane.com.tr",
            telegram_webhook_secret="a" * 64,
        )
    )
    assert "PANEL_SESSION_SECRET" not in _keys(problems)
    assert "PANEL_BASE_URL" not in _keys(problems)


def test_yazilamayan_depo_dizini_yakalanir(tmp_path):
    """Belge Telegram'dan indirildikten sonra öğrenmek çok geç."""
    engel = tmp_path / "dosya-degil-dizin"
    engel.write_text("ben bir dosyayım", encoding="utf-8")
    problems = preflight.problems(_prod(storage_dir=str(engel / "storage")))
    assert "STORAGE_DIR" in _fatal_keys(problems)
