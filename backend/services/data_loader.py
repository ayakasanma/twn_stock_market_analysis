# backend/services/data_loader.py - FinMind 資料取得並寫入 DB；櫃買分點 CSV 匯入
from datetime import date, timedelta
from pathlib import Path
from typing import Optional, Union
import re
import csv
import pandas as pd
from sqlalchemy.orm import Session
from sqlalchemy import text

from backend.config import get_settings
from backend.models import (
    StockBasic,
    InstitutionalDaily,
    CustodianShareholders,
    KLineTechnical,
    DailyChip,
)
from backend.services.sql_compat import FOUR_DIGIT_STOCK_SQL

def _safe_int(v: object, default: int = 0) -> int:
    if v is None or pd.isna(v):
        return default
    try:
        return int(v)
    except Exception:
        try:
            return int(float(v))
        except Exception:
            return default


def get_finmind_api():
    try:
        from FinMind.data import DataLoader
        api = DataLoader()
        token = get_settings().finmind_token
        if token:
            api.login_by_token(api_token=token)
        return api
    except Exception as e:
        raise RuntimeError(f"FinMind DataLoader init failed: {e}") from e


def load_stock_list(db: Session) -> int:
    """台股總覽 -> stock_basic"""
    api = get_finmind_api()
    df = api.taiwan_stock_info()
    if df is None or df.empty:
        return 0
    df = df.rename(columns={
        "stock_id": "stock_id",
        "stock_name": "name",
        "industry_category": "industry",
        "type": "type",
        "date": "updated_at",
    })
    list_date_col = df["list_date"] if "list_date" in df.columns else pd.Series([pd.NaT] * len(df))
    df["list_date"] = pd.to_datetime(list_date_col, errors="coerce").dt.date
    to_keep = ["stock_id", "name", "industry", "list_date", "type", "updated_at"]
    existing = {c for c in to_keep if c in df.columns}
    df = df[[c for c in existing]]
    # FinMind 可能同一 stock_id 回傳多筆（不同產業分類），去重避免 PK 衝突
    if "stock_id" in df.columns:
        df = df.drop_duplicates(subset=["stock_id"], keep="last")
    count = 0
    for _, row in df.iterrows():
        sid = str(row.get("stock_id", "")).strip()
        if not sid:
            continue
        rec = {
            "stock_id": sid,
            "name": row.get("name"),
            "industry": row.get("industry"),
            "list_date": None if pd.isna(row.get("list_date")) else row.get("list_date"),
            "type": row.get("type"),
            "updated_at": str(row.get("updated_at", "")),
        }
        db.merge(StockBasic(**rec))
        count += 1
    db.commit()
    return count


def load_institutional(db: Session, start_date: date, end_date: Optional[date] = None) -> int:
    """個股三大法人買賣 -> institutional_daily"""
    api = get_finmind_api()
    end_date = end_date or start_date
    try:
        df = api.taiwan_stock_institutional_investors(
            start_date=start_date.strftime("%Y-%m-%d"),
            end_date=end_date.strftime("%Y-%m-%d"),
        )
        if df is None or df.empty:
            return 0
        df["date"] = pd.to_datetime(df["date"]).dt.date
        count = 0
        for _, row in df.iterrows():
            r = InstitutionalDaily(
                date=row["date"],
                stock_id=str(row["stock_id"]),
                name=str(row.get("name", "")),
                buy=_safe_int(row.get("buy", 0), 0),
                sell=_safe_int(row.get("sell", 0), 0),
            )
            db.merge(r)
            count += 1
        db.commit()
        return count
    except Exception:
        # 新版 FinMind 某些情境下不支援全市場直接抓，改由逐檔回填
        stock_ids = [
            sid for (sid,) in db.execute(
                text(
                    f"""
                    SELECT stock_id FROM stock_basic
                    WHERE {FOUR_DIGIT_STOCK_SQL}
                    ORDER BY stock_id
                    """
                )
            ).fetchall()
        ]
        total = 0
        for sid in stock_ids:
            try:
                sdf = api.taiwan_stock_institutional_investors(
                    stock_id=str(sid),
                    start_date=start_date.strftime("%Y-%m-%d"),
                    end_date=end_date.strftime("%Y-%m-%d"),
                )
            except Exception:
                continue
            if sdf is None or sdf.empty:
                continue
            sdf["date"] = pd.to_datetime(sdf["date"]).dt.date
            for _, row in sdf.iterrows():
                db.merge(
                    InstitutionalDaily(
                        date=row["date"],
                        stock_id=str(row["stock_id"]),
                        name=str(row.get("name", "")),
                        buy=_safe_int(row.get("buy", 0), 0),
                        sell=_safe_int(row.get("sell", 0), 0),
                    )
                )
                total += 1
            db.commit()
        return total


def load_kline(
    db: Session,
    stock_id: str,
    start_date: date,
    end_date: Optional[date] = None,
    *,
    api=None,
) -> int:
    """股價 -> kline_technical（含 KD/布林/月線斜率計算）"""
    api = api or get_finmind_api()
    end_date = end_date or start_date
    # FinMind 新版 DataLoader 已將 taiwan_stock_price 更名/整併為 taiwan_stock_daily。
    # 這裡做向後相容：先嘗試新方法，失敗再回退舊方法。
    try:
        if hasattr(api, "taiwan_stock_daily"):
            df = api.taiwan_stock_daily(
                stock_id=stock_id,
                start_date=start_date.strftime("%Y-%m-%d"),
                end_date=end_date.strftime("%Y-%m-%d"),
            )
        else:
            df = api.taiwan_stock_price(
                stock_id=stock_id,
                start_date=start_date.strftime("%Y-%m-%d"),
                end_date=end_date.strftime("%Y-%m-%d"),
            )
    except Exception:
        df = None
    if df is None or df.empty:
        return 0
    df = df.sort_values("date")
    df["date"] = pd.to_datetime(df["date"]).dt.date
    # 相容大小寫欄位
    o = df.get("Open", df.get("open", pd.Series(dtype=float)))
    h = df.get("High", df.get("high", df.get("max", pd.Series(dtype=float))))
    l = df.get("Low", df.get("low", df.get("min", pd.Series(dtype=float))))
    c = df.get("Close", df.get("close", pd.Series(dtype=float)))
    v = df.get("Volume", df.get("volume", df.get("Trading_Volume", pd.Series(0, index=df.index))))
    if o.empty:
        return 0
    o_num = pd.to_numeric(o, errors="coerce")
    h_num = pd.to_numeric(h, errors="coerce")
    l_num = pd.to_numeric(l, errors="coerce")
    c_num = pd.to_numeric(c, errors="coerce")
    v_num = pd.to_numeric(v, errors="coerce")
    valid_candle = (
        o_num.notna() & h_num.notna() & l_num.notna() & c_num.notna() & v_num.notna()
        & (o_num > 0) & (h_num > 0) & (l_num > 0) & (c_num > 0) & (v_num > 0)
    )
    valid_index = df.index[valid_candle]
    valid_close = c_num.loc[valid_index]
    valid_high = h_num.loc[valid_index]
    valid_low = l_num.loc[valid_index]
    # KD (9,3,3)
    low_9 = valid_low.rolling(9).min()
    high_9 = valid_high.rolling(9).max()
    rsv = (valid_close - low_9) / (high_9 - low_9 + 1e-10) * 100
    kd_k = rsv.ewm(com=2, adjust=False).mean()
    kd_d = kd_k.ewm(com=2, adjust=False).mean()
    # 布林 20
    boll_mid = valid_close.rolling(20).mean()
    std20 = valid_close.rolling(20).std()
    # 月線 = 20 日均線，月線斜率
    ma20 = valid_close.rolling(20).mean()
    ma20_slope_pct = (ma20 - ma20.shift(1)) / (ma20.shift(1) + 1e-10) * 100
    for column in ("kd_k", "kd_d", "boll_upper", "boll_mid", "boll_lower", "ma20", "ma20_slope_pct"):
        df[column] = float("nan")
    df.loc[valid_index, "kd_k"] = kd_k
    df.loc[valid_index, "kd_d"] = kd_d
    df.loc[valid_index, "boll_mid"] = boll_mid
    df.loc[valid_index, "boll_upper"] = boll_mid + 2 * std20
    df.loc[valid_index, "boll_lower"] = boll_mid - 2 * std20
    df.loc[valid_index, "ma20"] = ma20
    df.loc[valid_index, "ma20_slope_pct"] = ma20_slope_pct
    def _cell_float(row_obj, *keys: str) -> float:
        for key in keys:
            if key in row_obj:
                raw = row_obj[key]
                if raw is None or pd.isna(raw):
                    continue
                try:
                    val = float(raw)
                    if pd.notna(val):
                        return val
                except (TypeError, ValueError):
                    continue
        return 0.0

    count = 0
    for _, row in df.iterrows():
        r = KLineTechnical(
            date=row["date"],
            stock_id=stock_id,
            open=_cell_float(row, "Open", "open"),
            high=_cell_float(row, "High", "high", "max"),
            low=_cell_float(row, "Low", "low", "min"),
            close=_cell_float(row, "Close", "close"),
            # FinMind TaiwanStockPrice reports traded shares; kline_technical
            # stores Taiwan volume in board lots everywhere else.
            volume=int(_cell_float(row, "Volume", "volume", "Trading_Volume") / 1000),
            kd_k=float(row["kd_k"]) if pd.notna(row.get("kd_k")) else None,
            kd_d=float(row["kd_d"]) if pd.notna(row.get("kd_d")) else None,
            boll_upper=float(row["boll_upper"]) if pd.notna(row.get("boll_upper")) else None,
            boll_mid=float(row["boll_mid"]) if pd.notna(row.get("boll_mid")) else None,
            boll_lower=float(row["boll_lower"]) if pd.notna(row.get("boll_lower")) else None,
            ma20=float(row["ma20"]) if pd.notna(row.get("ma20")) else None,
            ma20_slope_pct=float(row["ma20_slope_pct"]) if pd.notna(row.get("ma20_slope_pct")) else None,
        )
        db.merge(r)
        count += 1
    db.commit()
    return count


def load_daily_chip_for_date(db: Session, d: date, stock_ids: Optional[list] = None) -> int:
    """單日分點資料（需 sponsor token）。若無 token 或未提供 stock_ids 則跳過或取部分樣本。"""
    api = get_finmind_api()
    token = get_settings().finmind_token
    if not token:
        return 0
    try:
        # 單日全市場：api.taiwan_stock_trading_daily_report(date=d, use_async=True)
        df = api.taiwan_stock_trading_daily_report(
            date=d.strftime("%Y-%m-%d"),
        )
    except Exception:
        return 0
    if df is None or df.empty:
        return 0
    df["date"] = pd.to_datetime(df["date"]).dt.date
    if stock_ids:
        df = df[df["stock_id"].astype(str).isin([str(s) for s in stock_ids])]
    count = 0
    for _, row in df.iterrows():
        r = DailyChip(
            date=row["date"],
            stock_id=str(row["stock_id"]),
            securities_trader_id=str(row.get("securities_trader_id", "")),
            securities_trader=str(row.get("securities_trader", "")),
            price=float(row["price"]) if pd.notna(row.get("price")) else None,
            buy=int(row.get("buy", 0) or 0),
            sell=int(row.get("sell", 0) or 0),
        )
        db.merge(r)
        count += 1
    db.commit()
    return count


def load_daily_chip_auto(
    db: Session,
    start_date: date,
    end_date: Optional[date] = None,
    stock_ids: Optional[list] = None,
) -> dict:
    """
    自動抓取每日盤後分點（DailyChip）。
    目前來源：FinMind `taiwan_stock_trading_daily_report`（需 sponsor 權限 token）。

    回傳：
    {
      source: "finmind",
      start_date: "...",
      end_date: "...",
      loaded_total: int,
      loaded_days: [{"date":"YYYY-MM-DD","loaded":n}, ...],
      note: "..."
    }
    """
    end_date = end_date or start_date
    if end_date < start_date:
        raise ValueError("end_date 不可早於 start_date")

    settings = get_settings()
    if not settings.finmind_token:
        return {
            "source": "finmind",
            "start_date": str(start_date),
            "end_date": str(end_date),
            "loaded_total": 0,
            "loaded_days": [],
            "note": "未設定 FINMIND_TOKEN，無法自動抓分點資料。",
        }

    cur = start_date
    loaded_total = 0
    loaded_days: list[dict] = []
    while cur <= end_date:
        try:
            n = load_daily_chip_for_date(db, cur, stock_ids=stock_ids)
        except Exception:
            n = 0
        loaded_total += int(n)
        loaded_days.append({"date": str(cur), "loaded": int(n)})
        cur += timedelta(days=1)

    return {
        "source": "finmind",
        "start_date": str(start_date),
        "end_date": str(end_date),
        "loaded_total": int(loaded_total),
        "loaded_days": loaded_days,
        "note": "已執行自動抓取；遇到非交易日 loaded=0 屬正常。",
    }


def load_custodian(db: Session, d: date) -> int:
    """股權持股分級 -> 可彙總為集保戶數"""
    api = get_finmind_api()
    df = api.taiwan_stock_holding_share_per(
        start_date=d.strftime("%Y-%m-%d"),
        end_date=d.strftime("%Y-%m-%d"),
    )
    if df is None or df.empty:
        return 0
    df["date"] = pd.to_datetime(df["date"]).dt.date
    count = 0
    for _, row in df.iterrows():
        r = CustodianShareholders(
            date=row["date"],
            stock_id=str(row["stock_id"]),
            holding_shares_level=str(row.get("HoldingSharesLevel", "")),
            people=int(row.get("people", 0) or 0),
            percent=float(row.get("percent", 0) or 0),
            unit=int(row.get("unit", 0) or 0),
        )
        db.merge(r)
        count += 1
    db.commit()
    return count


def load_daily_chip_from_tpex_csv(
    db: Session,
    csv_path: Union[str, Path],
    trade_date: date,
    stock_id_override: Optional[str] = None,
    volume_in_shares: bool = True,
) -> int:
    """
    從櫃買中心「券商買賣證券日報表」下載的 CSV 匯入 daily_chip（免費分點資料，僅上櫃）。
    欄位兼容：證券代號/股票代碼、證券商/券商、成交單價、買進股數/買進、賣出股數/賣出。
    若 volume_in_shares 為 True，則買進/賣出欄位視為「股」並除以 1000 存入張數。
    """
    path = Path(csv_path)
    if not path.exists():
        return 0
    df = None
    for enc in ("utf-8", "utf-8-sig", "cp950"):
        try:
            df = pd.read_csv(path, encoding=enc)
            break
        except Exception:
            continue
    # 若 pandas 直接解析失敗（常見於櫃買雙欄格式），走下方手動 CSV 解析
    if df is None:
        df = pd.DataFrame()
    # 欄位對照（櫃買 CSV 常見欄位名）
    col_stock = None
    for c in ("證券代號", "股票代碼", "stock_id", "代號"):
        if c in df.columns:
            col_stock = c
            break
    col_broker = None
    for c in ("證券商", "券商", "securities_trader", "券商名稱"):
        if c in df.columns:
            col_broker = c
            break
    col_price = None
    for c in ("成交單價", "價格", "price", "單價"):
        if c in df.columns:
            col_price = c
            break
    col_buy = None
    for c in ("買進股數", "買進", "buy", "買入"):
        if c in df.columns:
            col_buy = c
            break
    col_sell = None
    for c in ("賣出股數", "賣出", "sell", "賣出股數"):
        if c in df.columns:
            col_sell = c
            break
    # 若不是一般欄位格式，嘗試解析櫃買「左右雙欄」格式：
    # L1: 券商買賣股票成交價量資訊
    # L2: 股票代碼,="1303"
    # L3: 序號,券商,價格,買進股數,賣出股數,,序號,券商,價格,買進股數,賣出股數
    if not col_stock or not col_broker or not col_buy or not col_sell:
        try:
            with open(path, "r", encoding="cp950", newline="") as f:
                rows = list(csv.reader(f))
        except Exception:
            return 0
        if len(rows) < 4:
            return 0
        sid = stock_id_override
        if not sid:
            # 例：股票代碼,="1303"
            line2 = ",".join(rows[1])
            m = re.search(r"([0-9]{4})", line2)
            sid = m.group(1) if m else ""
        if not sid:
            return 0

        def _parse_broker_name(raw: str) -> tuple[str, str]:
            s = (raw or "").strip()
            # 常見：1020合　　庫 -> id=1020, name=合庫
            m = re.match(r"^([0-9]{3,6})(.*)$", s)
            if m:
                tid = m.group(1)
                name = m.group(2).replace("　", " ").strip() or s
                return tid[:16], name[:64]
            # fallback：無代碼就用名稱前段作 id（超長則使用跨程序一致的 SHA-1 雜湊）
            if len(s) <= 16:
                tid = s
            else:
                import hashlib

                tid = hashlib.sha1(s.encode("utf-8")).hexdigest()[:12]
            return tid, s[:64]

        div = 1000 if volume_in_shares else 1
        # 以 (date, stock_id, trader_id) 聚合，符合資料表主鍵
        agg: dict[str, dict] = {}
        for row in rows[3:]:
            # 至少要有左半 + 右半欄位
            if len(row) < 11:
                continue
            # 左半：1=券商,2=價格,3=買,4=賣
            # 右半：7=券商,8=價格,9=買,10=賣
            halves = [
                (row[1], row[2], row[3], row[4]),
                (row[7], row[8], row[9], row[10]),
            ]
            for broker_raw, price_raw, buy_raw, sell_raw in halves:
                broker_raw = (broker_raw or "").strip()
                if not broker_raw:
                    continue
                tid, broker_name = _parse_broker_name(broker_raw)
                try:
                    buy = int(float((buy_raw or "0").replace(",", "").strip() or 0) / div)
                    sell = int(float((sell_raw or "0").replace(",", "").strip() or 0) / div)
                except Exception:
                    continue
                price = None
                try:
                    p = (price_raw or "").replace(",", "").strip()
                    price = float(p) if p else None
                except Exception:
                    price = None
                k = tid
                if k not in agg:
                    agg[k] = {
                        "broker_name": broker_name,
                        "buy": 0,
                        "sell": 0,
                        "price_num": 0.0,  # 以成交股數加權
                        "price_den": 0.0,
                    }
                else:
                    # 以較長名稱覆蓋，避免縮寫
                    if len(broker_name) > len(str(agg[k].get("broker_name", ""))):
                        agg[k]["broker_name"] = broker_name
                agg[k]["buy"] += buy
                agg[k]["sell"] += sell
                if price is not None:
                    w = float(max(buy + sell, 0))
                    if w > 0:
                        agg[k]["price_num"] += float(price) * w
                        agg[k]["price_den"] += w

        count = 0
        for tid, v in agg.items():
            avg_price = None
            if v["price_den"] > 0:
                avg_price = round(v["price_num"] / v["price_den"], 4)
            broker_name = str(v.get("broker_name") or "")
            r = DailyChip(
                date=trade_date,
                stock_id=str(sid),
                securities_trader_id=tid,
                securities_trader=broker_name,
                price=avg_price,
                buy=int(v["buy"]),
                sell=int(v["sell"]),
            )
            db.merge(r)
            count += 1
        db.commit()
        return count
    div = 1000 if volume_in_shares else 1
    count = 0
    for _, row in df.iterrows():
        sid = stock_id_override or str(row.get(col_stock, "")).strip()
        if not sid or sid == "nan":
            continue
        name = str(row.get(col_broker, "")).strip()
        if not name or name == "nan":
            continue
        # 櫃買通常只有券商名稱，沒有代碼；用名稱當 id（截斷）或跨程序一致的 SHA-1 雜湊
        if len(name) <= 16:
            tid = name
        else:
            import hashlib

            tid = hashlib.sha1(name.encode("utf-8")).hexdigest()[:12]
        price = None
        if col_price and pd.notna(row.get(col_price)):
            try:
                price = float(row[col_price])
            except Exception:
                pass
        try:
            buy = int(float(row.get(col_buy, 0) or 0) / div)
            sell = int(float(row.get(col_sell, 0) or 0) / div)
        except Exception:
            continue
        r = DailyChip(
            date=trade_date,
            stock_id=sid,
            securities_trader_id=tid,
            securities_trader=name,
            price=price,
            buy=buy,
            sell=sell,
        )
        db.merge(r)
        count += 1
    db.commit()
    return count


def import_tpex_broker_csv_folder(
    db: Session,
    folder: Union[str, Path],
    trade_date: Optional[date] = None,
    volume_in_shares: bool = True,
    recursive: bool = False,
    *,
    allowed_root: Optional[Path] = None,
) -> dict:
    """
    批次匯入資料夾內櫃買分點 CSV。
    - 若未指定 trade_date，會嘗試由檔名抓 YYYYMMDD 或 YYYY-MM-DD
    - 無法解析日期的檔案會略過
    """
    p = Path(folder).expanduser().resolve()
    root_resolved = Path(allowed_root).expanduser().resolve() if allowed_root is not None else None
    if root_resolved is not None:
        if not p.is_relative_to(root_resolved):
            return {
                "loaded_total": 0,
                "files": [],
                "note": f"資料夾必須位於允許的匯入目錄內: {root_resolved}",
            }
    if not p.exists() or not p.is_dir():
        return {"loaded_total": 0, "files": [], "note": f"資料夾不存在: {folder}"}

    files = sorted(p.rglob("*.csv") if recursive else p.glob("*.csv"))
    detail: list[dict] = []
    total = 0

    for f in files:
        if root_resolved is not None:
            try:
                resolved_file = f.resolve(strict=True)
            except OSError:
                detail.append({"file": str(f), "loaded": 0, "skipped": "檔案無法讀取"})
                continue
            if not resolved_file.is_relative_to(root_resolved):
                detail.append({"file": str(f), "loaded": 0, "skipped": "檔案超出允許的匯入目錄"})
                continue
        d = trade_date
        if d is None:
            s = f.stem
            m1 = re.search(r"(20\d{2})(\d{2})(\d{2})", s)
            m2 = re.search(r"(20\d{2})-(\d{2})-(\d{2})", s)
            try:
                if m1:
                    d = date(int(m1.group(1)), int(m1.group(2)), int(m1.group(3)))
                elif m2:
                    d = date(int(m2.group(1)), int(m2.group(2)), int(m2.group(3)))
            except Exception:
                d = None
        if d is None:
            detail.append({"file": str(f), "loaded": 0, "skipped": "無法判斷 trade_date"})
            continue
        try:
            n = load_daily_chip_from_tpex_csv(
                db=db,
                csv_path=f,
                trade_date=d,
                volume_in_shares=volume_in_shares,
            )
            total += int(n)
            detail.append({"file": str(f), "trade_date": str(d), "loaded": int(n)})
        except Exception as e:
            try:
                db.rollback()
            except Exception:
                pass
            detail.append({"file": str(f), "trade_date": str(d), "loaded": 0, "error": str(e)})

    return {
        "loaded_total": int(total),
        "file_count": len(files),
        "files": detail,
    }
