"""VisionProvider soyutlaması — PRD §24.

Sağlayıcıya (Claude/OpenAI/...) sıkı bağlı olmamak için ortak arayüz.
"""
from __future__ import annotations

import abc
from dataclasses import dataclass, field


@dataclass(frozen=True)
class ExtractionProfile:
    """Bir belge türünün okuma sözleşmesi: şema + prompt + kritik alanlar.

    Gelir tarafı gelince aynı sağlayıcının iki farklı belge türünü okuması
    gerekti (fiş/fatura ve gün sonu Z raporu). Sağlayıcıyı ikiye kopyalamak
    yerine değişen üç şey buraya alındı; model seçimi, fallback eşiği,
    structured output kurulumu ve önbellek davranışı tek yerde kalıyor.

    `critical_fields` fallback kararını belirliyor ve türe göre değişmek
    zorunda: giderde tedarikçi kritik, Z raporunda tedarikçi diye bir alan bile
    yok. Eksik bir alanın güvenini 0 sayıp her belgeyi fallback'e göndermek,
    fiş başına maliyeti iki katına çıkarırdı.
    """

    name: str
    json_schema: dict
    system_prompt: str
    critical_fields: tuple[str, ...]


@dataclass
class ExtractionResult:
    """Bir belge okuma denemesinin sonucu."""

    data: dict                       # şemaya uygun ham çıktı
    model_used: str
    confidence: dict = field(default_factory=dict)  # field_confidence kısayolu
    # Hangi alanların kritik olduğu belgenin türünden geliyor. Varsayılan gider
    # üçlüsü: eski çağrı yerleri (ve testleri) profil vermeden çalışsın.
    critical_fields: tuple[str, ...] = (
        "grand_total",
        "document_date",
        "supplier_name",
    )

    @property
    def min_critical_confidence(self) -> float:
        """Kritik alanların en düşük güveni (fallback kararı için)."""
        vals = [self.confidence.get(k, 0.0) for k in self.critical_fields]
        return min(vals) if vals else 0.0


class VisionProvider(abc.ABC):
    @abc.abstractmethod
    async def extract(
        self,
        *,
        content: bytes,
        mime_type: str,
        note: str | None = None,
        profile: ExtractionProfile | None = None,
    ) -> ExtractionResult:
        """Görüntü/PDF baytlarından yapılandırılmış veri çıkar.

        `profile` verilmezse gider profili kullanılır.
        """
        raise NotImplementedError
