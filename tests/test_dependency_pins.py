"""Pin ile kurulu sürüm arasındaki sapmayı yakalar.

Var olma sebebi gerçek bir üretim arızası: `requirements.txt`
`anthropic==0.42.0` pinliyordu, geliştirme makinesinde 0.120.2 kurulu idi.
`vision/claude_provider.py` yeni SDK'nın iki parametresini gönderiyor
(`thinking` ve `output_config`); 0.42.0 ikisini de tanımıyor. Sonuç: üretimde
**her fiş** şu hatayla düştü ve kullanıcı "teknik hata" gördü.

    TypeError: AsyncMessages.create() got an unexpected keyword argument 'thinking'

Testler bunu yakalamadı ve yakalayamazdı: testler **kurulu** sürümle koşuyor,
üretim ise pini kuruyor. İkisi ayrı düşerse test yeşil kalırken üretim bozuk
olur — bu projede aynı asimetri SQLite/Postgres'te de gerçek hataya yol
açmıştı (`health.duplicate_groups`).

Bu yüzden iki ayrı kontrol var:

1. **İmza kontrolü** — kurulu SDK, sağlayıcının gönderdiği parametreleri
   kabul ediyor mu? Geliştirme ortamını doğrular.
2. **Pin tabanı** — `requirements.txt`, o parametreleri destekleyen bir
   sürümü pinliyor mu? Üretimi doğrular.

İkisi birlikte "bende çalışıyor" ile "sunucuda çalışıyor" arasındaki boşluğu
kapatıyor.
"""
from __future__ import annotations

import inspect
import re
from pathlib import Path

import pytest

REQUIREMENTS = Path(__file__).resolve().parent.parent / "requirements.txt"

# `claude_provider._call` bu parametreleri gönderiyor. Listeyi elle tutuyoruz
# çünkü asıl soru "kod ne gönderiyor", "SDK ne kabul ediyor" değil.
PROVIDER_KWARGS = ("model", "max_tokens", "system", "thinking", "output_config", "messages")

# `thinking` ve `output_config`'i kabul ettiği doğrulanmış en düşük sürüm.
# Daha aşağı bir taban tahminle yazılmadı: bu sürüm gerçek fişlerle çalıştı.
ANTHROPIC_MIN = (0, 120, 0)


def _pins() -> dict[str, str]:
    pins: dict[str, str] = {}
    for line in REQUIREMENTS.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        match = re.match(r"^([A-Za-z0-9_.\-]+)(?:\[[^\]]*\])?==([0-9][^\s;]*)", line)
        if match:
            pins[match.group(1).lower()] = match.group(2)
    return pins


def _version_tuple(text: str) -> tuple[int, ...]:
    parts = []
    for chunk in text.split(".")[:3]:
        digits = re.match(r"^\d+", chunk)
        parts.append(int(digits.group()) if digits else 0)
    return tuple(parts)


def test_requirements_anthropic_pini_okunabiliyor():
    """Pin biçimi değişirse aşağıdaki testler sessizce atlanmasın."""
    assert "anthropic" in _pins(), "requirements.txt'de anthropic pini bulunamadı"


def test_anthropic_pini_yeni_parametreleri_destekliyor():
    """ÜRETİMİ doğrular: pinlenen sürüm `thinking`/`output_config` tanıyor mu?

    Bu test kırmızıysa üretimde hiçbir fiş okunamaz — kod yeni SDK'ya göre
    yazılmış, sunucuya eski SDK kurulur.
    """
    pinned = _version_tuple(_pins()["anthropic"])
    assert pinned >= ANTHROPIC_MIN, (
        f"requirements.txt anthropic=={_pins()['anthropic']} pinliyor ama "
        f"claude_provider.py {'/'.join(PROVIDER_KWARGS[3:5])} gönderiyor. "
        f"En az {'.'.join(map(str, ANTHROPIC_MIN))} gerekiyor; daha eskisi "
        "üretimde her fişi 'teknik hata' ile düşürür."
    )


def test_kurulu_sdk_saglayicinin_gonderdigi_parametreleri_kabul_ediyor():
    """GELİŞTİRME ORTAMINI doğrular: kurulu SDK bu çağrıyı kaldırıyor mu?"""
    anthropic = pytest.importorskip("anthropic")
    signature = inspect.signature(anthropic.resources.messages.AsyncMessages.create)
    accepted = set(signature.parameters)
    has_kwargs = any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in signature.parameters.values()
    )
    missing = [k for k in PROVIDER_KWARGS if k not in accepted]
    assert not missing or has_kwargs, (
        f"Kurulu anthropic {anthropic.__version__} şu parametreleri kabul "
        f"etmiyor: {missing}. claude_provider.py bunları gönderiyor."
    )


def test_provider_gonderdigi_parametreler_listeyle_ayni():
    """`PROVIDER_KWARGS` gerçekten kodun gönderdiği liste mi?

    Bu dosyadaki iki nöbetçi bu listeye dayanıyor. Sağlayıcıya yeni bir
    parametre eklenip liste güncellenmezse, nöbetçiler eski parametreleri
    kontrol edip yeşil kalır ve koruma sessizce biter.
    """
    source = (
        Path(__file__).resolve().parent.parent
        / "app" / "vision" / "claude_provider.py"
    ).read_text(encoding="utf-8")
    body = source.split("self.client.messages.create(", 1)[1].split("\n        )", 1)[0]
    sent = set(re.findall(r"^\s{12}([a-z_]+)=", body, flags=re.MULTILINE))
    assert sent == set(PROVIDER_KWARGS), (
        f"claude_provider.py şunları gönderiyor: {sorted(sent)}\n"
        f"PROVIDER_KWARGS ise: {sorted(PROVIDER_KWARGS)}\n"
        "Listeyi güncelleyin, yoksa sürüm nöbetçisi eksik parametre kontrol eder."
    )


# NOT: pin ile kurulu sürüm arasındaki **tüm** sapmaları
# `python scripts/surum_sapmasi.py` listeler. Bilerek test değil: sapmayı
# kapatmak 10 paketi üretimde birden yükseltmek demek ve bu bir karar, testin
# zorlayacağı bir şey değil. Ölçüldüğünde 17 paketten 10'u ayrışmıştı.
