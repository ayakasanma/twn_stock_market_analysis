import requests
from backend.config import get_settings

s = get_settings()
model = s.gemini_model
base = s.gemini_api_base.rstrip('/')
# Try both paths: with /v1beta and without
for url_tmpl in [f"{base}/v1beta/models/{model}:generateContent", f"{base}/models/{model}:generateContent"]:
    url = url_tmpl + f"?key={s.gemini_api_key}"
    payload = {
        "contents": [{"role": "user", "parts": [{"text": 'say hi as JSON {"hello":true}'}]}],
        "generationConfig": {"responseMimeType": "application/json"},
    }
    try:
        r = requests.post(url, json=payload, timeout=30)
        print("URL:", url_tmpl, "status:", r.status_code)
        print(r.text[:400])
        print("---")
    except Exception as e:
        print("ERR:", url_tmpl, e)
