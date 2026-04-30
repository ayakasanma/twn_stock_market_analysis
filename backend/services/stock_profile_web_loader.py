from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
import re
from typing import Any
import requests
from sqlalchemy import text
from sqlalchemy.orm import Session


UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)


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


def _fetch_page_profile(url: str, timeout_sec: int = 12) -> tuple[str, str, str]:
    try:
        r = requests.get(url, headers={"User-Agent": UA}, timeout=timeout_sec, allow_redirects=True)
        if r.status_code != 200:
            return "", "", ""
        html = r.text or ""
    except Exception:
        return "", "", ""

    title = ""
    m_title = re.search(r"(?is)<title[^>]*>(.*?)</title>", html)
    if m_title:
        title = re.sub(r"\s+", " ", m_title.group(1)).strip()

    desc = ""
    m_desc = re.search(
        r'(?is)<meta[^>]+name=["\']description["\'][^>]+content=["\'](.*?)["\']',
        html,
    )
    if not m_desc:
        m_desc = re.search(
            r'(?is)<meta[^>]+content=["\'](.*?)["\'][^>]+name=["\']description["\']',
            html,
        )
    if m_desc:
        desc = re.sub(r"\s+", " ", m_desc.group(1)).strip()

    body_txt = _clean_html_text(html)[:2000]
    return title[:300], desc[:500], body_txt


def enrich_stock_profiles_from_websites(
    db: Session,
    only_other_group: bool = True,
    max_workers: int = 10,
    limit: int | None = None,
) -> dict[str, Any]:
    ensure_stock_profile_web_table(db)
    where = "WHERE stc.precise_group LIKE '%-其他'" if only_other_group else ""
    rows = db.execute(
        text(
            f"""
            SELECT sb.stock_id, COALESCE(sp.summary, '') AS summary
            FROM stock_basic sb
            LEFT JOIN stock_profile sp ON sp.stock_id = sb.stock_id
            LEFT JOIN stock_theme_cache stc ON stc.stock_id = sb.stock_id
            {where}
            ORDER BY sb.stock_id
            """
        )
    ).fetchall()
    tasks: list[tuple[str, str]] = []
    for sid, summary in rows:
        sid_s = str(sid or "").strip()
        url = _extract_url(str(summary or ""))
        if sid_s and url:
            tasks.append((sid_s, url))
    if limit and limit > 0:
        tasks = tasks[:limit]

    now = datetime.now().isoformat(timespec="seconds")
    ok = 0
    empty = 0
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
                      url=excluded.url,
                      page_title=excluded.page_title,
                      meta_desc=excluded.meta_desc,
                      keywords=excluded.keywords,
                      updated_at=excluded.updated_at
                    """
                ),
                {"sid": sid, "url": url, "title": title, "desc": desc, "kw": kw[:3500], "ts": now},
            )
            if kw:
                ok += 1
            else:
                empty += 1
    db.commit()
    return {"ok": True, "requested": len(tasks), "filled": ok, "empty": empty, "updated_at": now}
