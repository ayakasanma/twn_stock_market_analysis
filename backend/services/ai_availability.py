from __future__ import annotations

from typing import Any

import requests

from backend.config import get_settings


def _check_gemini() -> dict[str, Any]:
    s = get_settings()
    key = (s.gemini_api_key or "").strip()
    if not key:
        return {"enabled": False, "ok": False, "reason": "no_key"}
    model = (s.gemini_model or "gemini-2.5-flash").strip()
    base = (s.gemini_api_base or "https://generativelanguage.googleapis.com").strip()
    url = f"{base.rstrip('/')}/v1beta/models/{model}:generateContent"
    payload = {
        "contents": [{"role": "user", "parts": [{"text": 'Return JSON {"ok":true}'}]}],
        "generationConfig": {"temperature": 0, "responseMimeType": "application/json"},
    }
    try:
        r = requests.post(
            url,
            headers={"x-goog-api-key": key, "Content-Type": "application/json"},
            json=payload,
            timeout=20,
        )
        if r.status_code == 200:
            return {"enabled": True, "ok": True, "model": model}
        return {"enabled": True, "ok": False, "model": model, "reason": f"http_{r.status_code}"}
    except Exception as e:
        return {"enabled": True, "ok": False, "model": model, "reason": type(e).__name__}


def _is_openrouter(base: str) -> bool:
    b = (base or "").lower()
    return "openrouter.ai" in b


def _check_openai_compatible() -> dict[str, Any]:
    s = get_settings()
    key = (s.openai_api_key or "").strip()
    base = (s.openai_api_base or "https://api.openai.com").strip()
    model = (s.openai_model or "").strip()
    if not key:
        return {"enabled": False, "ok": False, "reason": "no_key"}
    if not model:
        return {"enabled": True, "ok": False, "reason": "no_model"}
    url = f"{base.rstrip('/')}/v1/chat/completions"
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    if _is_openrouter(base):
        headers["HTTP-Referer"] = "http://127.0.0.1:5173"
        headers["X-Title"] = "chip-strategy"
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": 'Return JSON {"ok":true}'}],
        "temperature": 0,
        "response_format": {"type": "json_object"},
    }
    try:
        r = requests.post(url, headers=headers, json=payload, timeout=25)
        if r.status_code == 200:
            return {"enabled": True, "ok": True, "model": model, "base": base}
        return {"enabled": True, "ok": False, "model": model, "base": base, "reason": f"http_{r.status_code}"}
    except Exception as e:
        return {"enabled": True, "ok": False, "model": model, "base": base, "reason": str(e)}


def _openrouter_free_models() -> dict[str, Any]:
    s = get_settings()
    key = (s.openai_api_key or "").strip()
    base = (s.openai_api_base or "").strip()
    if not key or not _is_openrouter(base):
        return {"enabled": False, "models": []}
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    try:
        r = requests.get("https://openrouter.ai/api/v1/models", headers=headers, timeout=20)
        r.raise_for_status()
        data = r.json()
        items = data.get("data") or []
        free: list[dict[str, Any]] = []
        for m in items:
            mid = m.get("id") or ""
            pricing = m.get("pricing") or {}
            p = str(pricing.get("prompt", ""))
            c = str(pricing.get("completion", ""))
            is_free = (":free" in mid.lower()) or (p in ("0", "0.0")) or (c in ("0", "0.0"))
            if is_free:
                free.append({"id": mid, "name": m.get("name") or mid})
        free.sort(key=lambda x: x["id"])
        return {"enabled": True, "models": free}
    except Exception as e:
        return {"enabled": True, "models": [], "reason": str(e)}


def ai_availability_summary() -> dict[str, Any]:
    s = get_settings()
    gem = _check_gemini()
    oai = _check_openai_compatible()
    orm = _openrouter_free_models()
    selected_engine = "rules"
    if gem.get("ok"):
        selected_engine = "gemini"
    elif oai.get("ok"):
        selected_engine = "openai"
    return {
        "selected_engine": selected_engine,
        "gemini": gem,
        "openai_compatible": oai,
        "openrouter": {
            "enabled": orm.get("enabled", False),
            "free_models": orm.get("models", []),
            "reason": orm.get("reason"),
            "configured_model": (s.openai_model or "").strip(),
        },
    }

