from __future__ import annotations

import json
import statistics
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any

from sqlalchemy import inspect, text
from sqlalchemy.orm import Session

from backend.services.aistockmap_reference import (
    load_aistockmap_reference,
    segment_candidates as aistockmap_segment_candidates,
)
from backend.services.stock_theme import _GROUP_KEYWORDS, _keyword_group_from_text
from backend.services.industry_sources import is_forbidden_automation_source, source_policy_summary


_CHAIN_FILE = Path(__file__).resolve().parent.parent / "data" / "industry_chain.json"
_SEGMENTS_FILE = Path(__file__).resolve().parent.parent / "data" / "stock_segments.json"
_BOTTLENECK_FILE = Path(__file__).resolve().parent.parent / "data" / "bottleneck_profiles.json"
_FALLBACK_EXCLUDED_STOCK_IDS = {"2412", "3045", "4904"}


@lru_cache(maxsize=1)
def load_industry_chain() -> dict[str, Any]:
    if not _CHAIN_FILE.exists():
        return {"segments": []}
    try:
        payload = json.loads(_CHAIN_FILE.read_text(encoding="utf-8"))
        bottleneck_payload: dict[str, Any] = {}
        if _BOTTLENECK_FILE.exists():
            bottleneck_payload = json.loads(_BOTTLENECK_FILE.read_text(encoding="utf-8"))
        profiles = bottleneck_payload.get("profiles") or {}
        for segment in payload.get("segments") or []:
            profile = profiles.get(str(segment.get("id") or "")) or {}
            if not profile:
                continue
            if profile.get("factors"):
                segment["bottleneck_factors"] = dict(profile["factors"])
            segment["bottleneck_reviewed_at"] = profile.get("reviewed_at") or segment.get("bottleneck_reviewed_at")
            segment["bottleneck_review_confidence"] = profile.get("review_confidence")
            segment["bottleneck_evidence"] = list(profile.get("evidence") or [])
            segment["bottleneck_method"] = str((bottleneck_payload.get("method") or {}).get("id") or "")
        payload["bottleneck_method"] = bottleneck_payload.get("method") or {}
        payload["bottleneck_profile_version"] = int(bottleneck_payload.get("version") or 0)
        return payload
    except Exception:
        return {"segments": []}


@lru_cache(maxsize=1)
def load_stock_segments() -> dict[str, Any]:
    if not _SEGMENTS_FILE.exists():
        return {"stocks": {}}
    try:
        return json.loads(_SEGMENTS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"stocks": {}}


@lru_cache(maxsize=1)
def segment_by_id() -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for seg in load_industry_chain().get("segments") or []:
        sid = str(seg.get("id") or "").strip()
        if sid:
            out[sid] = seg
    return out


@lru_cache(maxsize=1)
def alias_to_segment_id() -> dict[str, str]:
    mapping: dict[str, str] = {}
    for seg_id, seg in segment_by_id().items():
        mapping[str(seg.get("name") or "").strip()] = seg_id
        for alias in seg.get("aliases") or []:
            mapping[str(alias).strip()] = seg_id
    return mapping


def ensure_stock_segment_map_table(db: Session) -> None:
    db.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS stock_segment_map (
              stock_id TEXT NOT NULL,
              segment_id TEXT NOT NULL,
              is_primary INTEGER NOT NULL DEFAULT 0,
              source TEXT,
              product_role TEXT,
              confidence REAL,
              review_status TEXT,
              sources_json TEXT,
              updated_at TEXT,
              PRIMARY KEY (stock_id, segment_id)
            )
            """
        )
    )
    existing = {str(col["name"]) for col in inspect(db.bind).get_columns("stock_segment_map")}
    for name, typ in [
        ("product_role", "TEXT"),
        ("confidence", "REAL"),
        ("review_status", "TEXT"),
        ("sources_json", "TEXT"),
    ]:
        if name not in existing:
            db.execute(text(f"ALTER TABLE stock_segment_map ADD COLUMN {name} {typ}"))


def industry_topics() -> list[dict[str, Any]]:
    return [
        dict(item)
        for item in (load_industry_chain().get("topics") or [])
        if item.get("id") and item.get("name")
    ]


@lru_cache(maxsize=1)
def _normalized_relations_cached() -> tuple[dict[str, Any], ...]:
    relations: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()

    def add(
        source_id: Any,
        target_id: Any,
        relation_type: str = "input_to",
        *,
        confidence: Any = 0.9,
        review_status: Any = "curated_structure",
    ) -> None:
        source = str(source_id or "").strip()
        target = str(target_id or "").strip()
        key = (source, target, relation_type)
        if not source or not target or source == target or key in seen:
            return
        if source not in segment_by_id() or target not in segment_by_id():
            return
        seen.add(key)
        relations.append(
            {
                "id": f"{source}__{target}__{relation_type}",
                "source": source,
                "target": target,
                "type": relation_type,
                "confidence": float(confidence or 0.9),
                "review_status": str(review_status or "curated_structure"),
            }
        )

    explicit = load_industry_chain().get("relations") or []
    for row in explicit:
        add(
            row.get("source"),
            row.get("target"),
            str(row.get("type") or "input_to"),
            confidence=row.get("confidence", 0.9),
            review_status=row.get("review_status", "curated_structure"),
        )
    if explicit:
        return tuple(relations)
    for segment_id, segment in segment_by_id().items():
        for target_id in segment.get("downstream") or []:
            add(segment_id, target_id)
        for source_id in segment.get("upstream") or []:
            add(source_id, segment_id)
    return tuple(relations)


def normalized_relations() -> list[dict[str, Any]]:
    return [dict(row) for row in _normalized_relations_cached()]


@lru_cache(maxsize=512)
def _relation_paths_to_cached(segment_id: str, max_hops: int = 2) -> tuple[tuple[str, ...], ...]:
    incoming: dict[str, list[str]] = {}
    for relation in _normalized_relations_cached():
        incoming.setdefault(str(relation["target"]), []).append(str(relation["source"]))
    paths: list[tuple[str, ...]] = []
    frontier: list[tuple[str, ...]] = [(str(segment_id),)]
    for _ in range(max(1, max_hops)):
        next_frontier: list[tuple[str, ...]] = []
        for path in frontier:
            for source in incoming.get(path[0], []):
                candidate = (source, *path)
                paths.append(candidate)
                next_frontier.append(candidate)
        frontier = next_frontier
    return tuple(paths)


def relation_paths_to(segment_id: str, max_hops: int = 2) -> list[list[str]]:
    return [list(path) for path in _relation_paths_to_cached(str(segment_id), int(max_hops))]


def _keyword_segment_id(precise_group: str, stock_name: str = "", industry: str = "") -> str | None:
    text_blob = f"{precise_group} {stock_name} {industry}"
    alias_map = alias_to_segment_id()
    for alias, seg_id in alias_map.items():
        if alias and alias in text_blob:
            return seg_id
    grp = _keyword_group_from_text(text_blob)
    if grp and grp in alias_map:
        return alias_map[grp]
    for kw, grp in _GROUP_KEYWORDS:
        if grp in alias_map and kw.upper() in text_blob.upper():
            return alias_map[grp]
    return None


def build_stock_segment_map(db: Session) -> dict[str, Any]:
    ensure_stock_segment_map_table(db)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    curated = load_stock_segments().get("stocks") or {}
    rows: list[dict[str, Any]] = []
    curated_count = 0
    reference_count = 0
    reference_stock_ids: set[str] = set()
    fallback_count = 0

    for stock_id, payload in curated.items():
        sid = str(stock_id or "").strip()
        if not sid:
            continue
        for item in payload.get("segments") or []:
            seg_id = str(item.get("id") or "").strip()
            if not seg_id or seg_id not in segment_by_id():
                continue
            rows.append(
                {
                    "stock_id": sid,
                    "segment_id": seg_id,
                    "is_primary": 1 if item.get("is_primary") else 0,
                    "source": "curated",
                    "product_role": str(item.get("product_role") or ""),
                    "confidence": float(item.get("confidence") or 0.65),
                    "review_status": str(item.get("review_status") or "needs_primary_evidence"),
                    "sources_json": json.dumps(item.get("sources") or [], ensure_ascii=False),
                    "updated_at": now,
                }
            )
            curated_count += 1

    theme_rows = db.execute(
        text("SELECT stock_id, name, industry, precise_group FROM stock_theme_cache")
    ).fetchall()
    existing_pairs = {(r["stock_id"], r["segment_id"]) for r in rows} if rows else set()
    curated_stock_ids = {r["stock_id"] for r in rows if r["source"] == "curated"}
    theme_stock_ids = {str(row[0] or "").strip() for row in theme_rows}
    theme_names = {str(row[0] or "").strip(): str(row[1] or "") for row in theme_rows}
    for sid, name, industry, grp in theme_rows:
        sid_s = str(sid or "").strip()
        if not sid_s or sid_s in _FALLBACK_EXCLUDED_STOCK_IDS:
            continue
        if sid_s in curated_stock_ids:
            continue
        seg_id = _keyword_segment_id(str(grp or ""), str(name or ""), str(industry or ""))
        if not seg_id:
            continue
        key = (sid_s, seg_id)
        if key in existing_pairs:
            continue
        rows.append(
            {
                "stock_id": sid_s,
                "segment_id": seg_id,
                "is_primary": 1,
                "source": "keyword_fallback",
                "product_role": "",
                "confidence": 0.35,
                "review_status": "automatic_unverified",
                "sources_json": "[]",
                "updated_at": now,
            }
        )
        existing_pairs.add(key)
        fallback_count += 1

    # External candidates are appended only for stocks without curated rows.
    # They are never core-primary: the current taxonomy/keyword row remains the
    # formal primary, while an otherwise unmapped stock keeps no formal primary
    # until evidence is curated.  Curated stocks still expose the external
    # classifications in company_profile, without polluting stock_segment_map.
    reference_stocks = load_aistockmap_reference().get("stocks") or {}
    reference_ids = (
        theme_stock_ids.intersection(reference_stocks)
        - _FALLBACK_EXCLUDED_STOCK_IDS
        - curated_stock_ids
    )
    for sid_s in sorted(reference_ids):
        candidates = aistockmap_segment_candidates(sid_s, theme_names.get(sid_s, ""))
        for candidate in candidates:
            seg_id = str(candidate.get("segment_id") or "").strip()
            key = (sid_s, seg_id)
            if not seg_id or seg_id not in segment_by_id() or key in existing_pairs:
                continue
            rows.append(
                {
                    "stock_id": sid_s,
                    "segment_id": seg_id,
                    "is_primary": 0,
                    "source": "aistockmap_reference",
                    "product_role": str(candidate.get("product_role") or ""),
                    "confidence": min(0.55, float(candidate.get("confidence") or 0.4)),
                    "review_status": "external_unverified",
                    # Keep empty so evidence-coverage consumers cannot mistake
                    # an offline reference label for a cited primary source.
                    "sources_json": "[]",
                    "updated_at": now,
                }
            )
            existing_pairs.add(key)
            reference_count += 1
            reference_stock_ids.add(sid_s)

    db.execute(text("DELETE FROM stock_segment_map"))
    if rows:
        db.execute(
            text(
                """
                INSERT INTO stock_segment_map(
                  stock_id, segment_id, is_primary, source, product_role,
                  confidence, review_status, sources_json, updated_at
                )
                VALUES (
                  :stock_id, :segment_id, :is_primary, :source, :product_role,
                  :confidence, :review_status, :sources_json, :updated_at
                )
                """
            ),
            rows,
        )
    db.commit()
    sync_precise_group_from_primary(db)
    return {
        "ok": True,
        "rows": len(rows),
        "curated_rows": curated_count,
        "reference_rows": reference_count,
        "reference_stocks": len(reference_stock_ids),
        "fallback_rows": fallback_count,
        "updated_at": now,
    }


def sync_precise_group_from_primary(db: Session) -> int:
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    seg_map = segment_by_id()
    rows = db.execute(
        text(
            """
            SELECT m.stock_id, m.segment_id, m.source
            FROM stock_segment_map m
            WHERE m.is_primary=1
            """
        )
    ).fetchall()
    changed = 0
    for stock_id, segment_id, source in rows:
        # External offline candidates are visible in the industry map, but must
        # not rewrite stock_theme_cache.precise_group.  That field feeds peer
        # valuation and screening breadth, which are verified production paths.
        if str(source or "") == "aistockmap_reference":
            continue
        seg = seg_map.get(str(segment_id or ""), {})
        group_name = str(seg.get("name") or segment_id or "").strip()
        if not group_name:
            continue
        where_clause = (
            "stock_id=:sid AND COALESCE(precise_group, '')<>:grp"
            if str(source or "") == "curated"
            else (
                "stock_id=:sid AND COALESCE(precise_group, '')<>:grp "
                "AND (precise_group IS NULL OR precise_group='' "
                "OR precise_group LIKE '%-其他' OR precise_group LIKE '%-綜合')"
            )
        )
        result = db.execute(
            text(
                f"""
                UPDATE stock_theme_cache
                SET precise_group=:grp, updated_at=:ts
                WHERE {where_clause}
                """
            ),
            {"grp": group_name, "ts": now, "sid": str(stock_id)},
        )
        changed += int(result.rowcount or 0)
    db.commit()
    return changed


def get_stock_segments(
    db: Session,
    stock_id: str,
    *,
    ensure_schema: bool = True,
) -> list[dict[str, Any]]:
    if ensure_schema:
        ensure_stock_segment_map_table(db)
    seg_map = segment_by_id()
    rows = db.execute(
        text(
            """
            SELECT segment_id, is_primary, source, product_role, confidence,
                   review_status, sources_json
            FROM stock_segment_map
            WHERE stock_id=:sid
            ORDER BY is_primary DESC, segment_id
            """
        ),
        {"sid": stock_id},
    ).fetchall()
    out: list[dict[str, Any]] = []
    for segment_id, is_primary, source, product_role, confidence, review_status, sources_json in rows:
        seg = seg_map.get(str(segment_id or ""), {})
        try:
            sources = json.loads(sources_json or "[]")
        except Exception:
            sources = []
        out.append(
            {
                "id": str(segment_id),
                "name": str(seg.get("name") or segment_id),
                "is_primary": bool(is_primary),
                "stage": str(seg.get("stage") or ""),
                "pricing_power": str(seg.get("pricing_power") or ""),
                "pricing_power_level": str(seg.get("pricing_power_level") or "medium"),
                "pricing_logic": str(seg.get("pricing_logic") or ""),
                "source": str(source or ""),
                "product_role": str(product_role or ""),
                "confidence": float(confidence or 0),
                "review_status": str(review_status or ""),
                "sources": sources if isinstance(sources, list) else [],
            }
        )
    return out


def segment_membership_is_display_only(segment: dict[str, Any]) -> bool:
    """Return whether a membership may be shown but must not drive signals."""

    return (
        str(segment.get("source") or "") == "aistockmap_reference"
        or str(segment.get("review_status") or "") == "external_unverified"
    )


def get_segment_stocks(
    db: Session,
    segment_ids: list[str],
    *,
    exclude_stock_id: str = "",
    limit: int = 12,
    curated_only: bool = False,
    ensure_schema: bool = True,
) -> list[dict[str, Any]]:
    if not segment_ids:
        return []
    if ensure_schema:
        ensure_stock_segment_map_table(db)
    # Round-robin across segments so one dense segment (e.g. PCB) cannot
    # crowd out thinner but more relevant upstream/downstream peers (e.g. CCL).
    per_seg = max(3, (limit + len(segment_ids) - 1) // len(segment_ids))
    source_filter = "AND m.source='curated'" if curated_only else ""
    seg_map = segment_by_id()
    buckets: list[list[dict[str, Any]]] = []
    for seg_id in segment_ids:
        rows = db.execute(
            text(
                f"""
                SELECT m.stock_id, COALESCE(c.name, b.name, '') AS name,
                       m.segment_id, COALESCE(k.volume, 0) AS volume, m.source
                FROM stock_segment_map m
                LEFT JOIN stock_theme_cache c ON c.stock_id=m.stock_id
                LEFT JOIN stock_basic b ON b.stock_id=m.stock_id
                LEFT JOIN kline_technical k
                  ON k.stock_id=m.stock_id
                 AND k.date=(SELECT MAX(date) FROM kline_technical WHERE stock_id=m.stock_id)
                WHERE m.segment_id=:sid
                  AND m.stock_id<>:exclude
                  {source_filter}
                ORDER BY CASE WHEN m.source='curated' THEN 0 ELSE 1 END, volume DESC, m.stock_id
                LIMIT :lim
                """
            ),
            {"sid": seg_id, "exclude": exclude_stock_id, "lim": per_seg},
        ).fetchall()
        buckets.append(
            [
                {
                    "stock_id": str(row[0]),
                    "name": str(row[1] or ""),
                    "segment_id": str(row[2]),
                    "segment_name": str(seg_map.get(str(row[2]), {}).get("name") or row[2]),
                    "source": str(row[4] or ""),
                }
                for row in rows
            ]
        )
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    idx = 0
    while len(out) < limit and any(buckets):
        progressed = False
        for bucket in buckets:
            if idx < len(bucket):
                item = bucket[idx]
                if item["stock_id"] not in seen:
                    seen.add(item["stock_id"])
                    out.append(item)
                    progressed = True
                    if len(out) >= limit:
                        break
        if not progressed:
            break
        idx += 1
    return out


def segment_capital_flows(db: Session, days: int = 5) -> dict[str, dict[str, Any]]:
    """Aggregate recent institutional net buying and turnover by curated segment."""
    inspector = inspect(db.bind)
    if not inspector.has_table("kline_technical") or not inspector.has_table("institutional_daily"):
        return {}

    coverage_rows = db.execute(
        text(
            """
            SELECT date, COUNT(DISTINCT stock_id) AS stock_count
            FROM kline_technical
            GROUP BY date
            ORDER BY date DESC
            LIMIT 30
            """
        )
    ).fetchall()
    max_coverage = max([int(row[1] or 0) for row in coverage_rows] or [0])
    min_coverage = max(1, int(max_coverage * 0.7))
    dates = [str(row[0]) for row in coverage_rows if row and row[0] and int(row[1] or 0) >= min_coverage][
        : max(1, min(int(days), 20))
    ]
    if not dates:
        return {}

    daily_rows = db.execute(
        text(
            """
            WITH recent_dates AS (
              SELECT date FROM (
                SELECT date, COUNT(DISTINCT stock_id) AS stock_count
                FROM kline_technical
                GROUP BY date
                ORDER BY date DESC
                LIMIT 30
              )
              WHERE stock_count >= :min_coverage
              ORDER BY date DESC
              LIMIT :days
            ), daily_inst AS (
              SELECT date, stock_id, SUM(COALESCE(buy, 0) - COALESCE(sell, 0)) AS net_shares
              FROM institutional_daily
              WHERE date IN (SELECT date FROM recent_dates)
              GROUP BY date, stock_id
            )
            SELECT k.stock_id, k.date, k.close, k.volume, COALESCE(i.net_shares, 0) AS net_shares
            FROM kline_technical k
            JOIN recent_dates d ON d.date=k.date
            LEFT JOIN daily_inst i ON i.date=k.date AND i.stock_id=k.stock_id
            WHERE k.close IS NOT NULL
            """
        ),
        {"days": len(dates), "min_coverage": min_coverage},
    ).fetchall()
    history_rows = db.execute(
        text(
            """
            SELECT stock_id, volume FROM (
              SELECT k.stock_id, k.volume,
                     ROW_NUMBER() OVER (PARTITION BY k.stock_id ORDER BY k.date DESC) AS row_n
              FROM kline_technical k
              WHERE k.stock_id IN (
                SELECT DISTINCT stock_id FROM stock_segment_map
                WHERE source='curated' AND confidence >= 0.8
                  AND review_status LIKE 'verified%'
                  AND COALESCE(sources_json, '[]') NOT IN ('', '[]')
              )
            )
            WHERE row_n <= 90 AND volume > 0
            """
        )
    ).fetchall()
    volume_history: dict[str, list[float]] = {}
    for stock_id, volume in history_rows:
        volume_history.setdefault(str(stock_id), []).append(float(volume or 0))
    volume_baseline = {
        stock_id: float(statistics.median(values))
        for stock_id, values in volume_history.items()
        if values
    }

    stock_flow: dict[str, dict[str, Any]] = {}
    for stock_id, _row_date, close, volume, net_shares in daily_rows:
        sid = str(stock_id)
        close_value = float(close or 0)
        volume_lots = float(volume or 0)
        baseline = volume_baseline.get(sid, 0)
        if baseline > 0 and volume_lots / baseline >= 300:
            scaled_ratio = (volume_lots / 1000.0) / baseline
            if 0.05 <= scaled_ratio <= 20:
                volume_lots /= 1000.0
        item = stock_flow.setdefault(
            sid,
            {"net_million": 0.0, "turnover_million": 0.0, "positive_days": 0, "negative_days": 0},
        )
        net_value = float(net_shares or 0)
        item["net_million"] += net_value * close_value / 1_000_000.0
        item["turnover_million"] += volume_lots * 1000.0 * close_value / 1_000_000.0
        item["positive_days"] += 1 if net_value > 0 else 0
        item["negative_days"] += 1 if net_value < 0 else 0
    memberships = db.execute(
        text(
            """
            SELECT segment_id, stock_id
            FROM stock_segment_map
            WHERE source='curated' AND confidence >= 0.8
              AND review_status LIKE 'verified%'
              AND COALESCE(sources_json, '[]') NOT IN ('', '[]')
            """
        )
    ).fetchall()
    grouped: dict[str, list[dict[str, Any]]] = {}
    for segment_id, stock_id in memberships:
        flow = stock_flow.get(str(stock_id))
        if flow is not None:
            grouped.setdefault(str(segment_id), []).append(flow)

    result: dict[str, dict[str, Any]] = {}
    for segment_id, rows in grouped.items():
        net_million = sum(float(row["net_million"]) for row in rows)
        turnover_million = sum(float(row["turnover_million"]) for row in rows)
        result[segment_id] = {
            "as_of": dates[0],
            "days": len(dates),
            "institutional_net_million": round(net_million, 1),
            "turnover_million": round(turnover_million, 1),
            "flow_intensity_pct": round(net_million / turnover_million * 100, 3) if turnover_million > 0 else None,
            "positive_stock_count": sum(1 for row in rows if float(row["net_million"]) > 0),
            "negative_stock_count": sum(1 for row in rows if float(row["net_million"]) < 0),
            "stock_count_with_data": len(rows),
            "data_status": "ok" if rows else "insufficient",
        }
    return result


def _add_capital_heat_scores(segments: list[dict[str, Any]]) -> None:
    flows = [segment.get("capital_flow") or {} for segment in segments]
    max_net = max([abs(float(row.get("institutional_net_million") or 0)) for row in flows] or [1.0]) or 1.0
    max_intensity = max([abs(float(row.get("flow_intensity_pct") or 0)) for row in flows] or [1.0]) or 1.0
    max_momentum = max(
        [abs(float((segment.get("metrics") or {}).get("tw_momentum_20d") or 0)) for segment in segments] or [1.0]
    ) or 1.0
    for segment in segments:
        flow = segment.get("capital_flow") or {}
        if flow.get("data_status") != "ok":
            flow["heat_score"] = None
            continue
        net_component = float(flow.get("institutional_net_million") or 0) / max_net
        intensity_component = float(flow.get("flow_intensity_pct") or 0) / max_intensity
        momentum_component = float((segment.get("metrics") or {}).get("tw_momentum_20d") or 0) / max_momentum
        flow["heat_score"] = round(max(-100.0, min(100.0, 70 * net_component + 20 * intensity_component + 10 * momentum_component)), 1)


_UNVERIFIED_PROSE_TOKENS = (
    "外部參考",
    "未逐檔覆核",
    "未覆核",
    "待覆核",
    "待補證據",
    "外部候選",
)
_INDUSTRY_MAP_DISPLAY_MIN_CONFIDENCE = 0.7


def _has_unverified_prose(value: Any) -> bool:
    text_value = str(value or "")
    return any(token in text_value for token in _UNVERIFIED_PROSE_TOKENS)


def _valid_source_items(sources: Any) -> list[dict[str, Any]]:
    if not isinstance(sources, list):
        return []
    out: list[dict[str, Any]] = []
    for item in sources:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        lower = url.lower()
        if (lower.startswith("https://") or lower.startswith("http://")) and len(url) > len("http://") and "://" in url:
            scheme_end = url.index("://") + 3
            if url[scheme_end:].strip():
                cleaned = dict(item)
                cleaned["url"] = url
                out.append(cleaned)
    return out


def _is_verified_industry_map_member(
    source: Any,
    confidence: Any,
    review_status: Any,
    sources: Any,
) -> bool:
    try:
        conf = float(confidence or 0)
    except (TypeError, ValueError):
        conf = 0.0
    return (
        str(source or "") == "curated"
        and conf >= _INDUSTRY_MAP_DISPLAY_MIN_CONFIDENCE
        and str(review_status or "").startswith("verified")
        and bool(_valid_source_items(sources))
    )


def _project_industry_map_profile(
    profile: Any,
    source_status: str,
    product_role: str,
) -> dict[str, Any]:
    raw_profile = profile if isinstance(profile, dict) else {}
    projected: dict[str, Any] = {
        key: value
        for key, value in raw_profile.items()
        if not str(key).startswith(("external_reference_", "tpex_reference_", "reference_"))
    }
    clean_role = str(product_role or "").strip()
    if _has_unverified_prose(clean_role):
        clean_role = ""
    trusted_profile = source_status in {"curated", "official_website"}

    raw_summary = str(projected.get("summary") or "").strip()
    if trusted_profile and raw_summary and not _has_unverified_prose(raw_summary):
        projected["summary"] = raw_summary
    else:
        projected["summary"] = clean_role

    raw_positioning = str(projected.get("positioning") or "").strip()
    if (
        trusted_profile
        and raw_positioning
        and raw_positioning != "業務定位待補"
        and not _has_unverified_prose(raw_positioning)
    ):
        projected["positioning"] = raw_positioning
    else:
        projected["positioning"] = clean_role

    if isinstance(projected.get("products"), list):
        if trusted_profile:
            projected["products"] = [
                str(item).strip()
                for item in projected["products"]
                if str(item or "").strip() and not _has_unverified_prose(item)
            ]
        else:
            projected["products"] = []

    projected["sources"] = _valid_source_items(projected.get("sources")) if trusted_profile else []
    if not trusted_profile and str(projected.get("status") or "") == "external_reference_unverified":
        projected["status"] = source_status
    return projected


def _project_industry_map_themes(themes: Any) -> list[dict[str, Any]]:
    if not isinstance(themes, list):
        return []
    out: list[dict[str, Any]] = []
    for theme in themes:
        if not isinstance(theme, dict):
            continue
        name = str(theme.get("name") or "").strip()
        status = str(theme.get("status") or "").strip()
        source_kind = str(theme.get("source_kind") or "").strip()
        if not name or status == "market_narrative_watch" or source_kind == "user_supplied_offline_snapshot":
            continue
        valid_sources = _valid_source_items(theme.get("sources"))
        if not valid_sources:
            continue
        item = dict(theme)
        item["sources"] = valid_sources
        out.append(item)
    return out


def supply_chain_map_payload(db: Session) -> dict[str, Any]:
    ensure_stock_segment_map_table(db)
    seg_map = segment_by_id()
    counts = db.execute(
        text(
            """
            SELECT segment_id, COUNT(DISTINCT stock_id) AS stock_n
            FROM stock_segment_map
            GROUP BY segment_id
            """
        )
    ).fetchall()
    count_map = {str(r[0]): int(r[1] or 0) for r in counts}
    curated_counts = db.execute(
        text(
            """
            SELECT segment_id, COUNT(DISTINCT stock_id) AS stock_n
            FROM stock_segment_map
            WHERE source='curated'
            GROUP BY segment_id
            """
        )
    ).fetchall()
    curated_count_map = {str(r[0]): int(r[1] or 0) for r in curated_counts}
    verified_counts = db.execute(
        text(
            """
            SELECT segment_id, COUNT(DISTINCT stock_id) AS stock_n
            FROM stock_segment_map
            WHERE source='curated' AND confidence >= 0.8
              AND review_status LIKE 'verified%'
              AND COALESCE(sources_json, '[]') NOT IN ('', '[]')
            GROUP BY segment_id
            """
        )
    ).fetchall()
    verified_count_map = {str(r[0]): int(r[1] or 0) for r in verified_counts}
    from backend.services.price_transmission import (
        compute_segment_chokepoint,
        ensure_transmission_tables,
        latest_industry_events,
        latest_segment_observation,
        latest_segment_signal,
    )

    ensure_transmission_tables(db)
    membership_rows = db.execute(
        text(
            """
            SELECT m.segment_id, m.stock_id, COALESCE(c.name, b.name, '') AS name,
                   m.is_primary, m.product_role, m.confidence, m.review_status, m.source,
                   m.sources_json
            FROM stock_segment_map m
            LEFT JOIN stock_theme_cache c ON c.stock_id=m.stock_id
            LEFT JOIN stock_basic b ON b.stock_id=m.stock_id
            ORDER BY m.segment_id, m.is_primary DESC, m.stock_id
            """
        )
    ).fetchall()
    from backend.services.company_profile import load_company_profile_cache

    company_profiles = load_company_profile_cache(db)
    members: dict[str, list[dict[str, Any]]] = {}
    for row in membership_rows:
        seg_id = str(row[0])
        if bool((seg_map.get(seg_id) or {}).get("is_abstract")):
            continue
        stock_id = str(row[1])
        product_role = str(row[4] or "")
        confidence = float(row[5] or 0)
        review_status = str(row[6] or "")
        source = str(row[7] or "")
        try:
            raw_sources = json.loads(row[8] or "[]")
        except Exception:
            raw_sources = []
        valid_sources = _valid_source_items(raw_sources)
        if not _is_verified_industry_map_member(source, confidence, review_status, valid_sources):
            continue
        company = company_profiles.get(stock_id) or {}
        profile_source_status = str(company.get("source_status") or "taxonomy_fallback")
        projected_profile = _project_industry_map_profile(
            company.get("profile") or {},
            profile_source_status,
            product_role,
        )
        projected_themes = _project_industry_map_themes(company.get("themes") or [])
        members.setdefault(seg_id, []).append(
            {
                "stock_id": stock_id,
                "name": str(row[2] or ""),
                "is_primary": bool(row[3]),
                "product_role": product_role,
                "confidence": confidence,
                "review_status": review_status,
                "source": source,
                "sources": valid_sources,
                "profile": projected_profile,
                "themes": projected_themes,
                "profile_source_status": profile_source_status,
            }
        )
    capital_flows = segment_capital_flows(db, days=5)
    segments: list[dict[str, Any]] = []
    for seg_id, seg in seg_map.items():
        segment_members = members.get(seg_id, [])
        evidence_count = sum(1 for item in segment_members if _valid_source_items(item.get("sources")))
        segments.append(
            {
                "id": seg_id,
                "name": seg.get("name"),
                "stage": seg.get("stage"),
                "family": seg.get("family") or "",
                "business_model": seg.get("business_model") or "",
                "is_abstract": bool(seg.get("is_abstract")),
                "upstream": seg.get("upstream") or [],
                "downstream": seg.get("downstream") or [],
                "pricing_power": seg.get("pricing_power"),
                "pricing_power_level": seg.get("pricing_power_level") or "medium",
                "pricing_logic": seg.get("pricing_logic") or "",
                "chokepoint_notes": seg.get("chokepoint_notes") or "",
                "topic_ids": seg.get("topic_ids") or [],
                "stock_count": len(segment_members),
                "display_stock_count": len(segment_members),
                "mapped_stock_count": count_map.get(seg_id, 0),
                "curated_stock_count": curated_count_map.get(seg_id, 0),
                "verified_stock_count": verified_count_map.get(seg_id, 0),
                "candidate_stock_count": max(0, count_map.get(seg_id, 0) - curated_count_map.get(seg_id, 0)),
                "unverified_stock_count": max(0, count_map.get(seg_id, 0) - verified_count_map.get(seg_id, 0)),
                "stocks": segment_members,
                "evidence_coverage": {
                    "verified": evidence_count,
                    "total": len(segment_members),
                    "ratio": round(evidence_count / len(segment_members), 3) if segment_members else None,
                },
                "leaders": seg.get("leaders") or [],
                "metrics": latest_segment_observation(db, seg_id, ensure_schema=False),
                "capital_flow": capital_flows.get(seg_id, {"days": 5, "data_status": "insufficient", "heat_score": None}),
                "signal": latest_segment_signal(db, seg_id, ensure_schema=False),
                "chokepoint": compute_segment_chokepoint(db, seg_id, assume_schema_ready=True),
                "events": latest_industry_events(db, seg_id, limit=4, ensure_schema=False),
            }
        )
    _add_capital_heat_scores(segments)
    segments.sort(key=lambda x: (-int(x.get("stock_count") or 0), str(x.get("name") or "")))
    return {
        "version": max(2, int(load_industry_chain().get("version", 1) or 1)),
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "segment_count": len(segments),
        "topics": industry_topics(),
        "relations": normalized_relations(),
        "segments": segments,
        "quality": audit_industry_taxonomy(db),
        "source_policy": source_policy_summary(),
    }


def stock_search_index(db: Session) -> dict[str, Any]:
    rows = db.execute(
        text(
            """
            SELECT b.stock_id, COALESCE(c.name, b.name, '') AS name, b.type, b.industry,
                   COALESCE(c.precise_group, '') AS precise_group
            FROM stock_basic b
            LEFT JOIN stock_theme_cache c ON c.stock_id=b.stock_id
            WHERE LENGTH(b.stock_id)=4 AND b.stock_id GLOB '[0-9][0-9][0-9][0-9]'
            ORDER BY CAST(b.stock_id AS INTEGER)
            """
        )
    ).fetchall()
    items = [
        {
            "stock_id": str(row[0]),
            "name": str(row[1] or ""),
            "market": str(row[2] or ""),
            "industry": str(row[3] or ""),
            "precise_group": str(row[4] or ""),
            "is_global": False,
        }
        for row in rows
    ]
    inspector = inspect(db.get_bind())
    if inspector.has_table("global_indicator_kline"):
        columns = {str(col["name"]) for col in inspector.get_columns("global_indicator_kline")}
        if {"name", "market"}.issubset(columns):
            global_rows = db.execute(
                text(
                    """
                    SELECT g.symbol, COALESCE(g.name, ''), COALESCE(g.market, 'GLOBAL')
                    FROM global_indicator_kline g
                    JOIN (
                      SELECT symbol, MAX(date) AS max_date
                      FROM global_indicator_kline
                      GROUP BY symbol
                    ) latest ON latest.symbol=g.symbol AND latest.max_date=g.date
                    WHERE UPPER(COALESCE(g.market, '')) NOT IN ('TW', 'COMEX')
                    ORDER BY UPPER(g.symbol)
                    """
                )
            ).fetchall()
            allowed_symbols = listed_global_leader_symbols()
            items.extend(
                {
                    "stock_id": str(row[0] or "").upper(),
                    "name": str(row[1] or ""),
                    "market": str(row[2] or "GLOBAL").upper(),
                    "industry": "海外產業領先股",
                    "precise_group": "海外產業指標",
                    "is_global": True,
                }
                for row in global_rows
                if row[0] and str(row[0]).lower() in allowed_symbols
            )
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "count": len(items),
        "items": items,
    }


def listed_global_leader_symbols() -> set[str]:
    """Listed overseas company symbols; excludes Taiwan duplicates and non-equity indicators."""
    symbols: set[str] = set()
    for segment in load_industry_chain().get("segments") or []:
        for leader in segment.get("leaders") or []:
            symbol = str(leader.get("symbol") or "").strip().lower()
            market = str(leader.get("market") or "").strip().upper()
            if symbol and market not in {"TW", "COMEX"}:
                symbols.add(symbol)
    return symbols


def audit_industry_taxonomy(db: Session) -> dict[str, Any]:
    segment_map = segment_by_id()
    seg_ids = set(segment_map)
    errors: list[str] = []
    relation_keys: set[tuple[str, str, str]] = set()
    for relation in normalized_relations():
        if relation["source"] not in seg_ids or relation["target"] not in seg_ids:
            errors.append(f"invalid relation {relation['source']} -> {relation['target']}")
        if relation["source"] == relation["target"]:
            errors.append(f"self relation {relation['source']}")
        relation_key = (str(relation["source"]), str(relation["target"]), str(relation.get("type") or ""))
        if relation_key in relation_keys:
            errors.append(f"duplicate relation {relation_key[0]} -> {relation_key[1]} ({relation_key[2]})")
        relation_keys.add(relation_key)
    factor_ids = {"supplier_concentration", "qualification_barrier", "capacity_expansion_lead_time", "substitution_difficulty"}
    non_abstract = [segment for segment in segment_map.values() if not segment.get("is_abstract")]
    calibrated_segment_ids: list[str] = []
    evidenced_segment_ids: list[str] = []
    fully_evidenced_segment_ids: list[str] = []
    missing_factor_segment_ids: list[str] = []
    missing_evidence_segment_ids: list[str] = []
    missing_factor_evidence: dict[str, list[str]] = {}
    bottleneck_forbidden_refs: list[dict[str, str]] = []
    for segment in non_abstract:
        segment_id = str(segment.get("id") or "")
        factors = segment.get("bottleneck_factors") or {}
        if set(factors) != factor_ids:
            missing_factor_segment_ids.append(segment_id)
        else:
            calibrated_segment_ids.append(segment_id)
            for factor_id, raw_value in factors.items():
                try:
                    value = float(raw_value)
                except (TypeError, ValueError):
                    errors.append(f"invalid bottleneck factor {segment_id}.{factor_id}")
                    continue
                if not 0 <= value <= 1:
                    errors.append(f"out-of-range bottleneck factor {segment_id}.{factor_id}")
        evidence = segment.get("bottleneck_evidence") or []
        if evidence:
            evidenced_segment_ids.append(segment_id)
        elif factors:
            missing_evidence_segment_ids.append(segment_id)
        supported_factor_ids: set[str] = set()
        for source in evidence:
            url = str(source.get("url") or "") if isinstance(source, dict) else ""
            supports = (source.get("supports") or []) if isinstance(source, dict) else []
            for supported_id in supports:
                if supported_id not in factor_ids:
                    errors.append(f"invalid bottleneck evidence support {segment_id}.{supported_id}")
                else:
                    supported_factor_ids.add(str(supported_id))
            if not url:
                errors.append(f"bottleneck evidence without URL for {segment_id}")
            elif is_forbidden_automation_source(url):
                bottleneck_forbidden_refs.append({"segment_id": segment_id, "url": url})
        if set(factors) == factor_ids and evidence:
            unsupported = sorted(factor_ids - supported_factor_ids)
            if unsupported:
                missing_factor_evidence[segment_id] = unsupported
            else:
                fully_evidenced_segment_ids.append(segment_id)

    rows = db.execute(
        text(
            """
            SELECT stock_id, segment_id, source, confidence, review_status, sources_json
            FROM stock_segment_map
            """
        )
    ).fetchall()
    review_queue: list[dict[str, Any]] = []
    forbidden_refs: list[dict[str, str]] = []
    for stock_id, segment_id, source, confidence, review_status, sources_json in rows:
        if segment_id not in seg_ids:
            errors.append(f"stock {stock_id} references invalid segment {segment_id}")
        if bool((segment_map.get(str(segment_id)) or {}).get("is_abstract")):
            errors.append(f"stock {stock_id} mapped to abstract segment {segment_id}")
        try:
            refs = json.loads(sources_json or "[]")
        except Exception:
            refs = []
        for ref in refs if isinstance(refs, list) else []:
            url = str(ref.get("url") or "") if isinstance(ref, dict) else ""
            if url and is_forbidden_automation_source(url):
                forbidden_refs.append({"stock_id": str(stock_id), "url": url})
        if str(source or "") != "curated" or not refs or float(confidence or 0) < 0.7:
            review_queue.append(
                {
                    "stock_id": str(stock_id),
                    "segment_id": str(segment_id),
                    "source": str(source or ""),
                    "confidence": float(confidence or 0),
                    "review_status": str(review_status or ""),
                    "reason": "missing_primary_evidence" if not refs else "low_confidence_or_automatic",
                }
            )
    all_forbidden_refs = [*forbidden_refs, *bottleneck_forbidden_refs]
    return {
        "ok": not errors and not all_forbidden_refs,
        "errors": errors,
        "forbidden_source_refs": all_forbidden_refs,
        "bottleneck_coverage": {
            "eligible_segments": len(non_abstract),
            "calibrated_segments": len(calibrated_segment_ids),
            "evidenced_segments": len(evidenced_segment_ids),
            "fully_evidenced_segments": len(fully_evidenced_segment_ids),
            "calibrated_pct": round(len(calibrated_segment_ids) / max(1, len(non_abstract)) * 100, 1),
            "evidenced_pct": round(len(evidenced_segment_ids) / max(1, len(non_abstract)) * 100, 1),
            "fully_evidenced_pct": round(len(fully_evidenced_segment_ids) / max(1, len(non_abstract)) * 100, 1),
            "missing_factor_segment_ids": missing_factor_segment_ids,
            "missing_evidence_segment_ids": missing_evidence_segment_ids,
            "missing_factor_evidence": missing_factor_evidence,
        },
        "review_queue_count": len(review_queue),
        "review_queue": review_queue[:200],
    }
