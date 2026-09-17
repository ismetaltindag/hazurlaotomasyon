"""Low-branching API schemas; application extraction contracts stay unchanged.

Required strings use an empty string for unknown values on the wire. Decode
them before any business logic sees the result. No amount/date is inferred.
"""
from __future__ import annotations

from copy import deepcopy


WIRE_INSTRUCTIONS = """
API encoding rule (overrides only the null/omission encoding rules above):
Return every property in the supplied schema. For unreadable or inapplicable
string fields return "" instead of null or omitting the field. For unknown
numbers use null only where the schema allows it; confidence is 0 when unknown.
For an inapplicable object return all its fields with these empty values, and
for absent line items return []. Never invent an amount, date, count or name
to fill a required field. A non-Z document has empty z_report_data fields.
"""


def _types(schema: dict) -> list[str]:
    if "anyOf" in schema:
        return [branch["type"] for branch in schema["anyOf"]]
    value = schema.get("type", [])
    return value if isinstance(value, list) else [value]


def api_schema(schema: dict, *, optional: bool = False) -> dict:
    """Remove optional-property/string-union combinations from our profiles."""
    result = deepcopy(schema)
    types = _types(schema)
    if "string" in types:
        if "anyOf" in schema:
            result = deepcopy(next(b for b in schema["anyOf"] if b["type"] == "string"))
        result["type"] = "string"
        if "enum" in result and (optional or "null" in types):
            result["enum"] = [v for v in result["enum"] if v is not None]
            if "" not in result["enum"]:
                result["enum"].append("")
    elif "object" in types:
        required = schema.get("required", [])
        result["properties"] = {
            key: api_schema(value, optional=key not in required)
            for key, value in schema["properties"].items()
        }
        result["required"] = list(result["properties"])
    elif "array" in types:
        result["items"] = api_schema(schema["items"])
    elif optional and "null" not in types:
        result["type"] = [*types, "null"]
    return result


def application_data(value, schema: dict):
    """Restore null/omission semantics, preserving real zeroes and raw strings."""
    if isinstance(value, dict) and schema.get("type") == "object":
        result = {}
        required = schema.get("required", [])
        for key, item in value.items():
            child = schema.get("properties", {}).get(key)
            if child is None:
                result[key] = item
                continue
            types = _types(child)
            decoded = application_data(item, child)
            if key not in required and "null" not in types:
                if decoded is None or decoded == "" or decoded == {}:
                    continue
            result[key] = decoded
        return result
    if isinstance(value, list) and schema.get("type") == "array":
        return [application_data(item, schema["items"]) for item in value]
    if value == "" and "null" in _types(schema):
        return None
    return value
