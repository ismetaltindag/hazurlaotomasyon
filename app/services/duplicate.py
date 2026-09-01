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

import imagehash
from PIL import Image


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
