"""Tedarikçi kimliği — isim normalizasyonu, vergi no ve benzerlik.

Bu dosyada **yalnızca deterministik saf fonksiyonlar** var; DB işleri
`services/supplier_registry.py` içinde. Ayrım bilinçli: eşleştirmenin doğru
olup olmadığını veritabanı olmadan test edebilmek gerekiyor.

Neden ASCII'ye katlıyoruz: fişlerde aynı firma "MİGROS", "MIGROS", "MIGROS "
diye geçiyor; termal yazıcılar Türkçe karakteri çoğu zaman basmıyor ve OCR
İ/I'yı sürekli karıştırıyor. Aksanları koruyup eşleştirmeye çalışmak, aynı
firmayı ayrı tutmanın garantili yolu olurdu.
"""
from __future__ import annotations

import re
from difflib import SequenceMatcher

# Türkçe karakterler önce ASCII küçük harfe, sonra hepsi büyük harfe çevrilir.
# Doğrudan .upper() yetmez: "ı".upper() -> "I" ama "İ".upper() -> "İ" kalır.
_FOLD = str.maketrans(
    {
        "İ": "i", "I": "i", "ı": "i", "î": "i", "Î": "i",
        "Ş": "s", "ş": "s",
        "Ç": "c", "ç": "c",
        "Ğ": "g", "ğ": "g",
        "Ü": "u", "ü": "u", "û": "u", "Û": "u",
        "Ö": "o", "ö": "o",
        "Â": "a", "â": "a",
    }
)

# Yalnızca **hukuki biçim** sözcükleri atılır. "GIDA", "TURİZM", "OTELCİLİK"
# gibi faaliyet sözcükleri KORUNUR: onları da atmak "X İnşaat" ile "X Turizm"i
# aynı firma yapardı. Turizm/Tourism gibi çeviri farklarını bulanık eşleşme
# yakalar, normalizasyon değil.
#
# Bu temizlik noktalamadan ÖNCE yapılır: "A.Ş." önce noktalarından arındırılsa
# "A" ve "S" diye iki ayrı token'a düşer ve listeye takılmaz. Uzun biçimler
# kısa olanlardan önce gelmeli (LTD.ŞTİ. -> LTD. + ŞTİ. değil, tek parça).
_LEGAL_PATTERN = re.compile(
    r"\b(?:"
    r"LTD\.?\s*STI\.?"
    r"|L\.T\.D\.?\s*S\.T\.I\.?"
    r"|A\.\s*S\.?"          # A.Ş. / A. S. — noktalı biçim
    r"|AS(?=\s|$)"          # noktasız AŞ; sözcük içine bulaşmaz
    r"|LTD\.?"
    r"|STI\.?"
    r"|S\.T\.I\.?"
    r"|LIMITED"
    r"|ANONIM"
    r"|SIRKET(?:LERI|I)?"
    r"|KOLL(?:EKTIF)?\.?"
    r"|ORT(?:AKLIGI)?\.?"
    r"|VE"
    r")(?!\w)",
    re.UNICODE,
)

# Regex'ten kaçan çıplak biçimler (noktasız, tek başına gelmiş).
_LEGAL_TOKENS = frozenset(
    {"AS", "LTD", "STI", "LIMITED", "ANONIM", "SIRKETI", "SIRKET", "VE", "ORT"}
)

_PUNCT = re.compile(r"[^\w\s]", re.UNICODE)
_SPACES = re.compile(r"\s+")
_DIGITS = re.compile(r"\D")

# Bulanık eşleşmede "aynı firma olabilir" sayılan eşik. Altındakiler ayrı
# tedarikçi olarak açılır; üstündekiler yöneticiye sorulur (asla otomatik
# birleştirilmez).
SIMILARITY_THRESHOLD = 0.80


def fold(text: str) -> str:
    """Türkçe karakterleri ASCII'ye katlar ve büyük harfe çevirir."""
    return text.translate(_FOLD).upper()


def normalize_name(raw: str | None) -> str:
    """Tedarikçi adını eşleştirmeye uygun kanonik biçime indirger.

    'MACROCENTER (MIGROS TICARET A.S.)' -> 'MACROCENTER MIGROS TICARET'
    'Migros Ticaret A.Ş.'               -> 'MIGROS TICARET'

    Parantez içi atılmaz, boşluğa çevrilir: orada çoğu zaman asıl tüzel kişi
    yazıyor ve eşleşmeye yarıyor.
    """
    if not raw:
        return ""
    text = fold(str(raw))
    text = _LEGAL_PATTERN.sub(" ", text)
    text = _PUNCT.sub(" ", text)
    tokens = [t for t in _SPACES.split(text) if t and t not in _LEGAL_TOKENS]
    return " ".join(tokens)


def sort_key(normalized: str) -> str:
    """Sözcük sırasından bağımsız kanonik anahtar.

    'GURMAR URLA 136 GURSAN SUT' ile 'GURSAN SUT GURMAR URLA 136' aynı anahtarı
    verir. Gerçek veride bu, şube kodunun bazen başa bazen parantez içinde
    yazılmasından doğuyor; aynı sözcük çoklu-kümesi aynı firma demektir ve
    bunu yöneticiye sormak gereksiz gürültü olurdu.

    Girdi **normalize edilmiş** ad olmalı (bkz. `normalize_name`).
    """
    return " ".join(sorted(normalized.split()))


def normalize_tax_number(raw: str | None) -> str | None:
    """Vergi/TC kimlik numarasını rakamlara indirger.

    Yalnızca 10 hane (VKN) veya 11 hane (TCKN) kabul edilir. Fişten yanlışlıkla
    okunmuş fiş no / telefon gibi değerler kimlik anahtarı olarak kullanılırsa
    iki ayrı firma birleşir — bu yüzden uzunluk kontrolü şart.
    """
    if not raw:
        return None
    digits = _DIGITS.sub("", str(raw))
    if len(digits) not in (10, 11):
        return None
    if set(digits) == {"0"}:
        return None
    return digits


def _jaccard(a: str, b: str) -> float:
    tokens_a, tokens_b = set(a.split()), set(b.split())
    if not tokens_a or not tokens_b:
        return 0.0
    return len(tokens_a & tokens_b) / len(tokens_a | tokens_b)


def similarity(a: str, b: str) -> float:
    """İki **normalize edilmiş** ad arasında 0..1 benzerlik.

    İki ölçünün büyüğü alınır; ikisi farklı hataları yakalıyor:
    - Karakter dizisi oranı: 'TURIZM' vs 'TOURISM' gibi yazım/çeviri farkları.
    - Token Jaccard: sözcük sırası değişmiş ya da fazladan sözcük eklenmiş
      adlar ('MIGROS TICARET' vs 'TICARET MIGROS').
    """
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    return max(SequenceMatcher(None, a, b).ratio(), _jaccard(a, b))


def is_similar(a: str, b: str, threshold: float = SIMILARITY_THRESHOLD) -> bool:
    return similarity(a, b) >= threshold
