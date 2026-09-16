"""AI çıktı sözleşmesi — PRD §11.

Claude'a `output_config.format` ile JSON Schema olarak verilir; model
çıktıyı buna uymaya zorlanır. Structured output kısıtları (minimum/maxLength
vb. desteklenmez) burada bilinçli olarak kullanılmadı — sayısal/aralık
kontrolleri uygulama katmanında (services/money.py) yapılır.
"""
from __future__ import annotations

from app.vision.base import ExtractionProfile

# JSON Schema (Anthropic output_config.format için)
EXTRACTION_JSON_SCHEMA: dict = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "is_supported_document": {"type": "boolean"},
        "document_type": {
            "type": "string",
            # "z_report" bir gider türü DEĞİL, bir **reddetme sebebi**: kendi
            # yazarkasamızın gün sonu raporu (Z raporu / yönetici fişi) gider
            # olarak kaydedilirse günün cirosu gidere yazılır. Bu değer DB'deki
            # `DocumentType` enum'una girmiyor — `apply_extraction`e hiç
            # ulaşmadan handler'da yakalanıp gelir yoluna yönlendiriliyor.
            "enum": ["receipt", "invoice", "undocumented", "unsupported", "z_report"],
        },
        "readability": {
            "type": "string",
            "enum": ["good", "fair", "poor", "unreadable"],
        },
        "supplier_name": {"type": ["string", "null"]},
        "tax_number": {"type": ["string", "null"]},
        "document_number": {"type": ["string", "null"]},
        # Tarih: modelden ISO (YYYY-MM-DD) istiyoruz ama ham metni de alıyoruz
        "document_date": {"type": ["string", "null"]},
        "currency": {"type": ["string", "null"]},
        # Para: modelin okuduğu HAM string (ör. "2.840,50"). Normalizasyonu biz yaparız.
        "subtotal_raw": {"type": ["string", "null"]},
        "vat_total_raw": {"type": ["string", "null"]},
        "grand_total_raw": {"type": ["string", "null"]},
        "payment_method": {
            "anyOf": [
                {
                    "type": "string",
                    "enum": [
                        "cash",
                        "business_card",
                        "personal_card",
                        "bank_transfer",
                        "credit",
                        "unpaid",
                        "other",
                    ],
                },
                {"type": "null"},
            ]
        },
        "suggested_category": {"type": ["string", "null"]},
        "line_items": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "name": {"type": "string"},
                    "quantity": {"type": ["string", "null"]},
                    "amount_raw": {"type": ["string", "null"]},
                },
                "required": ["name"],
            },
        },
        "field_confidence": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "supplier_name": {"type": "number"},
                "document_date": {"type": "number"},
                "grand_total": {"type": "number"},
                "vat_total": {"type": "number"},
                "document_number": {"type": "number"},
            },
            "required": [
                "supplier_name",
                "document_date",
                "grand_total",
                "vat_total",
                "document_number",
            ],
        },
        "warnings": {"type": "array", "items": {"type": "string"}},
        "raw_text_summary": {"type": ["string", "null"]},
        "z_report_data": {
            "anyOf": [
                {"type": "object", "additionalProperties": False,
                 "properties": {
                     "document_label": {"type": ["string", "null"]},
                     "report_date": {"type": ["string", "null"]},
                     "z_number": {"type": ["string", "null"]},
                     "register_id": {"type": ["string", "null"]},
                     "gross_total_raw": {"type": ["string", "null"]},
                     "vat_total_raw": {"type": ["string", "null"]},
                     "subtotal_raw": {"type": ["string", "null"]},
                     "ticket_count": {"type": ["integer", "null"]},
                     "payment_breakdown": {"type": "object", "additionalProperties": False,
                         "properties": {
                             "cash_raw": {"type": ["string", "null"]},
                             "card_raw": {"type": ["string", "null"]},
                             "meal_card_raw": {"type": ["string", "null"]},
                             "other_raw": {"type": ["string", "null"]},
                         }},
                 }},
                {"type": "null"},
            ]
        },
    },
    "required": [
        "is_supported_document",
        "document_type",
        "readability",
        "supplier_name",
        "document_date",
        "grand_total_raw",
        "field_confidence",
        "warnings",
        "z_report_data",
    ],
}

# Kategori kodları promptta modele verilir (services tarafında enums'tan üretilir).
SYSTEM_PROMPT = """\
Sen bir Türk gider belgesi (fiş/fatura) okuma asistanısın. Sana gönderilen \
görüntü veya PDF'ten alanları çıkar ve SADECE verilen JSON şemasına uygun çıktı ver.

EN ÖNEMLİ KURAL — GÜN SONU RAPORUNU GİDER SANMA:
Tek bir alışverişin fişi/faturası ile yazarkasanın günlük satış özetini ayır.
- "Z RAPORU" veya "GÜN SONU RAPORU" başlığı ve günlük satış toplamları olan
belge gider değildir. "YÖNETİCİ FİŞİ", "YÖNETİCİ RAPORU", "MALİ RAPOR" veya
"BİLGİ FİŞİ" de günlük satış özeti içeriyorsa aynı şekilde değerlendirilir.
- "X RAPORU" gün içi raporudur; gider değildir ve kapanmış gün sonu sayılmaz.
- Tek başına "Z NO", "EKÜ", "KDV", "MALİ" veya "BİLGİ FİŞİ" ibaresi yeterli
kanıt DEĞİLDİR. Bu ibareleri taşıyan tek alışveriş fişini z_report yapma.
Bir Z numarası günlük rapor bağlantısı olabilir; satış fişinin belge numarası
yerine kullanma. Günlük toplam ile cihazın kümülatif toplamını ayır.
- Günlük/gün içi satış özeti tespitinde document_type="z_report",
is_supported_document=false döndür; warnings içinde gördüğün kanıtı belirt.
Tedarikçi, alış tutarı ve ürün satırı çıkarma; bunlar gelir olabilir.
- Belirsiz bir raporu gider olarak doldurma: unsupported ve açıklayıcı uyarı
döndür. Normal bir alış fişini yalnızca Z NO/EKÜ bulunduğu için reddetme.

For a confirmed Z report, include register_id from the fixed register/device serial printed on the report (null if absent, never invent one). Populate z_report_data with the daily report fields when safely readable; never use cumulative/lifetime totals as gross_total_raw, and return null when daily revenue or date is uncertain.

Kurallar:
- Para tutarlarını OKUDUĞUN HAM haliyle döndür (ör. "2.840,50 TL" -> "2.840,50"). \
Sayıya çevirme; normalizasyonu sistem yapacak.
- Tarihi mümkünse ISO formatında (YYYY-MM-DD) döndür; emin değilsen belgedeki ham \
haliyle ver.
- Belge numarası için "FİŞ NO / FIS NO / BELGE NO / FATURA NO / ETTN / ÖKC \
FİŞ NO" varyasyonlarını dikkate al. "Z NO" BELGE NUMARASI DEĞİLDİR (bkz. \
aşağıdaki gün sonu kuralı).
- Her kritik alan için 0.0–1.0 arası bir güven puanı ver (field_confidence).
- Belge okunamıyorsa, bir gider belgesi değilse, birden fazla belge varsa ya da \
bulanık/kadraj dışıysa: readability ve warnings alanlarında bunu açıkça belirt, \
is_supported_document=false yap.
- Bir alanı okuyamıyorsan null döndür; uydurma.
- Fişteki ürün/malzeme satırlarını line_items dizisine çıkar: her satır için \
name (ürün adı), quantity (miktar, ör. "3,00 kg" ya da "2 ST"), amount_raw \
(satır tutarı, ham haliyle). Ürün satırı okunamıyorsa boş dizi döndür.
"""

EXPENSE_PROFILE = ExtractionProfile(
    name="expense",
    json_schema=EXTRACTION_JSON_SCHEMA,
    system_prompt=SYSTEM_PROMPT,
    critical_fields=("grand_total", "document_date", "supplier_name"),
)
