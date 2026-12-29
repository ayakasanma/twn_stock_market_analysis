"""Governed inputs for valuation v2.

Approved estimates and catalyst assumptions live in version-controlled JSON.
The database also accepts pending discoveries, but pending rows never affect an
automatic valuation recommendation.
"""
from __future__ import annotations

import json
import hashlib
import math
import re
import statistics
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

import requests
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.services.db_migrations import ensure_valuation_tables

DATA_DIR = Path(__file__).resolve().parents[1] / "data"
ESTIMATES_PATH = DATA_DIR / "valuation_estimates.json"
CATALYSTS_PATH = DATA_DIR / "valuation_catalysts.json"
TWSE_CAPITAL_URL = "https://openapi.twse.com.tw/v1/opendata/t187ap03_L"
TPEX_CAPITAL_URL = "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O"
INSTITUTION_ALIASES = {
    "花旗": "花旗證券",
    "高盛": "高盛證券",
    "兆豐": "兆豐國際投顧",
    "摩根士丹利": "摩根士丹利",
    "大摩": "摩根士丹利",
    "摩根大通": "摩根大通",
    "小摩": "摩根大通",
    "里昂": "里昂證券",
    "瑞銀": "瑞銀證券",
    "美銀": "美銀證券",
    "凱基": "凱基投顧",
}


def _load_json(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _roc_date(value: Any) -> str:
    text_val = str(value or "").strip()
    if not text_val:
        return ""
    sep = re.search(r"(\d{2,3})\s*[./-年]\s*(\d{1,2})\s*[./-月]\s*(\d{1,2})", text_val)
    if sep:
        try:
            y = int(sep.group(1))
            year = y + 1911 if y < 1911 else y
            return date(year, int(sep.group(2)), int(sep.group(3))).isoformat()
        except ValueError:
            pass
    raw = "".join(ch for ch in text_val if ch.isdigit())
    if len(raw) == 7:
        try:
            return date(int(raw[:3]) + 1911, int(raw[3:5]), int(raw[5:7])).isoformat()
        except ValueError:
            pass
    if len(raw) == 8:
        try:
            return date(int(raw[:4]), int(raw[4:6]), int(raw[6:8])).isoformat()
        except ValueError:
            pass
    return text_val


def _extract_candidate_stock_id(
    content: str,
    stock_names: list[tuple[str, str]],
) -> str:
    """Extract a Taiwan stock ID from headline text without mistaking calendar years (e.g. 2027年) for stock IDs."""
    valid_ids = {sid for sid, _ in stock_names}
    # 1. Explicit parenthesized stock code, e.g. 台積電(2330) or 大成鋼（2027）.
    for match in re.finditer(r"[(\（]\s*(\d{4})(?:\.TW|\.TWO)?\s*[)\）]", content, re.I):
        cand = match.group(1)
        if cand in valid_ids:
            return cand
    # 2. Exact company name match (length >= 3 avoids noisy 2-char collisions).
    by_name = next((sid for sid, name in stock_names if len(name) >= 3 and name in content), "")
    if by_name:
        return by_name
    # 3. Bare 4-digit token excluding calendar years (2000-2049) or date/year tokens.
    for match in re.finditer(r"(?<!\d)(\d{4})(?!\d)", content):
        cand = match.group(1)
        if cand not in valid_ids:
            continue
        end_pos = match.end()
        trailing = content[end_pos : end_pos + 3].lstrip()
        if trailing.startswith(("年", "/", "-", ".", "Q", "q")):
            continue
        if 2000 <= int(cand) <= 2049:
            continue
        return cand
    return ""


def sync_curated_valuation_inputs(db: Session) -> dict[str, int]:
    ensure_valuation_tables(db)
    now = datetime.now().isoformat(timespec="seconds")
    estimate_count = 0
    for row in _load_json(ESTIMATES_PATH).get("estimates") or []:
        if row.get("review_status") != "approved":
            continue
        db.execute(
            text(
                """
                INSERT INTO forward_eps_estimate(
                  estimate_id, stock_id, target_year, eps, institution, source_url,
                  source_title, published_at, discovered_at, review_status,
                  reviewed_at, notes, updated_at
                ) VALUES(
                  :estimate_id, :stock_id, :target_year, :eps, :institution, :source_url,
                  :source_title, :published_at, :discovered_at, 'approved',
                  :reviewed_at, :notes, :updated_at
                )
                ON CONFLICT(estimate_id) DO UPDATE SET
                  target_year=excluded.target_year, eps=excluded.eps,
                  institution=excluded.institution, source_url=excluded.source_url,
                  source_title=excluded.source_title, published_at=excluded.published_at,
                  review_status='approved', reviewed_at=excluded.reviewed_at,
                  notes=excluded.notes, updated_at=excluded.updated_at
                """
            ),
            {
                **row,
                "discovered_at": row.get("discovered_at") or now,
                "reviewed_at": row.get("reviewed_at") or now,
                "updated_at": now,
            },
        )
        estimate_count += 1

    catalyst_count = 0
    for row in _load_json(CATALYSTS_PATH).get("scenarios") or []:
        if row.get("review_status") != "approved":
            continue
        db.execute(
            text(
                """
                INSERT INTO catalyst_scenario(
                  scenario_id, stock_id, title, target_period, shipment_start_quarter,
                  units_low, units_base, units_high, asp, fx_rate, attribution_ratio,
                  net_margin, diluted_shares, source_type, source_name, source_url,
                  published_at, review_status, notes, updated_at
                ) VALUES(
                  :scenario_id, :stock_id, :title, :target_period, :shipment_start_quarter,
                  :units_low, :units_base, :units_high, :asp, :fx_rate, :attribution_ratio,
                  :net_margin, :diluted_shares, :source_type, :source_name, :source_url,
                  :published_at, 'approved', :notes, :updated_at
                )
                ON CONFLICT(scenario_id) DO UPDATE SET
                  title=excluded.title, target_period=excluded.target_period,
                  shipment_start_quarter=excluded.shipment_start_quarter,
                  units_low=excluded.units_low, units_base=excluded.units_base,
                  units_high=excluded.units_high, asp=excluded.asp, fx_rate=excluded.fx_rate,
                  attribution_ratio=excluded.attribution_ratio, net_margin=excluded.net_margin,
                  diluted_shares=excluded.diluted_shares, source_type=excluded.source_type,
                  source_name=excluded.source_name, source_url=excluded.source_url,
                  published_at=excluded.published_at, review_status='approved',
                  notes=excluded.notes, updated_at=excluded.updated_at
                """
            ),
            {**row, "updated_at": now},
        )
        catalyst_count += 1
    db.commit()
    return {"approved_estimates": estimate_count, "approved_catalysts": catalyst_count}


def sync_capital_snapshots(db: Session, timeout: int = 30) -> dict[str, Any]:
    ensure_valuation_tables(db)
    now = datetime.now().isoformat(timespec="seconds")
    parsed: list[dict[str, Any]] = []
    errors: list[str] = []
    sources = [
        ("TWSE OpenAPI", TWSE_CAPITAL_URL),
        ("TPEx OpenAPI", TPEX_CAPITAL_URL),
    ]
    for source_name, url in sources:
        try:
            response = requests.get(url, timeout=timeout, headers={"User-Agent": "twn-stock-market-analysis/1.0"})
            response.raise_for_status()
            payload = response.json()
            for row in payload if isinstance(payload, list) else []:
                if source_name.startswith("TWSE"):
                    sid = str(row.get("公司代號") or "").strip()
                    shares = row.get("已發行普通股數或TDR原股發行股數")
                    snapshot_date = _roc_date(row.get("出表日期"))
                else:
                    sid = str(row.get("SecuritiesCompanyCode") or "").strip()
                    shares = row.get("IssueShares")
                    snapshot_date = _roc_date(row.get("Date"))
                try:
                    share_value = float(str(shares).replace(",", ""))
                except (TypeError, ValueError):
                    continue
                if not sid or share_value <= 0:
                    continue
                parsed.append(
                    {
                        "date": snapshot_date or str(date.today()),
                        "stock_id": sid,
                        "issued_common_shares": share_value,
                        "diluted_shares": share_value,
                        "source_name": source_name,
                        "source_url": url,
                        "updated_at": now,
                    }
                )
        except Exception as exc:
            errors.append(f"{source_name}: {str(exc)[:160]}")
    if parsed:
        db.execute(
            text(
                """
                INSERT INTO stock_capital_snapshot(
                  date, stock_id, issued_common_shares, diluted_shares,
                  source_name, source_url, updated_at
                ) VALUES(
                  :date, :stock_id, :issued_common_shares, :diluted_shares,
                  :source_name, :source_url, :updated_at
                )
                ON CONFLICT(date, stock_id) DO UPDATE SET
                  issued_common_shares=excluded.issued_common_shares,
                  diluted_shares=excluded.diluted_shares,
                  source_name=excluded.source_name, source_url=excluded.source_url,
                  updated_at=excluded.updated_at
                """
            ),
            parsed,
        )
        db.commit()
    return {"rows": len(parsed), "errors": errors}


def discover_forward_eps_candidates(db: Session, timeout: int = 20) -> dict[str, Any]:
    """Discover public forward-EPS headlines; every result remains pending."""
    ensure_valuation_tables(db)
    target_year = date.today().year + 1
    queries = [
        f'台股 {target_year}年 EPS 預估 券商',
        f'台股 {target_year} EPS 上修 法人',
    ]
    stock_rows = db.execute(text("SELECT stock_id, name FROM stock_basic")).fetchall()
    stock_names = [(str(row[0]), str(row[1] or "").strip()) for row in stock_rows if row and row[0]]
    discovered = 0
    skipped = 0
    errors: list[str] = []
    now = datetime.now().isoformat(timespec="seconds")
    for query in queries:
        url = f"https://news.google.com/rss/search?q={quote_plus(query)}&hl=zh-TW&gl=TW&ceid=TW:zh-Hant"
        try:
            response = requests.get(url, timeout=timeout, headers={"User-Agent": "twn-stock-market-analysis/1.0"})
            response.raise_for_status()
            root = ET.fromstring(response.content)
        except Exception as exc:
            errors.append(str(exc)[:180])
            continue
        for item in root.findall(".//item"):
            title = str(item.findtext("title") or "").strip()
            description = re.sub(r"<[^>]+>", " ", str(item.findtext("description") or ""))
            content = f"{title} {description}"
            institution = next((normalized for alias, normalized in INSTITUTION_ALIASES.items() if alias in content), "")
            if not institution:
                skipped += 1
                continue
            stock_id = _extract_candidate_stock_id(content, stock_names)
            year_match = re.search(r"(20\d{2})\s*年?[^。；;]{0,35}?EPS[^\d-]{0,8}(-?\d+(?:\.\d+)?)", content, re.I)
            if not stock_id or not year_match:
                skipped += 1
                continue
            year = int(year_match.group(1))
            eps = float(year_match.group(2))
            if year < date.today().year or eps <= 0 or eps > 1000:
                skipped += 1
                continue
            source_url = str(item.findtext("link") or "").strip()
            published_raw = str(item.findtext("pubDate") or "")
            try:
                published_at = parsedate_to_datetime(published_raw).date().isoformat()
            except Exception:
                published_at = date.today().isoformat()
            duplicate = db.execute(
                text(
                    """
                    SELECT 1 FROM forward_eps_estimate
                    WHERE stock_id=:sid AND target_year=:year AND institution=:institution
                      AND ABS(eps-:eps)<0.0001
                    LIMIT 1
                    """
                ),
                {"sid": stock_id, "year": year, "institution": institution, "eps": eps},
            ).fetchone()
            if duplicate:
                skipped += 1
                continue
            digest = hashlib.sha256(f"{stock_id}|{year}|{institution}|{eps}|{source_url}".encode()).hexdigest()[:20]
            db.execute(
                text(
                    """
                    INSERT INTO forward_eps_estimate(
                      estimate_id,stock_id,target_year,eps,institution,source_url,source_title,
                      published_at,discovered_at,review_status,notes,updated_at
                    ) VALUES(:id,:sid,:year,:eps,:institution,:url,:title,:published,:now,'pending',:notes,:now)
                    ON CONFLICT(estimate_id) DO NOTHING
                    """
                ),
                {
                    "id": f"discovery-{digest}",
                    "sid": stock_id,
                    "year": year,
                    "eps": eps,
                    "institution": institution,
                    "url": source_url,
                    "title": title,
                    "published": published_at,
                    "now": now,
                    "notes": "自動發現候選；需人工開啟來源核對股票、年度、機構與EPS後才可核准。",
                },
            )
            discovered += 1
    db.commit()
    return {"discovered": discovered, "skipped": skipped, "errors": errors, "review_status": "pending"}


def _safe_pos_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool) or (type(value).__module__ == "numpy" and type(value).__name__ in ("bool", "bool_")):
        return None
    try:
        fv = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return fv if (math.isfinite(fv) and fv > 0.0) else None


def _build_consensus_payload(target_year: int, rows: list[Any]) -> dict[str, Any] | None:
    latest_by_institution: dict[str, tuple[Any, float]] = {}
    for row in rows:
        institution = str(row[3] or "").strip()
        if not institution or institution in latest_by_institution:
            continue
        eps_val = _safe_pos_float(row[2])
        if eps_val is not None:
            latest_by_institution[institution] = (row, eps_val)
    valid_pairs = list(latest_by_institution.values())
    if not valid_pairs:
        return None
    values = [eps_val for _, eps_val in valid_pairs]
    sorted_vals = sorted(values)
    n_vals = len(sorted_vals)
    mid = n_vals // 2
    if n_vals % 2 == 1:
        med = sorted_vals[mid]
    else:
        med = sorted_vals[mid - 1] / 2.0 + sorted_vals[mid] / 2.0
    if not math.isfinite(med) or med <= 0.0:
        return None
    sources = [
        {
            "estimate_id": row[0],
            "institution": row[3],
            "eps": eps_val,
            "url": row[4],
            "title": row[5],
            "published_at": row[6],
            "notes": row[7],
        }
        for row, eps_val in valid_pairs
    ]
    return {
        "target_year": target_year,
        "target_period": str(target_year),
        "median_eps": round(med, 4),
        "low_eps": round(sorted_vals[0], 4),
        "high_eps": round(sorted_vals[-1], 4),
        "source_count": n_vals,
        "is_recommended": n_vals >= 3,
        "confidence": "medium" if n_vals >= 3 else "reference_only",
        "latest_published_at": max(str(row[6]) for row, _ in valid_pairs),
        "sources": sources,
    }


def approved_consensus_map(db: Session, as_of: date | None = None) -> dict[str, dict[str, Any]]:
    """Preload all approved forward-EPS consensus payloads in one query for batch snapshots."""
    as_of = as_of or date.today()
    target_year = as_of.year + 1
    cutoff = as_of - timedelta(days=180)
    rows = db.execute(
        text(
            """
            SELECT stock_id, estimate_id, target_year, eps, institution, source_url, source_title,
                   published_at, notes
            FROM forward_eps_estimate
            WHERE target_year=:target_year
              AND review_status='approved'
              AND substr(published_at, 1, 10) BETWEEN :cutoff AND :as_of
            ORDER BY stock_id, institution, published_at DESC
            """
        ),
        {
            "target_year": target_year,
            "cutoff": cutoff.isoformat(),
            "as_of": as_of.isoformat(),
        },
    ).fetchall()
    grouped: dict[str, list[Any]] = {}
    for row in rows:
        if row and row[0]:
            grouped.setdefault(str(row[0]), []).append(row[1:])
    out: dict[str, dict[str, Any]] = {}
    for sid, group_rows in grouped.items():
        payload = _build_consensus_payload(target_year, group_rows)
        if payload is not None:
            out[sid] = payload
    return out


def approved_consensus(db: Session, stock_id: str, as_of: date | None = None) -> dict[str, Any] | None:
    as_of = as_of or date.today()
    target_year = as_of.year + 1
    cutoff = as_of - timedelta(days=180)
    rows = db.execute(
        text(
            """
            SELECT estimate_id, target_year, eps, institution, source_url, source_title,
                   published_at, notes
            FROM forward_eps_estimate
            WHERE stock_id=:sid AND target_year=:target_year
              AND review_status='approved'
              AND substr(published_at, 1, 10) BETWEEN :cutoff AND :as_of
            ORDER BY institution, published_at DESC
            """
        ),
        {
            "sid": stock_id,
            "target_year": target_year,
            "cutoff": cutoff.isoformat(),
            "as_of": as_of.isoformat(),
        },
    ).fetchall()
    return _build_consensus_payload(target_year, rows)


def latest_capital(db: Session, stock_id: str) -> dict[str, Any] | None:
    rows = db.execute(
        text(
            """
            SELECT date, issued_common_shares, diluted_shares, source_name, source_url
            FROM stock_capital_snapshot
            WHERE stock_id=:sid
              AND (
                (typeof(diluted_shares) IN ('integer', 'real') AND diluted_shares > 0 AND diluted_shares < 9e999)
                OR (typeof(issued_common_shares) IN ('integer', 'real') AND issued_common_shares > 0 AND issued_common_shares < 9e999)
              )
            ORDER BY date DESC
            """
        ),
        {"sid": stock_id},
    ).fetchall()
    for row in rows:
        issued = _safe_pos_float(row[1])
        diluted = _safe_pos_float(row[2])
        if diluted is None:
            diluted = issued
        if issued is None and diluted is None:
            continue
        return {
            "date": row[0],
            "issued_common_shares": issued if issued is not None else diluted,
            "diluted_shares": diluted if diluted is not None else issued,
            "source_name": row[3],
            "source_url": row[4],
        }
    return None


def _safe_finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool) or (
        type(value).__name__ == "bool" and getattr(type(value), "__module__", "") == "numpy"
    ):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return out if math.isfinite(out) else None


def catalyst_scenarios(db: Session, stock_id: str) -> list[dict[str, Any]]:
    rows = db.execute(
        text(
            """
            SELECT * FROM catalyst_scenario
            WHERE stock_id=:sid AND review_status='approved'
            ORDER BY published_at DESC, scenario_id
            """
        ),
        {"sid": stock_id},
    ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row._mapping)
        shares = _safe_finite_float(item.get("diluted_shares")) or 0.0
        asp = _safe_finite_float(item.get("asp")) or 0.0
        fx_rate = _safe_finite_float(item.get("fx_rate")) or 0.0
        attribution = _safe_finite_float(item.get("attribution_ratio")) or 0.0
        net_margin = _safe_finite_float(item.get("net_margin")) or 0.0
        for num_key in (
            "diluted_shares",
            "asp",
            "fx_rate",
            "attribution_ratio",
            "net_margin",
            "units_low",
            "units_base",
            "units_high",
        ):
            if num_key in item:
                item[num_key] = _safe_finite_float(item.get(num_key))
        raw_mult = asp * fx_rate * attribution * net_margin
        multiplier = raw_mult if math.isfinite(raw_mult) else None
        cases = {}
        for case in ("low", "base", "high"):
            units = _safe_finite_float(item.get(f"units_{case}")) or 0.0
            raw_rev = units * asp * fx_rate * attribution
            rev_val = round(raw_rev, 2) if math.isfinite(raw_rev) else None
            eps_val: float | None = None
            if shares > 0.0 and multiplier is not None:
                raw_eps = (units * multiplier) / shares
                if math.isfinite(raw_eps):
                    eps_val = round(raw_eps, 4)
            cases[case] = {
                "units": units,
                "incremental_revenue": rev_val,
                "incremental_eps": eps_val,
            }
        item["cases"] = cases
        item["warning"] = "研究情境，非公司財測；不影響自動推薦估值。"
        out.append(item)
    return out


def valuation_review_queue(db: Session) -> dict[str, Any]:
    rows = db.execute(
        text(
            """
            SELECT estimate_id, stock_id, target_year, eps, institution, source_url,
                   source_title, published_at, discovered_at, notes
            FROM forward_eps_estimate WHERE review_status='pending'
            ORDER BY discovered_at DESC LIMIT 500
            """
        )
    ).fetchall()
    items: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row._mapping)
        for key, val in list(item.items()):
            if isinstance(val, float) and not math.isfinite(val):
                item[key] = None
        if "eps" in item:
            item["eps"] = _safe_finite_float(item.get("eps"))
        items.append(item)
    return {"generated_at": datetime.now().isoformat(timespec="seconds"), "count": len(items), "items": items}
