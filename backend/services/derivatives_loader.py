from __future__ import annotations

from datetime import datetime
from typing import Any

import requests
from sqlalchemy import text
from sqlalchemy.orm import Session


TPEX_CB_ISSUES_URL = "https://www.tpex.org.tw/openapi/v1/bond_ISSBD5_data"
TAIFEX_SSF_LIST_URL = "https://openapi.taifex.com.tw/v1/SSFLists"
TAIFEX_DAILY_FUTURES_URL = "https://openapi.taifex.com.tw/v1/DailyMarketReportFut"


def _number(value: Any) -> float | None:
    raw = str(value or "").replace(",", "").replace("%", "").strip()
    if not raw or raw in {"-", "NULL", "null"}:
        return None
    try:
        return float(raw)
    except Exception:
        return None


def _date_text(value: Any) -> str:
    raw = str(value or "").strip()
    if len(raw) == 8 and raw.isdigit():
        return f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}"
    return raw


def _get_json(url: str) -> list[dict[str, Any]]:
    response = requests.get(
        url,
        headers={"User-Agent": "Mozilla/5.0 stock-analysis-data-loader"},
        timeout=60,
        verify=False,
    )
    response.raise_for_status()
    payload = response.json()
    return payload if isinstance(payload, list) else []


def _stock_maps(db: Session) -> tuple[dict[str, str], set[str]]:
    rows = db.execute(text("SELECT stock_id, name FROM stock_basic")).fetchall()
    by_name = {str(r[1] or "").strip(): str(r[0]) for r in rows if r and r[0] and r[1]}
    return by_name, {str(r[0]) for r in rows if r and r[0]}


def load_convertible_bonds(db: Session) -> dict[str, Any]:
    rows = _get_json(TPEX_CB_ISSUES_URL)
    by_name, _ = _stock_maps(db)
    now = datetime.now().isoformat(timespec="seconds")
    written = 0
    stocks: set[str] = set()
    dates: set[str] = set()
    for row in rows:
        bond_code = str(row.get("BondCode") or "").strip()
        issuer = str(row.get("IssuerName") or "").strip()
        stock_id = by_name.get(issuer)
        if not bond_code or not stock_id:
            continue
        snapshot_date = _date_text(row.get("Date"))
        db.execute(
            text(
                """
                INSERT INTO convertible_bond_snapshot(
                  date, stock_id, bond_code, short_name, issue_date, maturity_date,
                  issue_amount, outstanding_amount, conversion_price, listing_status, updated_at
                ) VALUES(
                  :date, :stock_id, :bond_code, :short_name, :issue_date, :maturity_date,
                  :issue_amount, :outstanding_amount, :conversion_price, :listing_status, :updated_at
                )
                ON CONFLICT(date, bond_code) DO UPDATE SET
                  stock_id=excluded.stock_id,
                  short_name=excluded.short_name,
                  outstanding_amount=excluded.outstanding_amount,
                  conversion_price=excluded.conversion_price,
                  listing_status=excluded.listing_status,
                  updated_at=excluded.updated_at
                """
            ),
            {
                "date": snapshot_date,
                "stock_id": stock_id,
                "bond_code": bond_code,
                "short_name": str(row.get("ShortName") or "").strip(),
                "issue_date": _date_text(row.get("IssueDate")),
                "maturity_date": _date_text(row.get("MaturityDate")),
                "issue_amount": _number(row.get("IssueAmount")),
                "outstanding_amount": _number(row.get("OutstandingAmount")),
                "conversion_price": _number(row.get("Conversion/ExchangePriceAtIssuance")),
                "listing_status": str(row.get("ListingStatus") or "").strip(),
                "updated_at": now,
            },
        )
        written += 1
        stocks.add(stock_id)
        dates.add(snapshot_date)
    db.commit()
    return {"rows_upserted": written, "stocks": len(stocks), "dates": sorted(dates)}


def load_stock_futures(db: Session) -> dict[str, Any]:
    contracts = _get_json(TAIFEX_SSF_LIST_URL)
    market = _get_json(TAIFEX_DAILY_FUTURES_URL)
    _, stock_ids = _stock_maps(db)
    contract_map = {
        str(row.get("Contract") or "").strip(): str(row.get("StockCode") or "").strip()
        for row in contracts
        if str(row.get("StockCode") or "").strip() in stock_ids
    }
    now = datetime.now().isoformat(timespec="seconds")
    written = 0
    stocks: set[str] = set()
    dates: set[str] = set()
    for row in market:
        contract = str(row.get("Contract") or "").strip()
        stock_id = contract_map.get(contract)
        month = str(row.get("ContractMonth(Week)") or "").strip()
        if not stock_id or len(month) != 6 or not month.isdigit() or str(row.get("TradingSession") or "") != "一般":
            continue
        settlement = _number(row.get("SettlementPrice"))
        last_price = _number(row.get("Last"))
        if settlement is None and last_price is None:
            continue
        snapshot_date = _date_text(row.get("Date"))
        spot_row = db.execute(
            text(
                """
                SELECT close FROM kline_technical
                WHERE stock_id=:sid AND date<=:date
                  AND close IS NOT NULL AND close > 0
                  AND (volume IS NULL OR volume > 0)
                ORDER BY date DESC LIMIT 1
                """
            ),
            {"sid": stock_id, "date": snapshot_date},
        ).fetchone()
        spot = float(spot_row[0]) if spot_row and spot_row[0] is not None else None
        future_price = settlement if settlement is not None else last_price
        basis_pct = ((future_price - spot) / spot * 100.0) if spot and future_price is not None else None
        db.execute(
            text(
                """
                INSERT INTO stock_futures_snapshot(
                  date, stock_id, contract, contract_month, settlement_price, last_price,
                  volume, open_interest, spot_close, basis_pct, updated_at
                ) VALUES(
                  :date, :stock_id, :contract, :contract_month, :settlement_price, :last_price,
                  :volume, :open_interest, :spot_close, :basis_pct, :updated_at
                )
                ON CONFLICT(date, contract, contract_month) DO UPDATE SET
                  settlement_price=excluded.settlement_price,
                  last_price=excluded.last_price,
                  volume=excluded.volume,
                  open_interest=excluded.open_interest,
                  spot_close=excluded.spot_close,
                  basis_pct=excluded.basis_pct,
                  updated_at=excluded.updated_at
                """
            ),
            {
                "date": snapshot_date,
                "stock_id": stock_id,
                "contract": contract,
                "contract_month": month,
                "settlement_price": settlement,
                "last_price": last_price,
                "volume": int(_number(row.get("Volume")) or 0),
                "open_interest": int(_number(row.get("OpenInterest")) or 0),
                "spot_close": spot,
                "basis_pct": basis_pct,
                "updated_at": now,
            },
        )
        written += 1
        stocks.add(stock_id)
        dates.add(snapshot_date)
    db.commit()
    return {"rows_upserted": written, "stocks": len(stocks), "dates": sorted(dates)}


def refresh_derivatives(db: Session) -> dict[str, Any]:
    result: dict[str, Any] = {}
    try:
        result["convertible_bonds"] = load_convertible_bonds(db)
    except Exception as exc:
        db.rollback()
        result["convertible_bonds"] = {"status": "failed", "error": str(exc)[:300]}
    try:
        result["stock_futures"] = load_stock_futures(db)
    except Exception as exc:
        db.rollback()
        result["stock_futures"] = {"status": "failed", "error": str(exc)[:300]}
    return result


def preload_derivatives_cache(db: Session) -> dict[str, Any]:
    """Preload latest CB and futures snapshots for all stocks in two bulk queries."""
    cb_by_stock: dict[str, list[tuple[Any, ...]]] = {}
    try:
        cb_rows = db.execute(
            text(
                """
                SELECT c.stock_id, c.date, c.bond_code, c.short_name, c.issue_date, c.maturity_date,
                       c.issue_amount, c.outstanding_amount, c.conversion_price, c.listing_status
                FROM convertible_bond_snapshot c
                JOIN (
                  SELECT stock_id, MAX(date) AS max_date
                  FROM convertible_bond_snapshot
                  GROUP BY stock_id
                ) m ON m.stock_id = c.stock_id AND m.max_date = c.date
                ORDER BY c.stock_id, c.bond_code
                """
            )
        ).fetchall()
        for row in cb_rows:
            cb_by_stock.setdefault(str(row[0]), []).append(tuple(row[1:]))
    except Exception:
        db.rollback()

    futures_by_stock: dict[str, list[tuple[Any, ...]]] = {}
    try:
        fut_rows = db.execute(
            text(
                """
                SELECT f.stock_id, f.date, f.contract, f.contract_month, f.settlement_price,
                       f.last_price, f.volume, f.open_interest, f.spot_close, f.basis_pct
                FROM stock_futures_snapshot f
                JOIN (
                  SELECT stock_id, MAX(date) AS max_date
                  FROM stock_futures_snapshot
                  GROUP BY stock_id
                ) m ON m.stock_id = f.stock_id AND m.max_date = f.date
                WHERE LENGTH(f.contract_month) = 6
                ORDER BY f.stock_id, f.contract, f.contract_month
                """
            )
        ).fetchall()
        grouped: dict[str, list[tuple[Any, ...]]] = {}
        for row in fut_rows:
            grouped.setdefault(str(row[0]), []).append(tuple(row[1:]))
        for sid, rows in grouped.items():
            best_row = max(rows, key=lambda r: int(r[5] or 0))
            best_contract = best_row[1]
            selected = [r for r in rows if r[1] == best_contract]
            selected.sort(key=lambda r: str(r[2] or ""))
            futures_by_stock[sid] = selected[:3]
    except Exception:
        db.rollback()

    return {"cb_by_stock": cb_by_stock, "futures_by_stock": futures_by_stock}


def derivative_snapshot(
    db: Session,
    stock_id: str,
    *,
    close_override: float | None = None,
    preload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if close_override is not None:
        close = float(close_override)
    else:
        close_row = db.execute(
            text(
                """
                SELECT close FROM kline_technical
                WHERE stock_id=:sid
                  AND close IS NOT NULL AND close > 0
                  AND volume IS NOT NULL AND volume > 0
                ORDER BY date DESC LIMIT 1
                """
            ),
            {"sid": stock_id},
        ).fetchone()
        close = float(close_row[0]) if close_row and close_row[0] is not None else None

    if preload is not None:
        cb_rows = preload.get("cb_by_stock", {}).get(stock_id, ())
        futures_rows = preload.get("futures_by_stock", {}).get(stock_id, ())
    else:
        cb_rows = db.execute(
            text(
                """
                SELECT date, bond_code, short_name, issue_date, maturity_date, issue_amount,
                       outstanding_amount, conversion_price, listing_status
                FROM convertible_bond_snapshot
                WHERE stock_id=:sid
                  AND date=(SELECT MAX(date) FROM convertible_bond_snapshot WHERE stock_id=:sid)
                ORDER BY bond_code
                """
            ),
            {"sid": stock_id},
        ).fetchall()
        futures_rows = db.execute(
            text(
                """
                SELECT date, contract, contract_month, settlement_price, last_price, volume,
                       open_interest, spot_close, basis_pct
                FROM stock_futures_snapshot
                WHERE stock_id=:sid
                  AND date=(SELECT MAX(date) FROM stock_futures_snapshot WHERE stock_id=:sid)
                  AND LENGTH(contract_month)=6
                  AND contract=(
                    SELECT contract FROM stock_futures_snapshot
                    WHERE stock_id=:sid
                      AND date=(SELECT MAX(date) FROM stock_futures_snapshot WHERE stock_id=:sid)
                      AND LENGTH(contract_month)=6
                    ORDER BY volume DESC LIMIT 1
                  )
                ORDER BY contract_month LIMIT 3
                """
            ),
            {"sid": stock_id},
        ).fetchall()

    convertible_bonds = []
    for row in cb_rows:
        issue = float(row[5]) if row[5] is not None else None
        outstanding = float(row[6]) if row[6] is not None else None
        conversion = float(row[7]) if row[7] is not None else None
        outstanding_pct = (outstanding / issue * 100.0) if issue and outstanding is not None else None
        conversion_value_index = (close / conversion * 100.0) if close and conversion else None
        signal = "low"
        if conversion_value_index is not None and outstanding_pct is not None:
            if conversion_value_index >= 110 and outstanding_pct >= 30:
                signal = "potential_dilution"
            elif conversion_value_index >= 90:
                signal = "watch"
        convertible_bonds.append(
            {
                "date": row[0],
                "bond_code": row[1],
                "short_name": row[2],
                "issue_date": row[3],
                "maturity_date": row[4],
                "issue_amount": issue,
                "outstanding_amount": outstanding,
                "outstanding_pct": outstanding_pct,
                "conversion_price": conversion,
                "conversion_value_index": conversion_value_index,
                "signal": signal,
            }
        )

    futures = [
        {
            "date": row[0],
            "contract": row[1],
            "contract_month": row[2],
            "settlement_price": row[3],
            "last_price": row[4],
            "volume": row[5],
            "open_interest": row[6],
            "spot_close": row[7],
            "basis_pct": row[8],
        }
        for row in futures_rows
    ]
    term_spread_pct = None
    if len(futures) >= 2 and futures[0].get("settlement_price"):
        near = float(futures[0]["settlement_price"])
        far = float(futures[1].get("settlement_price") or 0)
        if near > 0 and far > 0:
            term_spread_pct = (far - near) / near * 100.0
    near_basis = (
        float(futures[0]["basis_pct"])
        if futures and futures[0].get("basis_pct") is not None
        else None
    )
    if near_basis is None:
        basis_impact = "no_data"
    elif abs(near_basis) >= 1.5:
        basis_impact = "material"
    elif abs(near_basis) >= 0.5:
        basis_impact = "notable"
    else:
        basis_impact = "normal"
    return {
        "stock_id": stock_id,
        "convertible_bonds": convertible_bonds,
        "stock_futures": futures,
        "term_spread_pct": term_spread_pct,
        "interpretation": {
            "basis": {
                "value_pct": near_basis,
                "impact": basis_impact,
                "meaning": "正基差代表期貨相對現貨溢價，常見於偏多預期或持有成本；負基差代表折價，可能反映避險或短線謹慎。",
                "thresholds": "絕對值低於 0.5% 多屬一般，0.5% 至 1.5% 值得留意，1.5% 以上影響較明顯。",
            },
            "term_spread": {
                "value_pct": term_spread_pct,
                "meaning": "遠月高於近月為正價差，反之為逆價差；需同時觀察成交量與未平倉量，單日價差不等同方向訊號。",
            },
            "convertible_bond": {
                "meaning": "轉換價值指數超過 100 代表股價高於轉換價；若未轉換餘額仍高，潛在轉換稀釋需留意。",
                "watch_threshold": "轉換價值指數約 90 起進入觀察，110 以上且未轉換比例 30% 以上列為較明顯稀釋風險。",
            },
        },
    }
