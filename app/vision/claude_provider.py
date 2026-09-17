"""Claude tabanlı VisionProvider — Sonnet 5 default + Opus 4.8 fallback.

Akış:
  1. Belgeyi default model (Sonnet 5) ile structured-output olarak oku.
  2. Kritik alanların en düşük güveni eşiğin altındaysa aynı belgeyi
     fallback model (Opus 4.8) ile tekrar oku ve onun sonucunu kullan.

Structured output: `output_config.format` + JSON Schema ile model çıktıyı
şemaya uymaya zorlanır; serbest metin parse etmeyiz.
"""
from __future__ import annotations

import base64
import json
import logging

from anthropic import AsyncAnthropic

from app.config import settings
from app.core.enums import DEFAULT_CATEGORIES
from app.vision.base import ExtractionProfile, ExtractionResult, VisionProvider
from app.vision.schema import EXPENSE_PROFILE
from app.vision.wire_schema import WIRE_INSTRUCTIONS, api_schema, application_data

logger = logging.getLogger(__name__)

_CATEGORY_HINT = "Geçerli kategori kodları: " + ", ".join(
    code for code, _ in DEFAULT_CATEGORIES
)


class ClaudeVisionProvider(VisionProvider):
    def __init__(self, client: AsyncAnthropic | None = None) -> None:
        self.client = client or AsyncAnthropic(api_key=settings.anthropic_api_key)
        self.model = settings.vision_model
        self.fallback_model = settings.vision_fallback_model
        self.threshold = settings.vision_fallback_confidence

    def _content_block(self, content: bytes, mime_type: str) -> dict:
        data = base64.standard_b64encode(content).decode("ascii")
        if mime_type == "application/pdf":
            return {
                "type": "document",
                "source": {
                    "type": "base64",
                    "media_type": "application/pdf",
                    "data": data,
                },
            }
        return {
            "type": "image",
            "source": {"type": "base64", "media_type": mime_type, "data": data},
        }

    async def _extract_with(
        self,
        model: str,
        content: bytes,
        mime_type: str,
        note: str | None,
        profile: ExtractionProfile,
    ) -> ExtractionResult:
        user_blocks: list[dict] = [self._content_block(content, mime_type)]
        # Kategori ipucu yalnızca gider belgesinde anlamlı; Z raporunda kategori
        # diye bir alan yok, göndermek boş yere token yakmak olurdu.
        parts = [_CATEGORY_HINT] if profile.name == "expense" else []
        if note:
            parts.append(f"Personel açıklaması: {note}")
        if parts:
            user_blocks.append({"type": "text", "text": "\n\n".join(parts)})

        # Keep the stored extraction contract unchanged. Optional nested Z
        # fields plus nullable expense strings otherwise explode the grammar.
        compact = profile.name in {"expense", "income"}
        schema = api_schema(profile.json_schema) if compact else profile.json_schema
        prompt = profile.system_prompt + (WIRE_INSTRUCTIONS if compact else "")
        resp = await self.client.messages.create(
            model=model,
            max_tokens=2000,
            # `cache_control` bilerek yok: sistem promptu ~600 token, önbelleğin
            # alt sınırı 1024. İşaret duruyor ama hiçbir zaman devreye
            # girmiyordu — çalıştığı sanılan bir optimizasyon, olmayandan kötü.
            system=[{"type": "text", "text": prompt}],
            # Ekstraksiyon derin muhakeme gerektirmez; hız için düşük efor.
            thinking={"type": "disabled"},
            output_config={
                "effort": "low",
                "format": {"type": "json_schema", "schema": schema},
            },
            messages=[{"role": "user", "content": user_blocks}],
        )

        payload = "".join(b.text for b in resp.content if b.type == "text")
        data = json.loads(payload)
        if compact:
            data = application_data(data, profile.json_schema)
        return ExtractionResult(
            data=data,
            model_used=model,
            confidence=data.get("field_confidence", {}) or {},
            critical_fields=profile.critical_fields,
        )

    async def extract(
        self,
        *,
        content: bytes,
        mime_type: str,
        note: str | None = None,
        profile: ExtractionProfile | None = None,
    ) -> ExtractionResult:
        profile = profile or EXPENSE_PROFILE
        result = await self._extract_with(
            self.model, content, mime_type, note, profile
        )

        if result.min_critical_confidence < self.threshold:
            logger.info(
                "Düşük güven (%.2f, %s) -> fallback %s ile tekrar okunuyor",
                result.min_critical_confidence,
                profile.name,
                self.fallback_model,
            )
            try:
                result = await self._extract_with(
                    self.fallback_model, content, mime_type, note, profile
                )
            except Exception:  # noqa: BLE001 - fallback best-effort
                logger.exception("Fallback modeli başarısız; ilk sonuç kullanılıyor")

        return result
