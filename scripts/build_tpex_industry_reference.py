from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
from pathlib import Path
from typing import Any


_DOMESTIC_CATEGORIES = {"本國上市公司", "本國上櫃公司"}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _clean(value: Any, limit: int = 160) -> str:
    return " ".join(str(value or "").split())[:limit]


def build_reference_payload(source_db: Path) -> dict[str, Any]:
    from urllib.parse import quote

    quoted_db = quote(source_db.resolve().as_posix(), safe="/:")
    connection = sqlite3.connect(f"file:{quoted_db}?mode=ro", uri=True)
    connection.execute("PRAGMA query_only=ON")
    connection.row_factory = sqlite3.Row
    try:
        industry_rows = connection.execute(
            "SELECT id, code, name, level, parent_id FROM industries ORDER BY id"
        ).fetchall()
        industries = {int(row["id"]): dict(row) for row in industry_rows}
        membership_rows = connection.execute(
            """
            SELECT c.stock_code, c.name AS company_name, i.id AS industry_id,
                   i.code AS industry_code, i.name AS industry_name,
                   i.level, ic.category_type
            FROM industry_companies ic
            JOIN companies c ON c.id=ic.company_id
            JOIN industries i ON i.id=ic.industry_id
            ORDER BY c.stock_code, i.level, i.code, i.id
            """
        ).fetchall()
    finally:
        connection.close()

    path_cache: dict[int, list[dict[str, Any]]] = {}

    def industry_path(industry_id: int) -> list[dict[str, Any]]:
        if industry_id in path_cache:
            return path_cache[industry_id]
        path: list[dict[str, Any]] = []
        seen: set[int] = set()
        current = industries.get(industry_id)
        while current and int(current["id"]) not in seen:
            seen.add(int(current["id"]))
            path.append(
                {
                    "code": _clean(current.get("code")),
                    "name": _clean(current.get("name")),
                    "level": int(current.get("level") or 0),
                }
            )
            parent_id = current.get("parent_id")
            current = industries.get(int(parent_id)) if parent_id is not None else None
        path.reverse()
        path_cache[industry_id] = path
        return path

    industry_output: dict[str, dict[str, Any]] = {}
    for industry_id, row in industries.items():
        code = _clean(row.get("code")) or f"ID_{industry_id}"
        path = industry_path(industry_id)
        industry_output[code] = {
            "name": _clean(row.get("name")),
            "level": int(row.get("level") or 0),
            "path": path,
            "path_label": " › ".join(item["name"] for item in path if item.get("name")),
        }

    stocks: dict[str, dict[str, Any]] = {}
    pairs: set[tuple[str, int, str]] = set()
    for row in membership_rows:
        stock_id = str(row["stock_code"] or "").strip()
        category = str(row["category_type"] or "").strip()
        if not re.fullmatch(r"\d{4}", stock_id) or category not in _DOMESTIC_CATEGORIES:
            continue
        industry_id = int(row["industry_id"])
        key = (stock_id, industry_id, category)
        if key in pairs:
            continue
        pairs.add(key)
        stock = stocks.setdefault(
            stock_id,
            {"name": _clean(row["company_name"]), "category_type": category, "classification_codes": []},
        )
        code = _clean(row["industry_code"]) or f"ID_{industry_id}"
        if code not in stock["classification_codes"]:
            stock["classification_codes"].append(code)

    for stock in stocks.values():
        stock["classification_codes"].sort(
            key=lambda code: (
                -int((industry_output.get(code) or {}).get("level") or 0),
                str((industry_output.get(code) or {}).get("path_label") or ""),
            )
        )
    return {
        "version": 1,
        "source": {
            "name": "TPEx industry offline snapshot",
            "kind": "user_supplied_offline_snapshot",
            "database_sha256": _sha256(source_db),
        },
        "policy": {
            "verification": "external_reference_unverified",
            "signal_eligible": False,
            "notice": "使用者提供的離線產業階層參考，保留原路徑並與正式產業訊號隔離。",
        },
        "industries": {code: industry_output[code] for code in sorted(industry_output)},
        "stocks": {stock_id: stocks[stock_id] for stock_id in sorted(stocks)},
        "counts": {
            "stocks": len(stocks),
            "memberships": sum(len(stock["classification_codes"]) for stock in stocks.values()),
            "industries": len(
                {
                    code
                    for stock in stocks.values()
                    for code in stock["classification_codes"]
                }
            ),
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Build an explicitly unverified hierarchy reference from the provided TPEx database."
    )
    parser.add_argument("--source-db", required=True, type=Path)
    parser.add_argument(
        "--output",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "backend" / "data" / "tpex_industry_reference.json",
    )
    args = parser.parse_args()
    payload = build_reference_payload(args.source_db)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps({"output": str(args.output), **payload["counts"]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
