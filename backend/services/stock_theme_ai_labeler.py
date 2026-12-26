from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any

import requests
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.config import get_settings


def _parse_json_obj(s: str) -> dict[str, Any] | None:
    t = (s or "").strip()
    m = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", t, re.I)
    if m:
        t = m.group(1).strip()
    try:
        obj = json.loads(t)
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _call_openai_compatible(system_prompt: str, user_prompt: str) -> tuple[dict[str, Any] | None, str | None]:
    s = get_settings()
    key = (s.openai_api_key or "").strip()
    base = (s.openai_api_base or "https://api.openai.com").strip()
    model = (s.openai_model or "gpt-4o-mini").strip()
    if not key:
        return None, "no_openai_api_key"
    url = f"{base.rstrip('/')}/v1/chat/completions"
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    if "openrouter.ai" in base.lower():
        headers["HTTP-Referer"] = "http://127.0.0.1:5173"
        headers["X-Title"] = "chip-strategy"
    payload = {
        "model": model,
        "temperature": 0.1,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    try:
        r = requests.post(url, headers=headers, json=payload, timeout=90)
        r.raise_for_status()
        content = (r.json().get("choices") or [{}])[0].get("message", {}).get("content", "")
        return _parse_json_obj(content), None
    except Exception as e:
        return None, str(e)


def _call_gemini(system_prompt: str, user_prompt: str) -> tuple[dict[str, Any] | None, str | None]:
    s = get_settings()
    key = (s.gemini_api_key or "").strip()
    model = (s.gemini_model or "gemini-2.5-pro").strip()
    base = (s.gemini_api_base or "https://generativelanguage.googleapis.com").strip()
    if not key:
        return None, "no_gemini_api_key"
    url = f"{base.rstrip('/')}/v1beta/models/{model}:generateContent"
    payload = {
        "systemInstruction": {"role": "system", "parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
        "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"},
    }
    try:
        r = requests.post(
            url,
            headers={"x-goog-api-key": key, "Content-Type": "application/json"},
            json=payload,
            timeout=120,
        )
        r.raise_for_status()
        parts = ((r.json().get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
        content = "".join(p.get("text", "") for p in parts)
        return _parse_json_obj(content), None
    except Exception as e:
        return None, type(e).__name__


def ai_label_remaining_others(db: Session, max_items: int = 100) -> dict[str, Any]:
    remaining = db.execute(
        text(
            """
            SELECT stc.stock_id, sb.name, sb.industry, COALESCE(stc.hot_tags,'[]') AS hot_tags
            FROM stock_theme_cache stc
            LEFT JOIN stock_basic sb ON sb.stock_id = stc.stock_id
            WHERE stc.precise_group LIKE '%-其他'
            ORDER BY stc.stock_id
            LIMIT :n
            """
        ),
        {"n": max_items},
    ).fetchall()
    if not remaining:
        return {"ok": True, "count": 0, "updated": 0, "items": []}

    groups = db.execute(
        text(
            """
            SELECT DISTINCT precise_group
            FROM stock_theme_cache
            WHERE precise_group IS NOT NULL
              AND precise_group <> ''
              AND precise_group NOT LIKE '%-其他'
            ORDER BY precise_group
            """
        )
    ).fetchall()
    group_list = [str(x[0]) for x in groups if x and x[0]]
    candidates_text = "；".join(group_list[:400])

    items_payload: list[dict[str, Any]] = []
    for sid, name, industry, hot_tags in remaining:
        try:
            tags = json.loads(str(hot_tags or "[]"))
            if not isinstance(tags, list):
                tags = []
        except Exception:
            tags = []
        items_payload.append(
            {
                "stock_id": str(sid),
                "name": str(name or ""),
                "industry": str(industry or "未知"),
                "hot_tags": [str(t).strip() for t in tags if str(t).strip()],
            }
        )

    system_prompt = (
        "你是台股產業分類助手。任務：只為給定股票指派精細產業群組。"
        "優先使用候選群組；若無合適群組，請給一個簡短合理的業務標籤（例如：電子零組件-連接器）。"
        "輸出 JSON：{items:[{stock_id, precise_group, reason}]}。不要輸出其他文字。"
    )
    user_prompt = (
        f"候選群組（可參考）：{candidates_text}\n"
        f"待分類股票：{json.dumps(items_payload, ensure_ascii=False)}\n"
        "規則：不要輸出任何 *-其他；precise_group 必須具體。"
    )

    parsed, err = _call_gemini(system_prompt, user_prompt)
    engine = "gemini"
    if not parsed:
        parsed, err2 = _call_openai_compatible(system_prompt, user_prompt)
        engine = "openai"
        err = err or err2
    if not parsed:
        return {"ok": False, "error": err or "ai_parse_failed", "count": len(items_payload), "updated": 0}

    ai_items = parsed.get("items") if isinstance(parsed, dict) else None
    if not isinstance(ai_items, list):
        return {"ok": False, "error": "invalid_ai_output", "raw": parsed, "count": len(items_payload), "updated": 0}

    ai_map = {}
    for x in ai_items:
        if not isinstance(x, dict):
            continue
        sid = str(x.get("stock_id") or "").strip()
        grp = str(x.get("precise_group") or "").strip()
        if sid and grp:
            if grp.endswith("-其他"):
                grp = grp.replace("-其他", "").strip() or grp
            ai_map[sid] = {"precise_group": grp, "reason": str(x.get("reason") or "")}

    now = datetime.now().isoformat(timespec="seconds")
    updated = 0
    updated_items: list[dict[str, Any]] = []
    for src in items_payload:
        sid = src["stock_id"]
        if sid not in ai_map:
            continue
        grp = ai_map[sid]["precise_group"]
        if not grp:
            continue
        db.execute(
            text(
                """
                UPDATE stock_theme_cache
                SET precise_group=:grp, updated_at=:ts
                WHERE stock_id=:sid
                """
            ),
            {"grp": grp, "ts": now, "sid": sid},
        )
        updated += 1
        updated_items.append(
            {
                "stock_id": sid,
                "name": src["name"],
                "old_industry": src["industry"],
                "precise_group": grp,
                "reason": ai_map[sid]["reason"],
            }
        )
    db.commit()
    return {
        "ok": True,
        "engine": engine,
        "count": len(items_payload),
        "updated": updated,
        "updated_at": now,
        "items": updated_items,
    }
