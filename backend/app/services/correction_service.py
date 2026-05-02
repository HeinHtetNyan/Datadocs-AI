"""
Business logic for human-in-the-loop document correction.

Kept separate from routes and DB layer so each piece is independently testable.
"""
import logging
from typing import Any

logger = logging.getLogger(__name__)

# Top-level fields that have type constraints.
# Fields not in this list are accepted as-is (forward-compatible with schema changes).
_TYPED_FIELDS: dict[str, tuple] = {
    "merchant": (str,),
    "total": (int, float),
    "items": (list,),
    "date": (str,),
}

_MAX_RESULT_FIELDS = 50   # prevent absurdly wide payloads
_MAX_ITEMS = 200          # prevent runaway item arrays


def validate_correction(merged: dict) -> None:
    """
    Validate the merged result_json after applying the patch.
    Raises ValueError with a user-facing message on any type violation.
    """
    for field, expected_types in _TYPED_FIELDS.items():
        value = merged.get(field)
        if value is None:
            continue  # field absent — allowed; required-field checks happen at extraction time

        # bool is a subclass of int in Python; reject it for numeric fields
        if isinstance(value, bool) and float in expected_types:
            raise ValueError(f"'{field}' must be a number, not a boolean.")

        if not isinstance(value, expected_types):
            type_names = " or ".join(t.__name__ for t in expected_types)
            raise ValueError(f"'{field}' must be {type_names}, got {type(value).__name__}.")

    if len(merged) > _MAX_RESULT_FIELDS:
        raise ValueError(
            f"result_json must not exceed {_MAX_RESULT_FIELDS} top-level fields "
            f"(got {len(merged)})."
        )

    merchant = merged.get("merchant")
    if merchant is not None and not str(merchant).strip():
        raise ValueError("'merchant' must not be an empty string.")

    items = merged.get("items")
    if items is not None:
        if len(items) > _MAX_ITEMS:
            raise ValueError(
                f"'items' must contain at most {_MAX_ITEMS} entries (got {len(items)})."
            )
        for i, item in enumerate(items):
            if not isinstance(item, dict):
                raise ValueError(f"'items[{i}]' must be an object.")
            name = item.get("name")
            if name is not None and not isinstance(name, str):
                raise ValueError(f"'items[{i}].name' must be a string.")
            price = item.get("price")
            if price is not None:
                if isinstance(price, bool) or not isinstance(price, (int, float)):
                    raise ValueError(f"'items[{i}].price' must be a number.")


def update_field_metadata(existing: dict, merged_result: dict, corrected_fields: set) -> dict:
    """
    Return updated field_metadata_json after a human correction.

    Rules:
    - Fields present in merged_result that are in corrected_fields → source="human", corrected=True.
      Confidence is carried over from the prior metadata entry (preserves any AI confidence).
    - Fields present in merged_result that are NOT in corrected_fields → keep prior metadata
      unchanged, or default to {"source": "ai", "confidence": None, "corrected": False} for
      documents processed before this feature was introduced.
    - Fields absent from merged_result are dropped (field was removed by the patch).
    """
    metadata = {}
    for field in merged_result:
        prior = existing.get(field) or {}
        if field in corrected_fields:
            metadata[field] = {
                "source": "human",
                "confidence": prior.get("confidence"),
                "corrected": True,
            }
        else:
            metadata[field] = prior or {"source": "ai", "confidence": None, "corrected": False}
    return metadata


def compute_diff(original: dict, corrected: dict) -> dict:
    """
    Build a field-level diff of top-level keys between the original AI output
    and the human-corrected result.

    Returns a dict keyed by field name with {"from": <ai_value>, "to": <human_value>}
    for every key whose value differs. Fields present in only one side are included
    with None as the missing side's value.

    Example:
        {"merchant": {"from": "7-Eleven", "to": "7-11"}, "total": {"from": 120.5, "to": 118.0}}
    """
    all_keys = set(original.keys()) | set(corrected.keys())
    return {
        key: {"from": original.get(key), "to": corrected.get(key)}
        for key in all_keys
        if original.get(key) != corrected.get(key)
    }


def _normalize_for_comparison(
    value: Any,
    *,
    case_insensitive: bool,
    empty_as_null: bool,
) -> Any:
    """Return a normalized form of value used only for equality comparison, never for storage."""
    if empty_as_null and value in (None, ""):
        return None
    if isinstance(value, str):
        stripped = value.strip()
        return stripped.lower() if case_insensitive else stripped
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return value


def classify_patch_operations(
    body_fields: dict,
    current: dict,
    *,
    case_insensitive: bool = True,
    empty_as_null: bool = True,
) -> dict[str, str]:
    """
    Classify each field in the incoming PATCH body as 'added', 'updated', or 'unchanged'.

    Values are normalized before comparison so that formatting differences (leading/trailing
    whitespace, case, int/float equivalence, null vs empty string) do not produce false
    'updated' classifications. Original values in storage are never affected.
    """
    ops: dict[str, str] = {}
    for field, value in body_fields.items():
        if field not in current:
            ops[field] = "added"
        else:
            norm_kwargs = {"case_insensitive": case_insensitive, "empty_as_null": empty_as_null}
            norm_new = _normalize_for_comparison(value, **norm_kwargs)
            norm_cur = _normalize_for_comparison(current[field], **norm_kwargs)
            ops[field] = "unchanged" if norm_new == norm_cur else "updated"
    return ops


def compute_changed_fields(before: dict, after: dict) -> list[str]:
    """
    Return sorted list of top-level keys whose values differ between before and after.
    Used exclusively for audit logging — not for business logic.
    """
    all_keys = set(before.keys()) | set(after.keys())
    return sorted(k for k in all_keys if before.get(k) != after.get(k))
