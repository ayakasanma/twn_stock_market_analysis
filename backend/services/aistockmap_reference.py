from __future__ import annotations

from functools import lru_cache
import json
from pathlib import Path
from typing import Any


_REFERENCE_FILE = Path(__file__).resolve().parent.parent / "data" / "aistockmap_reference.json"
_NOTICE = "AI Stock Map 離線外部參考，未逐檔覆核；不代表已量產、已獲訂單或已形成營收。"
_SEGMENT_CONFIDENCE = {"高": 0.55, "high": 0.55, "中": 0.45, "medium": 0.45, "低": 0.35, "low": 0.35}
_EXPOSURE_RANK = {"高": 0, "high": 0, "中": 1, "medium": 1, "低": 2, "low": 2}
_SEGMENT_EXCLUSIONS = {
    # Official company material identifies Sigurd as OSAT/test, not a maker of
    # optical transceiver modules.  The broad external topic is too coarse.
    ("6257", "optical_transceiver"),
}


@lru_cache(maxsize=1)
def load_aistockmap_reference() -> dict[str, Any]:
    if not _REFERENCE_FILE.exists():
        return {"stocks": {}, "topics": {}, "policy": {}}
    try:
        payload = json.loads(_REFERENCE_FILE.read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        return {"stocks": {}, "topics": {}, "policy": {}}
    if not isinstance(payload, dict) or not isinstance(payload.get("stocks"), dict):
        return {"stocks": {}, "topics": {}, "policy": {}}
    return payload


def _normalized_company_name(value: Any) -> str:
    name = "".join(str(value or "").split()).rstrip("*")
    for suffix in ("-KY創", "-KY", "-創"):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
            break
    return name


def reference_stock(stock_id: str, current_name: str = "") -> dict[str, Any]:
    row = (load_aistockmap_reference().get("stocks") or {}).get(str(stock_id)) or {}
    if not isinstance(row, dict) or row.get("quarantine"):
        return {}
    if current_name and _normalized_company_name(row.get("name")) != _normalized_company_name(current_name):
        return {}
    return row


def _dedupe(values: list[str]) -> list[str]:
    return list(dict.fromkeys(value for value in values if value))


def profile_and_themes(stock_id: str, current_name: str = "") -> tuple[dict[str, Any], list[dict[str, Any]]]:
    stock = reference_stock(stock_id, current_name)
    if not stock:
        return {}, []
    payload = load_aistockmap_reference()
    snapshot_date = str((payload.get("source") or {}).get("snapshot_date") or "")[:10]
    memberships = [item for item in stock.get("memberships") or [] if isinstance(item, dict)]
    products = _dedupe([str(item.get("topic_name") or "").strip() for item in memberships])
    summary = " ".join(str(stock.get("summary") or "").split()).strip()
    if not summary:
        return {}, []
    profile = {
        "summary": f"【外部參考，未逐檔覆核】{summary}",
        "reference_summary": summary,
        "products": products,
        "positioning": str(stock.get("positioning") or "產業定位待覆核"),
        "status": "external_reference_unverified",
        "reviewed_at": snapshot_date,
        "reference_notice": _NOTICE,
        "reference_source": str((payload.get("source") or {}).get("name") or "AI Stock Map offline snapshot"),
        "reference_verified": False,
        "reference_classifications": [
            {
                "name": str(item.get("topic_name") or ""),
                "exposure": str(item.get("exposure") or ""),
                "roles": [str(value) for value in item.get("role_labels") or [] if value],
            }
            for item in memberships
            if item.get("topic_name")
        ],
        "sources": [],
    }
    # Classifications remain on the profile/map contract, not themes_json, so
    # they cannot accidentally contribute to the strategy theme tilt.
    return profile, []


def segment_candidates(stock_id: str, current_name: str = "") -> list[dict[str, Any]]:
    """Return one best unverified candidate per maintained taxonomy segment."""

    stock = reference_stock(stock_id, current_name)
    if not stock:
        return []
    memberships = [item for item in stock.get("memberships") or [] if isinstance(item, dict)]
    memberships.sort(
        key=lambda item: (
            _EXPOSURE_RANK.get(str(item.get("exposure") or "").lower(), 9),
            str(item.get("topic_id") or ""),
        )
    )
    candidates: dict[str, dict[str, Any]] = {}
    for membership in memberships:
        exposure = str(membership.get("exposure") or "").strip()
        role = "／".join(str(value) for value in membership.get("role_labels") or [] if value)
        topic_name = str(membership.get("topic_name") or "").strip()
        for segment_id in membership.get("segment_ids") or []:
            sid = str(segment_id or "").strip()
            if not sid or sid in candidates or (str(stock_id), sid) in _SEGMENT_EXCLUSIONS:
                continue
            candidates[sid] = {
                "segment_id": sid,
                "product_role": role or topic_name,
                "confidence": _SEGMENT_CONFIDENCE.get(exposure.lower(), 0.4),
                "review_status": "external_unverified",
                "topic_id": str(membership.get("topic_id") or ""),
                "topic_name": topic_name,
                "exposure": exposure,
            }
    return list(candidates.values())


def reference_notice() -> str:
    return _NOTICE
