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
        # Omit unreadable Z fields instead of adding nullable unions: the
        # expense profile must stay below Anthropic's structured-output limit.
        "z_report_data": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "document_label": {"type": "string"},
                "report_date": {"type": "string"},
                "z_number": {"type": "string"},
                "register_id": {"type": "string"},
                "gross_total_raw": {"type": "string"},
                "vat_total_raw": {"type": "string"},
                "subtotal_raw": {"type": "string"},
                "ticket_count": {"type": "integer"},
                "payment_breakdown": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "cash_raw": {"type": "string"},
                        "card_raw": {"type": "string"},
                        "meal_card_raw": {"type": "string"},
                        "other_raw": {"type": "string"},
                    },
                },
            },
        },
    },
    "required": [
        "is_supported_document",
        "document_type",
        "readability",
        "supplier_name",
        "document_date",
        "grand_total_raw",
        "line_items",
        "field_confidence",
        "warnings",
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

For a confirmed Z report, optionally include z_report_data with safely readable daily report fields. Inside z_report_data (including payment_breakdown), omit unreadable or uncertain properties entirely; do not return null. Include register_id only when the fixed register/device serial is printed and readable; never invent one. Never use cumulative/lifetime totals as gross_total_raw. For a normal receipt or invoice, omit z_report_data entirely.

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
- Bir gider alanını okuyamıyorsan null döndür; uydurma. z_report_data ve alt alanlarında ise okunamayan alanı hiç gönderme (null kullanma).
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
