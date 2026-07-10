from __future__ import annotations

import json
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote_plus

import requests
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.services.bulk_write import upsert_many


_HEADERS = {"User-Agent": "Mozilla/5.0 stock-analysis-data-loader"}
_UPSERT_SQL = """
INSERT INTO global_indicator_snapshot(
  date, symbol, name, price, change_pct, currency, market_time,
  headlines_json, updated_at
)
VALUES(
  :date, :symbol, :name, :price, :change_pct, :currency, :market_time,
  :headlines_json, :updated_at
)
ON CONFLICT(date, symbol) DO UPDATE SET
  name=excluded.name, price=excluded.price, change_pct=excluded.change_pct,
  currency=excluded.currency, market_time=excluded.market_time,
  headlines_json=excluded.headlines_json, updated_at=excluded.updated_at
"""

_PROFILES: dict[str, dict[str, Any]] = {
    "記憶體-DRAM": {
        "stage": "中游",
        "position": "DRAM 製造與報價循環",
        "tags": ["DRAM", "DDR4/DDR5", "記憶體報價"],
        "upstream": ["半導體材料", "半導體設備"],
        "downstream": ["記憶體模組", "伺服器代工-ODM", "消費電子"],
        "pricing_power": "高循環性",
        "pricing_logic": "供給集中且庫存偏低時，原廠漲價通常可向模組與終端傳導；擴產或庫存反轉時，獲利彈性也會快速收斂。",
        "leaders": [("mu.us", "Micron"), ("wdc.us", "Western Digital")],
    },
    "記憶體-Flash": {
        "stage": "中游",
        "position": "NOR/NAND Flash 設計或製造",
        "tags": ["NAND", "NOR Flash", "儲存"],
        "upstream": ["半導體材料", "晶圓代工"],
        "downstream": ["SSD/儲存", "消費電子", "車用電子"],
        "pricing_power": "中等",
        "pricing_logic": "漲價能否傳導取決於產品差異化與長約；標準品供給增加時，下游通常先面臨庫存與毛利壓力。",
        "leaders": [("mu.us", "Micron"), ("wdc.us", "Western Digital")],
    },
    "記憶體-IC設計": {
        "stage": "中游",
        "position": "特殊記憶體與控制 IC 設計",
        "tags": ["記憶體設計", "AI/HPC", "特殊型記憶體"],
        "upstream": ["晶圓代工", "先進封裝"],
        "downstream": ["AI加速器", "網通設備", "消費電子"],
        "pricing_power": "產品差異化",
        "pricing_logic": "客製化與認證門檻越高，成本較能轉嫁；標準品比重高時仍會受到代工與封測成本擠壓。",
        "leaders": [("mu.us", "Micron"), ("mchp.us", "Microchip")],
    },
    "被動元件-MLCC": {
        "stage": "中游",
        "position": "MLCC 與被動元件供應",
        "tags": ["MLCC", "高容值", "車用被動元件"],
        "upstream": ["陶瓷粉體", "金屬材料"],
        "downstream": ["車用電子", "消費電子", "伺服器/PC-綜合"],
        "pricing_power": "規模與規格驅動",
        "pricing_logic": "車規與高階 MLCC 認證期長，龍頭較能轉嫁成本；一般消費規格競爭高，下游需求弱時容易承壓。",
        "leaders": [("ttdky.us", "TDK ADR"), ("mraay.us", "Murata ADR")],
    },
    "PCB上游-銅箔": {
        "stage": "上游",
        "position": "PCB 電解銅箔與高階 HVLP 材料",
        "tags": ["HVLP銅箔", "AI伺服器PCB", "高頻高速材料"],
        "upstream": ["銅原料", "電力與化學品"],
        "downstream": ["PCB上游-銅箔基板(CCL)", "PCB", "伺服器代工-ODM"],
        "pricing_power": "高階規格較強",
        "pricing_logic": "HVLP 等高階認證材料供給受限時，漲價較能向 CCL 傳導；一般銅箔同質性高，銅價上升可能先壓縮加工利差。",
        "leaders": [("fcx.us", "Freeport-McMoRan"), ("scco.us", "Southern Copper")],
    },
    "PCB上游-銅箔基板(CCL)": {
        "stage": "上游",
        "position": "高頻高速 CCL 材料",
        "tags": ["CCL", "低損耗材料", "AI伺服器PCB"],
        "upstream": ["PCB上游-銅箔", "PCB上游-玻纖布", "樹脂材料"],
        "downstream": ["PCB", "網通設備", "伺服器代工-ODM"],
        "pricing_power": "高階規格較強",
        "pricing_logic": "低損耗材料需長期認證且供應商集中，可隨銅箔與玻纖布成本調價；一般 CCL 競爭較高，成本傳導會有時差。",
        "leaders": [("rog.us", "Rogers"), ("entg.us", "Entegris")],
    },
    "網通IC": {
        "stage": "中游",
        "position": "乙太網路、Wi-Fi 與交換器連線 IC",
        "tags": ["乙太網路控制器", "Wi-Fi 7", "網通IC"],
        "upstream": ["晶圓代工", "IC設計服務"],
        "downstream": ["網通設備", "伺服器代工-ODM", "消費電子"],
        "pricing_power": "平台與規格驅動",
        "pricing_logic": "新規格導入與軟硬體整合可提高議價力；成熟連線 IC 競爭高，晶圓成本上升時下游品牌可能承壓。",
        "leaders": [("avgo.us", "Broadcom"), ("mrvl.us", "Marvell"), ("qcom.us", "Qualcomm")],
    },
    "網通設備": {
        "stage": "下游",
        "position": "交換器、路由器與企業網路設備",
        "tags": ["交換器", "高速網路", "資料中心"],
        "upstream": ["網通IC", "PCB", "光通訊"],
        "downstream": ["雲端/資料中心", "電信營運商", "企業IT"],
        "pricing_power": "品牌與平台驅動",
        "pricing_logic": "具品牌、作業系統與客戶黏著度者可轉嫁零組件成本；白牌設備則較容易被上游晶片與光模組漲價壓縮毛利。",
        "leaders": [("csco.us", "Cisco"), ("anet.us", "Arista Networks")],
    },
    "光通訊": {
        "stage": "中游",
        "position": "高速光模組與光電元件",
        "tags": ["800G/1.6T", "光模組", "資料中心互連"],
        "upstream": ["雷射晶片", "光學元件", "晶圓代工"],
        "downstream": ["網通設備", "雲端/資料中心"],
        "pricing_power": "認證與良率驅動",
        "pricing_logic": "高速世代初期供應與良率受限，合格供應商較有議價力；規格成熟後價格下降速度通常加快。",
        "leaders": [("cohr.us", "Coherent"), ("lite.us", "Lumentum")],
    },
    "伺服器代工-ODM": {
        "stage": "下游",
        "position": "AI 與雲端伺服器整機設計製造",
        "tags": ["AI伺服器", "ODM", "資料中心"],
        "upstream": ["GPU/加速器", "記憶體-DRAM", "PCB", "伺服器散熱-液冷"],
        "downstream": ["雲端服務商", "企業IT"],
        "pricing_power": "規模但毛利受限",
        "pricing_logic": "材料通常可按合約轉嫁，但 ODM 毛利率薄；若 GPU、記憶體或散熱短缺且客戶不接受調價，營運資金與毛利會承壓。",
        "leaders": [("dell.us", "Dell"), ("hpe.us", "HPE"), ("smci.us", "Super Micro")],
    },
    "伺服器/PC-綜合": {
        "stage": "下游",
        "position": "伺服器與 PC 系統供應",
        "tags": ["伺服器", "PC", "供應鏈管理"],
        "upstream": ["處理器", "記憶體-DRAM", "PCB"],
        "downstream": ["雲端服務商", "企業IT", "消費通路"],
        "pricing_power": "客戶組合驅動",
        "pricing_logic": "企業與雲端專案較能依 BOM 調價，消費 PC 價格競爭高，零組件漲價較容易壓縮毛利。",
        "leaders": [("dell.us", "Dell"), ("hpq.us", "HP")],
    },
    "伺服器散熱": {
        "stage": "中游",
        "position": "風冷與液冷散熱模組",
        "tags": ["液冷", "散熱", "AI伺服器"],
        "upstream": ["銅鋁材料", "泵浦與風扇"],
        "downstream": ["伺服器代工-ODM", "雲端/資料中心"],
        "pricing_power": "客製化認證",
        "pricing_logic": "高功耗平台散熱需共同設計與認證，滲透初期較有議價力；標準風冷產品同質性高。",
        "leaders": [("vrt.us", "Vertiv"), ("mod.us", "Modine")],
    },
    "半導體": {
        "stage": "中游",
        "position": "半導體設計、製造或封測",
        "tags": ["半導體", "電子供應鏈"],
        "upstream": ["半導體設備", "半導體材料"],
        "downstream": ["消費電子", "車用電子", "雲端/資料中心"],
        "pricing_power": "製程與產品組合驅動",
        "pricing_logic": "先進製程、差異化產品與高產能利用率可提高議價力；成熟標準品供過於求時成本不易完全轉嫁。",
        "leaders": [("soxx.us", "iShares Semiconductor ETF"), ("nvda.us", "NVIDIA")],
    },
}


def _profile_for(group: str) -> dict[str, Any]:
    if group in _PROFILES:
        return _PROFILES[group]
    for key, profile in _PROFILES.items():
        if group.startswith(key) or key in group:
            return profile
    if "散熱" in group:
        return _PROFILES["伺服器散熱"]
    if "網通" in group:
        return _PROFILES["網通設備"]
    if "半導體" in group or "IC" in group:
        return _PROFILES["半導體"]
    return {
        "stage": "產業鏈中游",
        "position": group or "產業定位待補",
        "tags": [group] if group else [],
        "upstream": [],
        "downstream": [],
        "pricing_power": "待觀察",
        "pricing_logic": "需依產品差異化、供給集中度、合約調價條款與下游客戶黏著度判斷成本能否轉嫁。",
        "leaders": [("spy.us", "S&P 500 ETF")],
    }


def _market_history(symbol: str) -> tuple[str, float, float | None, str]:
    yahoo_symbol = str(symbol).lower().removesuffix(".us").upper()
    last_error: Exception | None = None
    for attempt in range(3):
        host = "query2.finance.yahoo.com" if attempt % 2 == 0 else "query1.finance.yahoo.com"
        try:
            response = requests.get(
                f"https://{host}/v8/finance/chart/{quote_plus(yahoo_symbol)}?range=5d&interval=1d",
                headers=_HEADERS,
                timeout=30,
            )
            response.raise_for_status()
            result = (response.json().get("chart", {}).get("result") or [None])[0] or {}
            timestamps = result.get("timestamp") or []
            closes = ((result.get("indicators", {}).get("quote") or [{}])[0].get("close") or [])
            valid = [(int(ts), float(close)) for ts, close in zip(timestamps, closes) if close is not None]
            if not valid:
                raise ValueError(f"no price history for {yahoo_symbol}")
            latest_ts, price = valid[-1]
            previous = valid[-2][1] if len(valid) >= 2 else None
            change_pct = (price - previous) / previous * 100.0 if previous else None
            currency = str(result.get("meta", {}).get("currency") or "USD")
            snapshot_date = datetime.fromtimestamp(latest_ts, tz=timezone.utc).date().isoformat()
            return snapshot_date, price, change_pct, currency
        except Exception as exc:
            last_error = exc
            time.sleep(0.4 * (attempt + 1))
    raise ValueError(str(last_error or f"no price history for {yahoo_symbol}"))


def _news(symbol: str, name: str) -> list[dict[str, str]]:
    query = quote_plus(f'"{name}" stock when:7d')
    response = requests.get(
        f"https://news.google.com/rss/search?q={query}&hl=en-US&gl=US&ceid=US:en",
        headers=_HEADERS,
        timeout=30,
    )
    response.raise_for_status()
    root = ET.fromstring(response.content)
    items: list[dict[str, str]] = []
    for node in root.findall(".//item")[:3]:
        items.append(
            {
                "title": str(node.findtext("title") or "").strip(),
                "url": str(node.findtext("link") or "").strip(),
                "published_at": str(node.findtext("pubDate") or "").strip(),
            }
        )
    return items


def _all_leaders() -> list[tuple[str, str]]:
    leaders: list[tuple[str, str]] = []
    seen: set[str] = set()
    for profile in _PROFILES.values():
        for symbol, name in profile.get("leaders") or []:
            symbol = str(symbol).lower()
            if symbol not in seen:
                leaders.append((symbol, name))
                seen.add(symbol)
    return leaders


def refresh_global_indicators(db: Session, max_workers: int = 6) -> dict[str, Any]:
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    results: list[dict[str, Any]] = []
    failures: list[dict[str, str]] = []

    def _one(symbol: str, name: str) -> dict[str, Any]:
        snapshot_date, price, change_pct, currency = _market_history(symbol)
        try:
            headlines = _news(symbol, name)
        except Exception:
            headlines = []
        return {
            "date": snapshot_date,
            "symbol": symbol,
            "name": name,
            "price": price,
            "change_pct": change_pct,
            "currency": currency,
            "market_time": snapshot_date,
            "headlines_json": json.dumps(headlines, ensure_ascii=False),
            "updated_at": now,
        }

    with ThreadPoolExecutor(max_workers=max(1, min(max_workers, 8))) as pool:
        futures = {pool.submit(_one, symbol, name): (symbol, name) for symbol, name in _all_leaders()}
        for future in as_completed(futures):
            symbol, _ = futures[future]
            try:
                results.append(future.result())
            except Exception as exc:
                failures.append({"symbol": symbol, "error": str(exc)[:200]})
    if results:
        upsert_many(db, _UPSERT_SQL, results)
        db.commit()
    return {"rows_upserted": len(results), "failed_count": len(failures), "failed": failures}


def _theme_row(db: Session, stock_id: str) -> dict[str, Any]:
    row = db.execute(
        text(
            """
            SELECT c.name, c.industry, c.precise_group, c.hot_tags
            FROM stock_theme_cache c WHERE c.stock_id=:sid
            """
        ),
        {"sid": stock_id},
    ).fetchone()
    if not row:
        row = db.execute(
            text("SELECT name, industry, industry, '[]' FROM stock_basic WHERE stock_id=:sid"),
            {"sid": stock_id},
        ).fetchone()
    if not row:
        return {"name": "", "industry": "", "precise_group": "", "tags": []}
    try:
        tags = json.loads(row[3] or "[]")
    except Exception:
        tags = []
    return {
        "name": str(row[0] or ""),
        "industry": str(row[1] or ""),
        "precise_group": str(row[2] or ""),
        "tags": tags if isinstance(tags, list) else [],
    }


def _related_stocks(
    db: Session,
    groups: list[str],
    stock_id: str,
    limit: int = 12,
    *,
    exact: bool = False,
    exclude_groups: list[str] | None = None,
) -> list[dict[str, Any]]:
    if not groups:
        return []
    conditions: list[str] = []
    params: dict[str, Any] = {"sid": stock_id, "limit": limit}
    for index, group in enumerate(groups):
        params[f"g{index}"] = group if exact else f"%{group}%"
        conditions.append(f"c.precise_group {'=' if exact else 'LIKE'} :g{index}")
    exclusions: list[str] = []
    for index, group in enumerate(exclude_groups or []):
        params[f"xg{index}"] = group
        exclusions.append(f"c.precise_group<>:xg{index}")
    exclusion_sql = f" AND {' AND '.join(exclusions)}" if exclusions else ""
    rows = db.execute(
        text(
            f"""
            SELECT c.stock_id, c.name, c.precise_group, COALESCE(k.volume, 0) AS volume
            FROM stock_theme_cache c
            LEFT JOIN kline_technical k
              ON k.stock_id=c.stock_id
             AND k.date=(SELECT MAX(date) FROM kline_technical WHERE stock_id=c.stock_id)
            WHERE c.stock_id<>:sid AND ({' OR '.join(conditions)}) {exclusion_sql}
            ORDER BY volume DESC, c.stock_id
            LIMIT :limit
            """
        ),
        params,
    ).fetchall()
    return [
        {"stock_id": str(row[0]), "name": str(row[1] or ""), "group": str(row[2] or "")}
        for row in rows
    ]


def _latest_leaders(db: Session, leaders: list[tuple[str, str]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for symbol, fallback_name in leaders:
        row = db.execute(
            text(
                """
                SELECT date, symbol, name, price, change_pct, currency, market_time, headlines_json
                FROM global_indicator_snapshot
                WHERE symbol=:symbol ORDER BY date DESC LIMIT 1
                """
            ),
            {"symbol": str(symbol).lower()},
        ).fetchone()
        if not row:
            out.append({"symbol": symbol, "name": fallback_name, "status": "pending_refresh", "headlines": []})
            continue
        try:
            headlines = json.loads(row[7] or "[]")
        except Exception:
            headlines = []
        out.append(
            {
                "date": str(row[0]),
                "symbol": str(row[1]).upper().removesuffix(".US"),
                "name": str(row[2] or fallback_name),
                "price": float(row[3]) if row[3] is not None else None,
                "change_pct": float(row[4]) if row[4] is not None else None,
                "currency": str(row[5] or ""),
                "market_time": str(row[6] or ""),
                "headlines": headlines if isinstance(headlines, list) else [],
            }
        )
    return out


def supply_chain_snapshot(db: Session, stock_id: str) -> dict[str, Any]:
    theme = _theme_row(db, stock_id)
    profile = _profile_for(theme["precise_group"])
    current_groups = [theme["precise_group"]] if theme["precise_group"] else []
    tags = list(dict.fromkeys([*(theme.get("tags") or []), *(profile.get("tags") or [])]))[:10]
    return {
        "stock_id": stock_id,
        "name": theme["name"],
        "industry": theme["industry"],
        "precise_group": theme["precise_group"],
        "stage": profile["stage"],
        "position": profile["position"],
        "tags": tags,
        "pricing_power": profile["pricing_power"],
        "pricing_logic": profile["pricing_logic"],
        "upstream": {
            "groups": profile.get("upstream") or [],
            "stocks": _related_stocks(db, profile.get("upstream") or [], stock_id),
        },
        "peers": {
            "groups": current_groups,
            "stocks": _related_stocks(db, current_groups, stock_id, exact=True),
        },
        "downstream": {
            "groups": profile.get("downstream") or [],
            "stocks": _related_stocks(
                db,
                profile.get("downstream") or [],
                stock_id,
                exclude_groups=current_groups,
            ),
        },
        "global_leaders": _latest_leaders(db, profile.get("leaders") or []),
        "method_note": "產業鏈由公司主題標籤與人工維護規則對應；價格傳導為情境推論，需搭配公司公告與法說驗證。",
    }
