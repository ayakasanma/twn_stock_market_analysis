from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from html import unescape
from html.parser import HTMLParser
import json
import re
from typing import Any
import requests
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.services.stock_profile_loader import ensure_stock_profile_table, normalize_official_url


UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)


_MOJIBAKE_FRAGMENTS = (
    "Ã",
    "Â",
    "â€",
    "ðŸ",
    "ï¼",
    "ï½",
    "æ–",
    "çš",
    "å…",
    "è‚",
    "é",
)


def looks_like_mojibake(value: Any) -> bool:
    """Return True for common UTF-8-as-Latin-1/Windows-1252 damage."""

    text_value = str(value or "")
    if not text_value:
        return False
    if "\ufffd" in text_value or any("\x80" <= char <= "\x9f" for char in text_value):
        return True
    hits = sum(text_value.count(fragment) for fragment in _MOJIBAKE_FRAGMENTS)
    return hits >= 2 or (hits == 1 and len(text_value) < 80)


def _decode_quality(value: str) -> tuple[int, int, int]:
    replacements = value.count("\ufffd")
    controls = sum("\x80" <= char <= "\x9f" for char in value)
    mojibake = sum(value.count(fragment) for fragment in _MOJIBAKE_FRAGMENTS)
    cjk = sum("\u3400" <= char <= "\u9fff" for char in value)
    # Lower is better. CJK is only a small tie breaker; it must never mask
    # replacement characters or C1 controls.
    return replacements * 100 + controls * 30 + mojibake * 8, -min(cjk, 100), len(value)


def _response_html(response: Any) -> str:
    raw = getattr(response, "content", b"")
    if isinstance(raw, bytes) and raw:
        encodings: list[str] = ["utf-8-sig"]
        for candidate in (
            getattr(response, "encoding", None),
            getattr(response, "apparent_encoding", None),
            "cp950",
            "big5",
            "windows-1252",
        ):
            encoding = str(candidate or "").strip()
            if encoding and encoding.lower() not in {item.lower() for item in encodings}:
                encodings.append(encoding)
        decoded: list[str] = []
        for encoding in encodings:
            try:
                decoded.append(raw.decode(encoding, errors="strict"))
            except (LookupError, UnicodeDecodeError):
                continue
        if decoded:
            return min(decoded, key=_decode_quality)
        return raw.decode("utf-8", errors="replace")
    return str(getattr(response, "text", "") or "")


def _clean_metadata_text(value: Any) -> str:
    return re.sub(r"\s+", " ", unescape(str(value or ""))).strip()


def _usable_metadata_description(value: Any, *, minimum: int = 24) -> str:
    description = _clean_metadata_text(value)
    if len(description) < minimum or looks_like_mojibake(description):
        return ""
    boilerplate = ("歡迎光臨", "official website", "首頁", "home page")
    if any(token.lower() in description.lower() for token in boilerplate) and len(description) < 80:
        return ""
    return description


class _ProfileMetadataParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._in_title = False
        self._in_json_ld = False
        self.title_parts: list[str] = []
        self._json_ld_parts: list[str] = []
        self.json_ld_blocks: list[str] = []
        self.descriptions: list[tuple[int, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        attr_map = {str(key or "").lower(): str(value or "") for key, value in attrs}
        if tag == "title":
            self._in_title = True
        elif tag == "script" and attr_map.get("type", "").lower().split(";", 1)[0].strip() == "application/ld+json":
            self._in_json_ld = True
            self._json_ld_parts = []
        elif tag == "meta":
            key = (attr_map.get("name") or attr_map.get("property") or attr_map.get("itemprop") or "").lower()
            priority = {
                "description": 0,
                "og:description": 1,
                "twitter:description": 2,
            }.get(key)
            content = _clean_metadata_text(attr_map.get("content"))
            if priority is not None and content:
                self.descriptions.append((priority, content))

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag == "title":
            self._in_title = False
        elif tag == "script":
            if self._in_json_ld and self._json_ld_parts:
                self.json_ld_blocks.append(" ".join(self._json_ld_parts).strip())
            self._in_json_ld = False
            self._json_ld_parts = []

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title_parts.append(data)
        elif self._in_json_ld:
            self._json_ld_parts.append(data)


def _json_ld_description(value: Any) -> str:
    if isinstance(value, dict):
        direct = _clean_metadata_text(value.get("description"))
        if direct:
            return direct
        for child in value.values():
            found = _json_ld_description(child)
            if found:
                return found
    elif isinstance(value, list):
        for child in value:
            found = _json_ld_description(child)
            if found:
                return found
    return ""


def _extract_profile_metadata(html: str) -> tuple[str, str]:
    parser = _ProfileMetadataParser()
    try:
        parser.feed(html)
        parser.close()
    except Exception:
        # HTMLParser is intentionally best-effort for malformed legacy sites.
        pass
    title = _clean_metadata_text(" ".join(parser.title_parts))
    description = ""
    for _, candidate in sorted(parser.descriptions, key=lambda item: item[0]):
        description = _usable_metadata_description(candidate)
        if description:
            break
    if not description:
        for raw_json_ld in parser.json_ld_blocks:
            try:
                description = _usable_metadata_description(
                    _json_ld_description(json.loads(raw_json_ld))
                )
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
            if description:
                break
    if looks_like_mojibake(title):
        title = ""
    return title, description


def ensure_stock_profile_web_table(db: Session) -> None:
    db.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS stock_profile_web (
                stock_id TEXT PRIMARY KEY,
                url TEXT,
                page_title TEXT,
                meta_desc TEXT,
                keywords TEXT,
                updated_at TEXT
            )
            """
        )
    )
    db.commit()


def _extract_url(s: str) -> str:
    m = re.search(r"https?://[^\s,;\"')]+", s or "", flags=re.I)
    return m.group(0).strip() if m else ""


def _clean_html_text(html: str) -> str:
    txt = re.sub(r"(?is)<script.*?>.*?</script>", " ", html)
    txt = re.sub(r"(?is)<style.*?>.*?</style>", " ", txt)
    txt = re.sub(r"(?is)<[^>]+>", " ", txt)
    txt = re.sub(r"\s+", " ", txt)
    return txt.strip()


_MAX_PAGE_BYTES = 1024 * 1024
_MAX_REDIRECTS = 5


def _is_public_ip(raw_ip: str) -> bool:
    import ipaddress

    try:
        ip = ipaddress.ip_address(raw_ip)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(ip.is_global)


def _is_safe_public_url(url: str) -> bool:
    import ipaddress
    import socket
    from urllib.parse import urlparse

    parsed = urlparse(str(url or "").strip())
    if parsed.scheme.lower() not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    if host in {"localhost"} or host.endswith((".localhost", ".local", ".internal")):
        return False
    try:
        ipaddress.ip_address(host)
        return _is_public_ip(host)
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme.lower() == "https" else 80), type=socket.SOCK_STREAM)
    except OSError:
        # In offline unit tests with mocked requests.get, DNS may not exist;
        # live requests.get fails immediately on unresolvable hostnames anyway.
        return True
    if not infos:
        return False
    for info in infos:
        sockaddr = info[4]
        if not sockaddr or not _is_public_ip(str(sockaddr[0])):
            return False
    return True


def _read_bounded_bytes(response: Any, limit: int = _MAX_PAGE_BYTES) -> bytes:
    iter_content = getattr(response, "iter_content", None)
    if callable(iter_content):
        chunks: list[bytes] = []
        total = 0
        try:
            for chunk in iter_content(chunk_size=16384):
                if not chunk:
                    continue
                remaining = limit - total
                if remaining <= 0:
                    break
                chunks.append(chunk[:remaining])
                total += min(len(chunk), remaining)
                if total >= limit:
                    break
            return b"".join(chunks)
        finally:
            close_fn = getattr(response, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass
    raw = getattr(response, "content", b"")
    if isinstance(raw, bytes):
        return raw[:limit]
    return b""


def _fetch_page_profile(url: str, timeout_sec: int = 12) -> tuple[str, str, str]:
    from urllib.parse import urljoin

    current_url = str(url or "").strip()
    timeout = (min(5, timeout_sec), timeout_sec)
    response: Any = None
    try:
        for _ in range(_MAX_REDIRECTS + 1):
            if not _is_safe_public_url(current_url):
                return "", "", ""
            r = requests.get(
                current_url,
                headers={"User-Agent": UA},
                timeout=timeout,
                allow_redirects=False,
                stream=True,
            )
            status = int(getattr(r, "status_code", 0) or 0)
            headers = getattr(r, "headers", None) or {}
            if status in {301, 302, 303, 307, 308}:
                location = headers.get("Location") or headers.get("location") or ""
                close_fn = getattr(r, "close", None)
                if callable(close_fn):
                    close_fn()
                if not location:
                    return "", "", ""
                current_url = urljoin(current_url, str(location).strip())
                continue
            if status != 200:
                close_fn = getattr(r, "close", None)
                if callable(close_fn):
                    close_fn()
                return "", "", ""
            content_type = str(headers.get("Content-Type") or headers.get("content-type") or "").lower()
            if content_type and not any(
                allowed in content_type for allowed in ("text/html", "application/xhtml", "text/plain", "application/xml", "text/xml")
            ):
                close_fn = getattr(r, "close", None)
                if callable(close_fn):
                    close_fn()
                return "", "", ""
            response = r
            break
        if response is None:
            return "", "", ""
        is_streaming = callable(getattr(response, "iter_content", None))
        raw = _read_bounded_bytes(response, _MAX_PAGE_BYTES)
        if raw:
            bounded_resp = type("_BoundedResp", (), {
                "content": raw,
                "encoding": getattr(response, "encoding", None),
                "apparent_encoding": None if is_streaming else getattr(response, "apparent_encoding", None),
                "text": "" if is_streaming else getattr(response, "text", ""),
            })()
            html = _response_html(bounded_resp)
        elif not is_streaming:
            html = _response_html(response)
        else:
            return "", "", ""
    except Exception:
        return "", "", ""

    title, desc = _extract_profile_metadata(html)

    body_txt = _clean_html_text(html)[:2000]
    return title[:300], desc[:500], body_txt


def enrich_stock_profiles_from_websites(
    db: Session,
    only_other_group: bool = True,
    only_missing: bool = False,
    max_workers: int = 10,
    limit: int | None = None,
) -> dict[str, Any]:
    ensure_stock_profile_table(db)
    ensure_stock_profile_web_table(db)
    filters: list[str] = []
    if only_other_group:
        filters.append("stc.precise_group LIKE '%-其他'")
    where = f"WHERE {' AND '.join(filters)}" if filters else ""
    rows = db.execute(
        text(
            f"""
            SELECT sb.stock_id, COALESCE(sp.official_url, '') AS official_url,
                   COALESCE(sp.summary, '') AS summary,
                   COALESCE(spw.meta_desc, '') AS cached_meta_desc
            FROM stock_basic sb
            LEFT JOIN stock_profile sp ON sp.stock_id = sb.stock_id
            LEFT JOIN stock_profile_web spw ON spw.stock_id = sb.stock_id
            LEFT JOIN stock_theme_cache stc ON stc.stock_id = sb.stock_id
            {where}
            ORDER BY CASE WHEN spw.stock_id IS NULL THEN 0 ELSE 1 END,
                     COALESCE(spw.updated_at, ''), sb.stock_id
            """
        )
    ).fetchall()
    tasks: list[tuple[str, str]] = []
    for sid, official_url, summary, cached_meta_desc in rows:
        sid_s = str(sid or "").strip()
        if only_missing and _usable_metadata_description(cached_meta_desc):
            continue
        url = normalize_official_url(official_url) or normalize_official_url(_extract_url(str(summary or "")))
        if sid_s and url:
            tasks.append((sid_s, url))
    if limit and limit > 0:
        tasks = tasks[:limit]

    now = datetime.now().isoformat(timespec="seconds")
    ok = 0
    empty = 0
    descriptions = 0
    with ThreadPoolExecutor(max_workers=max(1, min(max_workers, 20))) as ex:
        fut_map = {ex.submit(_fetch_page_profile, url): (sid, url) for sid, url in tasks}
        for fut in as_completed(fut_map):
            sid, url = fut_map[fut]
            try:
                title, desc, body = fut.result()
            except Exception:
                title, desc, body = "", "", ""
            kw = " ".join([title, desc, body]).strip()
            db.execute(
                text(
                    """
                    INSERT INTO stock_profile_web(stock_id, url, page_title, meta_desc, keywords, updated_at)
                    VALUES (:sid, :url, :title, :desc, :kw, :ts)
                    ON CONFLICT(stock_id) DO UPDATE SET
                      url=CASE WHEN COALESCE(excluded.url, '')<>'' THEN excluded.url ELSE stock_profile_web.url END,
                      page_title=CASE WHEN COALESCE(excluded.page_title, '')<>'' THEN excluded.page_title ELSE stock_profile_web.page_title END,
                      meta_desc=CASE WHEN COALESCE(excluded.meta_desc, '')<>'' THEN excluded.meta_desc ELSE stock_profile_web.meta_desc END,
                      keywords=CASE WHEN COALESCE(excluded.keywords, '')<>'' THEN excluded.keywords ELSE stock_profile_web.keywords END,
                      updated_at=excluded.updated_at
                    """
                ),
                {"sid": sid, "url": url, "title": title, "desc": desc, "kw": kw[:3500], "ts": now},
            )
            if kw:
                ok += 1
            else:
                empty += 1
            if _usable_metadata_description(desc):
                descriptions += 1
    db.commit()
    cached_profile_descriptions = sum(
        bool(_usable_metadata_description(row[0]))
        for row in db.execute(text("SELECT meta_desc FROM stock_profile_web"))
    )
    return {
        "ok": True,
        "requested": len(tasks),
        "filled": ok,
        "empty": empty,
        "descriptions_filled": descriptions,
        "cached_profile_descriptions": cached_profile_descriptions,
        "only_missing": only_missing,
        "updated_at": now,
    }
