"""Gün sonu (Z) raporu okuma sözleşmesi.

Gider şemasının kardeşi ama alanları bambaşka: Z raporunda tedarikçi yok,
kategori yok, ürün satırı yok; onun yerine **ödeme türü kırılımı**, fiş sayısı
ve Z numarası var.

"Z raporu" burada belgenin başlığı değil **işlevi**: yazarkasanın gün sonu
özeti. Aynı çıktı markaya göre "Z RAPORU", "YÖNETİCİ FİŞİ", "MALİ RAPOR" ya da
"BİLGİ FİŞİ" diye basılabiliyor; hepsi kabul ediliyor ve okunan başlık
`document_label` alanında yöneticiye gösteriliyor. Başlığa göre reddetmek,
kullanıcının elindeki tek gün sonu belgesini sisteme sokamaması demekti.

Ayrı şema olmasının nedeni sadece alan farkı değil. Z raporunun kendine özgü ve
pahalı bir tuzağı var: yazarkasa **kümülatif** toplamları da basıyor ("KÜM.
TOPLAM", "GENEL TOPLAM", "TOPLAM Z") — cihazın ilk kullanımından beri geçen tüm
ciro. Onu günün cirosu sanmak, tek bir günü milyonlarca liralık gelir gibi
göstermek demek ve sayı "makul olmadığı" için değil, çok büyük olduğu için
fark edilir; brüt kâr grafiğini tamamen bozar. Prompt bu ayrımı açıkça
zorluyor.
"""
from __future__ import annotations

from app.vision.base import ExtractionProfile

INCOME_JSON_SCHEMA: dict = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "is_z_report": {"type": "boolean"},
        # Belgenin üzerindeki BAŞLIK, okunduğu gibi (ör. "YÖNETİCİ FİŞİ",
        # "Z RAPORU", "MALİ RAPOR"). Enum değil çünkü yazarkasa markaları
        # başlığı farklı basıyor ve listelemediğimiz bir başlık "bilinmiyor"a
        # düşüp bilgiyi kaybettirir. Taslakta yöneticiye gösteriliyor: neyi
        # onayladığını bilmesi için (X raporu ile Z raporu aynı şey değil).
        "document_label": {"type": ["string", "null"]},
        "readability": {
            "type": "string",
            "enum": ["good", "fair", "poor", "unreadable"],
        },
        # Raporun kapsadığı işletme günü — ISO (YYYY-MM-DD) isteniyor.
        "report_date": {"type": ["string", "null"]},
        "z_number": {"type": ["string", "null"]},
        "register_id": {"type": ["string", "null"]},
        "currency": {"type": ["string", "null"]},
        # Para: HAM string (ör. "18.450,75"). Normalizasyonu sistem yapıyor.
        "gross_total_raw": {"type": ["string", "null"]},
        "vat_total_raw": {"type": ["string", "null"]},
        "subtotal_raw": {"type": ["string", "null"]},
        "payment_breakdown": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "cash_raw": {"type": ["string", "null"]},
                "card_raw": {"type": ["string", "null"]},
                "meal_card_raw": {"type": ["string", "null"]},
                "other_raw": {"type": ["string", "null"]},
            },
        },
        "ticket_count": {"type": ["integer", "null"]},
        "field_confidence": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "report_date": {"type": "number"},
                "gross_total": {"type": "number"},
                "vat_total": {"type": "number"},
                "z_number": {"type": "number"},
            },
            "required": ["report_date", "gross_total", "vat_total", "z_number"],
        },
        "warnings": {"type": "array", "items": {"type": "string"}},
        "raw_text_summary": {"type": ["string", "null"]},
    },
    "required": [
        "is_z_report",
        "readability",
        "report_date",
        "gross_total_raw",
        "field_confidence",
        "warnings",
    ],
}

INCOME_SYSTEM_PROMPT = """\
Sen bir Türk yazarkasa (ÖKC) gün sonu raporu okuma asistanısın. Sana \
gönderilen görüntü veya PDF'ten alanları çıkar ve SADECE verilen JSON \
şemasına uygun çıktı ver.

HANGİ BELGELER GEÇERLİ GÜN SONU BELGESİDİR (is_z_report=true):
- "Z RAPORU", "GÜN SONU RAPORU", "GÜNSONU", "MALİ RAPOR", "MALİ BİLDİRİM"
- "YÖNETİCİ FİŞİ", "YÖNETİCİ RAPORU", "BİLGİ FİŞİ" — yazarkasanın yönetici \
menüsünden basılan gün sonu özeti. Üzerinde "Z RAPORU" yazmasa bile günün \
satış toplamını (ve genelde fiş sayısı/ödeme dağılımını) basıyorsa GEÇERLİDİR.
- "X RAPORU" gün içi ara rapordur; kapanmış gün sonu DEĞİLDİR. is_z_report=false yap ve warnings içinde kapanış raporu gerektiğini belirt.
- Markası ne olursa olsun (Hugin, Beko, Ingenico, Profilo, Olivetti, Verifone, \
Token…) başlık farklı basılabilir. Okuduğun başlığı document_label alanına \
AYNEN yaz.

GEÇERLİ DEĞİLDİR (is_z_report=false): tek bir satışın fişi, bir tedarikçiden \
alınan fiş/fatura, POS slipi (yalnızca tek çekim), alakasız fotoğraf. Satış \
fişini gün sonu sanmak, o günün cirosunu tek fişe indirmek demek.

EN ÖNEMLİ KURAL — günün cirosu ile kümülatif toplamı KARIŞTIRMA:
- Z raporu hem O GÜNÜN toplamlarını hem cihazın ilk kullanımından beri biriken \
KÜMÜLATİF toplamları basar.
- "KÜM.", "KÜMÜLATİF", "TOPLAM Z", "GENEL TOPLAM", "EKÜ", "KUM. TOPLAM" gibi \
etiketlerin yanındaki tutarlar kümülatiftir; BUNLARI KULLANMA.
- Sen yalnızca o günün satış toplamını istiyorsun: genelde "GÜNLÜK TOPLAM", \
"TOPLAM SATIŞ", "GÜN SONU TOPLAM", "KDV'Lİ TOPLAM SATIŞ" etiketlerinin yanında.
- Hangisinin günlük olduğundan emin değilsen gross_total_raw'ı null bırak ve \
warnings'e neden emin olmadığını yaz. Yanlış tutar vermek, tutar vermemekten \
çok daha kötü.

Diğer kurallar:
- Para tutarlarını OKUDUĞUN HAM haliyle döndür (ör. "18.450,75 TL" -> \
"18.450,75"). Sayıya çevirme.
- gross_total_raw = KDV DAHİL günlük ciro (müşterilerin ödediği toplam).
- vat_total_raw = o günün toplam KDV'si. Rapor KDV'yi oranlara göre ayrı \
basıyorsa (%1, %10, %20) TOPLAMINI ver.
- subtotal_raw = KDV hariç toplam; basılı değilse null bırak (sistem \
hesaplayacak, sen çıkarma işlemi yapma).
- payment_breakdown: NAKİT -> cash_raw; KREDİ KARTI / BANKA KARTI / POS -> \
card_raw; YEMEK FİŞİ / YEMEK KARTI / MULTINET / SODEXO / TICKET / SETCARD -> \
meal_card_raw; bunların dışındaki ödeme türleri (açık hesap, veresiye, çek) -> \
other_raw. Basılı olmayanı null bırak.
- ticket_count = o gün kesilen fiş/müşteri sayısı ("FİŞ SAYISI", "MÜŞTERİ \
SAYISI", "TOPLAM FİŞ").
- report_date mümkünse ISO (YYYY-MM-DD); emin değilsen ham hâliyle ver.
- z_number = "Z NO", "Z RAPOR NO", "GÜN SONU NO".
- register_id = kasanın sabit cihaz/seri numarası veya kasa kimliği; POS işlem/sicil numarasını kullanma. Belgede yoksa null; asla varsayılan kasa uydurma.
- Her kritik alan için 0.0–1.0 arası güven puanı ver (field_confidence).
- document_label = belgenin üzerindeki başlık, okuduğun gibi (ör. "YÖNETİCİ \
FİŞİ"). Başlık yoksa null.
- Yukarıdaki listeye göre geçerli bir gün sonu belgesi değilse \
is_z_report=false yap ve warnings'e nedenini yaz.
- Bir alanı okuyamıyorsan null döndür; uydurma.
"""

INCOME_PROFILE = ExtractionProfile(
    name="income",
    json_schema=INCOME_JSON_SCHEMA,
    system_prompt=INCOME_SYSTEM_PROMPT,
    # Fallback kararı bu alanların en düşük güvenine bakıyor. Tedarikçi yok,
    # ciro ve tarih var: yanlış güne yazılan doğru ciro da yanlış ciro.
    critical_fields=("gross_total", "report_date"),
)
