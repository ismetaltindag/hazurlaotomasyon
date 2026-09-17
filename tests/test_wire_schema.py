"""Regression checks for the schema rejected by the live extraction API."""
from copy import deepcopy
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.vision.schema import EXPENSE_PROFILE
from app.vision.schema_income import INCOME_PROFILE
from app.vision.wire_schema import api_schema, application_data


def test_profiles_have_no_optional_branches_and_only_one_numeric_union():
    def count(schema):
        unions = int(isinstance(schema.get("type"), list)) + int("anyOf" in schema)
        if schema.get("type") == "object":
            assert set(schema["required"]) == set(schema["properties"])
            unions += sum(count(s) for s in schema["properties"].values())
        if "items" in schema:
            unions += count(schema["items"])
        return unions

    for profile in (EXPENSE_PROFILE, INCOME_PROFILE):
        original = deepcopy(profile.json_schema)
        assert count(api_schema(profile.json_schema)) == 1
        assert profile.json_schema == original


def test_expense_unknowns_restore_nulls_without_fabricating_z_data():
    data = {
        "supplier_name": "", "document_date": "", "grand_total_raw": "",
        "payment_method": "", "line_items": [],
        "z_report_data": {
            "document_label": "", "report_date": "", "ticket_count": None,
            "payment_breakdown": {"cash_raw": "", "card_raw": ""},
        },
    }
    restored = application_data(data, EXPENSE_PROFILE.json_schema)
    assert restored["grand_total_raw"] is None
    assert restored["document_date"] is None
    assert restored["supplier_name"] is None
    assert restored["payment_method"] is None
    assert restored["line_items"] == []
    assert "z_report_data" not in restored


def test_z_cache_preserves_raw_amounts_register_and_zero_count():
    data = {"z_report_data": {
        "report_date": "2026-09-17", "register_id": "000123",
        "gross_total_raw": "2.840,50", "ticket_count": 0,
        "payment_breakdown": {"cash_raw": "0,00", "card_raw": "2.840,50", "other_raw": ""},
    }}
    restored = application_data(data, EXPENSE_PROFILE.json_schema)["z_report_data"]
    assert restored["register_id"] == "000123"
    assert restored["gross_total_raw"] == "2.840,50"
    assert restored["ticket_count"] == 0
    assert restored["payment_breakdown"] == {"cash_raw": "0,00", "card_raw": "2.840,50"}


def test_income_unknown_amount_is_not_zero_and_line_items_keep_raw_values():
    restored = application_data({"gross_total_raw": "", "ticket_count": None,
        "payment_breakdown": {"cash_raw": "", "card_raw": "0,00"}}, INCOME_PROFILE.json_schema)
    assert restored["gross_total_raw"] is None
    assert restored["ticket_count"] is None
    assert restored["payment_breakdown"] == {"cash_raw": None, "card_raw": "0,00"}
    items = [{"name": "Un", "quantity": "", "amount_raw": "120,00"}]
    restored = application_data({"line_items": items}, EXPENSE_PROFILE.json_schema)
    assert restored["line_items"] == [{"name": "Un", "quantity": None, "amount_raw": "120,00"}]


def test_provider_sends_compact_schema_and_decodes_before_returning():
    from app.vision.claude_provider import ClaudeVisionProvider

    payload = {"supplier_name": "", "document_date": "", "grand_total_raw": "",
               "field_confidence": {"grand_total": 0, "document_date": 0, "supplier_name": 0}}
    create = AsyncMock(return_value=SimpleNamespace(content=[
        SimpleNamespace(type="text", text=json.dumps(payload))]))
    provider = ClaudeVisionProvider(client=SimpleNamespace(messages=SimpleNamespace(create=create)))
    result = asyncio.run(provider._extract_with("model", b"image", "image/png", None, EXPENSE_PROFILE))
    sent = create.call_args.kwargs["output_config"]["format"]["schema"]
    assert sent["properties"]["grand_total_raw"]["type"] == "string"
    assert result.data["grand_total_raw"] is None
    assert result.min_critical_confidence == 0
