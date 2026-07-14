from __future__ import annotations

from datetime import datetime, timezone
import json
from typing import Any

from sqlalchemy import inspect, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from backend.services.aistockmap_reference import profile_and_themes as aistockmap_profile_and_themes
from backend.services.stock_profile_web_loader import looks_like_mojibake
from backend.services.tpex_industry_reference import classifications_for_stock as tpex_classifications_for_stock


def ensure_company_profile_cache_table(db: Session) -> None:
    db.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS company_profile_cache (
                stock_id TEXT PRIMARY KEY,
                profile_json TEXT NOT NULL,
                themes_json TEXT NOT NULL,
                source_status TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
    )
    db.commit()


def _json_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    try:
        parsed = json.loads(value or "[]")
    except (TypeError, ValueError, json.JSONDecodeError):
        return []
    return parsed if isinstance(parsed, list) else []


def _usable_summary(value: Any, *, minimum: int = 24) -> str:
    summary = " ".join(str(value or "").split()).strip()
    if len(summary) < minimum:
        return ""
    if looks_like_mojibake(summary):
        return ""
    boilerplate = ("歡迎光臨", "official website", "首頁", "home page")
    if any(token.lower() in summary.lower() for token in boilerplate) and len(summary) < 80:
        return ""
    return summary[:700]


def _fallback_summary(name: str, stock_id: str, precise_group: str, industry: str) -> str:
    group = precise_group or industry or "交易所產業分類待補"
    original = f"；交易所原始產業為{industry}" if industry and industry != group else ""
    return (
        f"{name or stock_id}（{stock_id}）目前依公開市場資料歸屬於「{group}」{original}。"
        "公司產品、供應鏈角色與新題材會隨第一方資料覆核逐步補強；未覆核題材不視為已實現營收。"
    )


def _attach_tpex_reference(profile: dict[str, Any], stock_id: str, name: str) -> dict[str, Any]:
    result = dict(profile)
    reference = tpex_classifications_for_stock(stock_id, name)
    rows = list(reference.get("rows") or [])
    if rows:
        result["tpex_reference_classifications"] = rows
        result["tpex_reference_total"] = int(reference.get("total") or len(rows))
        result["tpex_reference_more_count"] = int(reference.get("more_count") or 0)
        result["tpex_reference_verified"] = False
    return result


def _market_theme_rows(
    hot_tags: list[Any],
    curated: list[dict[str, Any]],
    external_reference: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = [dict(item) for item in curated if isinstance(item, dict) and item.get("name")]
    transient_tags = {"技術突破", "爆量放大", "投信布局", "族群共振", "營收高成長", "獲利為正"}

    def theme_key(value: Any) -> str:
        return "".join(str(value or "").lower().split()).replace("／", "").replace("/", "")

    seen = {theme_key(item.get("name")) for item in rows}
    for item in external_reference or []:
        if not isinstance(item, dict) or not item.get("name"):
            continue
        key = theme_key(item.get("name"))
        if not key or key in seen:
            continue
        rows.append(dict(item))
        seen.add(key)
    for raw in hot_tags:
        name = str(raw or "").strip()
        key = theme_key(name)
        if not name or name in transient_tags or key in seen:
            continue
        rows.append(
            {
                "name": name,
                "status": "market_narrative_watch",
                "confidence": 0.45,
                "note": "市場題材觀察標籤；可參與題材動能判讀，但不代表公司已量產、取得訂單或形成重大營收。",
                "sources": [],
            }
        )
        seen.add(key)
    return rows[:12]


def rebuild_company_profile_cache(db: Session) -> dict[str, Any]:
    """Build one profile for every listed stock with explicit source precedence.

    Curated first-party profiles win. Official company-site metadata and existing
    reference summaries are supporting fallbacks.  The user-authorized AI Stock
    Map snapshot is exposed as an explicitly unverified external reference and is
    never promoted into the verified signal path.  Every remaining stock receives
    a taxonomy fallback so individual pages never lose the profile contract.
    """

    from backend.services.industry_taxonomy import load_stock_segments, segment_by_id

    ensure_company_profile_cache_table(db)
    table_names = set(inspect(db.bind).get_table_names())
    profile_rows: dict[str, dict[str, str]] = {}
    if "stock_profile" in table_names:
        for row in db.execute(text("SELECT stock_id, summary, source, updated_at FROM stock_profile")):
            profile_rows[str(row[0])] = {
                "summary": str(row[1] or ""),
                "source": str(row[2] or ""),
                "updated_at": str(row[3] or ""),
            }
    web_rows: dict[str, dict[str, str]] = {}
    if "stock_profile_web" in table_names:
        for row in db.execute(
            text("SELECT stock_id, url, page_title, meta_desc, updated_at FROM stock_profile_web")
        ):
            web_rows[str(row[0])] = {
                "url": str(row[1] or ""),
                "title": str(row[2] or ""),
                "description": str(row[3] or ""),
                "updated_at": str(row[4] or ""),
            }

    theme_rows = db.execute(
        text(
            """
            SELECT b.stock_id, COALESCE(c.name, b.name, ''), COALESCE(b.industry, ''),
                   COALESCE(c.precise_group, b.industry, ''), COALESCE(c.hot_tags, '[]')
            FROM stock_basic b
            LEFT JOIN stock_theme_cache c ON c.stock_id=b.stock_id
            ORDER BY b.stock_id
            """
        )
    ).fetchall()
    curated_stocks = load_stock_segments().get("stocks") or {}
    segment_map = segment_by_id()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    counts = {"curated": 0, "official_website": 0, "reference": 0, "taxonomy_fallback": 0}
    theme_count = 0

    db.execute(text("DELETE FROM company_profile_cache"))
    for stock_id, name, industry, precise_group, raw_tags in theme_rows:
        sid = str(stock_id)
        company_name = str(name or "")
        original_industry = str(industry or "")
        group = str(precise_group or original_industry or "")
        curated_payload = curated_stocks.get(sid) or {}
        reference_profile, reference_themes = aistockmap_profile_and_themes(sid, company_name)
        curated_profile = curated_payload.get("profile") if isinstance(curated_payload, dict) else None
        segments = (curated_payload.get("segments") or []) if isinstance(curated_payload, dict) else []
        products = [
            str((segment_map.get(str(item.get("id") or "")) or {}).get("name") or "")
            for item in segments
            if isinstance(item, dict)
        ]
        products = [item for item in dict.fromkeys(products) if item]
        primary = next((item for item in segments if isinstance(item, dict) and item.get("is_primary")), None)

        if isinstance(curated_profile, dict) and curated_profile.get("summary"):
            profile = dict(curated_profile)
            profile.setdefault("products", products)
            profile.setdefault("positioning", str((primary or {}).get("product_role") or group))
            profile.setdefault("status", "company_confirmed")
            source_status = "curated"
        else:
            web = web_rows.get(sid) or {}
            reference = profile_rows.get(sid) or {}
            web_summary = _usable_summary(web.get("description"))
            reference_summary = _usable_summary(reference.get("summary"), minimum=60)
            if web_summary:
                summary = web_summary
                source_status = "official_website"
                sources = [{"title": web.get("title") or f"{company_name}公司網站", "url": web.get("url"), "type": "company_website"}]
                reviewed_at = str(web.get("updated_at") or "")[:10]
            elif reference_profile.get("summary"):
                summary = str(reference_profile.get("summary") or "")
                source_status = "reference"
                sources = []
                reviewed_at = str(reference_profile.get("reviewed_at") or "")[:10]
            elif reference_summary and reference.get("source") == "yahoo":
                summary = reference_summary
                source_status = "reference"
                sources = []
                reviewed_at = str(reference.get("updated_at") or "")[:10]
            else:
                summary = _fallback_summary(company_name, sid, group, original_industry)
                source_status = "taxonomy_fallback"
                sources = []
                reviewed_at = now[:10]
            profile = {
                "summary": summary,
                "products": products or list(reference_profile.get("products") or []),
                "positioning": str(
                    (primary or {}).get("product_role")
                    or (reference_profile.get("positioning") if source_status == "reference" else "")
                    or group
                    or original_industry
                    or "業務定位待補"
                ),
                "status": source_status,
                "reviewed_at": reviewed_at,
                "sources": [source for source in sources if source.get("url")],
            }
            if source_status == "reference":
                profile.update(
                    {
                        key: value
                        for key, value in reference_profile.items()
                        if key not in {"summary", "products", "positioning", "sources"}
                    }
                )

        # Keep the bulk reference visible even when a curated or official profile
        # wins.  It is rendered in a separate, plainly labelled paragraph.
        if reference_profile.get("summary") and source_status != "reference":
            profile["external_reference_summary"] = str(
                reference_profile.get("reference_summary") or reference_profile.get("summary") or ""
            )
            profile["external_reference_notice"] = str(reference_profile.get("reference_notice") or "")
            profile["external_reference_snapshot"] = str(reference_profile.get("reviewed_at") or "")
            profile["external_reference_classifications"] = list(
                reference_profile.get("reference_classifications") or []
            )
        profile = _attach_tpex_reference(profile, sid, company_name)

        hot_tags = _json_list(raw_tags)
        themes = _market_theme_rows(
            hot_tags,
            curated_payload.get("themes") or [],
            reference_themes,
        )
        theme_count += len(themes)
        counts[source_status] += 1
        db.execute(
            text(
                """
                INSERT INTO company_profile_cache(stock_id, profile_json, themes_json, source_status, updated_at)
                VALUES (:stock_id, :profile_json, :themes_json, :source_status, :updated_at)
                """
            ),
            {
                "stock_id": sid,
                "profile_json": json.dumps(profile, ensure_ascii=False),
                "themes_json": json.dumps(themes, ensure_ascii=False),
                "source_status": source_status,
                "updated_at": now,
            },
        )
    db.commit()
    return {"ok": True, "stocks": len(theme_rows), "themes": theme_count, "sources": counts, "updated_at": now}


def load_company_profile_cache(db: Session) -> dict[str, dict[str, Any]]:
    ensure_company_profile_cache_table(db)
    rows: dict[str, dict[str, Any]] = {}
    for stock_id, profile_json, themes_json, source_status in db.execute(
        text("SELECT stock_id, profile_json, themes_json, source_status FROM company_profile_cache")
    ):
        try:
            profile = json.loads(profile_json or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            profile = {}
        rows[str(stock_id)] = {
            "profile": profile if isinstance(profile, dict) else {},
            "themes": _json_list(themes_json),
            "source_status": str(source_status or "taxonomy_fallback"),
        }
    return rows


def company_profile_for_stock(
    db: Session,
    stock_id: str,
    *,
    name: str = "",
    industry: str = "",
    precise_group: str = "",
) -> dict[str, Any]:
    try:
        row = db.execute(
            text(
                "SELECT profile_json, themes_json, source_status FROM company_profile_cache WHERE stock_id=:sid"
            ),
            {"sid": stock_id},
        ).fetchone()
    except SQLAlchemyError:
        # Older local databases may not have run the refresh stage yet. Create
        # the cache lazily once; the production exporter rebuilds it before the
        # per-stock loop, so the hot path performs only the indexed SELECT.
        db.rollback()
        ensure_company_profile_cache_table(db)
        row = None
    if row:
        try:
            profile = json.loads(row[0] or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            profile = {}
        return {
            "profile": profile if isinstance(profile, dict) else {},
            "themes": _json_list(row[1]),
            "source_status": str(row[2] or "taxonomy_fallback"),
        }
    from backend.services.industry_taxonomy import load_stock_segments

    curated = (load_stock_segments().get("stocks") or {}).get(str(stock_id)) or {}
    curated_profile = curated.get("profile") if isinstance(curated, dict) else None
    if isinstance(curated_profile, dict) and curated_profile.get("summary"):
        profile = dict(curated_profile)
        reference_profile, reference_themes = aistockmap_profile_and_themes(str(stock_id), name)
        if reference_profile.get("summary"):
            profile["external_reference_summary"] = str(
                reference_profile.get("reference_summary") or reference_profile.get("summary") or ""
            )
            profile["external_reference_notice"] = str(reference_profile.get("reference_notice") or "")
            profile["external_reference_snapshot"] = str(reference_profile.get("reviewed_at") or "")
            profile["external_reference_classifications"] = list(
                reference_profile.get("reference_classifications") or []
            )
        profile = _attach_tpex_reference(profile, str(stock_id), name)
        return {
            "profile": profile,
            "themes": _market_theme_rows([], list(curated.get("themes") or []), reference_themes),
            "source_status": "curated",
        }
    reference_profile, reference_themes = aistockmap_profile_and_themes(str(stock_id), name)
    if reference_profile.get("summary"):
        return {
            "profile": _attach_tpex_reference(reference_profile, str(stock_id), name),
            "themes": reference_themes[:12],
            "source_status": "reference",
        }
    return {
        "profile": _attach_tpex_reference({
            "summary": _fallback_summary(name, stock_id, precise_group, industry),
            "products": [],
            "positioning": precise_group or industry or "業務定位待補",
            "status": "taxonomy_fallback",
            "reviewed_at": datetime.now(timezone.utc).date().isoformat(),
            "sources": [],
        }, str(stock_id), name),
        "themes": [],
        "source_status": "taxonomy_fallback",
    }
