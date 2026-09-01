"""Görüntü kalite kontrolü — PRD §13.

AI'ya göndermeden önce çok karanlık / bulanık / düşük çözünürlük ele.
Basit ve deterministik; ileride gerekirse daha gelişmiş metrikler eklenir.
"""
from __future__ import annotations

import io
from dataclasses import dataclass

from PIL import Image, ImageFilter, ImageStat


@dataclass
class QualityReport:
    ok: bool
    reason: str | None = None


def check_image(content: bytes) -> QualityReport:
    try:
        img = Image.open(io.BytesIO(content))
    except Exception:  # noqa: BLE001
        return QualityReport(False, "Dosya açılamadı / bozuk.")

    w, h = img.size
    if min(w, h) < 400:
        return QualityReport(False, "Çözünürlük çok düşük.")

    gray = img.convert("L")

    # Parlaklık
    mean = ImageStat.Stat(gray).mean[0]
    if mean < 40:
        return QualityReport(False, "Görüntü çok karanlık.")
    if mean > 235:
        return QualityReport(False, "Görüntü aşırı parlak / yıkanmış.")

    # Bulanıklık: kenar varyansı (Laplacian benzeri) düşükse bulanıktır
    edges = gray.filter(ImageFilter.FIND_EDGES)
    variance = ImageStat.Stat(edges).stddev[0] ** 2
    if variance < 100:
        return QualityReport(False, "Görüntü bulanık görünüyor.")

    return QualityReport(True)
