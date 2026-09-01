"""Tedarikçi adı normalizasyonu ve benzerlik testleri.

Örneklerin çoğu gerçek veriden: mevcut DB'de aynı firma birden fazla yazımla
kayıtlı (MİGROS/MACROCENTER, Pietra Turizm/Tourism).
"""
from __future__ import annotations

import pytest

from app.services.supplier import (
    SIMILARITY_THRESHOLD,
    fold,
    is_similar,
    normalize_name,
    normalize_tax_number,
    similarity,
    sort_key,
)


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("MİGROS", "MIGROS"),
        ("Migros", "MIGROS"),
        ("mıgros", "MIGROS"),
        ("ŞİŞLİ", "SISLI"),
        ("Gürsan Çiğköfte", "GURSAN CIGKOFTE"),
    ],
)
def test_fold_turkish_characters(raw, expected):
    assert fold(raw) == expected


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("Migros Ticaret A.Ş.", "MIGROS TICARET"),
        ("MACROCENTER (MIGROS TICARET A.S.)", "MACROCENTER MIGROS TICARET"),
        ("A101 Yeni Mağazacılık A.Ş.", "A101 YENI MAGAZACILIK"),
        ("HAZ Gıda San. ve Tic. Ltd. Şti.", "HAZ GIDA SAN TIC"),
        ("  çok   boşluklu   ad  ", "COK BOSLUKLU AD"),
        ("", ""),
        (None, ""),
    ],
)
def test_normalize_name(raw, expected):
    assert normalize_name(raw) == expected


def test_normalize_name_keeps_activity_words():
    """Faaliyet sözcükleri atılmaz: 'X İnşaat' ile 'X Turizm' aynı firma değil."""
    insaat = normalize_name("Pietra Social İnşaat")
    turizm = normalize_name("Pietra Social Turizm")
    assert "INSAAT" in insaat
    assert "TURIZM" in turizm
    assert insaat != turizm


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("1234567890", "1234567890"),        # VKN
        ("12345678901", "12345678901"),      # TCKN
        ("VKN: 123 456 7890", "1234567890"),
        ("1234-567-890", "1234567890"),
        ("12345", None),                     # kısa: fiş no olabilir
        ("123456789012", None),              # uzun
        ("0000000000", None),                # anlamsız
        ("", None),
        (None, None),
    ],
)
def test_normalize_tax_number(raw, expected):
    assert normalize_tax_number(raw) == expected


def test_sort_key_ignores_word_order():
    """Gerçek veri: şube kodu bir kayıtta başta, diğerinde parantez içinde."""
    a = normalize_name(
        "Gürmar Urla - 136 (Gürsan Süt ve Et Ürün. Besi. Gıda İnş. San. ve Tic. A.Ş.)"
    )
    b = normalize_name(
        "GÜRSAN SÜT VE ET ÜRÜN. BESİ. GIDA İNŞ. SAN. VE TİC. A.Ş. (Gürmar Urla-136)"
    )
    assert a != b, "normalize adlar farklı olmalı (sıra korunuyor)"
    assert sort_key(a) == sort_key(b), "sıradan bağımsız anahtar eşleşmeli"


def test_sort_key_keeps_different_companies_apart():
    a = normalize_name("A101 Yeni Mağazacılık A.Ş.")
    b = normalize_name("MİGROS")
    assert sort_key(a) != sort_key(b)


def test_sort_key_preserves_repeated_words():
    """Küme değil çoklu-küme: tekrar eden sözcük yutulmamalı."""
    assert sort_key("A B B") == "A B B"
    assert sort_key("A B B") != sort_key("A B")


def test_identical_names_are_certain():
    name = normalize_name("META ENDÜSTRİYEL TEMİZLİK ÜRÜNLERİ MEHMET DAL")
    assert similarity(name, name) == 1.0


def test_translation_variant_is_flagged_as_similar():
    """Gerçek veri: aynı firma 'Turizm' ve 'Tourism' olarak iki kez kayıtlı."""
    a = normalize_name("Pietra Social Turizm Otelcilik Mimarlık İnşaat")
    b = normalize_name("Pietra Social Tourism Otelcilik Mimarlık İnşaat")
    assert is_similar(a, b), f"benzerlik {similarity(a, b):.2f} eşiğin altında"


def test_different_companies_are_not_similar():
    a = normalize_name("A101 Yeni Mağazacılık A.Ş.")
    b = normalize_name("GÜRSAN SÜT VE ET ÜRÜNLERİ")
    assert not is_similar(a, b)


def test_substring_brand_is_not_auto_merged():
    """'MİGROS' ile 'MACROCENTER (MIGROS TICARET A.S.)' eşik altında kalmalı.

    İkisi aynı gruba ait olabilir ama bunu isimden çıkarmak bizim işimiz değil;
    karar yöneticinin. Otomatik birleşmediğini garanti altına alıyoruz.
    """
    a = normalize_name("MİGROS")
    b = normalize_name("MACROCENTER (MIGROS TICARET A.S.)")
    assert not is_similar(a, b)


def test_word_order_change_still_matches():
    a = normalize_name("Migros Ticaret A.Ş.")
    b = normalize_name("Ticaret Migros A.Ş.")
    assert is_similar(a, b)


def test_similarity_is_symmetric_and_bounded():
    a = normalize_name("Pietra Social Turizm")
    b = normalize_name("Pietra Social Tourism")
    assert similarity(a, b) == similarity(b, a)
    assert 0.0 <= similarity(a, b) <= 1.0
    assert similarity("", b) == 0.0


def test_threshold_is_conservative():
    """Eşik düşerse yanlış birleştirme riski artar; bilinçli değişmeli."""
    assert SIMILARITY_THRESHOLD >= 0.75
