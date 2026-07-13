from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from typing import Any


_TOPIC_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,80}$", re.I)
_ROLE_CODE = re.compile(r"^[A-Z0-9][A-Z0-9_/-]{1,79}$")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _connect_readonly(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(f"file:{path.resolve().as_posix()}?mode=ro", uri=True)
    connection.execute("PRAGMA query_only=ON")
    return connection


def _official_stock_master(path: Path) -> dict[str, str]:
    with closing(_connect_readonly(path)) as connection:
        rows = connection.execute(
            """
            SELECT CAST(stock_id AS TEXT), COALESCE(name, '')
            FROM stock_basic
            WHERE LENGTH(CAST(stock_id AS TEXT))=4
            """
        ).fetchall()
    return {
        str(stock_id).strip(): str(name or "").strip()
        for stock_id, name in rows
        if str(stock_id or "").strip()
    }


def _role_codes(value: Any) -> tuple[list[str], bool]:
    raw_parts = re.split(r"[,;|]+", str(value or "").upper())
    valid: list[str] = []
    invalid = False
    for raw in raw_parts:
        code = raw.strip()
        if not code:
            continue
        if _ROLE_CODE.fullmatch(code):
            valid.append(code)
        else:
            invalid = True
    return list(dict.fromkeys(valid)), invalid


def build_candidate_audit(source_db: Path, market_db: Path) -> dict[str, Any]:
    """Build a provenance-only review queue without exporting third-party prose."""

    source_db = source_db.resolve()
    market_db = market_db.resolve()
    official = _official_stock_master(market_db)
    digest = _sha256(source_db)
    with closing(_connect_readonly(source_db)) as connection:
        rows = connection.execute(
            """
            SELECT d.topic_id, d.company_code, d.market, d.role, c.name
            FROM topic_companies_detail d
            LEFT JOIN companies c
              ON c.code=d.company_code AND c.market=d.market
            ORDER BY d.company_code, d.topic_id, d.market
            """
        ).fetchall()

    grouped: dict[str, dict[str, Any]] = {}
    for topic_id, company_code, market, role, source_name in rows:
        stock_id = str(company_code or "").strip()
        topic = str(topic_id or "").strip()
        market_name = str(market or "").strip().upper()
        if not stock_id or not _TOPIC_ID.fullmatch(topic):
            continue
        candidate = grouped.setdefault(
            stock_id,
            {
                "stock_id": stock_id,
                "source_record_keys": [],
                "source_topic_ids": [],
                "source_role_codes": [],
                "conflict_flags": [],
                "_source_names": set(),
            },
        )
        candidate["source_record_keys"].append(f"{topic}|{stock_id}|{market_name}")
        candidate["source_topic_ids"].append(topic)
        codes, invalid_role = _role_codes(role)
        candidate["source_role_codes"].extend(codes)
        if invalid_role:
            candidate["conflict_flags"].append("invalid_role_code_omitted")
        if source_name:
            candidate["_source_names"].add(str(source_name).strip())

    candidates: list[dict[str, Any]] = []
    for stock_id in sorted(grouped, key=lambda value: (not value.isdigit(), value)):
        candidate = grouped[stock_id]
        topics = list(dict.fromkeys(candidate["source_topic_ids"]))
        roles = list(dict.fromkeys(candidate["source_role_codes"]))
        record_keys = list(dict.fromkeys(candidate["source_record_keys"]))
        official_name = official.get(stock_id, "")
        flags = list(dict.fromkeys(candidate["conflict_flags"]))
        if len(topics) > 1:
            flags.append("multiple_topics_require_review")
        if not roles:
            flags.append("no_valid_role_code")
        if stock_id not in official:
            flags.append("not_in_stock_master")
        elif candidate["_source_names"] and official_name not in candidate["_source_names"]:
            flags.append("source_name_differs_from_official")
        priority = "high" if len(topics) >= 3 else "medium" if len(topics) == 2 else "normal"
        candidates.append(
            {
                "stock_id": stock_id,
                "official_name": official_name,
                "match_status": "matched" if stock_id in official else "not_in_stock_master",
                "source_kind": "aistockmap_offline",
                "source_snapshot_sha256": digest,
                "source_record_keys": record_keys,
                "source_topic_ids": topics,
                "source_role_codes": roles,
                "review_priority": priority,
                "proposed_segment_ids": [],
                "conflict_flags": list(dict.fromkeys(flags)),
                "review_status": "candidate_only",
                "first_party_sources": [],
            }
        )

    matched = sum(item["match_status"] == "matched" for item in candidates)
    return {
        "version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "policy": "candidate_only; no third-party prose, prices, forecasts, or production promotion",
        "source": {
            "kind": "aistockmap_offline",
            "snapshot_sha256": digest,
        },
        "counts": {
            "candidates": len(candidates),
            "matched": matched,
            "not_in_stock_master": len(candidates) - matched,
        },
        "candidates": candidates,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Audit offline industry candidates without copying source prose into production data."
    )
    parser.add_argument("--source-db", type=Path, required=True, help="Offline aistockmap.db path")
    parser.add_argument("--market-db", type=Path, required=True, help="Market SQLite DB containing stock_basic")
    parser.add_argument("--output", type=Path, help="Optional local artifact path; stdout when omitted")
    args = parser.parse_args()
    payload = build_candidate_audit(args.source_db, args.market_db)
    rendered = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")
        print(
            json.dumps(
                {"ok": True, "output": str(args.output), "counts": payload["counts"]},
                ensure_ascii=False,
            )
        )
    else:
        print(rendered, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
