# backend/services/screening_engine.py - 飆風向上股、高危險出貨股、七因子
from datetime import date, timedelta
from typing import List, Optional, Tuple, Any
import pandas as pd
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.models import StockBasic, InstitutionalDaily, CustodianShareholders, KLineTechnical, DailyChip
from backend.services.stock_theme import infer_precise_group, compose_hot_tags
from backend.services.screening_bulk import (
    bulk_kline_on_date,
    bulk_institutional_nets,
    bulk_custodian_change,
    bulk_price_change_pct,
    bulk_foreign_trust_series,
    bulk_kd_cross,
    bulk_branch_nets,
    bulk_branch_factors,
    bulk_trust_metrics,
    bulk_custodian_structure,
)


# --- 法人名稱對照（FinMind）---
FOREIGN = "Foreign_Investor"
TRUST = "Investment_Trust"
DEALER_HEDGE = "Dealer_Hedging"
DEALER_SELF = "Dealer_Self"


def _safe_pos(v: Optional[float]) -> float:
    return float(v) if v is not None and v > 0 else 0.0


def _safe_neg_abs(v: Optional[float]) -> float:
    return float(abs(v)) if v is not None and v < 0 else 0.0


def _load_stock_meta(db: Session) -> dict[str, dict[str, str]]:
    rows = db.execute(text("SELECT stock_id, name, industry FROM stock_basic")).fetchall()
    return {
        str(r[0]): {
            "name": str(r[1] or ""),
            "industry": str(r[2] or "未知"),
        }
        for r in rows
        if r and r[0]
    }


def _load_theme_cache_map(db: Session) -> dict[str, dict[str, Any]]:
    try:
        rows = db.execute(
            text(
                """
                SELECT stock_id, precise_group, hot_tags
                FROM stock_theme_cache
                """
            )
        ).fetchall()
    except Exception:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        sid = str(r[0] or "").strip()
        if not sid:
            continue
        grp = str(r[1] or "").strip()
        tags_raw = str(r[2] or "[]")
        tags: list[str] = []
        try:
            parsed = __import__("json").loads(tags_raw)
            if isinstance(parsed, list):
                tags = [str(x).strip() for x in parsed if str(x).strip()]
        except Exception:
            tags = []
        out[sid] = {"precise_group": grp, "hot_tags": tags}
    return out


def _to_iso(value: date) -> str:
    return value.isoformat() if hasattr(value, "isoformat") else str(value)[:10]


def _holiday_window(lookback: int) -> int:
    return max(25, int(lookback) * 3 + 12)


def _safe_date_minus(d: date, days: int) -> date:
    try:
        return d - timedelta(days=days)
    except OverflowError:
        return date.min


def _get_institutional_net(db: Session, stock_id: str, as_of: date, lookback: int) -> Optional[float]:
    """外資+投信 淨買超合計（張數），lookback 日累計。"""
    start = _safe_date_minus(as_of, _holiday_window(lookback))
    rows = db.execute(
        text("""
            SELECT date, name, buy, sell FROM institutional_daily
            WHERE stock_id = :sid AND date <= :ed AND date > :sd
            ORDER BY date
        """),
        {"sid": stock_id, "ed": _to_iso(as_of), "sd": _to_iso(start)},
    ).fetchall()
    if not rows:
        return None
    df = pd.DataFrame(rows, columns=["date", "name", "buy", "sell"])
    df["net"] = (df["buy"] - df["sell"]) / 1000.0
    # 只算外資+投信
    df = df[df["name"].isin([FOREIGN, TRUST])]
    if df.empty:
        return None
    by_date = df.groupby("date")["net"].sum()
    by_date = by_date.sort_index()
    # 取最近 lookback 個交易日
    recent = by_date.tail(lookback)
    return float(recent.sum()) if len(recent) >= lookback else None


def _get_volume(db: Session, stock_id: str, d: date) -> Optional[int]:
    row = db.execute(
        text("""
            SELECT volume FROM kline_technical
            WHERE stock_id = :sid AND date = :d
              AND close IS NOT NULL AND close > 0
              AND volume IS NOT NULL AND volume > 0
        """),
        {"sid": stock_id, "d": _to_iso(d)},
    ).fetchone()
    return int(row[0]) if row and row[0] is not None else None


def _get_custodian_change(db: Session, stock_id: str, as_of: date, lookback_weeks: int = 2) -> Optional[float]:
    """集保戶數變化：用 level='17'（合計）行計算，最近 - 較早。正=增加，負=減少。"""
    rows = db.execute(
        text("""
            SELECT date, people FROM custodian_shareholders
            WHERE stock_id = :sid AND holding_shares_level = '17' AND date <= :ed
            ORDER BY date DESC
            LIMIT :n
        """),
        {"sid": stock_id, "ed": _to_iso(as_of), "n": lookback_weeks + 2},
    ).fetchall()
    if len(rows) < 2:
        return None
    return float(rows[0][1] - rows[-1][1])


def _get_custodian_people(db: Session, stock_id: str, as_of: date) -> Optional[int]:
    """取得最近一期集保戶數合計（level='17'）。"""
    row = db.execute(
        text("""
            SELECT people FROM custodian_shareholders
            WHERE stock_id = :sid AND holding_shares_level = '17' AND date <= :ed
            ORDER BY date DESC LIMIT 1
        """),
        {"sid": stock_id, "ed": _to_iso(as_of)},
    ).fetchone()
    return int(row[0]) if row and row[0] is not None else None


def _get_price_change_pct(db: Session, stock_id: str, as_of: date, lookback: int) -> Optional[float]:
    """近 lookback 日漲跌幅 %。"""
    start = _safe_date_minus(as_of, _holiday_window(lookback))
    rows = db.execute(
        text("""
            SELECT date, close FROM kline_technical
            WHERE stock_id = :sid AND date <= :ed AND date > :sd
              AND close IS NOT NULL AND close > 0
              AND volume IS NOT NULL AND volume > 0
            ORDER BY date
        """),
        {"sid": stock_id, "ed": _to_iso(as_of), "sd": _to_iso(start)},
    ).fetchall()
    if len(rows) < lookback:
        return None
    df = pd.DataFrame(rows, columns=["date", "close"])
    df = df.sort_values("date").tail(lookback + 1)
    if len(df) < 2:
        return None
    old_c = float(df["close"].iloc[0])
    new_c = float(df["close"].iloc[-1])
    if old_c and old_c > 0:
        return (new_c - old_c) / old_c * 100.0
    return None


def _main_force_net_from_chips(db: Session, stock_id: str, as_of: date, lookback: int) -> Optional[float]:
    """從分點資料計算主力淨買超：前十大買超分點淨買超 - 前十大賣超分點淨賣超（lookback 日累計）。"""
    start = _safe_date_minus(as_of, _holiday_window(lookback))
    rows = db.execute(
        text("""
            SELECT date, securities_trader_id, buy, sell FROM daily_chip
            WHERE stock_id = :sid AND date <= :ed AND date > :sd
        """),
        {"sid": stock_id, "ed": _to_iso(as_of), "sd": _to_iso(start)},
    ).fetchall()
    if not rows:
        return None
    df = pd.DataFrame(rows, columns=["date", "securities_trader_id", "buy", "sell"])
    df["net"] = df["buy"] - df["sell"]
    by_branch = df.groupby("securities_trader_id")["net"].sum()
    by_branch = by_branch.sort_values(ascending=False)
    buy_top = by_branch[by_branch > 0].head(10).sum()
    sell_top = by_branch[by_branch < 0].tail(10).sum()
    return float(buy_top + sell_top)  # sell_top 已是負數


def screening_rising_storm(
    db: Session,
    as_of: date,
    min_volume: int = 1000,
    use_branch_for_main: bool = True,
) -> List[dict]:
    """
    飆風向上股：主力短多 + 成交量 > min_volume + 籌碼集中（集保戶數減少為佳）。
    主力：有分點資料時用分點前十大淨買超；否則用外資+投信淨買超代替。
    """
    kdf = bulk_kline_on_date(db, as_of)
    if kdf.empty:
        return []
    stock_meta = _load_stock_meta(db)
    theme_cache = _load_theme_cache_map(db)
    branch_nets = bulk_branch_nets(db, as_of, (1, 5, 10)) if use_branch_for_main else {}
    inst_nets = bulk_institutional_nets(db, as_of, (1, 5, 10))
    branch_factors = bulk_branch_factors(db, as_of) if use_branch_for_main else {}
    trust_metrics = bulk_trust_metrics(db, as_of)
    cust_map = bulk_custodian_change(db, as_of)
    custodian_structure = bulk_custodian_structure(db, as_of)
    result = []
    for _, row in kdf.iterrows():
        stock_id = str(row["stock_id"])
        vol = row["volume"]
        if vol is None or pd.isna(vol) or int(vol) < min_volume:
            continue
        vol = int(vol)
        branch_values = branch_nets.get(stock_id, {})
        branch_complete = all(branch_values.get(lb) is not None for lb in (1, 5, 10))
        nets = branch_values if branch_complete else inst_nets.get(stock_id, {})
        main_source = "broker_branch" if branch_complete else "institutional_proxy"
        main_1 = nets.get(1)
        main_5 = nets.get(5)
        main_10 = nets.get(10)
        if main_1 is None or main_5 is None or main_10 is None:
            continue
        if main_1 <= 0 or main_5 <= 0 or main_10 <= 0:
            continue
        branch_factor = branch_factors.get(stock_id, {})
        trust = trust_metrics.get(stock_id, {})
        top1_ok = (
            branch_factor.get("max_side") == "buy"
            and branch_factor.get("max_ratio") is not None
            and float(branch_factor["max_ratio"]) >= 0.20
        )
        top10_ratio = branch_factor.get("top10_balance_ratio")
        top10_ok = top10_ratio is not None and float(top10_ratio) >= 1.0
        trust_ratio = trust.get("ratio_2d_pct")
        trust_ratio_ok = trust_ratio is not None and float(trust_ratio) >= 10.0
        trust_two_day_ok = bool(trust.get("two_day_buy"))
        retail = custodian_structure.get(stock_id, {})
        retail_people_change = retail.get("small_people_change") if retail.get("available") else None
        retail_sell_ok = retail_people_change is not None and float(retail_people_change) < 0
        cust = cust_map.get(stock_id, {})
        cust_delta = cust.get("delta")
        cust_people = cust.get("people")
        name = stock_meta.get(stock_id, {}).get("name", "")
        industry = stock_meta.get(stock_id, {}).get("industry", "未知")
        tc = theme_cache.get(stock_id, {})
        precise_group = str(tc.get("precise_group") or "").strip() or infer_precise_group(
            stock_id, industry, name
        )
        hot_tags = tc.get("hot_tags") or compose_hot_tags(
            stock_id=stock_id,
            stock_name=name,
            industry=industry,
            precise_group=precise_group,
            trust_recent3_net=trust.get("net_2d_lots"),
        )
        top1_avail = branch_factor.get("max_ratio") is not None
        top10_avail = top10_ratio is not None
        confirmation_values = [
            top1_ok,
            top10_ok,
            trust_ratio_ok,
            trust_two_day_ok,
            retail_sell_ok,
            bool(cust_delta is not None and cust_delta < 0),
        ]
        confirmation_pass = sum(1 for value in confirmation_values if value)
        available_confirmation = (
            int(top1_avail)
            + int(top10_avail)
            + int(trust_ratio is not None)
            + int(bool(trust.get("available")))
            + int(retail_people_change is not None)
            + int(cust_delta is not None)
        )
        # The public method calls for several independent confirmations. Do not
        # lower the bar when data is missing; disclose proxy/coverage instead.
        if available_confirmation >= 2 and confirmation_pass < 2:
            continue
        scale = max(float(vol), 1.0)
        main_strength = min(40.0, (_safe_pos(main_1) / scale * 18.0) + (_safe_pos(main_5) / scale * 8.0) + (_safe_pos(main_10) / scale * 4.0))
        confirmation_score = confirmation_pass * 8.0
        coverage_penalty = 0.0 if main_source == "broker_branch" else 12.0
        ranking_score = round(max(0.0, min(100.0, 32.0 + main_strength + confirmation_score - coverage_penalty)), 2)
        trust_ratio_text = f"{trust_ratio:.1f}%" if trust_ratio is not None else "缺資料"
        ranking_reason = (
            f"主力來源={'分點' if main_source == 'broker_branch' else '法人代理'}、"
            f"確認={confirmation_pass}/{max(available_confirmation, 1)}、投量比={trust_ratio_text}"
        )
        result.append({
            "stock_id": stock_id,
            "name": name,
            "industry": industry,
            "precise_group": precise_group,
            "hot_tags": hot_tags,
            "volume": vol,
            "main_1": main_1,
            "main_5": main_5,
            "main_10": main_10,
            "main_source": main_source,
            "main_is_proxy": main_source != "broker_branch",
            "top_branch_ratio": branch_factor.get("max_ratio"),
            "top10_balance_ratio": top10_ratio,
            "trust_ratio_2d_pct": trust_ratio,
            "trust_consecutive_buy_days": trust.get("consecutive_buy_days"),
            "retail_people_change": retail_people_change,
            "custodian_change": cust_delta,
            "custodian_people": cust_people,
            "ranking_score": ranking_score,
            "ranking_reason": ranking_reason,
            "factor_states": [
                {"id": "main_1d_buy", "state": "pass", "value": main_1, "source": main_source},
                {"id": "main_5d_buy", "state": "pass", "value": main_5, "source": main_source},
                {"id": "main_10d_buy", "state": "pass", "value": main_10, "source": main_source},
                {"id": "top_branch_20pct", "state": "pass" if top1_ok else ("fail" if top1_avail else "unknown"), "value": branch_factor.get("max_ratio")},
                {"id": "top10_buy_balance", "state": "pass" if top10_ok else ("fail" if top10_avail else "unknown"), "value": top10_ratio},
                {"id": "trust_volume_ratio_10pct", "state": "pass" if trust_ratio_ok else ("fail" if trust_ratio is not None else "unknown"), "value": trust_ratio},
                {"id": "trust_two_day_buy", "state": "pass" if trust_two_day_ok else ("fail" if trust.get("available") else "unknown"), "value": trust.get("consecutive_buy_days")},
                {"id": "retail_selling", "state": "pass" if retail_sell_ok else ("fail" if retail_people_change is not None else "unknown"), "value": retail_people_change},
                {"id": "custodian_concentration", "state": "pass" if cust_delta is not None and cust_delta < 0 else ("fail" if cust_delta is not None else "unknown"), "value": cust_delta},
            ],
            "factor_pass_count": 3 + confirmation_pass,
            "factor_available_count": 3 + available_confirmation,
        })
    result.sort(
        key=lambda x: (
            x.get("ranking_score", 0),
            _safe_pos(x.get("main_1")),
            _safe_pos(x.get("main_5")),
            _safe_pos(x.get("main_10")),
            x.get("volume", 0),
        ),
        reverse=True,
    )
    return result


def screening_high_risk(
    db: Session,
    as_of: date,
    lookback_short: int = 5,
    rise_threshold_pct: float = 10.0,
    min_volume: int = 1000,
    use_branch_for_main: bool = True,
) -> List[dict]:
    """
    高危險出貨股：四特徵中至少三項。
    1. 短線漲幅過大  2. 主力持續賣超  3. TDCC 小額級距散戶增加  4. 集保總戶數增加
    """
    kdf = bulk_kline_on_date(db, as_of)
    if kdf.empty:
        return []
    stock_meta = _load_stock_meta(db)
    theme_cache = _load_theme_cache_map(db)
    branch_nets = bulk_branch_nets(db, as_of, (1, 5, 10)) if use_branch_for_main else {}
    inst_nets = bulk_institutional_nets(db, as_of, (1, 5, 10))
    custodian_structure = bulk_custodian_structure(db, as_of)
    cust_map = bulk_custodian_change(db, as_of)
    rise_map = bulk_price_change_pct(db, as_of, lookback_short)
    result = []
    for _, row in kdf.iterrows():
        stock_id = str(row["stock_id"])
        vol = row["volume"]
        if vol is None or pd.isna(vol) or int(vol) < min_volume:
            continue
        vol = int(vol)
        branch_values = branch_nets.get(stock_id, {})
        branch_complete = all(branch_values.get(lb) is not None for lb in (1, 5, 10))
        nets = branch_values if branch_complete else inst_nets.get(stock_id, {})
        main_source = "broker_branch" if branch_complete else "institutional_proxy"
        main_1 = nets.get(1)
        main_5 = nets.get(5)
        main_10 = nets.get(10)
        rise = rise_map.get(stock_id)
        cond_rise = None if rise is None else bool(rise >= rise_threshold_pct)
        main_available = all(value is not None for value in (main_1, main_5, main_10))
        cond_main_sell = (
            None
            if not main_available
            else bool(main_1 < 0 and main_5 < 0 and main_10 < 0)
        )
        structure = custodian_structure.get(stock_id, {})
        retail_people_change = structure.get("small_people_change")
        retail_percent_change = structure.get("small_percent_change")
        cond_retail_buy = (
            None
            if not structure.get("available")
            else bool((retail_people_change or 0) > 0 or (retail_percent_change or 0) > 0)
        )
        cust = cust_map.get(stock_id, {})
        cust_delta = cust.get("delta")
        cond_cust_up = None if cust_delta is None else (cust_delta > 0)
        checks = [cond_rise, cond_main_sell, cond_retail_buy, cond_cust_up]
        available = [x for x in checks if x is not None]
        score = sum(1 for x in available if x)
        need = 3
        if len(available) >= 3 and score >= need:
            cust_people = cust.get("people")
            name = stock_meta.get(stock_id, {}).get("name", "")
            industry = stock_meta.get(stock_id, {}).get("industry", "未知")
            tc = theme_cache.get(stock_id, {})
            precise_group = str(tc.get("precise_group") or "").strip() or infer_precise_group(
                stock_id, industry, name
            )
            rise_excess = max(0.0, float((rise or 0) - rise_threshold_pct))
            main_sell_strength = _safe_neg_abs(main_1) * 1.0 + _safe_neg_abs(main_5) * 0.7 + _safe_neg_abs(main_10) * 0.5
            cust_up_strength = max(0.0, float(cust_delta or 0))
            ranking_score = round(
                score * 1000.0
                + rise_excess * 6.0
                + main_sell_strength * 0.12
                + cust_up_strength * 0.25,
                2,
            )
            ranking_reason = (
                f"命中={score}/{need}、漲幅超標={rise_excess:.1f}% 、"
                f"主力賣超強度={main_sell_strength:.1f}、戶數增加={cust_up_strength:.1f}"
            )
            hot_tags = tc.get("hot_tags") or compose_hot_tags(
                stock_id=stock_id,
                stock_name=name,
                industry=industry,
                precise_group=precise_group,
                trust_recent3_net=None,
            )
            result.append({
                "stock_id": stock_id,
                "name": name,
                "industry": industry,
                "precise_group": precise_group,
                "hot_tags": hot_tags,
                "volume": vol,
                "rise_pct": rise,
                "main_1": main_1,
                "main_5": main_5,
                "main_10": main_10,
                "main_source": main_source,
                "main_is_proxy": main_source != "broker_branch",
                "custodian_change": cust_delta,
                "custodian_people": cust_people,
                "retail_people_change": retail_people_change,
                "retail_percent_change": retail_percent_change,
                "score": score,
                "required": need,
                "available_factor_count": len(available),
                "cond_rise": (None if cond_rise is None else bool(cond_rise)),
                "cond_main_sell": (None if cond_main_sell is None else bool(cond_main_sell)),
                "cond_retail_buy": (None if cond_retail_buy is None else bool(cond_retail_buy)),
                "cond_cust_up": (None if cond_cust_up is None else bool(cond_cust_up)),
                "ranking_score": ranking_score,
                "ranking_reason": ranking_reason,
                "factor_states": [
                    {"id": "price_runup", "state": "pass" if cond_rise else ("fail" if cond_rise is not None else "unknown"), "value": rise},
                    {"id": "main_force_selling", "state": "pass" if cond_main_sell else ("fail" if cond_main_sell is not None else "unknown"), "value": main_5, "source": main_source},
                    {"id": "retail_buying", "state": "pass" if cond_retail_buy else ("fail" if cond_retail_buy is not None else "unknown"), "value": retail_people_change},
                    {"id": "custodian_accounts_rising", "state": "pass" if cond_cust_up else ("fail" if cond_cust_up is not None else "unknown"), "value": cust_delta},
                ],
            })
    result.sort(
        key=lambda x: (
            x.get("score", 0),
            x.get("ranking_score", 0),
            _safe_neg_abs(x.get("main_1")),
            _safe_neg_abs(x.get("main_5")),
            _safe_neg_abs(x.get("main_10")),
            x.get("rise_pct") or 0,
            x.get("custodian_change") or 0,
        ),
        reverse=True,
    )
    return result


# --- 七因子：1 最大主力 2 前十大主力 3 外資連續 4 投信連續 5 外資轉向 6 投信轉向 7 KD 交叉 ---
def _foreign_trust_series(db: Session, stock_id: str, as_of: date, n_days: int) -> Tuple[Optional[pd.Series], Optional[pd.Series]]:
    """外資、投信 每日淨買超（張）序列。"""
    start = _safe_date_minus(as_of, _holiday_window(n_days))
    rows = db.execute(
        text("""
            SELECT date, name, buy, sell FROM institutional_daily
            WHERE stock_id = :sid AND date <= :ed AND date > :sd ORDER BY date
        """),
        {"sid": stock_id, "ed": _to_iso(as_of), "sd": _to_iso(start)},
    ).fetchall()
    if not rows:
        return None, None
    df = pd.DataFrame(rows, columns=["date", "name", "buy", "sell"])
    df["net"] = (df["buy"] - df["sell"]) / 1000.0
    f = df[df["name"] == FOREIGN].groupby("date")["net"].sum()
    t = df[df["name"] == TRUST].groupby("date")["net"].sum()
    return f.reindex(sorted(f.index)), t.reindex(sorted(t.index))


def _kd_cross(db: Session, stock_id: str, as_of: date) -> Optional[str]:
    """黃金交叉=golden, 死亡交叉=death, 無=neutral。"""
    start = _safe_date_minus(as_of, max(30, _holiday_window(10)))
    rows = db.execute(
        text("""
            SELECT date, kd_k, kd_d FROM kline_technical
            WHERE stock_id = :sid AND date <= :ed AND date > :sd
              AND close IS NOT NULL AND close > 0
              AND volume IS NOT NULL AND volume > 0
            ORDER BY date
        """),
        {"sid": stock_id, "ed": _to_iso(as_of), "sd": _to_iso(start)},
    ).fetchall()
    if len(rows) < 3:
        return None
    df = pd.DataFrame(rows, columns=["date", "k", "d"])
    df = df.dropna(subset=["k", "d"])
    if len(df) < 2:
        return None
    prev, cur = df.iloc[-2], df.iloc[-1]
    if prev["k"] <= prev["d"] and cur["k"] > cur["d"]:
        return "golden"
    if prev["k"] >= prev["d"] and cur["k"] < cur["d"]:
        return "death"
    return "neutral"


def _max_branch_ratio(db: Session, stock_id: str, d: date) -> Optional[Tuple[float, str]]:
    """單一券商分點占當日買賣量比例，回傳 (ratio, 'buy'|'sell')。>0.2 為最大主力。"""
    rows = db.execute(
        text("""
            SELECT securities_trader_id, buy, sell FROM daily_chip
            WHERE stock_id = :sid AND date = :d
        """),
        {"sid": stock_id, "d": _to_iso(d)},
    ).fetchall()
    if not rows:
        return None
    df = pd.DataFrame(rows, columns=["tid", "buy", "sell"])
    total_buy = df["buy"].sum()
    total_sell = df["sell"].sum()
    total = total_buy + total_sell
    if total <= 0:
        return None
    df["buy_ratio"] = df["buy"] / total
    df["sell_ratio"] = df["sell"] / total
    max_buy_ratio = df["buy_ratio"].max()
    max_sell_ratio = df["sell_ratio"].max()
    if max_buy_ratio >= 0.2 and max_buy_ratio >= max_sell_ratio:
        return (float(max_buy_ratio), "buy")
    if max_sell_ratio >= 0.2:
        return (float(max_sell_ratio), "sell")
    return None


def _top10_main_force(db: Session, stock_id: str, d: date) -> Optional[Tuple[float, float]]:
    """前十大買超合計、前十大賣超合計（張）。回傳 (buy_total, sell_total)。"""
    rows = db.execute(
        text("""
            SELECT buy, sell FROM daily_chip WHERE stock_id = :sid AND date = :d
        """),
        {"sid": stock_id, "d": _to_iso(d)},
    ).fetchall()
    if not rows:
        return None
    df = pd.DataFrame(rows, columns=["buy", "sell"])
    df["net"] = df["buy"] - df["sell"]
    buy_top = df.nlargest(10, "net")["net"].sum()
    sell_bottom = df.nsmallest(10, "net")["net"].sum()
    return (float(buy_top), float(sell_bottom))


def screening_seven_factors(
    db: Session,
    as_of: date,
    min_volume: int = 1000,
    consecutive_days: int = 3,
    use_branch: bool = True,
) -> List[dict]:
    """
    七因子篩選：每檔股票回傳 7 個因子的多空符合與計數。
    多頭條件：f1 最大主力買>20%, f2 前十大買氣強, f3 外資連買, f4 投信連買, f5 外資轉買, f6 投信轉買, f7 KD 黃金交叉。
    """
    kdf = bulk_kline_on_date(db, as_of)
    if kdf.empty:
        return []
    stock_meta = _load_stock_meta(db)
    fdf, tdf = bulk_foreign_trust_series(db, as_of, 15)
    f_by_sid = (
        {str(sid): grp.sort_values("date")["net"] for sid, grp in fdf.groupby("stock_id", sort=False)}
        if not fdf.empty
        else {}
    )
    t_by_sid = (
        {str(sid): grp.sort_values("date")["net"] for sid, grp in tdf.groupby("stock_id", sort=False)}
        if not tdf.empty
        else {}
    )
    kd_map = bulk_kd_cross(db, as_of)
    branch_factor_map = bulk_branch_factors(db, as_of) if use_branch else {}
    result = []
    for _, row in kdf.iterrows():
        stock_id = str(row["stock_id"])
        vol = row["volume"]
        if vol is None or pd.isna(vol) or int(vol) < min_volume:
            continue
        vol = int(vol)
        f_sub = f_by_sid.get(stock_id)
        t_sub = t_by_sid.get(stock_id)
        f_series = f_sub if f_sub is not None and len(f_sub) else None
        t_series = t_sub if t_sub is not None and len(t_sub) else None
        f_consec_buy = 0
        f_consec_sell = 0
        if f_series is not None and len(f_series) >= consecutive_days:
            tail = f_series.tail(consecutive_days)
            if (tail > 0).all():
                f_consec_buy = consecutive_days
            elif (tail < 0).all():
                f_consec_sell = consecutive_days
        t_consec_buy = 0
        t_consec_sell = 0
        if t_series is not None and len(t_series) >= consecutive_days:
            tail = t_series.tail(consecutive_days)
            if (tail > 0).all():
                t_consec_buy = consecutive_days
            elif (tail < 0).all():
                t_consec_sell = consecutive_days
        f_turn_buy = False
        f_turn_sell = False
        if f_series is not None and len(f_series) >= consecutive_days + 1:
            last = f_series.iloc[-1]
            prev_tail = f_series.iloc[-1 - consecutive_days : -1]
            if (prev_tail < 0).all() and last > 0:
                f_turn_buy = True
            if (prev_tail > 0).all() and last < 0:
                f_turn_sell = True
        t_turn_buy = False
        t_turn_sell = False
        if t_series is not None and len(t_series) >= consecutive_days + 1:
            last = t_series.iloc[-1]
            prev_tail = t_series.iloc[-1 - consecutive_days : -1]
            if (prev_tail < 0).all() and last > 0:
                t_turn_buy = True
            if (prev_tail > 0).all() and last < 0:
                t_turn_sell = True
        kd = kd_map.get(stock_id)
        branch_factor = branch_factor_map.get(stock_id)
        f1_bull, f1_bear = False, False
        f2_bull, f2_bear = False, False
        if branch_factor:
            ratio = branch_factor.get("max_ratio")
            side = branch_factor.get("max_side")
            if ratio is not None and float(ratio) >= 0.2:
                f1_bull = side == "buy"
                f1_bear = side == "sell"
            buy_t = float(branch_factor.get("top10_buy_net") or 0.0)
            sell_t = float(branch_factor.get("top10_sell_net") or 0.0)
            if sell_t < 0 and buy_t > abs(sell_t) * 1.5:
                f2_bull = True
            elif sell_t < 0 and abs(sell_t) > buy_t * 1.5:
                f2_bear = True
        f3_bull = f_consec_buy >= consecutive_days
        f3_bear = f_consec_sell >= consecutive_days
        f4_bull = t_consec_buy >= consecutive_days
        f4_bear = t_consec_sell >= consecutive_days
        f5_bull = f_turn_buy
        f5_bear = f_turn_sell
        f6_bull = t_turn_buy
        f6_bear = t_turn_sell
        f7_bull = kd == "golden"
        f7_bear = kd == "death"
        factors_bull = [f1_bull, f2_bull, f3_bull, f4_bull, f5_bull, f6_bull, f7_bull]
        factors_bear = [f1_bear, f2_bear, f3_bear, f4_bear, f5_bear, f6_bear, f7_bear]
        factor_available = [
            branch_factor is not None,
            branch_factor is not None,
            f_series is not None and len(f_series) >= consecutive_days,
            t_series is not None and len(t_series) >= consecutive_days,
            f_series is not None and len(f_series) >= consecutive_days + 1,
            t_series is not None and len(t_series) >= consecutive_days + 1,
            kd is not None,
        ]
        count_bull = sum(factors_bull)
        count_bear = sum(factors_bear)
        result.append({
            "stock_id": stock_id,
            "name": stock_meta.get(stock_id, {}).get("name", ""),
            "volume": vol,
            "factors_bull": factors_bull,
            "factors_bear": factors_bear,
            "factor_available": factor_available,
            "count_bull": count_bull,
            "count_bear": count_bear,
            "available_count": sum(factor_available),
            "f3_f_consec": f_consec_buy or -f_consec_sell,
            "f4_t_consec": t_consec_buy or -t_consec_sell,
            "f5_f_turn": "buy" if f_turn_buy else "sell" if f_turn_sell else "neutral",
            "f6_t_turn": "buy" if t_turn_buy else "sell" if t_turn_sell else "neutral",
            "top_branch_ratio": branch_factor.get("max_ratio") if branch_factor else None,
            "top_branch_side": branch_factor.get("max_side") if branch_factor else None,
            "top10_balance_ratio": branch_factor.get("top10_balance_ratio") if branch_factor else None,
            "kd": kd,
            "factor_states": [
                {
                    "id": factor_id,
                    "state": "unknown" if not factor_available[idx] else "pass" if factors_bull[idx] else "bear" if factors_bear[idx] else "neutral",
                }
                for idx, factor_id in enumerate(
                    ["max_branch", "top10_branch", "foreign_consecutive", "trust_consecutive", "foreign_turn", "trust_turn", "kd_cross"]
                )
            ],
        })
    return result


def generate_signal(
    db: Session,
    stock_id: str,
    as_of: date,
    seven_result: Optional[dict] = None,
    high_risk_result: Optional[dict] = None,
    stop_loss_pct: float = 6.0,
) -> dict:
    """
    依七因子與高危險結果產生買賣訊號與建議倉位、停損。
    強勢買進：七因子>=5 多頭；一般：主力短多+技術確認；觀察：部分符合。
    強勢賣出：高危險四特徵>=3；一般：主力轉賣+技術轉弱；停利：達目標或籌碼鬆動。
    """
    stock_id = str(stock_id)
    name_row = db.execute(text("SELECT name FROM stock_basic WHERE stock_id = :sid"), {"sid": stock_id}).fetchone()
    name = name_row[0] if name_row else ""
    close_row = db.execute(
        text(
            """
            SELECT close FROM kline_technical
            WHERE stock_id = :sid AND date = :d
              AND close IS NOT NULL AND close > 0
              AND volume IS NOT NULL AND volume > 0
            """
        ),
        {"sid": stock_id, "d": _to_iso(as_of)},
    ).fetchone()
    close = float(close_row[0]) if close_row and close_row[0] is not None else None
    # 預設
    out = {
        "stock_id": stock_id,
        "name": name,
        "as_of": str(as_of),
        "close": close,
        "signal_type": "neutral",
        "position_pct_min": 0,
        "position_pct_max": 0,
        "target_price": None,
        "stop_loss_price": None,
        "stop_loss_pct": stop_loss_pct,
        "reason": [],
    }
    if close is None or close <= 0:
        return out
    # 強勢賣出優先
    if high_risk_result and high_risk_result.get("stock_id") == stock_id:
        out["signal_type"] = "strong_sell"
        out["position_pct_min"] = 0
        out["position_pct_max"] = 0
        out["reason"].append("高危險出貨特徵")
        out["stop_loss_price"] = round(close * (1 - stop_loss_pct / 100), 2)
        return out
    # 七因子
    count_bull = 0
    if seven_result and seven_result.get("stock_id") == stock_id:
        count_bull = seven_result.get("count_bull", 0)
        count_bear = seven_result.get("count_bear", 0)
        if count_bear >= 5:
            out["signal_type"] = "strong_sell"
            out["reason"].append("七因子空頭>=5")
            out["stop_loss_price"] = round(close * (1 - stop_loss_pct / 100), 2)
            return out
    if count_bull >= 5:
        out["signal_type"] = "strong_buy"
        out["position_pct_min"] = 70
        out["position_pct_max"] = 100
        out["reason"].append("七因子多頭>=5")
        out["target_price"] = round(close * 1.15, 2)
        out["stop_loss_price"] = round(close * (1 - stop_loss_pct / 100), 2)
        return out
    main_1 = _get_institutional_net(db, stock_id, as_of, 1)
    main_5 = _get_institutional_net(db, stock_id, as_of, 5)
    main_10 = _get_institutional_net(db, stock_id, as_of, 10)
    kd = _kd_cross(db, stock_id, as_of)
    if main_1 and main_5 and main_10 and main_1 > 0 and main_5 > 0 and main_10 > 0 and kd == "golden":
        out["signal_type"] = "normal_buy"
        out["position_pct_min"] = 40
        out["position_pct_max"] = 70
        out["reason"].append("主力短多+KD黃金交叉")
        out["target_price"] = round(close * 1.10, 2)
        out["stop_loss_price"] = round(close * (1 - stop_loss_pct / 100), 2)
        return out
    if count_bull >= 1 or (main_1 and main_1 > 0):
        out["signal_type"] = "observe_buy"
        out["position_pct_min"] = 0
        out["position_pct_max"] = 20
        out["reason"].append("部分條件符合")
        out["stop_loss_price"] = round(close * (1 - stop_loss_pct / 100), 2)
        return out
    if main_1 is not None and main_5 is not None and main_1 < 0 and main_5 < 0 and kd == "death":
        out["signal_type"] = "normal_sell"
        out["reason"].append("主力轉賣+KD死亡交叉")
        out["stop_loss_price"] = round(close * (1 - stop_loss_pct / 100), 2)
        return out
    return out


def screening_triple_confirmation(
    db: Session,
    as_of: date,
    min_volume: int = 1500,
    breakout_lookback: int = 100,
    min_industry_breadth: float = 0.35,
) -> List[dict]:
    """
    三重客觀驗證（全台股）：
    1) 技術面領先表態：長區間壓力突破 + 趨勢轉強 + 量能放大
    2) 投信剛介入：最近 3 日有連續買超，且此前 7 日尚未大幅連買
    3) 族群共識：所屬產業同日「熱度」達門檻
    """
    k_start = _safe_date_minus(as_of, 260)
    inst_start = _safe_date_minus(as_of, 45)

    k_rows = db.execute(
        text(
            """
            SELECT stock_id, date, open, high, low, close, volume, ma20, ma20_slope_pct
            FROM kline_technical
            WHERE date BETWEEN :sd AND :ed
              AND open IS NOT NULL AND high IS NOT NULL AND low IS NOT NULL AND close IS NOT NULL
              AND open > 0 AND high > 0 AND low > 0 AND close > 0
              AND volume IS NOT NULL AND volume > 0
            ORDER BY stock_id, date
            """
        ),
        {"sd": _to_iso(k_start), "ed": _to_iso(as_of)},
    ).fetchall()
    if not k_rows:
        return []

    stock_rows = db.execute(
        text("SELECT stock_id, name, industry FROM stock_basic")
    ).fetchall()
    stock_meta = {
        str(r[0]): {"name": str(r[1] or ""), "industry": str(r[2] or "未知")}
        for r in stock_rows
        if r[0]
    }
    theme_cache = _load_theme_cache_map(db)

    # 基本面：最新月營收 YOY + 最新 EPS
    try:
        rev_rows = db.execute(
            text(
                """
                WITH x AS (
                  SELECT stock_id, date, yoy_pct,
                         ROW_NUMBER() OVER (PARTITION BY stock_id ORDER BY date DESC) AS rn
                  FROM monthly_revenue
                  WHERE date <= :as_of
                )
                SELECT stock_id, date, yoy_pct
                FROM x WHERE rn = 1
                """
            ),
            {"as_of": _to_iso(as_of)},
        ).fetchall()
    except Exception:
        rev_rows = []
    rev_map = {
        str(r[0]): {
            "date": str(r[1]),
            "yoy_pct": (float(r[2]) if r[2] is not None else None),
        }
        for r in rev_rows
        if r and r[0]
    }
    try:
        eps_rows = db.execute(
            text(
                """
                WITH x AS (
                  SELECT stock_id, date, eps_basic, eps_diluted,
                         ROW_NUMBER() OVER (PARTITION BY stock_id ORDER BY date DESC) AS rn
                  FROM quarterly_eps
                  WHERE date <= :as_of
                )
                SELECT stock_id, date, eps_basic, eps_diluted
                FROM x WHERE rn = 1
                """
            ),
            {"as_of": _to_iso(as_of)},
        ).fetchall()
    except Exception:
        eps_rows = []
    eps_map = {
        str(r[0]): {
            "date": str(r[1]),
            "eps_basic": (float(r[2]) if r[2] is not None else None),
            "eps_diluted": (float(r[3]) if r[3] is not None else None),
        }
        for r in eps_rows
        if r and r[0]
    }

    inst_rows = db.execute(
        text(
            """
            SELECT stock_id, date, buy, sell
            FROM institutional_daily
            WHERE name = :n AND date BETWEEN :sd AND :ed
            ORDER BY stock_id, date
            """
        ),
        {"n": TRUST, "sd": _to_iso(inst_start), "ed": _to_iso(as_of)},
    ).fetchall()

    kdf = pd.DataFrame(
        k_rows,
        columns=["stock_id", "date", "open", "high", "low", "close", "volume", "ma20", "ma20_slope_pct"],
    )
    kdf["stock_id"] = kdf["stock_id"].astype(str)
    kdf["date"] = pd.to_datetime(kdf["date"])
    for c in ["open", "high", "low", "close", "volume", "ma20", "ma20_slope_pct"]:
        kdf[c] = pd.to_numeric(kdf[c], errors="coerce")

    trust_by_sid: dict[str, pd.Series] = {}
    if inst_rows:
        idf = pd.DataFrame(inst_rows, columns=["stock_id", "date", "buy", "sell"])
        idf["stock_id"] = idf["stock_id"].astype(str)
        idf["date"] = pd.to_datetime(idf["date"])
        idf["buy"] = pd.to_numeric(idf["buy"], errors="coerce").fillna(0.0)
        idf["sell"] = pd.to_numeric(idf["sell"], errors="coerce").fillna(0.0)
        # institutional_daily uses shares; the strategy and UI use board lots.
        idf["net"] = (idf["buy"] - idf["sell"]) / 1000.0
        daily_trust = idf.groupby(["stock_id", "date"], as_index=False)["net"].sum()
        for sid, grp in daily_trust.groupby("stock_id", sort=False):
            s = grp.sort_values("date").set_index("date")["net"]
            trust_by_sid[str(sid)] = s

    # 先算每檔「技術熱度」供產業廣度使用
    stock_hot: dict[str, bool] = {}
    stock_signal: dict[str, dict[str, Any]] = {}
    for sid, g in kdf.groupby("stock_id", sort=False):
        g = g.sort_values("date").tail(170).reset_index(drop=True)
        if len(g) < 80:
            continue
        cur = g.iloc[-1]
        if pd.Timestamp(cur["date"]).date() != as_of:
            continue

        close = float(cur["close"])
        vol = float(cur["volume"] or 0)
        ma20 = float(cur["ma20"]) if pd.notna(cur["ma20"]) else None
        slope = float(cur["ma20_slope_pct"]) if pd.notna(cur["ma20_slope_pct"]) else 0.0

        base = g.iloc[:-5].tail(breakout_lookback)
        if base.empty:
            continue
        pressure = float(base["high"].max())
        avg20_vol = float(g["volume"].tail(20).mean() or 0.0)
        vol_ratio = (vol / avg20_vol) if avg20_vol > 0 else 0.0
        breakout_recent = float(g["close"].tail(3).max()) >= pressure * 0.98
        breakout_ok = close >= pressure * 0.98 or breakout_recent
        trend_ok = (ma20 is not None) and (close >= ma20 * 0.98) and (slope >= -0.05)
        hot = trend_ok and vol_ratio >= 1.0
        stock_hot[str(sid)] = bool(hot)

        stock_signal[str(sid)] = {
            "close": close,
            "volume": int(vol),
            "ma20": ma20,
            "ma20_slope_pct": slope,
            "pressure_break_price": round(pressure, 2),
            "volume_ratio": round(vol_ratio, 2),
            "breakout_ok": bool(breakout_ok),
            "tech_breakout_ok": bool((breakout_ok and vol_ratio >= 0.9) or (trend_ok and vol_ratio >= 1.2)),
            "tech_hot": bool(hot),
        }

    # 族群熱度（嚴格使用精細族群，不混用 coarse industry）
    industry_total: dict[str, int] = {}
    industry_hot: dict[str, int] = {}
    sid_group_map: dict[str, str] = {}
    for sid, hot in stock_hot.items():
        precise = str(theme_cache.get(sid, {}).get("precise_group") or "").strip()
        if not precise:
            continue
        sid_group_map[sid] = precise
        industry_total[precise] = industry_total.get(precise, 0) + 1
        if hot:
            industry_hot[precise] = industry_hot.get(precise, 0) + 1

    # 投信剛介入 + 三重交集
    trust_recency_floor = pd.Timestamp(_safe_date_minus(as_of, 12))
    out: list[dict[str, Any]] = []
    for sid, sig in stock_signal.items():
        if sig["volume"] < min_volume:
            continue

        trust_ok = False
        trust_recent3 = 0.0
        trust_prior7 = 0.0
        by_d_full = trust_by_sid.get(sid)
        if by_d_full is not None and not by_d_full.empty:
            by_d = by_d_full.tail(12)
            latest_trust_ts = pd.Timestamp(by_d.index[-1])
            recent3 = by_d.tail(3)
            recent5 = by_d.tail(5)
            prior7 = by_d.iloc[max(0, len(by_d) - 10): max(0, len(by_d) - 3)]
            trust_recent3 = float(recent3.sum()) if len(recent3) else 0.0
            trust_prior7 = float(prior7.sum()) if len(prior7) else 0.0
            trust_ok = (
                latest_trust_ts >= trust_recency_floor
                and len(recent3) >= 2
                and (recent3 > 0).sum() >= 1
                and float(recent5.sum()) > 0
                and (trust_prior7 <= 0 or float(recent5.sum()) >= trust_prior7 * 0.2)
            )

        coarse_industry = stock_meta.get(sid, {}).get("industry", "未知")
        stock_name = stock_meta.get(sid, {}).get("name", "")
        precise_group = sid_group_map.get(sid) or str(theme_cache.get(sid, {}).get("precise_group") or "").strip()
        if not precise_group:
            continue
        total_n = industry_total.get(precise_group, 0)
        hot_n = industry_hot.get(precise_group, 0)
        breadth = (hot_n / total_n) if total_n > 0 else 0.0
        industry_ok = total_n >= 3 and breadth >= min_industry_breadth
        rev = rev_map.get(sid, {})
        eps = eps_map.get(sid, {})
        yoy = rev.get("yoy_pct")
        eps_basic = eps.get("eps_basic")
        fundamental_ok = (yoy is not None and yoy > 0) and (eps_basic is not None and eps_basic > 0)

        # 三重策略硬條件：三層都要成立（技術 + 投信 + 基本面&族群）
        third_layer_ok = bool(industry_ok and fundamental_ok)
        pillar_ok = int(bool(sig["tech_breakout_ok"])) + int(bool(trust_ok)) + int(bool(third_layer_ok))
        if pillar_ok < 3:
            continue

        # 綜合分數
        tech_score = (40.0 if sig["tech_breakout_ok"] else 20.0) + min(max((sig["volume_ratio"] - 1.0) * 10.0, 0.0), 15.0)
        trust_score = (25.0 if trust_ok else 8.0) + min(max(trust_recent3 / 1000.0, 0.0), 18.0) - min(max(trust_prior7 / 1500.0, 0.0), 8.0)
        group_score = (20.0 if industry_ok else 6.0) + min(max((breadth - min_industry_breadth) * 35.0, 0.0), 12.0)
        fundamental_score = 10.0 + min(max((yoy or 0.0) / 10.0, 0.0), 12.0) + min(max((eps_basic or 0.0), 0.0), 8.0)
        ranking_score = round(min(100.0, tech_score + trust_score + group_score + fundamental_score), 2)

        tech_reason = (
            f"壓力突破：收盤 {sig['close']:.2f} 逼近／突破壓力 {sig['pressure_break_price']:.2f}"
            if sig.get("breakout_ok")
            else f"均線轉強放量：收盤 {sig['close']:.2f} 站穩月線（區間壓力 {sig['pressure_break_price']:.2f}）"
        )
        reasons = [
            tech_reason,
            f"量能放大：量比 {sig['volume_ratio']:.2f}",
            f"投信剛介入：近3日淨買 {int(trust_recent3)} 張（前7日 {int(trust_prior7)} 張）",
            f"族群熱度：{precise_group} {hot_n}/{total_n}（{breadth*100:.1f}%）",
            f"月營收YOY：{yoy:.1f}%；EPS：{eps_basic:.2f}",
        ]
        if not sig["tech_breakout_ok"]:
            reasons.append("技術面：未完全突破，先列觀察")
        if not trust_ok:
            reasons.append("投信：連買力道偏弱")
        if not industry_ok:
            reasons.append("族群熱度：尚未全面共振")

        hot_tags = compose_hot_tags(
            stock_id=sid,
            stock_name=stock_name,
            industry=coarse_industry,
            precise_group=precise_group,
            volume_ratio=sig.get("volume_ratio"),
            trust_recent3_net=trust_recent3,
            breadth=breadth,
            yoy=yoy,
            eps=eps_basic,
            tech_breakout_ok=bool(sig.get("tech_breakout_ok")),
        )
        cached_tags = theme_cache.get(sid, {}).get("hot_tags") or []
        for t in cached_tags:
            if t not in hot_tags:
                hot_tags.insert(0, t)
        hot_tags = hot_tags[:8]

        out.append(
            {
                "stock_id": sid,
                "name": stock_name,
                "industry": coarse_industry,
                "precise_group": precise_group,
                "hot_tags": hot_tags,
                "close": sig["close"],
                "volume": sig["volume"],
                "ma20": sig["ma20"],
                "ma20_slope_pct": round(sig["ma20_slope_pct"], 3),
                "pressure_break_price": sig["pressure_break_price"],
                "volume_ratio": sig["volume_ratio"],
                "trust_recent3_net": int(round(trust_recent3)),
                "trust_prior7_net": int(round(trust_prior7)),
                "industry_hot_count": hot_n,
                "industry_total_count": total_n,
                "industry_breadth": round(breadth, 4),
                "fundamental_revenue_yoy": round(yoy, 2) if yoy is not None else None,
                "fundamental_revenue_date": rev.get("date"),
                "fundamental_eps_basic": round(eps_basic, 4) if eps_basic is not None else None,
                "fundamental_eps_date": eps.get("date"),
                "pillar_ok_count": pillar_ok,
                "ranking_score": ranking_score,
                "ranking_reason": "；".join(reasons),
            }
        )

    out.sort(
        key=lambda x: (
            x.get("ranking_score", 0),
            x.get("industry_breadth", 0),
            x.get("trust_recent3_net", 0),
            x.get("volume_ratio", 0),
        ),
        reverse=True,
    )
    return out
