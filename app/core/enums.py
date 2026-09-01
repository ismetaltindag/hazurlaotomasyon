"""Sabit listeler — PRD §15, §16, §17 karşılığı."""
from __future__ import annotations

import enum


class Role(str, enum.Enum):
    admin = "admin"        # İşletme sahibi
    manager = "manager"    # Yönetici
    staff = "staff"        # Personel


# Panele girebilen roller. **Tek tanım**: `web/auth` ve `services/staff` bunu
# import ediyor. İki yerde iki küme, panelde "yönetici" görünen birinin giriş
# yapamaması gibi sessiz bir tutarsızlık üretirdi.
PANEL_ROLES: frozenset[Role] = frozenset({Role.admin, Role.manager})


class ReceiptStatus(str, enum.Enum):
    received = "received"                        # Belge alındı
    quality_check_failed = "quality_check_failed"  # Görüntü kalitesi yetersiz
    processing = "processing"                    # AI analizi sürüyor
    needs_information = "needs_information"       # Kullanıcıdan bilgi bekliyor
    duplicate_suspected = "duplicate_suspected"  # Mükerrer şüphesi
    pending_approval = "pending_approval"        # Yönetici onayı bekliyor
    approved = "approved"                        # Kesin kayıt
    rejected = "rejected"                        # Reddedildi
    processing_failed = "processing_failed"      # Teknik hata
    cancelled = "cancelled"                      # Taslak iptal


class ReceiptKind(str, enum.Enum):
    """Belge ne anlatıyor: para çıkışı mı, girişi mi?

    Belge makinesi (yükleme → kalite → okuma → onay → denetim) ikisi için de
    aynı; ayrılan tek şey hangi JSON şemasıyla okunduğu ve onaylandığında hangi
    tabloya yazıldığı. Tip **asla tahmin edilmiyor**: kullanıcı `/gunsonu`
    diyerek söylüyor. Bir Z raporunu fiş sanmak, günün cirosunu gider yazmak
    demek — sessiz ve pahalı.
    """

    expense = "expense"  # Fiş/fatura — gider
    income = "income"    # Gün sonu (Z) raporu — gelir


class PaymentMethod(str, enum.Enum):
    cash = "cash"                        # Nakit
    business_card = "business_card"      # İşletme kredi kartı
    personal_card = "personal_card"      # Kişisel kredi kartı
    bank_transfer = "bank_transfer"      # Banka havalesi
    credit = "credit"                    # Veresiye
    unpaid = "unpaid"                    # Henüz ödenmedi
    other = "other"                      # Diğer


class PaymentStatus(str, enum.Enum):
    paid = "paid"
    unpaid = "unpaid"
    partial = "partial"
    unknown = "unknown"


class RecipeType(str, enum.Enum):
    """Reçete türü — maliyet hesabı aynı, raporlama ayrı."""

    dish = "dish"          # Tabak / yemek
    cocktail = "cocktail"  # Kokteyl / bar
    prep = "prep"          # Ara hazırlık (sos, garnitür) — başka reçetede kullanılır


class MergeStatus(str, enum.Enum):
    """Tedarikçi birleştirme önerisinin durumu.

    Bulanık eşleşme asla otomatik birleştirilmez; iki farklı firmayı sessizce
    tek cariye toplamak, ayrı tutmaktan çok daha pahalı bir hata.
    """

    pending = "pending"      # Yönetici kararı bekliyor
    accepted = "accepted"    # Aynı firma — alias yazıldı, kayıtlar taşındı
    rejected = "rejected"    # Ayrı firma — bir daha sorulmaz


class DocumentType(str, enum.Enum):
    receipt = "receipt"      # Fiş (ÖKC)
    invoice = "invoice"      # Fatura
    undocumented = "undocumented"  # Belgesiz gider
    unsupported = "unsupported"


# Başlangıç kategorileri (PRD §15). Prod'da DB'den yönetilir; bu yalnızca seed.
DEFAULT_CATEGORIES: list[tuple[str, str]] = [
    ("fruit_vegetable", "Meyve-sebze"),
    ("meat_poultry", "Et ve tavuk"),
    ("seafood", "Balık ve deniz ürünleri"),
    ("alcohol", "Alkol"),
    ("soft_drink", "Alkolsüz içecek"),
    ("market", "Market"),
    ("cleaning", "Temizlik"),
    ("kitchen_supply", "Mutfak sarf"),
    ("service_supply", "Servis sarf"),
    ("repair_maintenance", "Tamirat ve bakım"),
    ("transport", "Nakliye ve ulaşım"),
    ("staff_advance", "Personel avansı"),
    ("staff_expense", "Personel gideri"),
    ("electricity", "Elektrik"),
    ("water", "Su"),
    ("internet_comm", "İnternet ve iletişim"),
    ("rent", "Kira"),
    ("tax_official", "Vergi ve resmi ödeme"),
    ("bank_pos_fee", "Banka ve POS komisyonu"),
    ("other", "Diğer"),
]
