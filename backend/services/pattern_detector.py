"""技術型態偵測器：
- rule-based：從日/週 K 線 OHLCV 以幾何關係偵測常見型態
- ai-assisted：以 Gemini/OpenAI 分析近期 bars，回傳結構化型態 + 錨點
輸出錨點格式：
  {"date": "YYYY-MM-DD", "price": 123.4, "role": "LS|H|RS|T1|..."}
前端可按「角色」在圖上畫趨勢線、頸線、目標投射。
"""
from __future__ import annotations

import json
import math
import re
from typing import Any, Optional

import numpy as np

from backend.config import get_settings

settings = get_settings()
from backend.services.pattern_catalog import find_spec, get_catalog


# ======================= utilities =======================
def _find_pivots(bars: list[dict], win: int = 3) -> tuple[list[int], list[int]]:
    """找 swing 高/低 (pivot) index；win=左右各 win 根皆較低(高) 則為高(低)點。"""
    n = len(bars)
    peaks, troughs = [], []
    highs = [b["high"] for b in bars]
    lows = [b["low"] for b in bars]
    for i in range(win, n - win):
        lh = highs[i - win : i]
        rh = highs[i + 1 : i + 1 + win]
        ll = lows[i - win : i]
        rl = lows[i + 1 : i + 1 + win]
        if highs[i] > max(lh) and highs[i] >= max(rh):
            peaks.append(i)
        if lows[i] < min(ll) and lows[i] <= min(rl):
            troughs.append(i)
    return peaks, troughs


def _anchor(bar: dict, price: float, role: str) -> dict:
    return {"date": bar["date"], "price": round(float(price), 2), "role": role}


def _body(bar: dict) -> float:
    return abs(bar["close"] - bar["open"])


def _upper_shadow(bar: dict) -> float:
    return bar["high"] - max(bar["open"], bar["close"])


def _lower_shadow(bar: dict) -> float:
    return min(bar["open"], bar["close"]) - bar["low"]


def _is_bull(bar: dict) -> bool:
    return bar["close"] > bar["open"]


def _is_bear(bar: dict) -> bool:
    return bar["close"] < bar["open"]


# ======================= 成交量輔助 =======================
def _avg_volume(bars: list[dict], end_idx: int, window: int = 20) -> float:
    """end_idx 前 window 根 (不含 end_idx) 的均量；window 不足就取所有可用。"""
    start = max(0, end_idx - window)
    vols = [int(b.get("volume") or 0) for b in bars[start:end_idx]]
    vols = [v for v in vols if v > 0]
    return (sum(vols) / len(vols)) if vols else 0.0


def _volume_ratio(bars: list[dict], idx: int, window: int = 20) -> float:
    """當前量 / 過去 window 根均量；0 表示資料不足。"""
    avg = _avg_volume(bars, idx, window)
    cur = int(bars[idx].get("volume") or 0)
    if avg <= 0:
        return 0.0
    return cur / avg


def _max_volume_ratio_after(bars: list[dict], after_idx: int, window: int = 20, horizon: int = 10) -> tuple[float, int]:
    """由 after_idx 往後 horizon 根找最大量比 (用於確認突破是否量增)。回傳 (ratio, 該根 index)。"""
    best = 0.0
    best_i = -1
    for j in range(after_idx + 1, min(len(bars), after_idx + 1 + horizon)):
        r = _volume_ratio(bars, j, window)
        if r > best:
            best = r
            best_i = j
    return best, best_i


def _vol_confirm_breakout(bars: list[dict], breakout_idx: int, threshold: float = 1.5, window: int = 20) -> bool:
    """突破當根（或後一根）量能 >= threshold x 均量視為量增確認。"""
    if breakout_idx < 0 or breakout_idx >= len(bars):
        return False
    r0 = _volume_ratio(bars, breakout_idx, window)
    r1 = _volume_ratio(bars, breakout_idx + 1, window) if breakout_idx + 1 < len(bars) else 0.0
    return max(r0, r1) >= threshold


def _vol_dry_up(bars: list[dict], from_idx: int, to_idx: int, window: int = 20, threshold: float = 0.8) -> bool:
    """區間內平均量比 < threshold 視為縮量（旗形、三角、杯柄常有）。"""
    if to_idx <= from_idx:
        return False
    ratios: list[float] = []
    for j in range(from_idx, min(to_idx + 1, len(bars))):
        r = _volume_ratio(bars, j, window)
        if r > 0:
            ratios.append(r)
    if not ratios:
        return False
    return (sum(ratios) / len(ratios)) < threshold


def _last_close(bars: list[dict]) -> float:
    return float(bars[-1]["close"])


# ======================= rule-based candlestick =======================
def detect_candlesticks(bars: list[dict], recent: int = 30) -> list[dict]:
    """在最後 `recent` 根偵測單/多根 K 線組合。"""
    out: list[dict] = []
    n = len(bars)
    if n < 5:
        return out
    start = max(2, n - recent)

    for i in range(start, n):
        b = bars[i]
        body = _body(b)
        rng = b["high"] - b["low"]
        if rng <= 0 or b["open"] <= 0:
            continue
        us = _upper_shadow(b)
        ls = _lower_shadow(b)
        # 近 20 根高低、均量以判斷位階
        slice_prev = bars[max(0, i - 20) : i]
        if not slice_prev:
            continue
        recent_high = max(p["high"] for p in slice_prev)
        recent_low = min(p["low"] for p in slice_prev)
        at_top = (b["close"] - recent_low) > 0.7 * (recent_high - recent_low)
        at_bottom = (b["close"] - recent_low) < 0.3 * (recent_high - recent_low)

        vr = _volume_ratio(bars, i, 20)  # 當根量比
        # 十字
        if body < rng * 0.1:
            conf = 0.5 + (0.1 if vr >= 1.5 else 0.0)
            out.append(
                {
                    "pattern_id": "doji",
                    "confidence": conf,
                    "anchors": [_anchor(b, b["close"], "Bar")],
                    "direction": "both",
                    "volume_ratio": round(vr, 2),
                    "volume_confirmed": vr >= 1.5,
                    "entry_price": round(b["close"], 2),
                    "stop_loss": round(min(b["low"], recent_low), 2),
                }
            )
        # 錘子 / 吊人
        if ls >= body * 2 and us <= body * 0.5 and body > 0:
            pid = "hammer" if at_bottom else ("hanging_man" if at_top else None)
            if pid:
                vol_ok = vr >= 1.2
                conf = 0.6 + (0.1 if vol_ok else -0.05)
                out.append(
                    {
                        "pattern_id": pid,
                        "confidence": conf,
                        "anchors": [_anchor(b, b["low"] if pid == "hammer" else b["high"], "Bar")],
                        "direction": "bullish" if pid == "hammer" else "bearish",
                        "volume_ratio": round(vr, 2),
                        "volume_confirmed": vol_ok,
                        "entry_price": round(b["high"] if pid == "hammer" else b["low"], 2),
                        "target_price": round((recent_high if pid == "hammer" else recent_low), 2),
                        "stop_loss": round((b["low"] if pid == "hammer" else b["high"]), 2),
                    }
                )
        # 流星 / 倒錘子
        if us >= body * 2 and ls <= body * 0.5 and body > 0:
            pid = "shooting_star" if at_top else ("inverted_hammer" if at_bottom else None)
            if pid:
                vol_ok = vr >= 1.2
                conf = 0.6 + (0.1 if vol_ok else -0.05)
                out.append(
                    {
                        "pattern_id": pid,
                        "confidence": conf,
                        "anchors": [_anchor(b, b["high"], "Bar")],
                        "direction": "bearish" if pid == "shooting_star" else "bullish",
                        "volume_ratio": round(vr, 2),
                        "volume_confirmed": vol_ok,
                        "entry_price": round(b["low"] if pid == "shooting_star" else b["high"], 2),
                        "target_price": round((recent_low if pid == "shooting_star" else recent_high), 2),
                        "stop_loss": round((b["high"] if pid == "shooting_star" else b["low"]), 2),
                    }
                )

        # 兩根組合：吞噬 / 孕線
        if i >= 1:
            p = bars[i - 1]
            p_body_top = max(p["open"], p["close"])
            p_body_bot = min(p["open"], p["close"])
            c_body_top = max(b["open"], b["close"])
            c_body_bot = min(b["open"], b["close"])
            # 多頭吞噬
            if _is_bear(p) and _is_bull(b) and c_body_top >= p_body_top and c_body_bot <= p_body_bot and at_bottom:
                vr_b = _volume_ratio(bars, i, 20)
                vol_ok = vr_b >= 1.5  # 吞噬量 >= 1.5 倍均量
                out.append(
                    {
                        "pattern_id": "bullish_engulfing",
                        "confidence": 0.7 + (0.1 if vol_ok else -0.1),
                        "anchors": [_anchor(p, p["close"], "Bar_prev"), _anchor(b, b["close"], "Bar")],
                        "direction": "bullish",
                        "volume_ratio": round(vr_b, 2),
                        "volume_confirmed": vol_ok,
                        "entry_price": round(b["close"], 2),
                        "target_price": round(recent_high, 2),
                        "stop_loss": round(min(p["low"], b["low"]), 2),
                    }
                )
            # 空頭吞噬
            if _is_bull(p) and _is_bear(b) and c_body_top >= p_body_top and c_body_bot <= p_body_bot and at_top:
                vr_b = _volume_ratio(bars, i, 20)
                vol_ok = vr_b >= 1.5
                out.append(
                    {
                        "pattern_id": "bearish_engulfing",
                        "confidence": 0.7 + (0.1 if vol_ok else -0.1),
                        "anchors": [_anchor(p, p["close"], "Bar_prev"), _anchor(b, b["close"], "Bar")],
                        "direction": "bearish",
                        "volume_ratio": round(vr_b, 2),
                        "volume_confirmed": vol_ok,
                        "entry_price": round(b["close"], 2),
                        "target_price": round(recent_low, 2),
                        "stop_loss": round(max(p["high"], b["high"]), 2),
                    }
                )
            # 多頭孕線
            if _is_bear(p) and _is_bull(b) and c_body_top <= p_body_top and c_body_bot >= p_body_bot and at_bottom:
                vr_b = _volume_ratio(bars, i, 20)
                vol_ok = vr_b <= 0.8  # 孕線宜量縮
                out.append(
                    {
                        "pattern_id": "harami_bullish",
                        "confidence": 0.55 + (0.1 if vol_ok else 0),
                        "anchors": [_anchor(p, p["close"], "Bar_prev"), _anchor(b, b["close"], "Bar")],
                        "direction": "bullish",
                        "volume_ratio": round(vr_b, 2),
                        "volume_confirmed": vol_ok,
                        "entry_price": round(max(p["open"], p["close"]), 2),
                        "target_price": round(recent_high, 2),
                        "stop_loss": round(p["low"], 2),
                    }
                )
            # 空頭孕線
            if _is_bull(p) and _is_bear(b) and c_body_top <= p_body_top and c_body_bot >= p_body_bot and at_top:
                vr_b = _volume_ratio(bars, i, 20)
                vol_ok = vr_b <= 0.8
                out.append(
                    {
                        "pattern_id": "harami_bearish",
                        "confidence": 0.55 + (0.1 if vol_ok else 0),
                        "anchors": [_anchor(p, p["close"], "Bar_prev"), _anchor(b, b["close"], "Bar")],
                        "direction": "bearish",
                        "volume_ratio": round(vr_b, 2),
                        "volume_confirmed": vol_ok,
                        "entry_price": round(min(p["open"], p["close"]), 2),
                        "target_price": round(recent_low, 2),
                        "stop_loss": round(p["high"], 2),
                    }
                )

        # 三根組合：晨星 / 夜星 / 紅三兵 / 三黑鴉
        if i >= 2:
            b1, b2, b3 = bars[i - 2], bars[i - 1], b
            # 三根組合通用：看第三根量比
            vr3 = _volume_ratio(bars, i, 20)
            # 晨星
            if (
                _is_bear(b1)
                and _body(b1) > 0
                and _body(b2) < _body(b1) * 0.5
                and _is_bull(b3)
                and b3["close"] > (b1["open"] + b1["close"]) / 2
                and at_bottom
            ):
                vol_ok = vr3 >= 1.2
                out.append(
                    {
                        "pattern_id": "morning_star",
                        "confidence": 0.78 + (0.07 if vol_ok else -0.05),
                        "anchors": [_anchor(b1, b1["close"], "Bar1"), _anchor(b2, b2["close"], "Bar2"), _anchor(b3, b3["close"], "Bar3")],
                        "direction": "bullish",
                        "volume_ratio": round(vr3, 2),
                        "volume_confirmed": vol_ok,
                        "entry_price": round(b3["close"], 2),
                        "target_price": round(recent_high, 2),
                        "stop_loss": round(min(b1["low"], b2["low"], b3["low"]), 2),
                    }
                )
            # 夜星
            if (
                _is_bull(b1)
                and _body(b1) > 0
                and _body(b2) < _body(b1) * 0.5
                and _is_bear(b3)
                and b3["close"] < (b1["open"] + b1["close"]) / 2
                and at_top
            ):
                vol_ok = vr3 >= 1.2
                out.append(
                    {
                        "pattern_id": "evening_star",
                        "confidence": 0.72 + (0.07 if vol_ok else -0.05),
                        "anchors": [_anchor(b1, b1["close"], "Bar1"), _anchor(b2, b2["close"], "Bar2"), _anchor(b3, b3["close"], "Bar3")],
                        "direction": "bearish",
                        "volume_ratio": round(vr3, 2),
                        "volume_confirmed": vol_ok,
                        "entry_price": round(b3["close"], 2),
                        "target_price": round(recent_low, 2),
                        "stop_loss": round(max(b1["high"], b2["high"], b3["high"]), 2),
                    }
                )
            # 紅三兵
            if (
                _is_bull(b1) and _is_bull(b2) and _is_bull(b3)
                and b2["close"] > b1["close"] and b3["close"] > b2["close"]
                and b2["open"] >= b1["open"] and b2["open"] <= b1["close"]
                and b3["open"] >= b2["open"] and b3["open"] <= b2["close"]
            ):
                # 三根量能逐步放大且不過度（> 1.0 但 < 3.0）
                vr1 = _volume_ratio(bars, i - 2, 20)
                vr2 = _volume_ratio(bars, i - 1, 20)
                vol_ok = vr1 <= vr2 <= vr3 and vr3 >= 1.2 and vr3 <= 3.0
                length = max(b1["high"], b2["high"], b3["high"]) - min(b1["low"], b2["low"], b3["low"])
                out.append(
                    {
                        "pattern_id": "three_white_soldiers",
                        "confidence": 0.82 + (0.08 if vol_ok else -0.1),
                        "anchors": [_anchor(b1, b1["close"], "Bar1"), _anchor(b2, b2["close"], "Bar2"), _anchor(b3, b3["close"], "Bar3")],
                        "direction": "bullish",
                        "volume_ratio": round(vr3, 2),
                        "volume_confirmed": vol_ok,
                        "entry_price": round(b3["close"], 2),
                        "target_price": round(b3["close"] + length, 2),
                        "stop_loss": round(b1["low"], 2),
                    }
                )
            # 三黑鴉
            if (
                _is_bear(b1) and _is_bear(b2) and _is_bear(b3)
                and b2["close"] < b1["close"] and b3["close"] < b2["close"]
                and b2["open"] <= b1["open"] and b2["open"] >= b1["close"]
                and b3["open"] <= b2["open"] and b3["open"] >= b2["close"]
            ):
                vr1 = _volume_ratio(bars, i - 2, 20)
                vr2 = _volume_ratio(bars, i - 1, 20)
                vol_ok = vr1 <= vr2 <= vr3 and vr3 >= 1.2
                length = max(b1["high"], b2["high"], b3["high"]) - min(b1["low"], b2["low"], b3["low"])
                out.append(
                    {
                        "pattern_id": "three_black_crows",
                        "confidence": 0.78 + (0.08 if vol_ok else -0.1),
                        "anchors": [_anchor(b1, b1["close"], "Bar1"), _anchor(b2, b2["close"], "Bar2"), _anchor(b3, b3["close"], "Bar3")],
                        "direction": "bearish",
                        "volume_ratio": round(vr3, 2),
                        "volume_confirmed": vol_ok,
                        "entry_price": round(b3["close"], 2),
                        "target_price": round(max(0.01, b3["close"] - length), 2),
                        "stop_loss": round(b1["high"], 2),
                    }
                )

    return out


# ======================= rule-based chart patterns =======================
def _find_breakout_index(bars: list[dict], from_idx: int, level: float, direction: str) -> int:
    """從 from_idx 之後第一根以收盤價突破 level 的 bar index；無則 -1。
    direction='up' 代表收盤 > level，'down' 代表 < level。"""
    for j in range(from_idx + 1, len(bars)):
        c = bars[j]["close"]
        if direction == "up" and c > level:
            return j
        if direction == "down" and c < level:
            return j
    return -1


def detect_double_top_bottom(bars: list[dict], tol: float = 0.03) -> list[dict]:
    """雙頂 / 雙底：最近兩個 pivot 高 (低) 價差 < tol*price，且中間有明顯 trough(peak)。
    成交量規則：
    - 雙頂第二頂量能 <= 第一頂；跌破頸線當根量放大
    - 雙底第二底量能 <= 第一底（買方耗盡賣壓）；突破頸線量放大
    """
    out: list[dict] = []
    peaks, troughs = _find_pivots(bars, win=3)
    # 雙頂
    if len(peaks) >= 2 and len(troughs) >= 1:
        p2, p1 = peaks[-1], peaks[-2]
        mid = [t for t in troughs if p1 < t < p2]
        if mid:
            t_idx = min(mid, key=lambda x: bars[x]["low"])
            h1, h2 = bars[p1]["high"], bars[p2]["high"]
            neckline = bars[t_idx]["low"]
            if abs(h1 - h2) / max(h1, 1e-9) <= tol and neckline < min(h1, h2):
                break_idx = _find_breakout_index(bars, p2, neckline, "down")
                broken = break_idx > 0 and (len(bars) - 1 - break_idx) <= 30
                stale_break = break_idx > 0 and not broken
                if not stale_break:
                    vr_p1 = _volume_ratio(bars, p1, 20)
                    vr_p2 = _volume_ratio(bars, p2, 20)
                    vol_pattern_ok = vr_p2 <= vr_p1 * 1.1  # 右頂量能未顯著放大
                    vol_break_ok = _vol_confirm_breakout(bars, break_idx, threshold=1.5) if broken else False
                    height = max(h1, h2) - neckline
                    target = max(0.01, neckline - height)
                    base_conf = 0.55
                    if broken:
                        base_conf += 0.2
                    if vol_break_ok:
                        base_conf += 0.1
                    if vol_pattern_ok:
                        base_conf += 0.05
                    out.append(
                        {
                            "pattern_id": "double_top",
                            "confidence": round(min(0.95, base_conf), 2),
                            "anchors": [
                                _anchor(bars[p1], h1, "Top1"),
                                _anchor(bars[t_idx], neckline, "Trough"),
                                _anchor(bars[p2], h2, "Top2"),
                            ],
                            "direction": "bearish",
                            "neckline": round(neckline, 2),
                            "entry_price": round(neckline, 2),
                            "target_price": round(target, 2),
                            "stop_loss": round(max(h1, h2), 2),
                            "height": round(height, 2),
                            "confirmed": broken,
                            "volume_ratio": round(vr_p2, 2),
                            "volume_ratio_breakout": round(_volume_ratio(bars, break_idx, 20), 2) if broken else 0,
                            "volume_confirmed": vol_pattern_ok and vol_break_ok,
                            "volume_note": ("右頂量縮" if vol_pattern_ok else "右頂量能偏大")
                            + "；" + ("頸線跌破量增" if vol_break_ok else ("頸線未量增確認" if broken else "尚未跌破頸線")),
                        }
                    )
    # 雙底
    if len(troughs) >= 2 and len(peaks) >= 1:
        t2, t1 = troughs[-1], troughs[-2]
        mid = [p for p in peaks if t1 < p < t2]
        if mid:
            p_idx = max(mid, key=lambda x: bars[x]["high"])
            l1, l2 = bars[t1]["low"], bars[t2]["low"]
            neckline = bars[p_idx]["high"]
            if abs(l1 - l2) / max(l1, 1e-9) <= tol and neckline > max(l1, l2):
                break_idx = _find_breakout_index(bars, t2, neckline, "up")
                broken = break_idx > 0 and (len(bars) - 1 - break_idx) <= 30
                stale_break = break_idx > 0 and not broken
                if not stale_break:
                    vr_t1 = _volume_ratio(bars, t1, 20)
                    vr_t2 = _volume_ratio(bars, t2, 20)
                    vol_pattern_ok = vr_t2 <= vr_t1 * 1.1
                    vol_break_ok = _vol_confirm_breakout(bars, break_idx, threshold=1.5) if broken else False
                    height = neckline - min(l1, l2)
                    target = neckline + height
                    base_conf = 0.58
                    if broken:
                        base_conf += 0.2
                    if vol_break_ok:
                        base_conf += 0.1
                    if vol_pattern_ok:
                        base_conf += 0.05
                    out.append(
                        {
                            "pattern_id": "double_bottom",
                            "confidence": round(min(0.95, base_conf), 2),
                            "anchors": [
                                _anchor(bars[t1], l1, "Bot1"),
                                _anchor(bars[p_idx], neckline, "Peak"),
                                _anchor(bars[t2], l2, "Bot2"),
                            ],
                            "direction": "bullish",
                            "neckline": round(neckline, 2),
                            "entry_price": round(neckline, 2),
                            "target_price": round(target, 2),
                            "stop_loss": round(min(l1, l2), 2),
                            "height": round(height, 2),
                            "confirmed": broken,
                            "volume_ratio": round(vr_t2, 2),
                            "volume_ratio_breakout": round(_volume_ratio(bars, break_idx, 20), 2) if broken else 0,
                            "volume_confirmed": vol_pattern_ok and vol_break_ok,
                            "volume_note": ("右底量縮" if vol_pattern_ok else "右底量能偏大")
                            + "；" + ("頸線突破量增" if vol_break_ok else ("頸線未量增確認" if broken else "尚未突破頸線")),
                        }
                    )
    return out


def detect_head_and_shoulders(bars: list[dict], tol: float = 0.03) -> list[dict]:
    """頭肩頂/底：三個 pivot，中間最高(低)，兩肩接近。
    成交量經典規則：
    - 頭肩頂：左肩量最大、頭次之、右肩最小；跌破頸線放量
    - 頭肩底：左肩量大、頭次之、右肩應放量；突破頸線放量確認
    """
    out: list[dict] = []
    peaks, troughs = _find_pivots(bars, win=3)
    # 頭肩頂
    if len(peaks) >= 3 and len(troughs) >= 2:
        rs, h, ls = peaks[-1], peaks[-2], peaks[-3]
        h1 = bars[h]["high"]
        ls1 = bars[ls]["high"]
        rs1 = bars[rs]["high"]
        if h1 > ls1 and h1 > rs1 and abs(ls1 - rs1) / max(ls1, 1e-9) <= tol:
            left_troughs = [t for t in troughs if ls < t < h]
            right_troughs = [t for t in troughs if h < t < rs]
            if left_troughs and right_troughs:
                t1 = min(left_troughs, key=lambda idx: bars[idx]["low"])
                t2 = min(right_troughs, key=lambda idx: bars[idx]["low"])
                neck = (bars[t1]["low"] + bars[t2]["low"]) / 2.0
                if neck < min(ls1, rs1):
                    break_idx = _find_breakout_index(bars, rs, neck, "down")
                    broken = break_idx > 0 and (len(bars) - 1 - break_idx) <= 30
                    stale_break = break_idx > 0 and not broken
                    if not stale_break:
                        v_ls = _volume_ratio(bars, ls, 20)
                        v_h = _volume_ratio(bars, h, 20)
                        v_rs = _volume_ratio(bars, rs, 20)
                        vol_pattern_ok = v_ls >= v_h >= v_rs  # 經典遞減量能
                        vol_break_ok = _vol_confirm_breakout(bars, break_idx, 1.5) if broken else False
                        height = h1 - neck
                        target = max(0.01, neck - height)
                        base_conf = 0.6
                        if broken: base_conf += 0.15
                        if vol_break_ok: base_conf += 0.1
                        if vol_pattern_ok: base_conf += 0.08
                        out.append(
                            {
                                "pattern_id": "head_and_shoulders_top",
                                "confidence": round(min(0.95, base_conf), 2),
                                "anchors": [
                                    _anchor(bars[ls], ls1, "LS"),
                                    _anchor(bars[t1], bars[t1]["low"], "T1"),
                                    _anchor(bars[h], h1, "H"),
                                    _anchor(bars[t2], bars[t2]["low"], "T2"),
                                    _anchor(bars[rs], rs1, "RS"),
                                ],
                                "direction": "bearish",
                                "neckline": round(neck, 2),
                                "entry_price": round(neck, 2),
                                "target_price": round(target, 2),
                                "stop_loss": round(h1, 2),
                                "height": round(height, 2),
                                "confirmed": broken,
                                "volume_ratio": round(v_rs, 2),
                                "volume_ratio_breakout": round(_volume_ratio(bars, break_idx, 20), 2) if broken else 0,
                                "volume_confirmed": vol_pattern_ok and vol_break_ok,
                                "volume_note": f"左肩量{v_ls:.1f}x/頭{v_h:.1f}x/右肩{v_rs:.1f}x"
                                    + ("；符合量能遞減" if vol_pattern_ok else "；未符合量能遞減")
                                    + "；" + ("頸線跌破量增" if vol_break_ok else ("頸線未放量" if broken else "尚未跌破")),
                            }
                        )
    # 頭肩底
    if len(troughs) >= 3 and len(peaks) >= 2:
        rs, h, ls = troughs[-1], troughs[-2], troughs[-3]
        h1 = bars[h]["low"]
        ls1 = bars[ls]["low"]
        rs1 = bars[rs]["low"]
        if h1 < ls1 and h1 < rs1 and abs(ls1 - rs1) / max(ls1, 1e-9) <= tol:
            left_peaks = [p for p in peaks if ls < p < h]
            right_peaks = [p for p in peaks if h < p < rs]
            if left_peaks and right_peaks:
                p1 = max(left_peaks, key=lambda idx: bars[idx]["high"])
                p2 = max(right_peaks, key=lambda idx: bars[idx]["high"])
                neck = (bars[p1]["high"] + bars[p2]["high"]) / 2.0
                if neck > max(ls1, rs1):
                    break_idx = _find_breakout_index(bars, rs, neck, "up")
                    broken = break_idx > 0 and (len(bars) - 1 - break_idx) <= 30
                    stale_break = break_idx > 0 and not broken
                    if not stale_break:
                        v_ls = _volume_ratio(bars, ls, 20)
                        v_h = _volume_ratio(bars, h, 20)
                        v_rs = _volume_ratio(bars, rs, 20)
                        vol_pattern_ok = v_rs >= v_h  # 右肩放量才是啟動訊號
                        vol_break_ok = _vol_confirm_breakout(bars, break_idx, 1.5) if broken else False
                        height = neck - h1
                        target = neck + height
                        base_conf = 0.6
                        if broken: base_conf += 0.15
                        if vol_break_ok: base_conf += 0.1
                        if vol_pattern_ok: base_conf += 0.08
                        out.append(
                            {
                                "pattern_id": "inverse_head_and_shoulders",
                                "confidence": round(min(0.95, base_conf), 2),
                                "anchors": [
                                    _anchor(bars[ls], ls1, "LS"),
                                    _anchor(bars[p1], bars[p1]["high"], "T1"),
                                    _anchor(bars[h], h1, "H"),
                                    _anchor(bars[p2], bars[p2]["high"], "T2"),
                                    _anchor(bars[rs], rs1, "RS"),
                                ],
                                "direction": "bullish",
                                "neckline": round(neck, 2),
                                "entry_price": round(neck, 2),
                                "target_price": round(target, 2),
                                "stop_loss": round(h1, 2),
                                "height": round(height, 2),
                                "confirmed": broken,
                                "volume_ratio": round(v_rs, 2),
                                "volume_ratio_breakout": round(_volume_ratio(bars, break_idx, 20), 2) if broken else 0,
                                "volume_confirmed": vol_pattern_ok and vol_break_ok,
                                "volume_note": f"左肩量{v_ls:.1f}x/頭{v_h:.1f}x/右肩{v_rs:.1f}x"
                                    + ("；右肩放量" if vol_pattern_ok else "；右肩未放量")
                                    + "；" + ("頸線突破量增" if vol_break_ok else ("頸線未放量" if broken else "尚未突破")),
                            }
                        )
    return out


def _vol_context_in_pattern(bars: list[dict], start_abs: int, end_abs: int, window: int = 20) -> dict:
    """型態區間的量能輪廓：進入時量、區間均量比、是否縮量。"""
    if end_abs <= start_abs:
        return {"shrinking": False, "avg_ratio": 0.0, "entry_ratio": 0.0, "exit_ratio": 0.0}
    ratios = [_volume_ratio(bars, j, window) for j in range(start_abs, end_abs + 1)]
    ratios = [r for r in ratios if r > 0]
    if not ratios:
        return {"shrinking": False, "avg_ratio": 0.0, "entry_ratio": 0.0, "exit_ratio": 0.0}
    mid = len(ratios) // 2
    left_avg = sum(ratios[:mid]) / max(1, len(ratios[:mid]))
    right_avg = sum(ratios[mid:]) / max(1, len(ratios[mid:]))
    shrinking = right_avg < left_avg * 0.9  # 後半段比前半段縮量
    return {
        "shrinking": shrinking,
        "avg_ratio": round(sum(ratios) / len(ratios), 2),
        "entry_ratio": round(ratios[0], 2),
        "exit_ratio": round(ratios[-1], 2),
        "left_avg": round(left_avg, 2),
        "right_avg": round(right_avg, 2),
    }


def detect_triangle(bars: list[dict], window: int = 40) -> list[dict]:
    """三角形（對稱/上升/下降）：近 window 根的 pivot 高低點用線性回歸擬合；兩邊斜率判斷型態。
    成交量規則：形成期量能應萎縮（apex 逼近）；突破當根放量 >= 1.5x 均量。
    目標價：三角形底部最寬處高度 ± 突破價。
    """
    out: list[dict] = []
    if len(bars) < window + 5:
        return out
    n = len(bars)
    start_abs = n - window
    recent = bars[-window:]
    peaks, troughs = _find_pivots(recent, win=2)
    if len(peaks) < 2 or len(troughs) < 2:
        return out
    px = np.array(peaks, dtype=float)
    py = np.array([recent[i]["high"] for i in peaks], dtype=float)
    tx = np.array(troughs, dtype=float)
    ty = np.array([recent[i]["low"] for i in troughs], dtype=float)
    slope_p, intercept_p = np.polyfit(px, py, 1)
    slope_t, intercept_t = np.polyfit(tx, ty, 1)
    price = recent[-1]["close"] or 1.0
    sp = float(slope_p) / price
    st = float(slope_t) / price

    def _anchors_top_bot():
        return [
            _anchor(recent[peaks[0]], recent[peaks[0]]["high"], "P1"),
            _anchor(recent[troughs[0]], recent[troughs[0]]["low"], "T1"),
            _anchor(recent[peaks[-1]], recent[peaks[-1]]["high"], "P2"),
            _anchor(recent[troughs[-1]], recent[troughs[-1]]["low"], "T2"),
        ]

    # 型態底部最寬處的垂直高度
    widest = max(recent[peaks[0]]["high"] - recent[troughs[0]]["low"], 1.0)
    vol_ctx = _vol_context_in_pattern(bars, start_abs, n - 1, 20)
    pattern_vol_ok = vol_ctx["shrinking"]
    last_close = recent[-1]["close"]

    upper_at_end = float(intercept_p + slope_p * (len(recent) - 1))
    lower_at_end = float(intercept_t + slope_t * (len(recent) - 1))
    if upper_at_end <= lower_at_end or lower_at_end <= 0:
        return out

    def _pack_triangle(pid: str, direction: str, base_conf: float) -> dict:
        if direction == "bullish":
            entry = upper_at_end
            target = entry + widest
            stop = lower_at_end
        elif direction == "bearish":
            entry = lower_at_end
            target = max(0.01, entry - widest)
            stop = upper_at_end
        else:  # both
            entry = None
            target = None
            stop = None
        # 檢查最後一根是否已突破（若已突破則檢查量能）
        vol_break_ok = False
        broken = False
        if direction == "bullish" and last_close > upper_at_end * 1.001:
            broken = True
            vol_break_ok = _vol_confirm_breakout(bars, n - 1, 1.5)
        elif direction == "bearish" and last_close < lower_at_end * 0.999:
            broken = True
            vol_break_ok = _vol_confirm_breakout(bars, n - 1, 1.5)
        # 對稱三角：只看是否已突破任一邊
        if direction == "both":
            if last_close > upper_at_end * 1.001:
                broken = True
                direction = "bullish"
                entry = upper_at_end
                target = entry + widest
                stop = lower_at_end
                vol_break_ok = _vol_confirm_breakout(bars, n - 1, 1.5)
            elif last_close < lower_at_end * 0.999:
                broken = True
                direction = "bearish"
                entry = lower_at_end
                target = max(0.01, entry - widest)
                stop = upper_at_end
                vol_break_ok = _vol_confirm_breakout(bars, n - 1, 1.5)

        conf = base_conf
        if pattern_vol_ok: conf += 0.08
        if broken: conf += 0.1
        if vol_break_ok: conf += 0.08
        return {
            "pattern_id": pid,
            "confidence": round(min(0.95, conf), 2),
            "anchors": _anchors_top_bot(),
            "direction": direction,
            "slopes": {"upper": round(sp * 100, 2), "lower": round(st * 100, 2)},
            "upper_level": round(upper_at_end, 2),
            "lower_level": round(lower_at_end, 2),
            "entry_price": round(entry, 2) if entry is not None else None,
            "target_price": round(target, 2) if target is not None else None,
            "stop_loss": round(stop, 2) if stop is not None else None,
            "height": round(widest, 2),
            "confirmed": broken,
            "volume_ratio": vol_ctx["avg_ratio"],
            "volume_ratio_breakout": round(_volume_ratio(bars, n - 1, 20), 2) if broken else 0,
            "volume_confirmed": pattern_vol_ok and (vol_break_ok if broken else True),
            "volume_note": (f"區間平均量比 {vol_ctx['avg_ratio']}x，"
                            + ("符合縮量" if pattern_vol_ok else "量能未縮")
                            + "；" + ("突破量增確認" if (broken and vol_break_ok) else ("突破未放量" if broken else "尚未突破"))),
        }

    if sp < -0.001 and st > 0.001:
        out.append(_pack_triangle("symmetric_triangle", "both", 0.55))
    elif abs(sp) < 0.0008 and st > 0.001:
        out.append(_pack_triangle("ascending_triangle", "bullish", 0.7))
    elif sp < -0.001 and abs(st) < 0.0008:
        out.append(_pack_triangle("descending_triangle", "bearish", 0.7))
    return out


def detect_wedge(bars: list[dict], window: int = 40) -> list[dict]:
    """上升/下降楔形：兩邊同向但斜率差距大。
    楔形目標價：回測楔形起點價位（上升楔形→看空，目標 = 楔形起點低點；下降楔形→看多，目標 = 楔形起點高點）。
    """
    out: list[dict] = []
    if len(bars) < window + 5:
        return out
    n = len(bars)
    start_abs = n - window
    recent = bars[-window:]
    peaks, troughs = _find_pivots(recent, win=2)
    if len(peaks) < 2 or len(troughs) < 2:
        return out
    slope_p = np.polyfit(peaks, [recent[i]["high"] for i in peaks], 1)[0]
    slope_t = np.polyfit(troughs, [recent[i]["low"] for i in troughs], 1)[0]
    price = recent[-1]["close"] or 1.0
    sp, st = slope_p / price, slope_t / price
    anchors = [
        _anchor(recent[peaks[0]], recent[peaks[0]]["high"], "P1"),
        _anchor(recent[troughs[0]], recent[troughs[0]]["low"], "T1"),
        _anchor(recent[peaks[-1]], recent[peaks[-1]]["high"], "P2"),
        _anchor(recent[troughs[-1]], recent[troughs[-1]]["low"], "T2"),
    ]
    vol_ctx = _vol_context_in_pattern(bars, start_abs, n - 1, 20)
    pattern_vol_ok = vol_ctx["shrinking"]
    last_close = recent[-1]["close"]

    # 上升楔形：兩邊皆上傾且下緣更陡（看空）；目標 = 楔形起點的低點
    if sp > 0.0005 and st > sp and st > 0.001:
        entry = float(recent[troughs[-1]]["low"])  # 下緣最近低點
        target = float(recent[troughs[0]]["low"])
        stop = float(recent[peaks[-1]]["high"])
        broken = last_close < entry
        vol_break_ok = _vol_confirm_breakout(bars, n - 1, 1.5) if broken else False
        conf = 0.6
        if pattern_vol_ok: conf += 0.08
        if broken: conf += 0.1
        if vol_break_ok: conf += 0.07
        out.append({
            "pattern_id": "rising_wedge",
            "confidence": round(min(0.95, conf), 2),
            "anchors": anchors,
            "direction": "bearish",
            "entry_price": round(entry, 2),
            "target_price": round(target, 2),
            "stop_loss": round(stop, 2),
            "confirmed": broken,
            "volume_ratio": vol_ctx["avg_ratio"],
            "volume_confirmed": pattern_vol_ok and (vol_break_ok if broken else True),
            "volume_note": (f"區間量比 {vol_ctx['avg_ratio']}x，"
                            + ("符合縮量" if pattern_vol_ok else "未縮量")
                            + "；" + ("跌破量增" if (broken and vol_break_ok) else ("跌破但未放量" if broken else "尚未跌破"))),
        })
    # 下降楔形：兩邊皆下傾且上緣更陡（看多）
    elif st < -0.0005 and sp < st and sp < -0.001:
        entry = float(recent[peaks[-1]]["high"])
        target = float(recent[peaks[0]]["high"])
        stop = float(recent[troughs[-1]]["low"])
        broken = last_close > entry
        vol_break_ok = _vol_confirm_breakout(bars, n - 1, 1.5) if broken else False
        conf = 0.6
        if pattern_vol_ok: conf += 0.08
        if broken: conf += 0.1
        if vol_break_ok: conf += 0.07
        out.append({
            "pattern_id": "falling_wedge",
            "confidence": round(min(0.95, conf), 2),
            "anchors": anchors,
            "direction": "bullish",
            "entry_price": round(entry, 2),
            "target_price": round(target, 2),
            "stop_loss": round(stop, 2),
            "confirmed": broken,
            "volume_ratio": vol_ctx["avg_ratio"],
            "volume_confirmed": pattern_vol_ok and (vol_break_ok if broken else True),
            "volume_note": (f"區間量比 {vol_ctx['avg_ratio']}x，"
                            + ("符合縮量" if pattern_vol_ok else "未縮量")
                            + "；" + ("突破量增" if (broken and vol_break_ok) else ("突破未放量" if broken else "尚未突破"))),
        })
    return out


def detect_rectangle(bars: list[dict], window: int = 40, tol: float = 0.02) -> list[dict]:
    """矩形（箱型）：上下緣接近水平。
    目標價：突破 ± 箱高度。
    """
    out: list[dict] = []
    if len(bars) < window + 5:
        return out
    n = len(bars)
    start_abs = n - window
    recent = bars[-window:]
    peaks, troughs = _find_pivots(recent, win=2)
    if len(peaks) < 2 or len(troughs) < 2:
        return out
    top = float(np.mean([recent[i]["high"] for i in peaks]))
    bot = float(np.mean([recent[i]["low"] for i in troughs]))
    if top - bot <= 0:
        return out
    top_var = float(np.std([recent[i]["high"] for i in peaks]) / top)
    bot_var = float(np.std([recent[i]["low"] for i in troughs]) / bot)
    if top_var <= tol and bot_var <= tol:
        anchors = [
            _anchor(recent[peaks[0]], top, "P1"),
            _anchor(recent[troughs[0]], bot, "T1"),
            _anchor(recent[peaks[-1]], top, "P2"),
            _anchor(recent[troughs[-1]], bot, "T2"),
        ]
        height = top - bot
        vol_ctx = _vol_context_in_pattern(bars, start_abs, n - 1, 20)
        last_close = recent[-1]["close"]
        broken = False
        direction = "both"
        entry = None
        target = None
        stop = None
        vol_break_ok = False
        if last_close > top * 1.001:
            broken = True
            direction = "bullish"
            entry = top
            target = top + height
            stop = bot
            vol_break_ok = _vol_confirm_breakout(bars, n - 1, 1.5)
        elif last_close < bot * 0.999:
            broken = True
            direction = "bearish"
            entry = bot
            target = max(0.01, bot - height)
            stop = top
            vol_break_ok = _vol_confirm_breakout(bars, n - 1, 1.5)
        conf = 0.6
        if broken: conf += 0.1
        if vol_break_ok: conf += 0.1
        out.append({
            "pattern_id": "rectangle",
            "confidence": round(min(0.95, conf), 2),
            "anchors": anchors,
            "direction": direction,
            "upper_level": round(top, 2),
            "lower_level": round(bot, 2),
            "entry_price": round(entry, 2) if entry is not None else None,
            "target_price": round(target, 2) if target is not None else None,
            "stop_loss": round(stop, 2) if stop is not None else None,
            "height": round(height, 2),
            "confirmed": broken,
            "volume_ratio": vol_ctx["avg_ratio"],
            "volume_ratio_breakout": round(_volume_ratio(bars, n - 1, 20), 2) if broken else 0,
            "volume_confirmed": vol_break_ok if broken else True,
            "volume_note": (f"區間量比 {vol_ctx['avg_ratio']}x；"
                            + ("突破量增確認" if (broken and vol_break_ok) else ("突破未放量" if broken else "尚未突破"))),
        })
    return out


def detect_flag(bars: list[dict]) -> list[dict]:
    """多頭/空頭旗形：急漲或急跌後短暫反向小幅盤整。
    量能規則：旗桿放量（pole 平均量比 >= 1.3x），旗面縮量（flag 平均量比 <= 0.9x）。
    目標價：測量旗桿長度，由突破點加（減）。
    """
    out: list[dict] = []
    if len(bars) < 25:
        return out
    n = len(bars)
    for pole_len in (10, 8, 6, 5):
        if n < pole_len + 10:
            continue
        pole_start_abs = n - (pole_len + 8)
        pole_end_abs = n - 8 - 1
        flag_start_abs = n - 8
        flag_end_abs = n - 1
        pole = bars[pole_start_abs : pole_end_abs + 1]
        flag = bars[flag_start_abs:]
        if not pole or not flag:
            continue
        pole_start = pole[0]["close"]
        pole_end = pole[-1]["close"]
        if pole_start <= 0:
            continue
        rise = (pole_end - pole_start) / pole_start
        flag_high = max(b["high"] for b in flag)
        flag_low = min(b["low"] for b in flag)
        flag_rng = flag_high - flag_low
        pole_rng = abs(pole_end - pole_start)

        pole_ratios = [_volume_ratio(bars, j, 20) for j in range(pole_start_abs, pole_end_abs + 1)]
        pole_ratios = [r for r in pole_ratios if r > 0]
        flag_ratios = [_volume_ratio(bars, j, 20) for j in range(flag_start_abs, flag_end_abs + 1)]
        flag_ratios = [r for r in flag_ratios if r > 0]
        pole_avg = sum(pole_ratios) / len(pole_ratios) if pole_ratios else 0
        flag_avg = sum(flag_ratios) / len(flag_ratios) if flag_ratios else 0
        vol_pattern_ok = pole_avg >= 1.3 and flag_avg <= 0.9

        if rise > 0.1 and flag_rng < pole_rng * 0.4 and flag[-1]["close"] < pole_end:
            entry = flag_high
            target = entry + pole_rng
            stop = flag_low
            conf = 0.65 + (0.1 if vol_pattern_ok else -0.05)
            out.append({
                "pattern_id": "bull_flag",
                "confidence": round(min(0.95, conf), 2),
                "anchors": [
                    _anchor(pole[0], pole_start, "Pole_Start"),
                    _anchor(pole[-1], pole_end, "Pole_End"),
                    _anchor(flag[0], flag[0]["high"], "Flag_Top"),
                    _anchor(flag[-1], flag[-1]["low"], "Flag_Bot"),
                ],
                "direction": "bullish",
                "entry_price": round(entry, 2),
                "target_price": round(target, 2),
                "stop_loss": round(stop, 2),
                "volume_ratio": round(flag_avg, 2),
                "volume_confirmed": vol_pattern_ok,
                "volume_note": f"旗桿量 {pole_avg:.1f}x / 旗面量 {flag_avg:.1f}x；" + ("符合放量-縮量" if vol_pattern_ok else "量能不典型"),
            })
            break
        if rise < -0.1 and flag_rng < pole_rng * 0.4 and flag[-1]["close"] > pole_end:
            entry = flag_low
            target = max(0.01, entry - pole_rng)
            stop = flag_high
            conf = 0.6 + (0.1 if vol_pattern_ok else -0.05)
            out.append({
                "pattern_id": "bear_flag",
                "confidence": round(min(0.95, conf), 2),
                "anchors": [
                    _anchor(pole[0], pole_start, "Pole_Start"),
                    _anchor(pole[-1], pole_end, "Pole_End"),
                    _anchor(flag[0], flag[0]["low"], "Flag_Bot"),
                    _anchor(flag[-1], flag[-1]["high"], "Flag_Top"),
                ],
                "direction": "bearish",
                "entry_price": round(entry, 2),
                "target_price": round(target, 2),
                "stop_loss": round(stop, 2),
                "volume_ratio": round(flag_avg, 2),
                "volume_confirmed": vol_pattern_ok,
                "volume_note": f"旗桿量 {pole_avg:.1f}x / 旗面量 {flag_avg:.1f}x；" + ("符合放量-縮量" if vol_pattern_ok else "量能不典型"),
            })
            break
    return out


def detect_all_rule(bars: list[dict]) -> list[dict]:
    """集合所有規則型偵測器，去重並附上 catalog 詳細資訊。"""
    findings: list[dict] = []
    findings += detect_candlesticks(bars, recent=15)
    findings += detect_double_top_bottom(bars)
    findings += detect_head_and_shoulders(bars)
    findings += detect_triangle(bars)
    findings += detect_wedge(bars)
    findings += detect_rectangle(bars)
    findings += detect_flag(bars)

    # 補上目錄說明
    enriched: list[dict] = []
    seen_keys: set[str] = set()
    for f in findings:
        key = f"{f['pattern_id']}:{f['anchors'][-1]['date'] if f.get('anchors') else ''}"
        if key in seen_keys:
            continue
        seen_keys.add(key)
        spec = find_spec(f["pattern_id"])
        if spec:
            f["name_zh"] = spec["name_zh"]
            f["name_en"] = spec["name_en"]
            f["category"] = spec["category"]
            f["description"] = spec["description"]
            f["confirmation"] = spec["confirmation"]
            f["typical_move"] = spec["typical_move"]
            f["target_rule"] = spec["target_rule"]
            f["success_rate"] = spec.get("success_rate", "")
        enriched.append(f)
    # 依信賴度排序
    enriched.sort(key=lambda x: x.get("confidence", 0), reverse=True)
    return enriched


# ======================= AI assist =======================
_SYS_PROMPT = """你是專業技術分析師。根據提供的 K 線 OHLCV（含成交量）序列（日期升序），辨識當下最可能出現的技術型態並回傳 JSON。
規則：
- 只回傳 JSON，不要多餘文字或 Markdown。
- **必須將成交量納入判斷**：典型規則如下：
  * 頭肩頂/雙頂：左高量 > 右高量（量能遞減）、跌破頸線放量（>= 1.5x 均量）。
  * 頭肩底/雙底：右底應放量、突破頸線放量確認。
  * 三角形/楔形：形成期量能萎縮、突破當根放量確認。
  * 旗形：旗桿放量（>= 1.3x 均量），旗面縮量（<= 0.9x）。
  * K 線組合（吞噬、晨星、夜星、紅三兵）：確認棒量能應放大。
- **必須計算目標價位**（target_price），使用以下慣用法：
  * 雙頂/雙底/頭肩：頸線 ± 型態高度
  * 三角形/矩形：突破點 ± 型態最寬處高度
  * 楔形：回測楔形起點高/低
  * 旗形：突破點 ± 旗桿長度
  * K 線組合：近 20 根內的前高/前低
- 欄位如下：
  {
    "patterns": [
      {
        "pattern_id": "<catalog 中的 id，例如 double_top>",
        "confidence": 0.0~1.0,
        "direction": "bullish|bearish|both",
        "anchors": [{"date": "YYYY-MM-DD", "price": 123.4, "role": "T1|Top1|LS|..."}],
        "neckline": 123.4,
        "entry_price": 105.0,
        "target_price": 120.0,
        "stop_loss": 100.0,
        "volume_ratio": 1.8,
        "volume_confirmed": true,
        "volume_note": "右頂量能遞減、頸線跌破放量 1.8x",
        "rationale": "中文說明（<= 60 字），務必提到量能是否確認"
      }, ...
    ]
  }
- 可用的 pattern_id 僅限以下清單：{CATALOG_IDS}
- 型態至多 5 個；沒找到明顯型態就回傳 {"patterns": []}。
- anchors 的 date 必須是 bars 內實際出現的日期（每個錨點對應 K 線中的一根）。
"""


def _build_ai_input(bars: list[dict], tf: str) -> str:
    """壓縮 bars 內容給 AI：保留 date, OHLCV 與 20 根量比 (vr) 讓模型判斷量能。"""
    slim = []
    start = max(0, len(bars) - 200)
    for i in range(start, len(bars)):
        b = bars[i]
        vr = _volume_ratio(bars, i, 20)
        slim.append(
            {
                "d": b["date"],
                "o": round(b["open"], 2),
                "h": round(b["high"], 2),
                "l": round(b["low"], 2),
                "c": round(b["close"], 2),
                "v": b["volume"],
                "vr": round(vr, 2),  # 當根 / 前 20 根均量
            }
        )
    return json.dumps({"tf": tf, "bars": slim}, ensure_ascii=False)


def _extract_json(s: str) -> Optional[dict]:
    s = s.strip()
    # 去 ```json ... ``` fence
    m = re.search(r"```(?:json)?\s*([\s\S]+?)\s*```", s)
    if m:
        s = m.group(1)
    try:
        return json.loads(s)
    except Exception:
        # 嘗試找第一個 { 到最後一個 }
        i, j = s.find("{"), s.rfind("}")
        if i >= 0 and j > i:
            try:
                return json.loads(s[i : j + 1])
            except Exception:
                return None
    return None


def _sys_prompt() -> str:
    ids = ",".join(p["id"] for p in get_catalog())
    return _SYS_PROMPT.replace("{CATALOG_IDS}", ids)


def _call_ai_detect(bars: list[dict], tf: str) -> list[dict]:
    """優先 Gemini，再 OpenAI；回傳結構化 patterns。"""
    # Gemini
    if settings.gemini_api_key:
        try:
            import requests  # lazy

            model = settings.gemini_model or "gemini-2.5-flash"
            url = f"{settings.gemini_api_base.rstrip('/')}/v1beta/models/{model}:generateContent"
            headers = {
                "x-goog-api-key": settings.gemini_api_key,
                "Content-Type": "application/json",
            }
            payload = {
                "systemInstruction": {"parts": [{"text": _sys_prompt()}]},
                "contents": [{"role": "user", "parts": [{"text": _build_ai_input(bars, tf)}]}],
                "generationConfig": {"responseMimeType": "application/json", "temperature": 0.2},
            }
            r = requests.post(url, json=payload, headers=headers, timeout=60)
            if r.status_code == 429 and "2.5-pro" in model:
                # pro 配額常為 0；自動 fallback
                model = "gemini-2.5-flash"
                url = f"{settings.gemini_api_base.rstrip('/')}/v1beta/models/{model}:generateContent"
                r = requests.post(url, json=payload, headers=headers, timeout=60)
            if r.status_code == 200:
                data = r.json()
                text = "".join(
                    p.get("text", "")
                    for p in data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
                )
                parsed = _extract_json(text)
                if parsed and isinstance(parsed.get("patterns"), list):
                    return parsed["patterns"]
        except Exception:
            pass

    # OpenAI
    if settings.openai_api_key:
        try:
            import requests

            base = (settings.openai_api_base or "https://api.openai.com").rstrip("/")
            url = f"{base}/chat/completions" if base.endswith("/v1") else f"{base}/v1/chat/completions"
            headers = {"Authorization": f"Bearer {settings.openai_api_key}"}
            payload = {
                "model": settings.openai_model or "gpt-4o-mini",
                "messages": [
                    {"role": "system", "content": _sys_prompt()},
                    {"role": "user", "content": _build_ai_input(bars, tf)},
                ],
                "response_format": {"type": "json_object"},
                "temperature": 0.2,
            }
            r = requests.post(url, json=payload, headers=headers, timeout=60)
            if r.status_code == 200:
                parsed = _extract_json(r.json()["choices"][0]["message"]["content"])
                if parsed and isinstance(parsed.get("patterns"), list):
                    return parsed["patterns"]
        except Exception:
            pass

    return []


def detect_patterns(bars: list[dict], tf: str = "D", use_ai: bool = True) -> dict:
    """主入口：結合規則法與 AI，返回合併後型態列表。"""
    rule_list = detect_all_rule(bars)
    ai_list: list[dict] = []
    if use_ai:
        raw = _call_ai_detect(bars, tf)
        catalog_ids = {p["id"] for p in get_catalog()}
        for it in raw:
            if not isinstance(it, dict):
                continue
            pid = str(it.get("pattern_id") or "").strip()
            if pid not in catalog_ids:
                continue
            spec = find_spec(pid)
            try:
                conf = float(it.get("confidence") if it.get("confidence") is not None else 0.5)
            except (TypeError, ValueError):
                conf = 0.5
            if not math.isfinite(conf):
                conf = 0.5
            anchors_raw = it.get("anchors")
            anchors = anchors_raw if isinstance(anchors_raw, list) else []
            out = {
                "pattern_id": pid,
                "confidence": max(0.0, min(1.0, conf)),
                "direction": it.get("direction") or (spec["direction"] if spec else "both"),
                "anchors": anchors,
                "neckline": it.get("neckline"),
                "entry_price": it.get("entry_price") or it.get("neckline"),
                "target_price": it.get("target_price") or it.get("target"),
                "stop_loss": it.get("stop_loss"),
                "volume_ratio": it.get("volume_ratio"),
                "volume_confirmed": bool(it.get("volume_confirmed")) if it.get("volume_confirmed") is not None else None,
                "volume_note": it.get("volume_note") or "",
                "rationale": it.get("rationale") or "",
                "source": "ai",
            }
            if spec:
                out["name_zh"] = spec["name_zh"]
                out["name_en"] = spec["name_en"]
                out["category"] = spec["category"]
                out["description"] = spec["description"]
                out["confirmation"] = spec["confirmation"]
                out["typical_move"] = spec["typical_move"]
                out["target_rule"] = spec["target_rule"]
                out["success_rate"] = spec.get("success_rate", "")
            ai_list.append(out)

    # 標記 source=rule
    for r in rule_list:
        r["source"] = "rule"
    merged = ai_list + rule_list
    # 依 pattern_id + 最末錨點日期去重，保留信賴度較高
    dedup: dict[str, dict] = {}
    for m in merged:
        last_date = (m.get("anchors") or [{}])[-1].get("date", "")
        key = f"{m['pattern_id']}::{last_date}"
        if key not in dedup or (m.get("confidence", 0) > dedup[key].get("confidence", 0)):
            dedup[key] = m
    result = list(dedup.values())
    result.sort(key=lambda x: x.get("confidence", 0), reverse=True)
    return {"tf": tf, "patterns": result[:20]}
