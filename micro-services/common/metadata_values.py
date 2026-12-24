"""Pure shared metadata definitions; no ORM or service-context dependencies."""
import json
from typing import Any

TARGET_FIELDS = ("dc.description.abstract", "dc.subject", "dc.rights.accessRights",
                 "dc.description.sponsorship", "area_ocde", "area_ods")


def normalize_field_value(val: Any) -> str:
    """Normaliza None/[]/espacios/separadores de listas para comparar DSpace-CRIS vs FieldProposal."""
    if val is None:
        return ""
    if isinstance(val, (list, tuple)):
        parts = [normalize_field_value(x) for x in val if x is not None]
        parts = [x for x in parts if x]
        return " || ".join(sorted(parts))
    s = str(val).strip()
    if not s or s.lower() in ("none", "null", "[]", "no disponible", "sin resumen", "[no abstract available]", "undefined"):
        return ""
    if s.startswith("["):
        try:
            return normalize_field_value(json.loads(s))
        except (ValueError, TypeError):
            pass
    if "||" in s:
        parts = [p.strip() for p in s.split("||") if p.strip()]
        return " || ".join(sorted(parts))
    return s
