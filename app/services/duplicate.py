"""Mükerrer belge kontrolü — PRD §14.

Katmanlar:
  1. Dosya SHA-256 (birebir aynı dosya)
  2. Perceptual hash (pHash) — aynı fişin farklı çekimi
  3. Belge kimliği alanları (tedarikçi + tarih + toplam / fiş no)

Not: DB sorguları services/expense.py orkestrasyonunda yapılır; burada
yalnızca deterministik hesaplayıcılar var.
"""
from __future__ import annotations

import hashlib
import io
import re
from datetime import datetime
from decimal import Decimal

import imagehash
from PIL import Image

from app.services.supplier import fold

_NOT_ALNUM = re.compile(r"[^0-9A-Z]")
# Okumanın numaranın önüne taşıyabildiği etiketler. Uzundan kısaya: "FISNO"
# kontrol edilmeden "NO" atılırsa "FIS" kalırdı.
_NUMBER_LABELS = ("FATURANO", "BELGENO", "FISNO", "NO")


def sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def perceptual_hash(content: bytes) -> str | None:
    """pHash — PDF/görsel değilse None döner."""
    try:
        img = Image.open(io.BytesIO(content)).convert("L")
    except Exception:  # noqa: BLE001 - PDF ya da bozuk görsel
        return None
    return str(imagehash.phash(img))


def hamming_distance(a: str | None, b: str | None) -> int | None:
    """İki pHash arası Hamming mesafesi (küçük = benzer). <=8 tipik eşik."""
    if not a or not b:
        return None
    try:
        return imagehash.hex_to_hash(a) - imagehash.hex_to_hash(b)
    except Exception:  # noqa: BLE001
        return None


# --------------------------------------------------------------------------- #
# Katman 3 — belge kimliği
# --------------------------------------------------------------------------- #
# SHA-256 ve pHash dosyaya bakar; aynı fiş yeniden fotoğraflanınca ikisi de
# değişebilir. Gerçek veride aynı META faturası üç, aynı Migros fişi iki kez bu
# yoldan girmişti. Okunan alanlar ise değişmez: tedarikçi, belge no, tarih, tutar.

def normalize_document_number(raw: str | None) -> str | None:
    """'FİŞ NO: 0045' -> '45'; 'ABC-2026/000123' -> 'ABC2026000123'.

    Yalnızca harf ve rakam kalır. Tamamen sayısal numarada baştaki sıfırlar
    atılır: yazarkasa '0045' basar, okuma '45' döndürebilir. Harfli numarada
    (e-Fatura) sıfırlar numaranın parçasıdır, dokunulmaz.
    """
    if not raw:
        return None
    text = _NOT_ALNUM.sub("", fold(str(raw)))
    for label in _NUMBER_LABELS:
        if text.startswith(label) and len(text) > len(label):
            text = text[len(label):]
            break
    if text.isdigit():
        text = text.lstrip("0") or "0"
    return text or None


def day_total_key(
    supplier_id: int | None, document_date: datetime | None, grand_total
) -> tuple[int | None, str | None, Decimal | None]:
    """Tedarikçi + gün + genel toplam.

    `health.duplicate_groups` (veri sağlığı kartı) ile yeni gelen fişin
    kontrolü bu **tek** tanımı kullanır: iki yerde iki farklı "mükerrer"
    tanımı, iki farklı sayı demek olurdu.
    """
    day = document_date.date().isoformat() if document_date else None
    total = Decimal(str(grand_total)) if grand_total is not None else None
    return supplier_id, day, total
