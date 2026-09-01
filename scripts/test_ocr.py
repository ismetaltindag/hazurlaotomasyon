"""Tek dosyalık OCR/ekstraksiyon testi — tüm app'i import etmeden çalışır.

Kullanım:
    python scripts/test_ocr.py samples/sample_fis.png

ANTHROPIC_API_KEY ortamdan ya da .env'den okunur. Model .env'deki VISION_MODEL,
yoksa claude-sonnet-5.
"""
from __future__ import annotations

import base64
import json
import os
import sys
import time

# app.vision.schema ve app.services.normalize yalnızca stdlib'e bağlı -> güvenli import
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from app.services import normalize  # noqa: E402
from app.vision.schema import EXTRACTION_JSON_SCHEMA, SYSTEM_PROMPT  # noqa: E402
from app.core.enums import DEFAULT_CATEGORIES  # noqa: E402


def load_env() -> None:
    """.env'i çok basit şekilde ortam değişkenlerine yükle (harici bağımlılık yok)."""
    path = os.path.join(os.path.dirname(__file__), "..", ".env")
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())


def mime_for(path: str) -> str:
    ext = path.lower().rsplit(".", 1)[-1]
    return {
        "png": "image/png",
        "jpg": "image/jpeg",
        "jpeg": "image/jpeg",
        "pdf": "application/pdf",
    }.get(ext, "image/jpeg")


def content_block(content: bytes, mime: str) -> dict:
    data = base64.standard_b64encode(content).decode("ascii")
    if mime == "application/pdf":
        return {
            "type": "document",
            "source": {"type": "base64", "media_type": mime, "data": data},
        }
    return {"type": "image", "source": {"type": "base64", "media_type": mime, "data": data}}


def main() -> None:
    load_env()
    from anthropic import Anthropic

    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key or key.startswith("sk-ant-...") or "..." in key:
        print("HATA: ANTHROPIC_API_KEY yok/placeholder. .env'e gerçek anahtarı gir.")
        sys.exit(1)

    path = sys.argv[1] if len(sys.argv) > 1 else "samples/sample_fis.png"
    if not os.path.exists(path):
        print(f"HATA: dosya bulunamadı: {path}")
        sys.exit(1)

    with open(path, "rb") as f:
        content = f.read()
    mime = mime_for(path)
    model = os.environ.get("VISION_MODEL", "claude-sonnet-5")

    client = Anthropic(api_key=key)
    hint = "Geçerli kategori kodları: " + ", ".join(c for c, _ in DEFAULT_CATEGORIES)

    print(f"Model: {model} | Dosya: {path} ({len(content)} bayt, {mime})")
    t0 = time.time()
    resp = client.messages.create(
        model=model,
        max_tokens=2000,
        system=[{"type": "text", "text": SYSTEM_PROMPT}],
        thinking={"type": "disabled"},
        output_config={
            "effort": "low",
            "format": {"type": "json_schema", "schema": EXTRACTION_JSON_SCHEMA},
        },
        messages=[
            {
                "role": "user",
                "content": [content_block(content, mime), {"type": "text", "text": hint}],
            }
        ],
    )
    dt = time.time() - t0

    payload = "".join(b.text for b in resp.content if b.type == "text")
    data = json.loads(payload)

    print("\n=== HAM AI ÇIKTISI ===")
    print(json.dumps(data, ensure_ascii=False, indent=2))

    print("\n=== DETERMİNİSTİK NORMALİZASYON ===")
    print("supplier      :", data.get("supplier_name"))
    print("document_date :", normalize.parse_date(data.get("document_date")))
    print("document_no   :", data.get("document_number"))
    sub = normalize.parse_money(data.get("subtotal_raw"))
    vat = normalize.parse_money(data.get("vat_total_raw"))
    grand = normalize.parse_money(data.get("grand_total_raw"))
    print("subtotal      :", sub)
    print("vat_total     :", vat)
    print("grand_total   :", grand)
    print("payment       :", data.get("payment_method"))
    print("category      :", data.get("suggested_category"))
    print("KDV matematik :", normalize.vat_math_ok(sub, vat, grand))

    print(f"\n(süre: {dt:.1f}s, in/out token: "
          f"{resp.usage.input_tokens}/{resp.usage.output_tokens})")


if __name__ == "__main__":
    main()
