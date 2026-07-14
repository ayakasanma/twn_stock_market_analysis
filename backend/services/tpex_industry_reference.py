from __future__ import annotations

from functools import lru_cache
import json
from pathlib import Path
from typing import Any


_REFERENCE_FILE = Path(__file__).resolve().parent.parent / "data" / "tpex_industry_reference.json"


def _normalized_company_name(value: Any) -> str:
    name = "".join(str(value or "").split()).rstrip("*")
    for suffix in ("-KY創", "-KY", "-創"):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
            break
    return name


@lru_cache(maxsize=1)
def load_tpex_industry_reference() -> dict[str, Any]:
    if not _REFERENCE_FILE.exists():
        return {"stocks": {}, "industries": {}, "policy": {}}
    try:
        payload = json.loads(_REFERENCE_FILE.read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        return {"stocks": {}, "industries": {}, "policy": {}}
    if not isinstance(payload, dict) or not isinstance(payload.get("stocks"), dict):
        return {"stocks": {}, "industries": {}, "policy": {}}
    return payload


def classifications_for_stock(
    stock_id: str,
    current_name: str = "",
    *,
    display_limit: int = 12,
) -> dict[str, Any]:
    payload = load_tpex_industry_reference()
    stock = (payload.get("stocks") or {}).get(str(stock_id)) or {}
    if not isinstance(stock, dict):
        return {"rows": [], "total": 0}
    if current_name and _normalized_company_name(stock.get("name")) != _normalized_company_name(current_name):
        return {"rows": [], "total": 0, "quarantined": "stock_name_conflict"}
    industries = payload.get("industries") or {}
    rows: list[dict[str, Any]] = []
    for code in stock.get("classification_codes") or []:
        industry = industries.get(str(code)) or {}
        if not industry:
            continue
        rows.append(
            {
                "code": str(code),
                "name": str(industry.get("name") or code),
                "level": int(industry.get("level") or 0),
                "path_label": str(industry.get("path_label") or industry.get("name") or code),
                "verified": False,
            }
        )
    rows.sort(key=lambda item: (-item["level"], item["path_label"], item["code"]))
    return {
        "rows": rows[: max(0, int(display_limit))],
        "total": len(rows),
        "more_count": max(0, len(rows) - max(0, int(display_limit))),
        "source_kind": "user_supplied_offline_snapshot",
        "verified": False,
    }
