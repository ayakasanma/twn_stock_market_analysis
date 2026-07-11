from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.services.stock_theme import _GROUP_KEYWORDS, _keyword_group_from_text


_CHAIN_FILE = Path(__file__).resolve().parent.parent / "data" / "industry_chain.json"
_SEGMENTS_FILE = Path(__file__).resolve().parent.parent / "data" / "stock_segments.json"


@lru_cache(maxsize=1)
def load_industry_chain() -> dict[str, Any]:
    if not _CHAIN_FILE.exists():
        return {"segments": []}
    try:
        return json.loads(_CHAIN_FILE.read_text(encoding="utf-8"))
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
              updated_at TEXT,
              PRIMARY KEY (stock_id, segment_id)
            )
            """
        )
    )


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
    from datetime import datetime, timezone

    ensure_stock_segment_map_table(db)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    curated = load_stock_segments().get("stocks") or {}
    rows: list[dict[str, Any]] = []
    curated_count = 0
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
                    "updated_at": now,
                }
            )
            curated_count += 1

    theme_rows = db.execute(
        text("SELECT stock_id, name, industry, precise_group FROM stock_theme_cache")
    ).fetchall()
    existing_pairs = {(r["stock_id"], r["segment_id"]) for r in rows} if rows else set()
    for sid, name, industry, grp in theme_rows:
        sid_s = str(sid or "").strip()
        if not sid_s:
            continue
        has_curated = any(r["stock_id"] == sid_s and r["source"] == "curated" for r in rows)
        if has_curated:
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
                "updated_at": now,
            }
        )
        existing_pairs.add(key)
        fallback_count += 1

    db.execute(text("DELETE FROM stock_segment_map"))
    for row in rows:
        db.execute(
            text(
                """
                INSERT INTO stock_segment_map(stock_id, segment_id, is_primary, source, updated_at)
                VALUES (:stock_id, :segment_id, :is_primary, :source, :updated_at)
                """
            ),
            row,
        )
    db.commit()
    sync_precise_group_from_primary(db)
    return {
        "ok": True,
        "rows": len(rows),
        "curated_rows": curated_count,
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
            SELECT m.stock_id, m.segment_id
            FROM stock_segment_map m
            WHERE m.is_primary=1
            """
        )
    ).fetchall()
    changed = 0
    for stock_id, segment_id in rows:
        seg = seg_map.get(str(segment_id or ""), {})
        group_name = str(seg.get("name") or segment_id or "").strip()
        if not group_name:
            continue
        result = db.execute(
            text(
                """
                UPDATE stock_theme_cache
                SET precise_group=:grp, updated_at=:ts
                WHERE stock_id=:sid AND (precise_group IS NULL OR precise_group='' OR precise_group LIKE '%-其他' OR precise_group LIKE '%-綜合')
                """
            ),
            {"grp": group_name, "ts": now, "sid": str(stock_id)},
        )
        changed += int(result.rowcount or 0)
    db.commit()
    return changed


def get_stock_segments(db: Session, stock_id: str) -> list[dict[str, Any]]:
    ensure_stock_segment_map_table(db)
    seg_map = segment_by_id()
    rows = db.execute(
        text(
            """
            SELECT segment_id, is_primary, source
            FROM stock_segment_map
            WHERE stock_id=:sid
            ORDER BY is_primary DESC, segment_id
            """
        ),
        {"sid": stock_id},
    ).fetchall()
    out: list[dict[str, Any]] = []
    for segment_id, is_primary, source in rows:
        seg = seg_map.get(str(segment_id or ""), {})
        out.append(
            {
                "id": str(segment_id),
                "name": str(seg.get("name") or segment_id),
                "is_primary": bool(is_primary),
                "stage": str(seg.get("stage") or ""),
                "pricing_power": str(seg.get("pricing_power") or ""),
                "pricing_logic": str(seg.get("pricing_logic") or ""),
                "source": str(source or ""),
            }
        )
    return out


def get_segment_stocks(
    db: Session,
    segment_ids: list[str],
    *,
    exclude_stock_id: str = "",
    limit: int = 12,
    curated_only: bool = False,
) -> list[dict[str, Any]]:
    if not segment_ids:
        return []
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
    segments: list[dict[str, Any]] = []
    for seg_id, seg in seg_map.items():
        segments.append(
            {
                "id": seg_id,
                "name": seg.get("name"),
                "stage": seg.get("stage"),
                "upstream": seg.get("upstream") or [],
                "downstream": seg.get("downstream") or [],
                "pricing_power": seg.get("pricing_power"),
                "stock_count": count_map.get(seg_id, 0),
                "leaders": seg.get("leaders") or [],
            }
        )
    segments.sort(key=lambda x: (-int(x.get("stock_count") or 0), str(x.get("name") or "")))
    return {
        "version": load_industry_chain().get("version", 1),
        "segment_count": len(segments),
        "segments": segments,
    }
