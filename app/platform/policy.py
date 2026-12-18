"""Validated commercial settings and a shared module vocabulary."""
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

MODULES = {
    "documents":"Belgeler", "incomes":"Gün sonu", "products":"Ürünler ve fiyatlar",
    "ledger":"Tedarikçi hesapları", "finance":"Banka ve finans raporu",
    "suppliers":"Alış analizi", "recipes":"Reçeteler", "reports":"Yönetici raporları",
    "archive":"Ay sonu ve arşiv",
}
CARDS = {"kpis":"Durum kartları", "today":"Bugün kontrol et", "finance":"Finansal görünüm", "products":"Ürün kontrolü",
         "suppliers":"Hesap takibi", "prices":"Fiyat hareketleri", "records":"Kayıt kontrolleri"}
PAGES = {"dashboard":"Yönetim", "expenses":"Belgeler", "incomes":"Gün sonu", "products":"Ürünler",
         "ledger":"Tedarikçi hesapları", "finance":"Finans raporu", "suppliers":"Alış analizi",
         "recipes":"Reçeteler", "management-summary":"Yönetici özeti", "month-end":"Ay sonu", "help":"Yardım"}
PAGE_MODULE = {"expenses":"documents", "incomes":"incomes", "products":"products", "price-changes":"products",
               "ledger":"ledger", "finance":"finance", "suppliers":"suppliers", "recipes":"recipes",
               "management-summary":"reports", "month-end":"archive"}


class PackagePolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    modules: list[str] = Field(default_factory=lambda:list(MODULES))
    user_limit: int | None = Field(default=None, ge=1, le=10000)

    @field_validator("modules")
    @classmethod
    def valid_modules(cls, value):
        if len(value)!=len(set(value)) or any(m not in MODULES for m in value):
            raise ValueError("Bilinmeyen veya yinelenen modül.")
        return value


class Profile(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    display_name: str = Field(default="", max_length=128)
    accent: str = Field(default="#245844", pattern=r"^#[0-9a-fA-F]{6}$")
    theme: Literal["light","dark","system"] = "light"
    default_page: str = "dashboard"
    cards: list[str] = Field(default_factory=lambda:list(CARDS))
    modules: list[str] | None = None
    user_limit: int | None = Field(default=None, ge=1, le=10000)
    monthly_price: int | None = Field(default=None, ge=0, le=100_000_000)
    payment_status: Literal["unpaid","paid","overdue","waived"] = "unpaid"
    billing_note: str = Field(default="", max_length=1000)
    contact_phone: str = Field(default="", max_length=40)
    domain_note: str = Field(default="", max_length=400)
    integration_note: str = Field(default="", max_length=400)

    @field_validator("modules")
    @classmethod
    def valid_modules(cls,value):
        return PackagePolicy.valid_modules(value) if value is not None else value

    @field_validator("cards")
    @classmethod
    def valid_cards(cls,value):
        if len(value)!=len(set(value)) or any(c not in CARDS for c in value):
            raise ValueError("Bilinmeyen veya yinelenen dashboard kartı.")
        return value

    @field_validator("default_page")
    @classmethod
    def valid_page(cls,value):
        if value not in PAGES: raise ValueError("Bilinmeyen açılış sayfası.")
        return value


def effective(profile: Profile, plan: PackagePolicy) -> dict:
    modules = plan.modules if profile.modules is None else profile.modules
    page = profile.default_page
    if PAGE_MODULE.get(page) and PAGE_MODULE[page] not in modules: page = "dashboard"
    return {"display_name":profile.display_name,"accent":profile.accent,"theme":profile.theme,
            "default_page":page,"cards":profile.cards,"modules":modules,
            "user_limit":profile.user_limit if profile.user_limit is not None else plan.user_limit}


def path_module(path: str) -> str | None:
    groups = (
        ("finance", ("/api/finans", "/api/ekstre")),
        ("ledger", ("/api/cari",)),
        ("recipes", ("/api/recete", "/api/malzeme-esle")),
        ("products", ("/api/urun", "/api/satirlar")),
        ("suppliers", ("/api/tedarikci",)),
        ("incomes", ("/api/gelirler",)),
        ("reports", ("/api/management-summary",)),
        ("archive", ("/api/temizlik", "/arsiv/")),
        ("documents", ("/api/fis/", "/fis/", "/api/fatura-ice-aktar", "/api/kuyruk", "/api/duzeltme", "/api/kategori-ata", "/api/ozet")),
    )
    local = path.removeprefix("/panel")
    for module,prefixes in groups:
        if any(local.startswith(p) for p in prefixes):return module
    return None
