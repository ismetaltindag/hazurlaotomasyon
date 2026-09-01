"""Test için sentetik bir Türk ÖKC fişi görseli üretir (samples/sample_fis.png).

Gerçek OCR kalitesini ölçmez ama pipeline'ı (API + structured output +
normalizasyon) uçtan uca denemek için yeterli.
"""
from __future__ import annotations

import os

from PIL import Image, ImageDraw, ImageFont

OUT = os.path.join(os.path.dirname(__file__), "..", "samples", "sample_fis.png")

LINES = [
    ("URLA MANAV GIDA TIC. LTD. STI.", "center"),
    ("Urla / IZMIR", "center"),
    ("VKN: 1234567890", "center"),
    ("-" * 40, "left"),
    ("TARIH: 30.07.2026      SAAT: 14:22", "left"),
    ("FIS NO: 0042", "left"),
    ("-" * 40, "left"),
    ("Domates        3,00 kg     x 24,00", "left"),
    ("Salatalik      2,00 kg     x 18,00", "left"),
    ("Biber          1,50 kg     x 30,00", "left"),
    ("Elma           4,00 kg     x 22,00", "left"),
    ("-" * 40, "left"),
    ("ARA TOPLAM              4.409,09", "left"),
    ("KDV %1                    440,91", "left"),
    ("-" * 40, "left"),
    ("TOPLAM                  4.850,00 TL", "left"),
    ("NAKIT                   5.000,00 TL", "left"),
    ("PARA USTU                 150,00 TL", "left"),
    ("-" * 40, "left"),
    ("MALI DEGERI YOKTUR", "center"),
]


def _font(size: int):
    for name in ("consola.ttf", "cour.ttf", "DejaVuSansMono.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def main() -> None:
    W, H = 620, 720
    img = Image.new("RGB", (W, H), "white")
    draw = ImageDraw.Draw(img)
    font = _font(20)
    title = _font(22)

    y = 24
    for text, align in LINES:
        f = title if y < 30 else font
        w = draw.textlength(text, font=f)
        x = (W - w) / 2 if align == "center" else 30
        draw.text((x, y), text, fill="black", font=f)
        y += 34

    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    img.save(OUT)
    print("Yazıldı:", os.path.abspath(OUT))


if __name__ == "__main__":
    main()
