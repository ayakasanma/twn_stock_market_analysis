from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any, Optional

import requests
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.config import get_settings
from backend.services.chip_strength import chip_strength_summary


def _fmt(x: Any) -> str:
    if x is None:
        return "-"
    try:
        return f"{float(x):.2f}"
    except (TypeError, ValueError):
        return "-"


def _compact_bars_for_prompt(bars: list[dict[str, Any]], tail: int = 60) -> str:
    use = bars[-tail:] if len(bars) > tail else bars
    lines: list[str] = []
    for b in use:
        lines.append(
            f"{b['date']}: O={b['open']:.2f} H={b['high']:.2f} L={b['low']:.2f} C={b['close']:.2f} V={b['volume']} "
            f"K={_fmt(b.get('kd_k'))} D={_fmt(b.get('kd_d'))} MA20={_fmt(b.get('ma20'))} "
            f"BollU={_fmt(b.get('boll_upper'))} BollL={_fmt(b.get('boll_lower'))}"
        )
    return "\n".join(lines)


def _parse_json_obj(text: str) -> Optional[dict[str, Any]]:
    text = text.strip()
    m = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", text, re.I)
    if m:
        text = m.group(1).strip()
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        return None


def _stance_from_score(s: float) -> str:
    if s >= 0.35:
        return "buy"
    if s <= -0.35:
        return "sell"
    return "hold"


def _recent_gap_context(bars: list[dict[str, Any]], lookback: int = 60) -> dict[str, Any]:
    if len(bars) < 3:
        return {"has_gap": False, "recent_gaps": []}
    start = max(1, len(bars) - lookback)
    gaps: list[dict[str, Any]] = []
    for i in range(start, len(bars)):
        prev = bars[i - 1]
        cur = bars[i]
        if float(cur["low"]) > float(prev["high"]):
            gaps.append({"date": cur["date"], "type": "gap_up", "zone": [round(float(prev["high"]), 2), round(float(cur["low"]), 2)]})
        elif float(cur["high"]) < float(prev["low"]):
            gaps.append({"date": cur["date"], "type": "gap_down", "zone": [round(float(cur["high"]), 2), round(float(prev["low"]), 2)]})
    if not gaps:
        return {"has_gap": False, "recent_gaps": []}
    last_close = float(bars[-1]["close"])
    for g in gaps:
        z0, z1 = g["zone"][0], g["zone"][1]
        g["filled"] = (last_close <= z0) if g["type"] == "gap_up" else (last_close >= z1)
    return {"has_gap": True, "recent_gaps": gaps[-6:], "unfilled_count": len([g for g in gaps if not g.get("filled")])}


def _rule_hints(bars: list[dict[str, Any]]) -> list[str]:
    hints: list[str] = []
    try:
        from backend.services.pattern_detector import detect_all_rule
        for p in detect_all_rule(bars)[:5]:
            nm = p.get("name_zh") or p.get("pattern_id")
            hints.append(f"{nm}({p.get('confidence', 0):.2f})")
    except Exception:
        pass
    return hints


def _chip_context(db: Optional[Session], stock_id: str, as_of: str) -> dict[str, Any]:
    if db is None:
        return {}
    try:
        as_of_d = datetime.strptime(as_of[:10], "%Y-%m-%d").date()
        chip = chip_strength_summary(db, stock_id, as_of_d)
    except Exception:
        chip = {}
    try:
        rows = db.execute(
            text(
                """
                SELECT securities_trader, securities_trader_id, (COALESCE(buy,0)-COALESCE(sell,0)) AS net
                FROM daily_chip
                WHERE stock_id = :sid AND date = :d
                ORDER BY ABS(net) DESC
                LIMIT 5
                """
            ),
            {"sid": stock_id, "d": as_of},
        ).fetchall()
        top_branch = [{"name": r[0], "id": r[1], "net": int(r[2] or 0)} for r in rows]
    except Exception:
        top_branch = []
    return {"chip_strength": chip, "top_branch_net": top_branch}


def rule_based_analysis(stock_id: str, stock_name: Optional[str], bars: list[dict[str, Any]]) -> dict[str, Any]:
    if not bars:
        return {
            "engine": "rules",
            "stock_id": stock_id,
            "stock_name": stock_name,
            "patterns_observed": [],
            "pattern_summary": "資料不足，無法判讀型態。",
            "risk_factors": ["無 K 線資料"],
            "short_term": {"stance": "hold", "confidence": 0.2, "rationale": "無資料"},
            "medium_term": {"stance": "hold", "confidence": 0.2, "rationale": "無資料"},
            "long_term": {"stance": "hold", "confidence": 0.2, "rationale": "無資料"},
            "disclaimer": "僅供研究參考，不構成投資建議；投資必有風險。",
        }

    last = bars[-1]
    prev = bars[-2] if len(bars) >= 2 else last
    c = float(last["close"] or 0)
    ma20 = last.get("ma20")
    kk, dd = last.get("kd_k"), last.get("kd_d")
    bu, bl = last.get("boll_upper"), last.get("boll_lower")
    slope = last.get("ma20_slope_pct")

    patterns: list[str] = []
    risks: list[str] = []
    if ma20 is not None and c and float(ma20) > 0:
        patterns.append("收盤位於月線（MA20）之上" if c > float(ma20) else "收盤位於月線（MA20）之下")
    if bu is not None and bl is not None and c:
        bw = float(bu) - float(bl)
        if bw > 0:
            if c > float(bu) - 0.15 * bw:
                patterns.append("接近布林上軌（偏熱）")
                risks.append("短線過熱拉回風險")
            elif c < float(bl) + 0.15 * bw:
                patterns.append("接近布林下軌（偏冷）")
    if kk is not None and dd is not None:
        if float(kk) > float(dd) and prev.get("kd_k") is not None and prev.get("kd_d") is not None and float(prev["kd_k"]) <= float(prev["kd_d"]):
            patterns.append("KD 黃金交叉（短多訊號）")
        if float(kk) < float(dd) and prev.get("kd_k") is not None and prev.get("kd_d") is not None and float(prev["kd_k"]) >= float(prev["kd_d"]):
            patterns.append("KD 死亡交叉（短空訊號）")
    if len(bars) >= 5:
        c0 = float(bars[-5]["close"] or 0)
        if c0 > 0:
            r5 = (c - c0) / c0 * 100
            if r5 > 5:
                patterns.append("近五日漲幅偏大")
                risks.append("短線乖離與獲利了結賣壓")
            elif r5 < -5:
                patterns.append("近五日跌幅偏大")
                risks.append("恐慌性殺盤或趨勢轉弱")

    short_score = 0.0
    if kk is not None and dd is not None:
        short_score += (float(kk) - float(dd)) / 50.0
    if len(bars) >= 5:
        c0 = float(bars[-5]["close"] or 0)
        if c0 > 0:
            short_score += min(0.4, max(-0.4, (c - c0) / c0 * 3))

    ma20_val = float(ma20) if ma20 is not None else 0.0
    med_score = max(-0.6, min(0.6, (c - ma20_val) / ma20_val * 5.0)) if ma20_val > 0 and c else 0.0
    long_score = max(-0.5, min(0.5, float(slope) * 2.0)) if slope is not None else 0.0

    def pack(score: float, label: str) -> dict[str, Any]:
        stance = _stance_from_score(score)
        conf = min(0.85, 0.35 + min(abs(score), 0.8) * 0.55)
        return {"stance": stance, "confidence": round(conf, 2), "rationale": f"規則引擎加權分數 {score:.2f}（{label}）。"}

    return {
        "engine": "rules",
        "stock_id": stock_id,
        "stock_name": stock_name,
        "patterns_observed": patterns or ["未偵測到顯著經典型態"],
        "pattern_summary": "、".join(patterns) if patterns else "技術訊號中性，未偵測到強烈單邊型態。",
        "risk_factors": risks or ["一般市場與個股波動風險"],
        "short_term": pack(short_score, "短線"),
        "medium_term": pack(med_score, "中線"),
        "long_term": pack(long_score, "長線"),
        "disclaimer": "僅供研究參考，不構成投資建議；投資必有風險。",
    }


def _build_prompt(
    stock_id: str,
    stock_name: Optional[str],
    bars: list[dict[str, Any]],
    tail_for_prompt: int,
    chip_ctx: dict[str, Any],
    gap_ctx: dict[str, Any],
    rule_hints: list[str],
) -> tuple[str, str]:
    compact = _compact_bars_for_prompt(bars, tail=tail_for_prompt)
    sys = (
        "你是台股技術分析助理。只輸出 JSON（不可 markdown）。"
        "欄位必須有：patterns_observed, pattern_summary, risk_factors, short_term, medium_term, long_term, disclaimer。"
        "short_term/medium_term/long_term 各為 {stance: buy|sell|hold, confidence: 0~1, rationale: string}。"
        "請綜合趨勢、均線、KD、布林、價量、缺口回補、分點籌碼、集保戶數變化，"
        "明確指出是否偏向『拉回上漲』『回補缺口』『突破失敗』等情境。"
    )
    user = (
        f"股票代號 {stock_id}，名稱：{stock_name or '未知'}。\n"
        f"K線與技術指標（由舊到新）：\n{compact}\n"
        f"籌碼資訊：{json.dumps(chip_ctx, ensure_ascii=False)}\n"
        f"缺口資訊：{json.dumps(gap_ctx, ensure_ascii=False)}\n"
        f"規則法提示：{'、'.join(rule_hints) if rule_hints else '無'}\n"
        "請輸出短中長線結論與風險，若訊號矛盾請降低信心並偏向 hold。"
    )
    return sys, user


def _pack_ai_result(engine: str, model: str, stock_id: str, stock_name: Optional[str], parsed: dict[str, Any], trace: dict[str, Any]) -> dict[str, Any]:
    return {
        "engine": engine,
        "model": model,
        "stock_id": stock_id,
        "stock_name": stock_name,
        "patterns_observed": parsed.get("patterns_observed") or [],
        "pattern_summary": parsed.get("pattern_summary") or "",
        "risk_factors": parsed.get("risk_factors") or [],
        "short_term": parsed.get("short_term") or {},
        "medium_term": parsed.get("medium_term") or {},
        "long_term": parsed.get("long_term") or {},
        "disclaimer": parsed.get("disclaimer") or "僅供研究參考，不構成投資建議。",
        "ai_trace": trace,
    }


def _call_openai(sys_prompt: str, user_prompt: str, key: str, model: str, base: str) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    try:
        url = f"{base.rstrip('/')}/v1/chat/completions"
        headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
        if "openrouter.ai" in (base or "").lower():
            headers["HTTP-Referer"] = "http://127.0.0.1:5173"
            headers["X-Title"] = "chip-strategy"
        payload: dict[str, Any] = {
            "model": model,
            "temperature": 0.25,
            "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": sys_prompt}, {"role": "user", "content": user_prompt}],
        }
        r = requests.post(url, headers=headers, json=payload, timeout=90)
        r.raise_for_status()
        data = r.json()
        content = (data.get("choices") or [{}])[0].get("message", {}).get("content") or ""
        return _parse_json_obj(content), None
    except Exception as e:
        return None, str(e)


def _openrouter_free_model_ids(key: str) -> list[str]:
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    try:
        r = requests.get("https://openrouter.ai/api/v1/models", headers=headers, timeout=20)
        r.raise_for_status()
        items = (r.json() or {}).get("data") or []
    except Exception:
        return []
    mids: list[str] = []
    for m in items:
        mid = (m.get("id") or "").strip()
        if not mid:
            continue
        pricing = m.get("pricing") or {}
        p = str(pricing.get("prompt", ""))
        c = str(pricing.get("completion", ""))
        is_free = (":free" in mid.lower()) or (p in ("0", "0.0")) or (c in ("0", "0.0"))
        if is_free:
            mids.append(mid)
    # 盡量優先速度/可用度較高模型
    mids.sort(key=lambda x: (0 if "flash" in x.lower() else 1, x))
    return mids


def _gemini_once(sys_prompt: str, user_prompt: str, key: str, model: str, base: str, strict_json: bool = True) -> requests.Response:
    url = f"{base.rstrip('/')}/v1beta/models/{model}:generateContent"
    payload: dict[str, Any] = {
        "systemInstruction": {"role": "system", "parts": [{"text": sys_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
        "generationConfig": {"temperature": 0.25},
    }
    if strict_json:
        payload["generationConfig"]["responseMimeType"] = "application/json"
    return requests.post(
        url,
        headers={"Content-Type": "application/json", "x-goog-api-key": key},
        json=payload,
        timeout=120,
    )


def _call_gemini(sys_prompt: str, user_prompt: str, key: str, model: str, base: str) -> tuple[Optional[dict[str, Any]], str, Optional[str]]:
    candidates = [model, "gemini-2.5-flash", "gemini-2.0-flash", "gemini-1.5-flash"]
    dedup: list[str] = []
    for m in candidates:
        if m and m not in dedup:
            dedup.append(m)
    last_err: Optional[str] = None
    last_model = model
    for used in dedup:
        last_model = used
        try:
            r = _gemini_once(sys_prompt, user_prompt, key, used, base, strict_json=True)
            if r.status_code >= 400:
                r = _gemini_once(sys_prompt, user_prompt, key, used, base, strict_json=False)
            r.raise_for_status()
            data = r.json()
            cands = data.get("candidates") or []
            if not cands:
                last_err = f"{used}: no_candidates"
                continue
            parts = (cands[0].get("content") or {}).get("parts") or []
            text = "".join(p.get("text", "") for p in parts)
            parsed = _parse_json_obj(text)
            if parsed:
                return parsed, used, None
            last_err = f"{used}: parse_failed"
        except Exception as e:
            last_err = f"{used}: {type(e).__name__}"
            continue
    return None, last_model, last_err


def openai_chart_analysis(
    stock_id: str,
    stock_name: Optional[str],
    bars: list[dict[str, Any]],
    tail_for_prompt: int = 72,
    db: Optional[Session] = None,
) -> dict[str, Any]:
    settings = get_settings()
    if not bars:
        return rule_based_analysis(stock_id, stock_name, bars)

    as_of = bars[-1]["date"]
    chip_ctx = _chip_context(db, stock_id, as_of)
    gap_ctx = _recent_gap_context(bars)
    hints = _rule_hints(bars)

    gemini_key = (settings.gemini_api_key or "").strip()
    gemini_model = (settings.gemini_model or "gemini-2.5-pro").strip()
    gemini_base = (settings.gemini_api_base or "https://generativelanguage.googleapis.com").strip()
    openai_key = (settings.openai_api_key or "").strip()
    openai_model = (settings.openai_model or "gpt-4o-mini").strip()
    openai_base = (settings.openai_api_base or "https://api.openai.com").strip()

    if not gemini_key and not openai_key:
        r = rule_based_analysis(stock_id, stock_name, bars)
        r["ai_trace"] = {"reason": "no_api_key"}
        return r

    sys_prompt, user_prompt = _build_prompt(stock_id, stock_name, bars, tail_for_prompt, chip_ctx, gap_ctx, hints)
    trace: dict[str, Any] = {"gemini_attempted": bool(gemini_key), "openai_attempted": bool(openai_key)}

    if gemini_key:
        parsed, used, err = _call_gemini(sys_prompt, user_prompt, gemini_key, gemini_model, gemini_base)
        trace["gemini_model"] = used
        trace["gemini_error"] = err
        if parsed:
            return _pack_ai_result("gemini", used, stock_id, stock_name, parsed, trace)

    if openai_key:
        if "openrouter.ai" in openai_base.lower() and (not openai_model or openai_model.lower() in ("auto-free", "free")):
            free_ids = _openrouter_free_model_ids(openai_key)
            trace["openrouter_free_candidates"] = free_ids[:10]
            for mid in free_ids[:5]:
                parsed, err = _call_openai(sys_prompt, user_prompt, openai_key, mid, openai_base)
                if parsed:
                    trace["openai_model"] = mid
                    trace["openai_error"] = None
                    return _pack_ai_result("openai", mid, stock_id, stock_name, parsed, trace)
                trace["openai_error"] = err
        else:
            parsed, err = _call_openai(sys_prompt, user_prompt, openai_key, openai_model, openai_base)
            trace["openai_model"] = openai_model
            trace["openai_error"] = err
            if parsed:
                return _pack_ai_result("openai", openai_model, stock_id, stock_name, parsed, trace)

    r = rule_based_analysis(stock_id, stock_name, bars)
    r["ai_trace"] = trace
    return r

