from __future__ import annotations

from urllib.parse import urlparse


FORBIDDEN_AUTOMATION_DOMAINS = {
    "statementdog.com",
    "www.statementdog.com",
    "ic.tpex.org.tw",
    "aistockmap.com",
    "www.aistockmap.com",
}

ALLOWED_AUTOMATION_DOMAINS = {
    "data.gov.tw",
    "openapi.twse.com.tw",
    "www.twse.com.tw",
    "www.tpex.org.tw",
    "mops.twse.com.tw",
    "news.google.com",
    "query1.finance.yahoo.com",
    "query2.finance.yahoo.com",
}


def source_domain(url: str) -> str:
    try:
        return (urlparse(str(url or "")).hostname or "").lower()
    except Exception:
        return ""


def is_forbidden_automation_source(url: str) -> bool:
    domain = source_domain(url)
    return domain in FORBIDDEN_AUTOMATION_DOMAINS or any(
        domain.endswith(f".{blocked}") for blocked in FORBIDDEN_AUTOMATION_DOMAINS
    )


def automation_source_allowed(url: str) -> bool:
    domain = source_domain(url)
    if not domain or is_forbidden_automation_source(url):
        return False
    return domain in ALLOWED_AUTOMATION_DOMAINS


def source_policy_summary() -> dict[str, object]:
    return {
        "mode": "open-data-only",
        "allowed_domains": sorted(ALLOWED_AUTOMATION_DOMAINS),
        "forbidden_domains": sorted(FORBIDDEN_AUTOMATION_DOMAINS),
        "manual_reference_only": ["statementdog.com", "ic.tpex.org.tw", "aistockmap.com"],
    }
