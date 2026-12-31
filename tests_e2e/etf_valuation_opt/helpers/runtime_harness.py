"""Runtime harnesses for ETF & Valuation Optimization E2E tests.

Provides:
- Node ESM pure model runner (`eval_frontend_esm`)
- Zero-mutation cached Vite static build (`get_cached_static_frontend_dist`, `clone_static_dist`)
- Strict local SPA HTTP server (`SpaStaticHttpServer`)
- Portable Playwright Chromium launcher (`launch_chromium`, handles revision skew)
- Complete synthetic static-api fixture generator (`build_synthetic_static_site`)
- Isolated live FastAPI (`uvicorn --loop asyncio`) server manager (`LiveFastApiServer`)
- 1,800-stock OCI validator splice harness (`build_oci_1800_site_dir`)
"""
from __future__ import annotations

import atexit
import gzip
import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from functools import partial
import http.client
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo


REPO_ROOT = Path(__file__).resolve().parents[3]
FRONTEND_DIR = REPO_ROOT / "frontend"
VENV_PYTHON = REPO_ROOT / "venv" / "bin" / "python"
VENV_UVICORN = REPO_ROOT / "venv" / "bin" / "uvicorn"

_VITE_CACHE_DIR: Path | None = None
_VITE_DIST_DIR: Path | None = None
_VITE_DYN_CACHE_DIR: Path | None = None
_VITE_DYN_DIST_DIR: Path | None = None


def _cleanup_vite_cache() -> None:
    global _VITE_CACHE_DIR, _VITE_DIST_DIR, _VITE_DYN_CACHE_DIR, _VITE_DYN_DIST_DIR
    if _VITE_CACHE_DIR is not None and _VITE_CACHE_DIR.exists():
        shutil.rmtree(_VITE_CACHE_DIR, ignore_errors=True)
        _VITE_CACHE_DIR = None
        _VITE_DIST_DIR = None
    if _VITE_DYN_CACHE_DIR is not None and _VITE_DYN_CACHE_DIR.exists():
        shutil.rmtree(_VITE_DYN_CACHE_DIR, ignore_errors=True)
        _VITE_DYN_CACHE_DIR = None
        _VITE_DYN_DIST_DIR = None


atexit.register(_cleanup_vite_cache)


# ---------------------------------------------------------------------------
# 1. Node ESM Pure Model Evaluation
# ---------------------------------------------------------------------------

def eval_frontend_esm(
    test_case: unittest.TestCase,
    js_body: str,
    *,
    timeout: int = 30,
) -> dict[str, Any]:
    """Run an ES module snippet from `frontend/` and parse stdout JSON cleanly."""
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", js_body],
        cwd=str(FRONTEND_DIR),
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if proc.returncode != 0:
        test_case.fail(
            f"Node ESM contract check failed (rc={proc.returncode}):\n"
            f"STDERR:\n{proc.stderr}\nSTDOUT:\n{proc.stdout}"
        )
    stdout = proc.stdout.strip()
    if not stdout:
        test_case.fail(f"Node ESM contract check returned empty stdout (stderr={proc.stderr!r})")
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError as exc:
        test_case.fail(f"Node ESM returned invalid JSON: {exc}\nSTDOUT:\n{stdout}")
    if not isinstance(data, dict):
        test_case.fail(f"Node ESM must print a JSON object; got {type(data).__name__}")
    return data


# ---------------------------------------------------------------------------
# 2. Zero-Mutation Cached Vite Static Build
# ---------------------------------------------------------------------------

def get_cached_static_frontend_dist() -> Path:
    """Build `VITE_STATIC_API=true` into a temp cache dir at most once per process.

    Never writes into `frontend/dist/` or `frontend/public/`.
    """
    global _VITE_CACHE_DIR, _VITE_DIST_DIR
    if _VITE_DIST_DIR is not None and (_VITE_DIST_DIR / "index.html").is_file():
        return _VITE_DIST_DIR

    _VITE_CACHE_DIR = Path(tempfile.mkdtemp(prefix="e2e_vite_static_cache_"))
    dist_dir = _VITE_CACHE_DIR / "dist"
    vite_bin = FRONTEND_DIR / "node_modules" / ".bin" / "vite"
    if not vite_bin.is_file():
        raise RuntimeError(f"Vite binary not found at {vite_bin}")

    env = os.environ.copy()
    env["VITE_STATIC_API"] = "true"
    proc = subprocess.run(
        [str(vite_bin), "build", "--outDir", str(dist_dir), "--emptyOutDir"],
        cwd=str(FRONTEND_DIR),
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    if proc.returncode != 0 or not (dist_dir / "index.html").is_file():
        raise RuntimeError(
            f"Vite static build failed (rc={proc.returncode}):\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    _VITE_DIST_DIR = dist_dir
    return dist_dir


def clone_static_dist(target_site_dir: Path) -> Path:
    """Copy the cached Vite static build into an isolated per-suite directory."""
    src_dist = get_cached_static_frontend_dist()
    if target_site_dir.exists():
        shutil.rmtree(target_site_dir)
    shutil.copytree(src_dist, target_site_dir)
    return target_site_dir


def get_cached_dynamic_frontend_dist() -> Path:
    """Build `VITE_STATIC_API=false` into a temp cache dir at most once per process.

    Never writes into `frontend/dist/` or `frontend/public/`.
    """
    global _VITE_DYN_CACHE_DIR, _VITE_DYN_DIST_DIR
    if _VITE_DYN_DIST_DIR is not None and (_VITE_DYN_DIST_DIR / "index.html").is_file():
        return _VITE_DYN_DIST_DIR

    _VITE_DYN_CACHE_DIR = Path(tempfile.mkdtemp(prefix="e2e_vite_dynamic_cache_"))
    dist_dir = _VITE_DYN_CACHE_DIR / "dist"
    vite_bin = FRONTEND_DIR / "node_modules" / ".bin" / "vite"
    if not vite_bin.is_file():
        raise RuntimeError(f"Vite binary not found at {vite_bin}")

    env = os.environ.copy()
    env["VITE_STATIC_API"] = "false"
    proc = subprocess.run(
        [str(vite_bin), "build", "--outDir", str(dist_dir), "--emptyOutDir"],
        cwd=str(FRONTEND_DIR),
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    if proc.returncode != 0 or not (dist_dir / "index.html").is_file():
        raise RuntimeError(
            f"Vite dynamic build failed (rc={proc.returncode}):\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    _VITE_DYN_DIST_DIR = dist_dir
    return dist_dir


# ---------------------------------------------------------------------------
# 3. Local Strict SPA Static HTTP Server
# ---------------------------------------------------------------------------

class _SpaStaticHandler(SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return  # Keep unittest output quiet

    def do_GET(self) -> None:
        parsed = urlsplit(self.path)
        rel = parsed.path.lstrip("/")
        fs_target = Path(self.directory) / rel
        # Static API & hashed assets MUST NOT fall back to index.html (404 loudly on missing file!)
        if rel.startswith(("static-api/", "assets/")) or (rel and fs_target.is_file()):
            super().do_GET()
            return
        self.path = "/index.html"
        super().do_GET()


class SpaStaticHttpServer:
    """Ephemeral localhost HTTP server for built static SPA + `static-api/` fixtures."""

    def __init__(self, root_dir: Path) -> None:
        self.root_dir = Path(root_dir)
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port: int = 0

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> str:
        handler_cls = partial(_SpaStaticHandler, directory=str(self.root_dir))
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self.base_url

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def __enter__(self) -> "SpaStaticHttpServer":
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()


class _SpaLiveApiProxyHandler(SimpleHTTPRequestHandler):
    """Serve dynamic SPA assets from disk and reverse-proxy `/api/*` to a live uvicorn port."""

    api_port: int = 0

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def _proxy_api(self, method: str) -> None:
        content_len = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(content_len) if content_len > 0 else None
        fwd_headers: dict[str, str] = {}
        for hdr in ("Content-Type", "Accept", "Accept-Encoding", "Authorization", "X-Admin-Token"):
            val = self.headers.get(hdr)
            if val is not None:
                fwd_headers[hdr] = val
        conn = http.client.HTTPConnection("127.0.0.1", int(self.api_port), timeout=30)
        try:
            conn.request(method, self.path, body=body, headers=fwd_headers)
            resp = conn.getresponse()
            resp_body = resp.read()
            try:
                self.send_response(resp.status, resp.reason)
                for k, v in resp.getheaders():
                    kl = k.lower()
                    if kl in ("transfer-encoding", "connection", "keep-alive", "content-length"):
                        continue
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(resp_body)))
                self.end_headers()
                if method != "HEAD" and resp_body:
                    self.wfile.write(resp_body)
            except (BrokenPipeError, ConnectionResetError):
                return
        finally:
            conn.close()

    def do_GET(self) -> None:
        parsed = urlsplit(self.path)
        if parsed.path.startswith("/api/"):
            self._proxy_api("GET")
            return
        rel = parsed.path.lstrip("/")
        fs_target = Path(self.directory) / rel
        if rel.startswith(("assets/", "static-api/")) or (rel and fs_target.is_file()):
            super().do_GET()
            return
        self.path = "/index.html"
        super().do_GET()

    def do_HEAD(self) -> None:
        if urlsplit(self.path).path.startswith("/api/"):
            self._proxy_api("HEAD")
            return
        super().do_HEAD()

    def do_POST(self) -> None:
        self._proxy_api("POST")

    def do_PUT(self) -> None:
        self._proxy_api("PUT")

    def do_DELETE(self) -> None:
        self._proxy_api("DELETE")

    def do_PATCH(self) -> None:
        self._proxy_api("PATCH")


class SpaLiveApiProxyServer:
    """Ephemeral localhost SPA + `/api/*` proxy server backed by `LiveFastApiServer`."""

    def __init__(self, dist_dir: Path, api_port: int) -> None:
        self.dist_dir = Path(dist_dir)
        self.api_port = int(api_port)
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port: int = 0

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> str:
        api_port = self.api_port

        class _BoundHandler(_SpaLiveApiProxyHandler):
            pass

        _BoundHandler.api_port = api_port
        handler_cls = partial(_BoundHandler, directory=str(self.dist_dir))
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self.base_url

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def __enter__(self) -> "SpaLiveApiProxyServer":
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()


# ---------------------------------------------------------------------------
# 4. Portable Playwright Chromium Launcher
# ---------------------------------------------------------------------------

def launch_chromium(playwright: Any) -> Any:
    """Launch headless Chromium portably across OCI/CI and sandbox revision skew."""
    default_exe = Path(playwright.chromium.executable_path)
    if default_exe.is_file() and os.access(default_exe, os.X_OK):
        return playwright.chromium.launch(headless=True)

    browsers_root = Path(os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "/opt/ms-playwright"))
    candidates: list[Path] = [
        *sorted(
            browsers_root.glob("chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell"),
            reverse=True,
        ),
        *sorted(
            browsers_root.glob("chromium-*/chrome-linux64/chrome"),
            reverse=True,
        ),
    ]
    for fallback in (shutil.which("google-chrome"), shutil.which("chromium"), "/usr/bin/google-chrome"):
        if fallback:
            candidates.append(Path(fallback))

    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return playwright.chromium.launch(headless=True, executable_path=str(candidate))

    raise RuntimeError(
        f"No Chromium executable found (default={default_exe}, browsers_root={browsers_root})"
    )


def attach_strict_page_guards(
    page: Any,
    base_url: str,
) -> tuple[list[str], list[str], list[tuple[str, int]], list[str]]:
    """Attach console/pageerror/HTTP>=400 listeners and block non-localhost network requests."""
    console_errors: list[str] = []
    page_errors: list[str] = []
    http_errors: list[tuple[str, int]] = []
    requested_urls: list[str] = []

    page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
    page.on("pageerror", lambda err: page_errors.append(str(err)))
    page.on("response", lambda r: http_errors.append((r.url, r.status)) if r.status >= 400 else None)

    def _route_handler(route: Any) -> None:
        url = route.request.url
        requested_urls.append(url)
        if url.startswith(base_url) or url.startswith("data:") or url.startswith("blob:"):
            route.continue_()
        else:
            route.abort("blockedbyclient")

    page.route("**/*", _route_handler)
    return console_errors, page_errors, http_errors, requested_urls


# ---------------------------------------------------------------------------
# 5. Complete Strictly-Finite Synthetic Static-API Site Generator
# ---------------------------------------------------------------------------

def _write_strict_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False),
        encoding="utf-8",
    )


def _slug(url: str) -> str:
    import re

    raw = re.sub(r"^https?://[^/]+", "", str(url or ""), flags=re.IGNORECASE)
    slug = re.sub(r"[^0-9A-Za-z._-]+", "_", raw.lstrip("/"))
    slug = re.sub(r"_+", "_", slug).strip("_")
    return slug or "root"


def build_synthetic_static_site(static_api_dir: Path) -> dict[str, Any]:
    """Generate a complete, strictly finite synthetic `static-api/` tree for Playwright UX tests.

    Covers every URL fetched by `/`, `/etf-flow` (all 7 tabs + All/Active top-holdings),
    `/valuation` (32 rows + detail-index + review-queue + per-stock analysis),
    `/chart?stock_id=8358&auto=1` (D/W/M kline + full analysis), and `/watchlist`.
    """
    static_api_dir.mkdir(parents=True, exist_ok=True)
    taipei_today = datetime.now(ZoneInfo("Asia/Taipei")).date()
    today_iso = taipei_today.isoformat()
    upcoming_iso = (taipei_today + timedelta(days=14)).isoformat()
    as_of = "2026-06-30"
    kline_as_of = "2026-07-03"  # Intentionally newer than valuation as_of (2026-06-30) for V-UX-04 lag banner!

    urls_manifest: list[dict[str, str]] = []

    def emit(url: str, payload: Any) -> None:
        fname = f"{_slug(url)}.json"
        _write_strict_json(static_api_dir / fname, payload)
        urls_manifest.append({"url": url, "file": fname, "source": "computed"})

    # 1. Core Home / Market / Stock-Index / Watchlist assets
    stock_catalog = [
        ("2330", "台積電", "半導體業", "晶圓代工", 2415.0, "twse"),
        ("2881", "富邦金", "金融保險", "金控", 91.2, "twse"),
        ("2882", "國泰金", "金融保險", "金控", 65.0, "twse"),
        ("3363", "上詮", "通信網路業", "光通訊-CPO", 96.0, "tpex"),
        ("7101", "景氣循環陷阱", "航運業", "航運", 100.0, "twse"),
        ("7501", "銅板低價股", "電子零組件業", "低價測試", 9.45, "twse"),
        ("8358", "金居", "電子零組件業", "PCB上游-銅箔", 150.0, "tpex"),
    ]
    for i in range(1, 26):
        sid = f"{6000 + i:04d}"
        stock_catalog.append((sid, f"測試股{i:02d}", "電腦及週邊設備業", "AI伺服器", round(45.0 + i * 2.5, 2), "twse"))

    stock_index_items = [
        {
            "stock_id": sid,
            "name": name,
            "industry": ind,
            "precise_group": grp,
            "market": mkt,
            "is_global": False,
            "close": close,
            "change_pct": 1.25,
        }
        for sid, name, ind, grp, close, mkt in stock_catalog
    ]
    emit("/api/health", {"status": "ok"})
    emit(
        "/api/market/stock-index",
        {
            "generated_at": f"{as_of}T18:30:00+00:00",
            "as_of": kline_as_of,
            "count": len(stock_index_items),
            "items": stock_index_items,
        },
    )
    emit(
        "/api/market/supply-chain-map",
        {
            "version": 2,
            "generated_at": f"{as_of}T18:30:00+00:00",
            "segment_count": 2,
            "topics": [{"id": "ai-infrastructure", "name": "AI 基礎設施"}],
            "relations": [],
            "segments": [
                {
                    "id": "ai-pcb",
                    "name": "PCB上游與銅箔",
                    "stage": "上游材料",
                    "family": "ai-server",
                    "business_model": "高頻銅箔與載板材料",
                    "is_abstract": False,
                    "upstream": [],
                    "downstream": ["foundry"],
                    "pricing_power": "強",
                    "pricing_power_level": "high",
                    "pricing_logic": "高階銅箔供給吃緊",
                    "chokepoint_notes": "",
                    "topic_ids": ["ai-infrastructure"],
                    "stock_count": 8,
                    "display_stock_count": 8,
                    "mapped_stock_count": 8,
                    "curated_stock_count": 8,
                    "verified_stock_count": 8,
                    "candidate_stock_count": 0,
                    "unverified_stock_count": 0,
                    "stocks": [{"stock_id": "8358", "name": "金居", "is_primary": True}],
                    "evidence_coverage": {"verified": 8, "total": 8, "ratio": 1.0},
                    "leaders": [{"stock_id": "8358", "name": "金居", "close": 150.0, "change_pct": 3.1}],
                    "metrics": {
                        "date": as_of,
                        "revenue_yoy_median": 14.5,
                        "revenue_yoy_accel": 3.2,
                        "tw_momentum_20d": 8.4,
                        "leader_trend_summary": "偏多",
                        "news_hit_count": 3,
                    },
                    "capital_flow": {
                        "as_of": as_of,
                        "days": 5,
                        "institutional_net_million": 320.0,
                        "turnover_million": 8500.0,
                        "flow_intensity_pct": 3.765,
                        "positive_stock_count": 6,
                        "negative_stock_count": 2,
                        "stock_count_with_data": 8,
                        "data_status": "ok",
                        "heat_score": 47.9,
                    },
                    "signal": {},
                    "chokepoint": {},
                    "events": [],
                },
                {
                    "id": "foundry",
                    "name": "晶圓代工",
                    "stage": "中游製造",
                    "family": "semiconductor",
                    "business_model": "先進製程代工",
                    "is_abstract": False,
                    "upstream": ["ai-pcb"],
                    "downstream": [],
                    "pricing_power": "強",
                    "pricing_power_level": "high",
                    "pricing_logic": "先進製程市占領先",
                    "chokepoint_notes": "",
                    "topic_ids": ["ai-infrastructure"],
                    "stock_count": 6,
                    "display_stock_count": 6,
                    "mapped_stock_count": 6,
                    "curated_stock_count": 6,
                    "verified_stock_count": 6,
                    "candidate_stock_count": 0,
                    "unverified_stock_count": 0,
                    "stocks": [{"stock_id": "2330", "name": "台積電", "is_primary": True}],
                    "evidence_coverage": {"verified": 6, "total": 6, "ratio": 1.0},
                    "leaders": [{"stock_id": "2330", "name": "台積電", "close": 2415.0, "change_pct": 1.8}],
                    "metrics": {
                        "date": as_of,
                        "revenue_yoy_median": 18.0,
                        "revenue_yoy_accel": 2.1,
                        "tw_momentum_20d": 6.2,
                        "leader_trend_summary": "偏多",
                        "news_hit_count": 5,
                    },
                    "capital_flow": {
                        "as_of": as_of,
                        "days": 5,
                        "institutional_net_million": 1250.0,
                        "turnover_million": 42000.0,
                        "flow_intensity_pct": 2.976,
                        "positive_stock_count": 5,
                        "negative_stock_count": 1,
                        "stock_count_with_data": 6,
                        "data_status": "ok",
                        "heat_score": 93.2,
                    },
                    "signal": {},
                    "chokepoint": {},
                    "events": [],
                },
            ],
            "quality": {"ok": True, "errors": []},
            "source_policy": {},
        },
    )
    emit(
        "/api/dashboard",
        {
            "as_of": kline_as_of,
            "rising_storm": [{"stock_id": "8358", "name": "金居", "close": 150.0, "change_pct": 3.1, "score": 82}],
            "swing_main": [{"stock_id": "2330", "name": "台積電", "close": 2415.0, "change_pct": 1.8, "score": 78}],
            "high_risk": [],
        },
    )
    emit(
        "/api/market/entry-signals?limit=5000",
        {
            "as_of": kline_as_of,
            "count": len(stock_catalog),
            "items": [
                {
                    "stock_id": sid,
                    "name": name,
                    "close": close,
                    "valuation_tier": "特價" if sid in ("8358", "2330") else "合理",
                    "entry_signal": "觀察進場",
                    "score": 75.0,
                }
                for sid, name, _ind, _grp, close, _mkt in stock_catalog
            ],
        },
    )

    # 2. ETF Assets
    emit(
        "/api/etf/status",
        {
            "etf_basic_count": 56,
            "holdings_rows": 420,
            "etf_with_holdings": 52,
            "latest_date": as_of,
            "snapshot_days": 5,
            "needs_load": False,
            "can_compare": True,
        },
    )

    # Recommendations with exact live backend enums/weights (00981A: diversification=85, view=66, total=74.2)
    rec_items = [
        {
            "etf_id": "00981A",
            "name": "主動統一台股增長",
            "issuer": "統一",
            "is_active": True,
            "as_of": as_of,
            "theme": "科技成長",
            "score": 74.2,
            "action": "優先布局",
            "confidence": "high",
            "freshness": "current",
            "holding_lag_sessions": 0,
            "holding_count": 25,
            "strategy_coverage_pct": 88.0,
            "momentum_coverage_pct": 92.0,
            "bullish_weight_pct": 74.0,
            "weighted_view_score": 32.0,
            "weighted_return_20d_pct": 6.4,
            "top10_weight_pct": 65.0,
            "score_breakdown": {
                "view": {"score": 66.0, "weight": 0.35, "raw": 32.0, "available": True},
                "momentum": {"score": 69.2, "weight": 0.25, "raw": 6.4, "available": True},
                "breadth": {"score": 74.0, "weight": 0.15, "raw": 74.0, "available": True},
                "diversification": {"score": 85.0, "weight": 0.15, "raw": 65.0, "available": True},
                "freshness": {"score": 100.0, "weight": 0.10, "lag_sessions": 0, "status": "current", "available": True},
                "bearish_penalty": 0.0,
                "total": 74.2,
            },
            "top_holdings": [
                {"stock_id": "2330", "stock_name": "台積電", "weight_pct": 12.0},
                {"stock_id": "8358", "stock_name": "金居", "weight_pct": 8.0},
            ],
            "reasons": ["成分股策略多方覆蓋高", "近20日加權動能正向"],
            "risk_flags": [],
            "rank": 1,
        },
        {
            "etf_id": "0050",
            "name": "元大台灣50",
            "issuer": "元大",
            "is_active": False,
            "as_of": as_of,
            "theme": "台灣大型權值",
            "score": 68.4,
            "action": "優先布局",
            "confidence": "high",
            "freshness": "current",
            "holding_lag_sessions": 0,
            "holding_count": 50,
            "strategy_coverage_pct": 95.0,
            "momentum_coverage_pct": 95.0,
            "bullish_weight_pct": 68.0,
            "weighted_view_score": 22.0,
            "weighted_return_20d_pct": 4.2,
            "top10_weight_pct": 72.0,
            "score_breakdown": {
                "view": {"score": 61.0, "weight": 0.35, "raw": 22.0, "available": True},
                "momentum": {"score": 62.6, "weight": 0.25, "raw": 4.2, "available": True},
                "breadth": {"score": 68.0, "weight": 0.15, "raw": 68.0, "available": True},
                "diversification": {"score": 74.5, "weight": 0.15, "raw": 72.0, "available": True},
                "freshness": {"score": 100.0, "weight": 0.10, "lag_sessions": 0, "status": "current", "available": True},
                "bearish_penalty": 0.0,
                "total": 68.4,
            },
            "top_holdings": [{"stock_id": "2330", "stock_name": "台積電", "weight_pct": 55.0}],
            "reasons": ["大型權值穩健"],
            "risk_flags": ["前十大持股較集中"],
            "rank": 2,
        },
        {
            "etf_id": "0056",
            "name": "元大高股息",
            "issuer": "元大",
            "is_active": False,
            "as_of": as_of,
            "theme": "高股息",
            "score": 67.0,
            "action": "分批觀察",
            "confidence": "high",
            "freshness": "current",
            "holding_lag_sessions": 0,
            "holding_count": 50,
            "strategy_coverage_pct": 90.0,
            "momentum_coverage_pct": 90.0,
            "bullish_weight_pct": 54.0,
            "weighted_view_score": 14.0,
            "weighted_return_20d_pct": 2.0,
            "top10_weight_pct": 38.0,
            "score_breakdown": {
                "view": {"score": 57.0, "weight": 0.35, "raw": 14.0, "available": True},
                "momentum": {"score": 56.0, "weight": 0.25, "raw": 2.0, "available": True},
                "breadth": {"score": 54.0, "weight": 0.15, "raw": 54.0, "available": True},
                "diversification": {"score": 100.0, "weight": 0.15, "raw": 38.0, "available": True},
                "freshness": {"score": 100.0, "weight": 0.10, "lag_sessions": 0, "status": "current", "available": True},
                "bearish_penalty": 0.0,
                "total": 67.0,
            },
            "top_holdings": [{"stock_id": "2330", "stock_name": "台積電", "weight_pct": 15.0}],
            "reasons": ["持股分散"],
            "risk_flags": [],
            "rank": 3,
        },
        {
            "etf_id": "00982A",
            "name": "主動保德信科技成長",
            "issuer": "保德信",
            "is_active": True,
            "as_of": as_of,
            "theme": "科技成長",
            "score": 65.2,
            "action": "分批觀察",
            "confidence": "medium",
            "freshness": "current",
            "holding_lag_sessions": 0,
            "holding_count": 20,
            "strategy_coverage_pct": 72.0,
            "momentum_coverage_pct": 75.0,
            "bullish_weight_pct": 55.0,
            "weighted_view_score": 10.0,
            "weighted_return_20d_pct": 1.8,
            "top10_weight_pct": 60.0,
            "score_breakdown": {
                "view": {"score": 55.0, "weight": 0.35, "raw": 10.0, "available": True},
                "momentum": {"score": 55.4, "weight": 0.25, "raw": 1.8, "available": True},
                "breadth": {"score": 55.0, "weight": 0.15, "raw": 55.0, "available": True},
                "diversification": {"score": 92.5, "weight": 0.15, "raw": 60.0, "available": True},
                "freshness": {"score": 100.0, "weight": 0.10, "lag_sessions": 0, "status": "current", "available": True},
                "bearish_penalty": 0.0,
                "total": 65.2,
            },
            "top_holdings": [{"stock_id": "2330", "stock_name": "台積電", "weight_pct": 30.0}],
            "reasons": ["科技題材配置"],
            "risk_flags": [],
            "rank": 4,
        },
        {
            "etf_id": "00878",
            "name": "國泰永續高股息",
            "issuer": "國泰",
            "is_active": False,
            "as_of": "2026-06-29",
            "theme": "高股息",
            "score": 62.3,
            "action": "分批觀察",
            "confidence": "medium",
            "freshness": "recent",
            "holding_lag_sessions": 1,
            "holding_count": 30,
            "strategy_coverage_pct": 85.0,
            "momentum_coverage_pct": 85.0,
            "bullish_weight_pct": 52.0,
            "weighted_view_score": 8.0,
            "weighted_return_20d_pct": 1.2,
            "top10_weight_pct": 42.0,
            "score_breakdown": {
                "view": {"score": 54.0, "weight": 0.35, "raw": 8.0, "available": True},
                "momentum": {"score": 53.6, "weight": 0.25, "raw": 1.2, "available": True},
                "breadth": {"score": 52.0, "weight": 0.15, "raw": 52.0, "available": True},
                "diversification": {"score": 100.0, "weight": 0.15, "raw": 42.0, "available": True},
                "freshness": {"score": 72.0, "weight": 0.10, "lag_sessions": 1, "status": "recent", "available": True},
                "bearish_penalty": 0.0,
                "total": 62.3,
            },
            "top_holdings": [{"stock_id": "2881", "stock_name": "富邦金", "weight_pct": 12.0}],
            "reasons": ["高息分散"],
            "risk_flags": ["持股揭露落後盤面 1 個交易日"],
            "rank": 5,
        },
    ]

    emit(
        "/api/etf/recommendations",
        {
            "as_of": as_of,
            "strategy_as_of": as_of,
            "holdings_latest_date": as_of,
            "market_context": {"label": "偏多盤", "score": 15.0, "bullish_ratio_pct": 64.0, "decision_count": 25},
            "count": len(rec_items),
            "items": rec_items,
            "methodology": "加權多因子評分",
            "disclaimer": "僅供研究參考。",
        },
    )

    overview_items = [
        {
            "etf_id": r["etf_id"],
            "name": r["name"],
            "issuer": r["issuer"],
            "is_active": r["is_active"],
            "as_of": r["as_of"],
            "is_baseline": False,
            "net_buy_value": 125_000_000 if r["etf_id"] == "00981A" else -42_000_000,
            "changed_count": 4,
            "holdings_count": r["holding_count"],
            "top_holdings": r["top_holdings"],
            "top_buys": [{"stock_id": "8358", "stock_name": "金居", "value": 15_000_000}],
            "top_sells": [{"stock_id": "2603", "stock_name": "長榮", "value": -105_000_000}],
        }
        for r in rec_items
    ]
    emit("/api/etf/overview", {"items": overview_items})
    emit("/api/etf/overview?only_active=true", {"items": [x for x in overview_items if x["is_active"]]})
    emit("/api/etf/overview?only_active=false", {"items": [x for x in overview_items if not x["is_active"]]})

    flow_payload = {
        "as_of": as_of,
        "start_date": "2026-06-29",
        "days": 1,
        "buys": [
            {
                "stock_id": "2330",
                "stock_name": "台積電",
                "total_change_shares": 150000,
                "total_value": 362_250_000,
                "has_price": True,
                "etf_count": 3,
                "etfs": [{"etf_id": "00981A", "change_shares": 50000, "value": 120_750_000}],
            },
            {
                "stock_id": "8358",
                "stock_name": "金居",
                "total_change_shares": 10000,
                "total_value": 1_500_000,
                "has_price": True,
                "etf_count": 1,
                "etfs": [{"etf_id": "00981A", "change_shares": 10000, "value": 1_500_000}],
            },
        ],
        "sells": [
            {
                "stock_id": "2603",
                "stock_name": "長榮",
                "total_change_shares": -500000,
                "total_value": -105_000_000,
                "has_price": True,
                "etf_count": 1,
                "etfs": [{"etf_id": "00981A", "change_shares": -500000, "value": -105_000_000}],
            }
        ],
    }
    for d_val in (1, 5, 20, 60):
        for oa in ("true", "false"):
            emit(f"/api/etf/flow-ranking?days={d_val}&only_active={oa}", {**flow_payload, "days": d_val})

    daily_changes_payload = {
        "as_of": as_of,
        "prev_date": "2026-06-29",
        "count": 2,
        "message": None,
        "items": [
            {
                "etf_id": "00981A",
                "etf_name": "主動統一台股增長",
                "as_of": as_of,
                "prev_date": "2026-06-29",
                "stock_id": "8358",
                "stock_name": "金居",
                "prev_shares": 100_000.0,
                "cur_shares": 110_000.0,
                "change_shares": 10000,
                "prev_weight_pct": 7.0,
                "cur_weight_pct": 8.0,
                "close": 150.0,
                "change_value": 1_500_000,
                "status": "increased",
            },
            {
                "etf_id": "00981A",
                "etf_name": "主動統一台股增長",
                "as_of": as_of,
                "prev_date": "2026-06-29",
                "stock_id": "2603",
                "stock_name": "長榮",
                "prev_shares": 500_000.0,
                "cur_shares": 0.0,
                "change_shares": -500000,
                "prev_weight_pct": 5.0,
                "cur_weight_pct": None,
                "close": 210.0,
                "change_value": -105_000_000,
                "status": "removed",
            },
        ],
    }
    emit("/api/etf/daily-changes?only_active=false", daily_changes_payload)
    emit("/api/etf/daily-changes?only_active=true", daily_changes_payload)

    # Top-holdings active-only vs ALL ETFs (distinct counts for ETF-F6 toggle verification!)
    emit(
        "/api/etf/top-holdings",
        {
            "as_of": as_of,
            "items": [
                {"stock_id": "2330", "stock_name": "台積電", "etf_count": 10, "total_weight_pct": 240.0, "avg_weight_pct": 24.0},
                {"stock_id": "8358", "stock_name": "金居", "etf_count": 1, "total_weight_pct": 8.0, "avg_weight_pct": 8.0},
            ],
        },
    )
    emit(
        "/api/etf/top-holdings?only_active=false",
        {
            "as_of": as_of,
            "items": [
                {"stock_id": "2330", "stock_name": "台積電", "etf_count": 35, "total_weight_pct": 810.0, "avg_weight_pct": 23.14},
                {"stock_id": "2881", "stock_name": "富邦金", "etf_count": 14, "total_weight_pct": 168.0, "avg_weight_pct": 12.0},
                {"stock_id": "8358", "stock_name": "金居", "etf_count": 4, "total_weight_pct": 22.0, "avg_weight_pct": 5.5},
            ],
        },
    )

    # Per-ETF diff files
    for r in rec_items:
        eid = r["etf_id"]
        emit(
            f"/api/etf/{eid}/diff",
            {
                "etf_id": eid,
                "as_of": r["as_of"],
                "prev_date": "2026-06-29",
                "is_baseline": False,
                "net_buy_value": 125_000_000 if eid == "00981A" else 42_000_000,
                "changed_count": 3,
                "items": [
                    {
                        "stock_id": "2330",
                        "stock_name": "台積電",
                        "prev_shares": 2_000_000,
                        "cur_shares": 2_050_000,
                        "change_shares": 50_000,
                        "change_value": 120_750_000,
                        "cur_weight_pct": 55.0 if eid == "0050" else 12.0,
                        "prev_weight_pct": 54.5 if eid == "0050" else 11.5,
                        "close": 2415.0,
                        "status": "increased",
                    },
                    {
                        "stock_id": "8358",
                        "stock_name": "金居",
                        "prev_shares": 100_000,
                        "cur_shares": 110_000,
                        "change_shares": 10_000,
                        "change_value": 1_500_000,
                        "cur_weight_pct": 8.0,
                        "prev_weight_pct": 7.0,
                        "close": 150.0,
                        "status": "increased",
                    },
                    {
                        "stock_id": "2603",
                        "stock_name": "長榮",
                        "prev_shares": 500_000,
                        "cur_shares": 0,
                        "change_shares": -500_000,
                        "change_value": -105_000_000,
                        "cur_weight_pct": None,
                        "prev_weight_pct": 5.0,
                        "close": 210.0,
                        "status": "removed",
                    },
                ],
            },
        )

    # Weekly series for cumulative growth curve (ETF-F8) — exact live 3-element tuple arrays [date, close, total_index]
    DIVIDEND_SOURCE_URL = "https://wwwc.twse.com.tw/zh/ETFortune-institute/dividendList"
    TWSE_STOCK_DAY_URL = "https://www.twse.com.tw/rwd/zh/afterTrading/STOCK_DAY"
    weekly_dates = [(date(2025, 7, 4) + timedelta(days=7 * i)).isoformat() for i in range(48)]

    def make_weekly_series(
        start_close: float,
        slope: float,
        *,
        tr_bonus: float = 0.0012,
    ) -> list[list[Any]]:
        out: list[list[Any]] = []
        for idx, d_iso in enumerate(weekly_dates):
            px = round(start_close * (1.0 + slope * idx), 4)
            tr = round(100.0 * (1.0 + (slope + tr_bonus) * idx), 6)
            out.append([d_iso, px, tr])
        return out

    def make_div_coverage(etf_id: str, event_count: int) -> dict[str, Any]:
        return {
            "etf_id": etf_id,
            "status": "covered",
            "label": "已更新",
            "coverage_start": "2021-01-01",
            "coverage_end": "2027-12-31",
            "event_count": event_count,
            "source_url": DIVIDEND_SOURCE_URL,
            "updated_at": f"{as_of}T18:00:00",
        }

    div_cov_by_id = {
        r["etf_id"]: make_div_coverage(r["etf_id"], 0 if r["etf_id"] == "00982A" else 6)
        for r in rec_items
    }

    def make_perf_item(
        *,
        etf_id: str,
        name: str,
        issuer: str,
        is_active: bool,
        listed_date: str,
        holding_date: str,
        holding_count: int,
        holding_weight_coverage_pct: float,
        latest_close: float,
        estimated_units_market_value_twd: int,
        continuity_start: str,
        discontinuity_detected: bool,
        history_span_days: int,
        trading_days: int,
        annualized_price_return_pct: float,
        annualized_total_return_pct: float,
        total_vol: float,
        total_dd: float,
        price_vol: float,
        price_dd: float,
        returns: dict[str, dict[str, float | None]],
        weekly_series: list[list[Any]],
        trailing_cash_twd: float,
        trailing_yield_pct: float,
        dist_events_365d: int,
        dist_frequency: str | None,
        has_trailing_dist: bool,
    ) -> dict[str, Any]:
        cov = div_cov_by_id[etf_id]
        return {
            "etf_id": etf_id,
            "name": name,
            "issuer": issuer,
            "fund_type": (
                "國內成分證券指數股票型基金（主動式）" if is_active else "國內成分證券指數股票型基金"
            ),
            "is_active": is_active,
            "listed_date": listed_date,
            "units_outstanding": round(estimated_units_market_value_twd / latest_close),
            "status": "ready",
            "reason": None,
            "data_label": "已更新",
            "series_status": "ready",
            "series_reason": None,
            "freshness": {
                "etf_id": etf_id,
                "listed_date": listed_date,
                "eligible": True,
                "target_date": as_of,
                "latest_date": as_of,
                "lag_calendar_days": 0,
                "status": "current",
                "label": "已更新",
            },
            "dividend_coverage": {
                **cov,
                "has_missing_cash_distribution": False,
                "missing_cash_ex_dates": [],
            },
            "holding_date": holding_date,
            "holding_count": holding_count,
            "holding_weight_coverage_pct": holding_weight_coverage_pct,
            "estimated_units_market_value_twd": estimated_units_market_value_twd,
            "first_date": continuity_start,
            "last_date": as_of,
            "trading_days": trading_days,
            "history_span_days": history_span_days,
            "history_span_years": round(history_span_days / 365.25, 3),
            "continuity_start": continuity_start,
            "discontinuity_detected": discontinuity_detected,
            "discontinuity_reasons": ["raw_price_discontinuity"] if discontinuity_detected else [],
            "basis": "cash_distribution_total_return",
            "cash_distribution_adjusted": True,
            "has_missing_cash_distribution": False,
            "missing_cash_ex_dates": [],
            "total_return_unavailable_reason": None,
            "split_adjusted": False,
            "latest_close": round(latest_close, 4),
            "weekly_series": weekly_series,
            "returns": returns,
            "annualized_price_return_pct": annualized_price_return_pct,
            "annualized_total_return_pct": annualized_total_return_pct,
            "annualized_volatility_pct": total_vol,
            "max_drawdown_pct": total_dd,
            "risk_basis": "total_return",
            "price_annualized_volatility_pct": price_vol,
            "total_return_annualized_volatility_pct": total_vol,
            "price_max_drawdown_pct": price_dd,
            "total_return_max_drawdown_pct": total_dd,
            "trailing_cash_distribution_twd": trailing_cash_twd,
            "trailing_cash_distribution_yield_pct": trailing_yield_pct,
            "distribution_events_365d": dist_events_365d,
            "distribution_frequency": dist_frequency,
            "dividend_data_status": "ready",
            "has_trailing_distribution": has_trailing_dist,
            "best_similarity_matches": [],
        }

    # All 5 tracked ETFs sorted by (not is_active, etf_id): ["00981A", "00982A", "0050", "0056", "00878"]
    perf_items = [
        make_perf_item(
            etf_id="00981A",
            name="主動統一台股增長",
            issuer="統一",
            is_active=True,
            listed_date="2024-01-02",
            holding_date=as_of,
            holding_count=25,
            holding_weight_coverage_pct=77.0,
            latest_close=26.85,
            estimated_units_market_value_twd=25_507_500_000,
            continuity_start="2024-01-02",
            discontinuity_detected=False,
            history_span_days=900,
            trading_days=600,
            annualized_price_return_pct=14.2,
            annualized_total_return_pct=16.5,
            total_vol=18.4,
            total_dd=-11.2,
            price_vol=18.6,
            price_dd=-11.8,
            returns={
                "1m": {"price_pct": 3.4, "total_return_pct": 3.4},
                "3m": {"price_pct": 8.2, "total_return_pct": 9.1},
                "6m": {"price_pct": 12.5, "total_return_pct": 14.0},
                "1y": {"price_pct": 18.0, "total_return_pct": 21.2},
                "3y": {"price_pct": None, "total_return_pct": None},
                "5y": {"price_pct": None, "total_return_pct": None},
                "ytd": {"price_pct": 11.4, "total_return_pct": 12.8},
                "available_history": {"price_pct": 38.6, "total_return_pct": 45.8},
            },
            weekly_series=make_weekly_series(22.0, 0.0046),
            trailing_cash_twd=1.10,
            trailing_yield_pct=4.1,
            dist_events_365d=4,
            dist_frequency="quarterly",
            has_trailing_dist=True,
        ),
        make_perf_item(
            etf_id="00982A",
            name="主動保德信科技成長",
            issuer="保德信",
            is_active=True,
            listed_date="2024-05-02",
            holding_date=as_of,
            holding_count=20,
            holding_weight_coverage_pct=82.0,
            latest_close=18.40,
            estimated_units_market_value_twd=11_408_000_000,
            continuity_start="2024-05-02",
            discontinuity_detected=False,
            history_span_days=789,
            trading_days=525,
            annualized_price_return_pct=9.2,
            annualized_total_return_pct=9.2,
            total_vol=17.0,
            total_dd=-12.4,
            price_vol=17.0,
            price_dd=-12.4,
            returns={
                "1m": {"price_pct": 1.1, "total_return_pct": 1.1},
                "3m": {"price_pct": 4.0, "total_return_pct": 4.0},
                "6m": {"price_pct": 6.5, "total_return_pct": 6.5},
                "1y": {"price_pct": 10.5, "total_return_pct": 10.5},
                "3y": {"price_pct": None, "total_return_pct": None},
                "5y": {"price_pct": None, "total_return_pct": None},
                "ytd": {"price_pct": 6.1, "total_return_pct": 6.1},
                "available_history": {"price_pct": 21.0, "total_return_pct": 21.0},
            },
            weekly_series=make_weekly_series(16.8, 0.0020, tr_bonus=0.0),
            trailing_cash_twd=0.0,
            trailing_yield_pct=0.0,
            dist_events_365d=0,
            dist_frequency=None,
            has_trailing_dist=False,
        ),
        make_perf_item(
            etf_id="0050",
            name="元大台灣50",
            issuer="元大",
            is_active=False,
            listed_date="2003-06-30",
            holding_date=as_of,
            holding_count=50,
            holding_weight_coverage_pct=91.0,
            latest_close=54.20,
            estimated_units_market_value_twd=271_000_000_000,
            continuity_start="2025-06-18",
            discontinuity_detected=True,
            history_span_days=377,
            trading_days=252,
            annualized_price_return_pct=11.8,
            annualized_total_return_pct=14.1,
            total_vol=16.2,
            total_dd=-9.4,
            price_vol=16.5,
            price_dd=-9.9,
            returns={
                "1m": {"price_pct": 2.1, "total_return_pct": 2.1},
                "3m": {"price_pct": 6.4, "total_return_pct": 6.4},
                "6m": {"price_pct": 9.8, "total_return_pct": 11.2},
                "1y": {"price_pct": 12.6, "total_return_pct": 14.8},
                "3y": {"price_pct": None, "total_return_pct": None},
                "5y": {"price_pct": None, "total_return_pct": None},
                "ytd": {"price_pct": 9.5, "total_return_pct": 10.9},
                "available_history": {"price_pct": 12.6, "total_return_pct": 14.8},
            },
            weekly_series=make_weekly_series(49.5, 0.0021),
            trailing_cash_twd=1.25,
            trailing_yield_pct=2.31,
            dist_events_365d=2,
            dist_frequency="semiannual",
            has_trailing_dist=True,
        ),
        make_perf_item(
            etf_id="0056",
            name="元大高股息",
            issuer="元大",
            is_active=False,
            listed_date="2007-12-26",
            holding_date=as_of,
            holding_count=50,
            holding_weight_coverage_pct=92.0,
            latest_close=41.80,
            estimated_units_market_value_twd=200_640_000_000,
            continuity_start="2021-01-04",
            discontinuity_detected=False,
            history_span_days=2003,
            trading_days=1330,
            annualized_price_return_pct=6.4,
            annualized_total_return_pct=11.8,
            total_vol=13.5,
            total_dd=-8.1,
            price_vol=13.8,
            price_dd=-8.7,
            returns={
                "1m": {"price_pct": -1.2, "total_return_pct": -1.2},
                "3m": {"price_pct": 2.4, "total_return_pct": 4.6},
                "6m": {"price_pct": 4.8, "total_return_pct": 8.9},
                "1y": {"price_pct": 7.5, "total_return_pct": 14.2},
                "3y": {"price_pct": 21.0, "total_return_pct": 44.5},
                "5y": {"price_pct": 36.2, "total_return_pct": 78.4},
                "ytd": {"price_pct": 4.2, "total_return_pct": 8.3},
                "available_history": {"price_pct": 40.5, "total_return_pct": 84.2},
            },
            weekly_series=make_weekly_series(38.0, 0.0022),
            trailing_cash_twd=3.50,
            trailing_yield_pct=8.37,
            dist_events_365d=4,
            dist_frequency="quarterly",
            has_trailing_dist=True,
        ),
        make_perf_item(
            etf_id="00878",
            name="國泰永續高股息",
            issuer="國泰",
            is_active=False,
            listed_date="2020-07-20",
            holding_date="2026-06-29",
            holding_count=30,
            holding_weight_coverage_pct=88.0,
            latest_close=23.00,
            estimated_units_market_value_twd=320_000_000_000,
            continuity_start="2021-07-01",
            discontinuity_detected=False,
            history_span_days=1825,
            trading_days=1215,
            annualized_price_return_pct=5.8,
            annualized_total_return_pct=11.4,
            total_vol=12.8,
            total_dd=-7.9,
            price_vol=13.2,
            price_dd=-8.4,
            returns={
                "1m": {"price_pct": 0.9, "total_return_pct": 0.9},
                "3m": {"price_pct": 3.1, "total_return_pct": 5.2},
                "6m": {"price_pct": 5.4, "total_return_pct": 9.5},
                "1y": {"price_pct": 6.8, "total_return_pct": 13.6},
                "3y": {"price_pct": 18.5, "total_return_pct": 41.2},
                "5y": {"price_pct": 32.0, "total_return_pct": 71.8},
                "ytd": {"price_pct": 4.8, "total_return_pct": 8.9},
                "available_history": {"price_pct": 32.0, "total_return_pct": 71.8},
            },
            weekly_series=make_weekly_series(21.4, 0.0016),
            trailing_cash_twd=1.90,
            trailing_yield_pct=8.26,
            dist_events_365d=4,
            dist_frequency="quarterly",
            has_trailing_dist=True,
        ),
    ]
    perf_items.sort(key=lambda row: (not row.get("is_active"), row.get("etf_id") or ""))

    similarity_pairs = [
        {
            "left_etf_id": "0050",
            "right_etf_id": "00981A",
            "left_holding_date": as_of,
            "right_holding_date": as_of,
            "quality": "ready",
            "left_weight_coverage_pct": 91.0,
            "right_weight_coverage_pct": 77.0,
            "weighted_overlap_pct": 42.5,
            "cosine_similarity_pct": 68.4,
            "holding_jaccard_pct": 33.3,
            "common_holding_count": 2,
            "union_holding_count": 6,
            "top_common_holdings": [
                {
                    "stock_id": "2330",
                    "stock_name": "台積電",
                    "left_weight_pct": 55.0,
                    "right_weight_pct": 12.0,
                    "left_normalized_weight_pct": 55.0,
                    "right_normalized_weight_pct": 12.0,
                    "raw_left_weight_pct": 50.05,
                    "raw_right_weight_pct": 9.24,
                    "overlap_weight_pct": 12.0,
                },
                {
                    "stock_id": "2317",
                    "stock_name": "鴻海",
                    "left_weight_pct": 15.0,
                    "right_weight_pct": 10.0,
                    "left_normalized_weight_pct": 15.0,
                    "right_normalized_weight_pct": 10.0,
                    "raw_left_weight_pct": 13.65,
                    "raw_right_weight_pct": 7.7,
                    "overlap_weight_pct": 10.0,
                },
            ],
        },
        {
            "left_etf_id": "0050",
            "right_etf_id": "0056",
            "left_holding_date": as_of,
            "right_holding_date": as_of,
            "quality": "ready",
            "left_weight_coverage_pct": 91.0,
            "right_weight_coverage_pct": 92.0,
            "weighted_overlap_pct": 31.0,
            "cosine_similarity_pct": 52.0,
            "holding_jaccard_pct": 40.0,
            "common_holding_count": 2,
            "union_holding_count": 5,
            "top_common_holdings": [
                {
                    "stock_id": "2330",
                    "stock_name": "台積電",
                    "left_weight_pct": 55.0,
                    "right_weight_pct": 15.0,
                    "left_normalized_weight_pct": 55.0,
                    "right_normalized_weight_pct": 15.0,
                    "raw_left_weight_pct": 50.05,
                    "raw_right_weight_pct": 13.8,
                    "overlap_weight_pct": 15.0,
                }
            ],
        },
        {
            "left_etf_id": "0056",
            "right_etf_id": "00981A",
            "left_holding_date": as_of,
            "right_holding_date": as_of,
            "quality": "ready",
            "left_weight_coverage_pct": 92.0,
            "right_weight_coverage_pct": 77.0,
            "weighted_overlap_pct": 28.0,
            "cosine_similarity_pct": 46.5,
            "holding_jaccard_pct": 33.3,
            "common_holding_count": 2,
            "union_holding_count": 6,
            "top_common_holdings": [
                {
                    "stock_id": "2330",
                    "stock_name": "台積電",
                    "left_weight_pct": 15.0,
                    "right_weight_pct": 12.0,
                    "left_normalized_weight_pct": 15.0,
                    "right_normalized_weight_pct": 12.0,
                    "raw_left_weight_pct": 13.8,
                    "raw_right_weight_pct": 9.24,
                    "overlap_weight_pct": 12.0,
                },
                {
                    "stock_id": "2317",
                    "stock_name": "鴻海",
                    "left_weight_pct": 8.0,
                    "right_weight_pct": 10.0,
                    "left_normalized_weight_pct": 8.0,
                    "right_normalized_weight_pct": 10.0,
                    "raw_left_weight_pct": 7.36,
                    "raw_right_weight_pct": 7.7,
                    "overlap_weight_pct": 8.0,
                },
            ],
        },
    ]

    best_matches_map: dict[str, list[dict[str, Any]]] = {}
    for pair in similarity_pairs:
        best_matches_map.setdefault(pair["left_etf_id"], []).append(
            {"etf_id": pair["right_etf_id"], "weighted_overlap_pct": pair["weighted_overlap_pct"]}
        )
        best_matches_map.setdefault(pair["right_etf_id"], []).append(
            {"etf_id": pair["left_etf_id"], "weighted_overlap_pct": pair["weighted_overlap_pct"]}
        )
    for item in perf_items:
        item["best_similarity_matches"] = sorted(
            best_matches_map.get(item["etf_id"], []),
            key=lambda row: (-(row["weighted_overlap_pct"] or 0.0), row["etf_id"]),
        )[:3]

    calendar_items = [
        {
            "ex_date": today_iso,
            "etf_id": "0056",
            "etf_name": "元大高股息",
            "is_active": False,
            "record_date": (taipei_today + timedelta(days=5)).isoformat(),
            "payment_date": (taipei_today + timedelta(days=25)).isoformat(),
            "cash_distribution": 0.95,
            "announced_year": taipei_today.year,
            "source_url": DIVIDEND_SOURCE_URL,
            "days_until_ex_date": 25,  # Intentionally stale! Live client MUST render "今日除息" (ETF-F5)!
            "cash_distribution_to_latest_close_pct": 2.27,
        },
        {
            "ex_date": upcoming_iso,
            "etf_id": "0050",
            "etf_name": "元大台灣50",
            "is_active": False,
            "record_date": (taipei_today + timedelta(days=19)).isoformat(),
            "payment_date": (taipei_today + timedelta(days=35)).isoformat(),
            "cash_distribution": 0.50,
            "announced_year": taipei_today.year,
            "source_url": DIVIDEND_SOURCE_URL,
            "days_until_ex_date": 99,  # Intentionally stale! Live client computes 14d
            "cash_distribution_to_latest_close_pct": 0.92,
        },
        {
            "ex_date": "2025-10-20",
            "etf_id": "0056",
            "etf_name": "元大高股息",
            "is_active": False,
            "record_date": "2025-10-25",
            "payment_date": "2025-11-15",
            "cash_distribution": 0.85,
            "announced_year": 2025,
            "source_url": DIVIDEND_SOURCE_URL,
            "days_until_ex_date": -250,
            "cash_distribution_to_latest_close_pct": 2.03,
        },
        {
            "ex_date": "2024-07-18",
            "etf_id": "0056",
            "etf_name": "元大高股息",
            "is_active": False,
            "record_date": "2024-07-23",
            "payment_date": "2024-08-12",
            "cash_distribution": 0.80,
            "announced_year": 2024,
            "source_url": DIVIDEND_SOURCE_URL,
            "days_until_ex_date": -700,
            "cash_distribution_to_latest_close_pct": 1.91,
        },
    ]
    calendar_items.sort(key=lambda row: (row["ex_date"], row["etf_id"]))

    calculator_items: list[dict[str, Any]] = []
    for p in perf_items:
        span_days = int(p["history_span_days"])
        ref_ret = p["annualized_total_return_pct"]
        ref_basis = "cash_distribution_total_return_cagr"
        auto_fill = bool(span_days >= 1095 and ref_ret is not None)
        calculator_items.append(
            {
                "etf_id": p["etf_id"],
                "name": p["name"],
                "calculation_as_of": as_of,
                "suggested_annual_return_pct": ref_ret if auto_fill else None,
                "suggestion_basis": ref_basis if auto_fill else None,
                "default_annual_return_pct": 6.0,
                "minimum_auto_fill_years": 3,
                "auto_fill_return": auto_fill,
                "suggestion_auto_fill": auto_fill,
                "history_days": span_days,
                "history_years": round(span_days / 365.25, 3),
                "reference_annual_return_pct": ref_ret,
                "reference_basis": ref_basis,
                "annual_price_return_pct": p["annualized_price_return_pct"],
                "trailing_cash_distribution_twd": p["trailing_cash_distribution_twd"],
                "trailing_cash_distribution_yield_pct": p["trailing_cash_distribution_yield_pct"],
                "distribution_events_365d": p["distribution_events_365d"],
                "distribution_frequency": p["distribution_frequency"],
                "dividend_data_status": p["dividend_data_status"],
                "has_trailing_distribution": p["has_trailing_distribution"],
                "dividend_coverage": p["dividend_coverage"],
                "inputs_editable": True,
            }
        )
    calculator_items.sort(key=lambda row: row["etf_id"])

    similarity_etf_count = len(
        {eid for pair in similarity_pairs for eid in (pair["left_etf_id"], pair["right_etf_id"])}
    )
    retirement_auto_fill_count = sum(1 for item in calculator_items if item["auto_fill_return"])

    emit(
        "/api/etf/toolkit",
        {
            "version": 1,
            "as_of": as_of,
            "availability": {
                "performance": "ready",
                "performance_etf_count": len(perf_items),
                "performance_expected_date": as_of,
                "performance_current_etf_count": len(perf_items),
                "performance_eligible_etf_count": len(perf_items),
                "performance_current_ratio": 1.0,
                "similarity": "ready",
                "similarity_etf_count": similarity_etf_count,
                "similarity_ready_pair_count": len(similarity_pairs),
                "dividend_calendar": "ready",
                "dividend_covered_etf_count": len(perf_items),
                "dividend_tracked_etf_count": len(perf_items),
                "retirement_calculator": "ready",
                "retirement_auto_fill_etf_count": retirement_auto_fill_count,
            },
            "performance": {
                "series_frequency": "weekly_last_valid_session",
                "max_history_years": 5,
                "default_basis": "cash_distribution_total_return_when_covered_else_unadjusted_price",
                "expected_price_date": as_of,
                "freshness": {
                    "ok": True,
                    "target_date": as_of,
                    "minimum_current_ratio": 0.9,
                    "eligible_etf_count": len(perf_items),
                    "current_etf_count": len(perf_items),
                    "required_current_etf_count": len(perf_items),
                    "current_ratio": 1.0,
                    "stale_etf_count": 0,
                    "missing_etf_count": 0,
                    "not_yet_listed_etf_count": 0,
                    "latest_date_distribution": {as_of: len(perf_items)},
                    "items": [p["freshness"] for p in perf_items],
                    "errors": [],
                },
                "items": perf_items,
            },
            "similarity": {
                "method": "latest-holdings normalized weighted overlap; cosine and holding-set Jaccard are supplementary",
                "pair_count": len(similarity_pairs),
                "pairs": similarity_pairs,
            },
            "dividend_calendar": {
                "status": "ready",
                "source_url": DIVIDEND_SOURCE_URL,
                "coverage_start": "2021-01-01",
                "coverage_end": "2027-12-31",
                "updated_at": f"{as_of}T18:00:00",
                "tracked_etf_count": len(perf_items),
                "covered_etf_count": len(perf_items),
                "coverage_ratio": 100.0,
                "coverage_by_etf": [div_cov_by_id[eid] for eid in sorted(div_cov_by_id)],
                "item_count": len(calendar_items),
                "items": calendar_items,
            },
            "retirement_calculator": {
                "method": "client-side compound projection with user-editable assumptions",
                "contribution_frequencies": ["monthly", "quarterly", "annual"],
                "return_note": (
                    "A historical CAGR auto-fills only with at least three years of current price history. "
                    "Shorter samples remain a visible reference while the editable default stays at 6%. "
                    "They are historical scenarios, not forecasts."
                ),
                "items": calculator_items,
            },
            "sources": [
                {
                    "name": "TWSE STOCK_DAY",
                    "url": TWSE_STOCK_DAY_URL,
                    "covers": ["official ETF OHLCV"],
                },
                {
                    "name": "TWSE ETF e添富",
                    "url": DIVIDEND_SOURCE_URL,
                    "covers": ["ex-dividend date", "record date", "payment date", "cash distribution per unit"],
                },
                {
                    "name": "stored ETF holdings snapshots",
                    "url": None,
                    "covers": ["latest holdings similarity"],
                    "note": "Holding changes describe manager allocation changes, not investor fund flows.",
                },
            ],
            "caveats": [
                "Price history is not split-adjusted; a raw move over 35% or a calendar gap over 14 days starts a new comparison segment.",
                "Cash-distribution total return is available only when the official dividend coverage spans the complete price segment.",
                "Estimated units market value is units outstanding multiplied by latest close; it is not official NAV or AUM.",
            ],
        },
    )

    # 3. Valuation Table (32 rows) + Detail-Index + Review-Queue + Per-Stock Analysis
    val_items: list[dict[str, Any]] = []
    detail_index_items: list[dict[str, Any]] = []

    tier_rank_map = {"特價": 0, "便宜": 1, "合理": 2, "偏高": 3, "昂貴": 4, "瘋狂": 5}
    pb_preferred_industries = {
        "金融保險",
        "建材營造",
        "航運業",
        "鋼鐵工業",
        "水泥工業",
        "造紙工業",
        "玻璃陶瓷",
        "橡膠工業",
    }
    model_guidance_map = {
        "analyst_consensus": {
            "applicability": "大型法人覆蓋股與次年度估值",
            "limitations": "少於3家、來源超過180日或目標年度不同時不作推薦",
        },
        "ttm": {
            "applicability": "獲利與毛利率相對穩定的公司",
            "limitations": "轉折、循環谷底或仍在虧損時容易落後",
        },
        "ytd_annualized": {
            "applicability": "當年度已有財報且季節性相對穩定",
            "limitations": "一次性收益與淡旺季會放大誤差",
        },
        "revenue_adjusted": {
            "applicability": "營收領先獲利轉折且已有至少3個月資料",
            "limitations": "毛利率或產品組合劇變時僅供低信心參考",
        },
        "downward_revenue_run_rate": {
            "applicability": "營收年減幅度擴大且季獲利同步轉弱的下修估值",
            "limitations": "短期庫存調整或一次性訂單遞延時可能過度保守",
        },
        "cycle_high": {
            "applicability": "循環股景氣上緣壓力測試",
            "limitations": "不是自動推薦基準，不能視為公司財測",
        },
        "peer_ps": {
            "applicability": "EPS非正但營收與股本可用的轉折或成長股",
            "limitations": "未反映毛利率與費用結構差異，不可冒充PE",
        },
    }

    def make_val_row(
        sid: str,
        name: str,
        industry: str,
        group: str,
        close: float,
        *,
        status: str = "ok_own_pe",
        band_metric: str = "pe",
        valuation_method: str = "own_pe",
        tier: str = "合理",
        eps_grade: str = "A",
        forecast_eps: float | None = 10.0,
        ttm_eps: float | None = 10.0,
        forecast_method: str = "ttm",
        forecast_confidence: str = "medium",
        bounds: list[float] | None = None,
        anchors: list[float] | None = None,
        current_pe: float | None = 15.0,
        current_ps: float | None = 3.2,
        pb_ratio: float | None = 2.8,
        dividend_yield: float | None = 3.5,
        official_pe: float | None = 15.2,
        market_cap_billion: float | None = 35.0,
        revenue_avg_yoy: float | None = 8.5,
        has_consensus: bool = False,
        has_catalyst: bool = False,
        quality_flags: list[str] | None = None,
    ) -> dict[str, Any]:
        b = bounds or [
            round(close * 0.78, 2),
            round(close * 0.89, 2),
            round(close * 1.01, 2),
            round(close * 1.13, 2),
            round(close * 1.25, 2),
        ]
        anc = anchors or [12.0, 14.0, 16.0, 18.0, 20.0, 22.0]
        price_anc = [round(b[0] * 0.9, 2), *b]
        fair_price = round((b[1] + b[2]) / 2.0, 2)
        upside = round((fair_price / close - 1.0) * 100.0, 2)
        pe_qs = [None, None, None, None, None] if band_metric == "ps" else anc[1:]
        qflags = list(quality_flags or [])
        tier_rank = tier_rank_map.get(tier, 99)
        target_period = (
            "2027"
            if has_consensus
            else ("TTM revenue" if band_metric == "ps" else f"next_12_months_from_{as_of}")
        )
        pb_ref: dict[str, Any] | None = None
        if pb_ratio is not None and pb_ratio > 0 and close > 0:
            implied_bps = round(close / pb_ratio, 2)
            is_pb_pref = (industry in pb_preferred_industries) or (band_metric == "ps")
            has_pb_hist = sid in ("2881", "2882")
            pb_ref = {
                "pb_ratio": round(pb_ratio, 4),
                "implied_bps": implied_bps,
                "source": "own_history" if has_pb_hist else "spot_only",
                "peer_count": 25 if has_pb_hist else 0,
                "pb_anchors": [0.95, 1.05, 1.15, 1.25, 1.35, 1.45] if has_pb_hist else [],
                "price_bounds": (
                    [round(a * implied_bps, 2) for a in (1.05, 1.15, 1.25, 1.35, 1.45)] if has_pb_hist else []
                ),
                "pb_tier": tier if has_pb_hist else None,
                "fair_price": round((1.15 + 1.25) / 2.0 * implied_bps, 2) if has_pb_hist else None,
                "is_pb_preferred": is_pb_pref,
            }
        return {
            "stock_id": sid,
            "name": name,
            "industry": industry,
            "precise_group": group,
            "hot_tags": [group, industry],
            "theme_updated_at": f"{as_of}T18:00:00",
            "as_of": as_of,
            "forecast_eps": forecast_eps,
            "forecast_method": forecast_method,
            "forecast_low_eps": round(forecast_eps * 0.9, 2) if forecast_eps else None,
            "forecast_high_eps": round(forecast_eps * 1.1, 2) if forecast_eps else None,
            "forecast_confidence": forecast_confidence,
            "forecast_signal_count": 2,
            "ttm_eps": ttm_eps,
            "annual_eps_est": forecast_eps,
            "pe_q1": pe_qs[0],
            "pe_q2": pe_qs[1],
            "pe_q3": pe_qs[2],
            "pe_q4": pe_qs[3],
            "pe_q5": pe_qs[4],
            "price_b1": b[0],
            "price_b2": b[1],
            "price_b3": b[2],
            "price_b4": b[3],
            "price_b5": b[4],
            "current_close": close,
            "current_pe": None if band_metric == "ps" else current_pe,
            "current_ps": current_ps,
            "fair_price": fair_price,
            "upside_to_fair_pct": upside,
            "pb_ratio": pb_ratio,
            "dividend_yield": dividend_yield,
            "official_pe": official_pe,
            "market_cap_billion": market_cap_billion,
            "revenue_avg_yoy": revenue_avg_yoy,
            "latest_eps_quarter": "2026Q1",
            "eps_quarters_count": 20,
            "eps_source": "mops",
            "has_consensus": has_consensus,
            "has_catalyst": has_catalyst,
            "quality_flags": qflags,
            "quality_flags_json": json.dumps(qflags, ensure_ascii=False, allow_nan=False),
            "pb_reference": pb_ref,
            "pb_reference_json": (
                json.dumps(pb_ref, ensure_ascii=False, allow_nan=False) if pb_ref is not None else None
            ),
            "tier": tier,
            "tier_rank": tier_rank,
            "cycle_tier": tier,
            "eps_grade": eps_grade,
            "pe_percentile": None if band_metric == "ps" else 38.5,
            "peer_pe_percentile": None,
            "months_covered": 48,
            "status": status,
            "valuation_method": valuation_method,
            "band_metric": band_metric,
            "target_period": target_period,
            "band_source": "precise_group" if band_metric == "ps" else "own_history",
            "peer_count": 9 if band_metric == "ps" else 0,
            "anchor_values_json": json.dumps(anc, ensure_ascii=False, allow_nan=False),
            "price_anchors_json": json.dumps(price_anc, ensure_ascii=False, allow_nan=False),
            "status_reason": "同業 P/S 替代估值" if band_metric == "ps" else "近五年歷史本益比區間",
            "updated_at": f"{as_of}T18:00:00",
        }

    special_rows = [
        make_val_row(
            "2330", "台積電", "半導體業", "晶圓代工", 2415.0,
            tier="特價", eps_grade="S", forecast_eps=130.72, ttm_eps=75.08,
            forecast_method="analyst_consensus", forecast_confidence="medium",
            bounds=[2542.5, 2797.41, 3052.31, 3307.22, 3562.12],
            anchors=[17.5, 19.45, 21.4, 23.35, 25.3, 27.25],
            current_pe=18.47, current_ps=19.8, pb_ratio=6.80, dividend_yield=1.85, official_pe=32.17,
            market_cap_billion=62627.55, revenue_avg_yoy=18.0, has_consensus=True,
            quality_flags=["forward_consensus_vs_ttm_multiple"],
        ),
        make_val_row(
            "2881", "富邦金", "金融保險", "金控", 91.2,
            tier="便宜", eps_grade="A", forecast_eps=8.0, ttm_eps=8.0,
            bounds=[80.0, 88.0, 96.0, 104.0, 112.0],
            current_pe=11.4, current_ps=2.5, pb_ratio=1.25, dividend_yield=5.10, official_pe=11.4,
            market_cap_billion=1240.3, revenue_avg_yoy=7.2,
        ),
        make_val_row(
            "2882", "國泰金", "金融保險", "金控", 65.0,
            tier="合理", eps_grade="B", forecast_eps=5.5, ttm_eps=5.5,
            bounds=[56.0, 61.5, 67.0, 72.5, 78.0],
            current_pe=11.82, pb_ratio=1.15, dividend_yield=4.60, official_pe=11.8,
        ),
        make_val_row(
            "3363", "上詮", "通信網路業", "光通訊-CPO", 96.0,
            status="ok_peer_ps", band_metric="ps", valuation_method="peer_ps",
            tier="合理", eps_grade="無", forecast_eps=-0.88, ttm_eps=-0.88,
            forecast_method="peer_ps", forecast_confidence="low_medium",
            bounds=[64.0, 80.0, 98.0, 118.0, 140.0],
            anchors=[1.2, 1.8, 2.4, 3.0, 3.6, 4.2],
            current_pe=None, current_ps=2.4, pb_ratio=4.50, dividend_yield=0.0, official_pe=None,
            market_cap_billion=9.6, revenue_avg_yoy=12.0, has_catalyst=True,
        ),
        make_val_row(
            "7101", "景氣循環陷阱", "航運業", "航運", 100.0,
            tier="昂貴", eps_grade="B", forecast_eps=6.2, ttm_eps=12.5,
            forecast_method="downward_revenue_run_rate", forecast_confidence="medium",
            bounds=[55.0, 68.0, 81.0, 94.0, 107.0],
            current_pe=16.13, pb_ratio=0.95, dividend_yield=6.50, official_pe=8.0,
            revenue_avg_yoy=-40.0, quality_flags=["earnings_deceleration"],
        ),
        make_val_row(
            "7501", "銅板低價股", "電子零組件業", "低價測試", 9.45,
            tier="合理", eps_grade="無", forecast_eps=0.50, ttm_eps=0.50,
            bounds=[8.12, 8.85, 9.58, 10.31, 11.04],
            anchors=[14.78, 16.24, 17.7, 19.16, 20.62, 22.08],
            current_pe=18.9, pb_ratio=1.12, dividend_yield=2.40, official_pe=18.9,
            revenue_avg_yoy=3.1,
        ),
        make_val_row(
            "8358", "金居", "電子零組件業", "PCB上游-銅箔", 150.0,
            tier="特價", eps_grade="AA", forecast_eps=10.0, ttm_eps=10.0,
            bounds=[159.0, 183.0, 207.0, 231.0, 255.0],
            anchors=[13.5, 15.9, 18.3, 20.7, 23.1, 25.5],
            current_pe=15.0, current_ps=3.16, pb_ratio=3.10, dividend_yield=4.20, official_pe=15.0,
            market_cap_billion=37.89, revenue_avg_yoy=14.5,
        ),
    ]
    val_items.extend(special_rows)
    for i in range(1, 26):
        sid = f"{6000 + i:04d}"
        close = round(45.0 + i * 2.5, 2)
        val_items.append(
            make_val_row(
                sid, f"測試股{i:02d}", "電腦及週邊設備業", "AI伺服器", close,
                tier="便宜" if i % 3 == 0 else "合理",
                eps_grade="A" if i % 2 == 0 else "B",
                forecast_eps=round(3.5 + i * 0.2, 2),
                ttm_eps=round(3.4 + i * 0.2, 2),
                current_pe=round(12.0 + (i % 7), 2),
                pb_ratio=round(1.5 + (i % 5) * 0.3, 2),
                dividend_yield=round(2.5 + (i % 4) * 0.8, 2),
                revenue_avg_yoy=round(4.0 + i * 0.5, 1),
            )
        )
    val_items.sort(key=lambda r: r["stock_id"])

    emit("/api/valuation?sort=stock_id&direction=asc&limit=5000", {"count": len(val_items), "items": val_items})

    for row in val_items:
        q_eps = round((row["ttm_eps"] or 2.0) / 4.0, 2)
        detail_index_items.append(
            {
                "stock_id": row["stock_id"],
                "recent_quarters": [
                    {"date": "2024-06-30", "eps": q_eps, "year": 2024, "quarter": 2, "source": "mops"},
                    {"date": "2024-09-30", "eps": q_eps, "year": 2024, "quarter": 3, "source": "mops"},
                    {"date": "2024-12-31", "eps": q_eps, "year": 2024, "quarter": 4, "source": "mops"},
                    {"date": "2025-03-31", "eps": q_eps, "year": 2025, "quarter": 1, "source": "mops"},
                    {"date": "2025-06-30", "eps": q_eps, "year": 2025, "quarter": 2, "source": "mops"},
                    {"date": "2025-09-30", "eps": q_eps, "year": 2025, "quarter": 3, "source": "mops"},
                    {"date": "2025-12-31", "eps": q_eps, "year": 2025, "quarter": 4, "source": "mops"},
                    {"date": "2026-03-31", "eps": q_eps, "year": 2026, "quarter": 1, "source": "mops"},
                ],
            }
        )
    emit(
        "/api/valuation/detail-index?quarters=8",
        {"as_of": as_of, "count": len(detail_index_items), "quarters": 8, "items": detail_index_items},
    )
    emit(
        "/api/valuation/review-queue",
        {
            "generated_at": f"{as_of}T18:00:00",
            "count": 2,
            "items": [
                {
                    "estimate_id": "8358-2027-pending-demo",
                    "stock_id": "8358",
                    "target_year": 2027,
                    "eps": 14.2,
                    "institution": "示範研究機構",
                    "source_url": "https://example.test/8358-report",
                    "source_title": "金居高階銅箔放量 2027 年 EPS 上看 14.2 元",
                    "published_at": "2026-06-25",
                    "discovered_at": f"{as_of}T09:00:00",
                    "notes": "待人工核對來源機構與年度 EPS",
                },
                {
                    "estimate_id": "2330-2027-pending-demo",
                    "stock_id": "2330",
                    "target_year": 2027,
                    "eps": 136.0,
                    "institution": "外資研究示範",
                    "source_url": "https://example.test/2330-report",
                    "source_title": "台積電先進製程調漲 2027 年 EPS 預估 136 元",
                    "published_at": "2026-06-26",
                    "discovered_at": f"{as_of}T09:00:00",
                    "notes": "待人工核對來源機構與年度 EPS",
                },
            ],
        },
    )

    # K-line series for 8358 & 2882 (D / W / M)
    def make_kline_bars(base_start: float, final_close: float) -> list[dict[str, Any]]:
        bars: list[dict[str, Any]] = []
        cur_d = date(2025, 11, 3)
        idx_bar = 0
        scale = final_close / 150.0
        while cur_d <= date(2026, 7, 3):
            if cur_d.weekday() < 5:
                c = round(base_start + (0.14 * idx_bar + 2.5 * (idx_bar % 5 - 2) * 0.3) * scale, 2)
                bars.append(
                    {
                        "date": cur_d.isoformat(),
                        "open": round(c - 0.8 * scale, 2),
                        "high": round(c + 1.6 * scale, 2),
                        "low": round(c - 1.5 * scale, 2),
                        "close": c,
                        "volume": 3200 + (idx_bar % 9) * 250,
                        "kd_k": 56.0,
                        "kd_d": 51.0,
                        "boll_upper": round(c * 1.05, 2),
                        "boll_mid": c,
                        "boll_lower": round(c * 0.95, 2),
                        "ma20": round(c * 0.985, 2),
                        "ma20_slope_pct": 0.22,
                    }
                )
                idx_bar += 1
            cur_d += timedelta(days=1)
        bars[-1]["close"] = final_close
        return bars

    for ksid, kstart, kclose in (("8358", 128.0, 150.0), ("2882", 55.5, 65.0)):
        bars = make_kline_bars(kstart, kclose)
        emit(f"/api/stocks/{ksid}/kline?limit=360&tf=D", {"stock_id": ksid, "tf": "D", "count": len(bars), "bars": bars})
        emit(
            f"/api/stocks/{ksid}/kline?limit=200&tf=W",
            {"stock_id": ksid, "tf": "W", "count": len(bars[::5]), "bars": bars[::5]},
        )
        emit(
            f"/api/stocks/{ksid}/kline?limit=120&tf=M",
            {"stock_id": ksid, "tf": "M", "count": len(bars[::20]), "bars": bars[::20]},
        )

    # Build rich pe_history (48m, DESC) & revenue_history (12m, DESC, exact 3 keys) + full analysis payload
    def make_pe_hist(ttm_v: float, base_pe: float) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        y, m = 2022, 7
        for i in range(48):
            pe = round(base_pe + 0.22 * (i % 24), 2)
            out.append(
                {
                    "ym": f"{y:04d}-{m:02d}",
                    "pe": pe,
                    "close_avg": round(pe * max(0.5, abs(ttm_v)), 2),
                    "ttm_eps": ttm_v,
                }
            )
            m += 1
            if m > 12:
                m = 1
                y += 1
        out.reverse()
        return out

    def make_rev_hist(base_yoy: float) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        y, m = 2025, 6
        for i in range(12):
            out.append(
                {
                    "date": f"{y:04d}-{m:02d}-01",
                    "revenue": round(100_000.0 * (1.0 + 0.02 * i), 1),
                    "yoy_pct": round(base_yoy + (i - 6) * 0.8, 2),
                }
            )
            m += 1
            if m > 12:
                m = 1
                y += 1
        out.reverse()
        return out

    # 8 holders + 1 recent exit for 8358 (ETF-F15 expand toggle + recent_exits + 張 unit formatting!)
    etf_8358_items = [
        {"etf_id": "00981A", "etf_name": "主動統一台股增長", "is_active": True, "as_of": as_of, "weight_pct": 8.0, "shares": 110000, "change_shares": 10000},
        {"etf_id": "00980A", "etf_name": "主動野村臺灣優選", "is_active": True, "as_of": as_of, "weight_pct": 4.2, "shares": 90000, "change_shares": 5000},
        {"etf_id": "0050", "etf_name": "元大台灣50", "is_active": False, "as_of": as_of, "weight_pct": 2.8, "shares": 85000, "change_shares": 0},
        {"etf_id": "0056", "etf_name": "元大高股息", "is_active": False, "as_of": as_of, "weight_pct": 2.4, "shares": 75000, "change_shares": 0},
        {"etf_id": "00878", "etf_name": "國泰永續高股息", "is_active": False, "as_of": "2026-06-29", "weight_pct": 2.1, "shares": 65000, "change_shares": -5000},
        {"etf_id": "00919", "etf_name": "群益台灣精選高息", "is_active": False, "as_of": "2026-06-29", "weight_pct": 1.9, "shares": 60000, "change_shares": 0},
        {"etf_id": "00929", "etf_name": "復華台灣科技優息", "is_active": False, "as_of": "2026-06-29", "weight_pct": 1.7, "shares": 55000, "change_shares": 0},
        {"etf_id": "00713", "etf_name": "元大台灣高息低波", "is_active": False, "as_of": "2026-06-29", "weight_pct": 1.5, "shares": 50000, "change_shares": 0},
    ]
    etf_8358_exits = [
        {
            "etf_id": "00982A",
            "etf_name": "主動保德信科技成長",
            "is_active": True,
            "prev_date": "2026-06-29",
            "cur_date": as_of,
            "prev_weight_pct": 4.0,
            "prev_shares": 200000,
            "change_shares": -200000,
            "change_weight_pct": -4.0,
        }
    ]
    etf_8358 = {
        "stock_id": "8358",
        "holder_count": 8,
        "total_weight_pct": 24.6,
        "net_change_shares": -190000,
        "buying_etf_count": 2,
        "selling_etf_count": 2,
        "exited_etf_count": 1,
        "signal": "net_outflow",
        "items": etf_8358_items,
        "recent_exits": etf_8358_exits,
        "top_holdings": etf_8358_items[:8],
        "top_buying": [etf_8358_items[0], etf_8358_items[1]],
        "top_selling": [
            {
                "etf_id": "00982A",
                "etf_name": "主動保德信科技成長",
                "is_active": True,
                "as_of": as_of,
                "weight_pct": 0.0,
                "shares": 0.0,
                "change_shares": -200000,
            },
            etf_8358_items[4],
        ],
    }

    def _tier_from_bounds(price: float, bounds_5: list[float]) -> str:
        labels = ("特價", "便宜", "合理", "偏高", "昂貴", "瘋狂")
        for idx, bval in enumerate(bounds_5):
            if price < bval:
                return labels[idx]
        return labels[-1]

    for row in val_items:
        sid = row["stock_id"]
        ttm_v = row["ttm_eps"] if row["ttm_eps"] is not None else 4.0
        q_eps = round(ttm_v / 4.0, 2)
        b = [row["price_b1"], row["price_b2"], row["price_b3"], row["price_b4"], row["price_b5"]]
        anc = json.loads(row["anchor_values_json"])
        price_anc = json.loads(row["price_anchors_json"])
        snap_only = {
            k: v
            for k, v in row.items()
            if k not in {"name", "industry", "precise_group", "hot_tags", "theme_updated_at"}
        }
        consensus_obj = (
            {
                "target_year": 2027,
                "target_period": "2027",
                "horizon_years_ahead": 1,
                "horizon_type": "next_year",
                "horizon_label": "2027 次年共識",
                "forward_consensus_vs_ttm_multiple": True,
                "median_eps": 130.72,
                "low_eps": 125.0,
                "high_eps": 131.6,
                "source_count": 3,
                "confidence": "medium",
                "latest_published_at": "2026-03-30",
                "is_recommended": True,
                "alternate_horizons": [],
                "sources": [
                    {
                        "estimate_id": "2330-2027-citi",
                        "institution": "花旗證券",
                        "eps": 130.72,
                        "published_at": "2026-03-30",
                        "url": "https://example.test/citi",
                        "title": "台積電2027年EPS預估",
                        "notes": "",
                    }
                ],
            }
            if sid == "2330"
            else None
        )

        recent_quarters = [
            {"date": "2025-06-30", "eps": q_eps, "year": 2025, "quarter": 2, "source": "mops"},
            {"date": "2025-09-30", "eps": q_eps, "year": 2025, "quarter": 3, "source": "mops"},
            {"date": "2025-12-31", "eps": q_eps, "year": 2025, "quarter": 4, "source": "mops"},
            {"date": "2026-03-31", "eps": q_eps, "year": 2026, "quarter": 1, "source": "mops"},
        ]

        def _guidance(method_name: str) -> dict[str, str]:
            return dict(model_guidance_map.get(method_name, model_guidance_map["ttm"]))

        forecast_scenarios: list[dict[str, Any]] = []
        scenario_valuations: list[dict[str, Any]] = []
        if row["band_metric"] == "ps":
            scenario_valuations.append(
                {
                    "id": "base",
                    "label": "自動推薦：同業P/S",
                    "eps": None,
                    "method": "peer_ps",
                    "confidence": "low_medium",
                    "target_period": "TTM revenue",
                    "source_count": int(row["peer_count"] or 0),
                    "recommended": True,
                    **_guidance("peer_ps"),
                    "band_metric": "ps",
                    "metric_anchors": list(anc),
                    "metric_boundaries": list(anc[1:]),
                    "price_anchors": list(price_anc),
                    "price_bounds": list(b),
                    "tier": row["tier"],
                    "current_pe": None,
                    "future_quarters": [],
                }
            )
        else:
            feps = float(row["forecast_eps"] or 0.0)
            base_pre = {
                "id": "base",
                "label": "自動推薦",
                "eps": round(feps, 4),
                "method": row["forecast_method"],
                "confidence": row["forecast_confidence"],
                "target_period": row["target_period"],
                "source_count": 3 if row["has_consensus"] else 0,
                "recommended": True,
                **_guidance(row["forecast_method"]),
                "future_quarters": [
                    {"label": f"2026Q{q}", "eps": round(feps / 4.0, 2)} for q in (2, 3, 4)
                ],
            }
            forecast_scenarios.append(base_pre)
            scenario_valuations.append(
                {
                    **base_pre,
                    "band_metric": "pe",
                    "metric_anchors": list(anc),
                    "metric_boundaries": list(anc[1:]),
                    "price_anchors": list(price_anc),
                    "price_bounds": list(b),
                    "tier": row["tier"],
                    "current_pe": row["current_pe"],
                }
            )
            if row["forecast_method"] != "ttm" and row["ttm_eps"] is not None and float(row["ttm_eps"]) > 0:
                ttm_val = float(row["ttm_eps"])
                ttm_pa = [round(a * ttm_val, 2) for a in anc]
                ttm_bounds = ttm_pa[1:]
                ttm_pre = {
                    "id": "ttm",
                    "label": "近四季 TTM",
                    "eps": round(ttm_val, 4),
                    "method": "ttm",
                    "confidence": "reported",
                    "target_period": "TTM",
                    "source_count": 0,
                    "recommended": False,
                    **_guidance("ttm"),
                    "future_quarters": [],
                }
                forecast_scenarios.append(ttm_pre)
                scenario_valuations.append(
                    {
                        **ttm_pre,
                        "band_metric": "pe",
                        "metric_anchors": list(anc),
                        "metric_boundaries": list(anc[1:]),
                        "price_anchors": ttm_pa,
                        "price_bounds": ttm_bounds,
                        "tier": _tier_from_bounds(row["current_close"], ttm_bounds),
                        "current_pe": round(row["current_close"] / ttm_val, 4),
                    }
                )
            if row["forecast_high_eps"] is not None and float(row["forecast_high_eps"]) > 0:
                hi_val = float(row["forecast_high_eps"])
                hi_pa = [round(a * hi_val, 2) for a in anc]
                hi_bounds = hi_pa[1:]
                hi_pre = {
                    "id": "high",
                    "label": "景氣上緣",
                    "eps": round(hi_val, 4),
                    "method": "cycle_high",
                    "confidence": row["forecast_confidence"],
                    "target_period": row["target_period"],
                    "source_count": 0,
                    "recommended": False,
                    **_guidance("cycle_high"),
                    "future_quarters": [],
                }
                forecast_scenarios.append(hi_pre)
                scenario_valuations.append(
                    {
                        **hi_pre,
                        "band_metric": "pe",
                        "metric_anchors": list(anc),
                        "metric_boundaries": list(anc[1:]),
                        "price_anchors": hi_pa,
                        "price_bounds": hi_bounds,
                        "tier": _tier_from_bounds(row["current_close"], hi_bounds),
                        "current_pe": round(row["current_close"] / hi_val, 4),
                    }
                )

        val_detail = {
            "stock_id": sid,
            "name": row["name"],
            "industry": row["industry"],
            "precise_group": row["precise_group"],
            "hot_tags": [row["precise_group"], row["industry"]],
            "theme_updated_at": f"{as_of}T18:00:00",
            "as_of": as_of,
            "snapshot": snap_only,
            "estimates": {
                "stock_id": sid,
                "as_of": as_of,
                "ttm": row["ttm_eps"],
                "ytd_annualized": row["forecast_eps"],
                "ytd_seasonality_adjusted": False,
                "revenue_adjusted": row["forecast_eps"],
                "revenue_avg_yoy": row["revenue_avg_yoy"],
                "revenue_samples": 3,
                "precise_group": row["precise_group"],
                "is_cyclical": sid == "7101",
                "latest_quarter_eps": q_eps,
                "previous_quarter_eps": q_eps,
                "same_quarter_last_year_eps": q_eps,
                "qoq_growth_pct": 0.0,
                "yoy_growth_pct": row["revenue_avg_yoy"],
                "forecast_eps": row["forecast_eps"],
                "forecast_low_eps": row["forecast_low_eps"],
                "forecast_high_eps": row["forecast_high_eps"],
                "forecast_confidence": row["forecast_confidence"],
                "forecast_method": row["forecast_method"],
                "forecast_signal_count": row["forecast_signal_count"],
                "downside_signal_count": 2 if sid == "7101" else 0,
                "target_period": row["target_period"],
                "risk_flags": ["earnings_deceleration"] if sid == "7101" else [],
                "latest_eps_quarter": row["latest_eps_quarter"],
                "eps_quarters_count": row["eps_quarters_count"],
                "eps_source": row["eps_source"],
                "consensus": consensus_obj,
                "recent_quarters": recent_quarters,
                "future_quarters": [],
                "forecast_scenarios": forecast_scenarios,
            },
            "fair_price": row["fair_price"],
            "upside_to_fair_pct": row["upside_to_fair_pct"],
            "current_ps": row["current_ps"],
            "pb_ratio": row["pb_ratio"],
            "dividend_yield": row["dividend_yield"],
            "official_pe": row["official_pe"],
            "market_cap_billion": row["market_cap_billion"],
            "peer_pe_percentile": row["peer_pe_percentile"],
            "revenue_avg_yoy": row["revenue_avg_yoy"],
            "latest_eps_quarter": row["latest_eps_quarter"],
            "eps_quarters_count": row["eps_quarters_count"],
            "eps_source": row["eps_source"],
            "has_consensus": row["has_consensus"],
            "has_catalyst": row["has_catalyst"],
            "quality_flags": list(row["quality_flags"]),
            "pb_reference": row["pb_reference"],
            "pe_history": [] if row["band_metric"] == "ps" else make_pe_hist(ttm_v, 13.0),
            "revenue_history": make_rev_hist(row["revenue_avg_yoy"] or 5.0),
            "tiers": ["特價", "便宜", "合理", "偏高", "昂貴", "瘋狂"],
            "price_bounds": {"b1": b[0], "b2": b[1], "b3": b[2], "b4": b[3], "b5": b[4]},
            "pe_quantiles": [row["pe_q1"], row["pe_q2"], row["pe_q3"], row["pe_q4"], row["pe_q5"]],
            "scenario_valuations": scenario_valuations,
            "primary_valuation": {
                "status": row["status"],
                "reason": row["status_reason"],
                "method": row["valuation_method"],
                "forecast_method": row["forecast_method"],
                "band_metric": row["band_metric"],
                "target_period": row["target_period"],
                "band_source": row["band_source"],
                "metric_anchors": list(anc),
                "metric_boundaries": list(anc[1:]),
                "price_anchors": list(price_anc),
                "price_boundaries": list(price_anc[1:]),
                "tier": row["tier"],
                "peer_count": int(row["peer_count"] or 0),
            },
            "consensus": consensus_obj,
            "peer_basis": {
                "source": row["band_source"],
                "sample_count": int(row["peer_count"] or 0),
                "metric": row["band_metric"],
                "precise_group": row["precise_group"],
                "industry": row["industry"],
            },
            "capital": {
                "date": as_of,
                "issued_common_shares": 252_600_000.0,
                "diluted_shares": 252_600_000.0,
                "source_name": "TWSE OpenAPI",
                "source_url": "https://openapi.twse.com.tw/v1/opendata/t187ap03_L",
                "convertible_dilution_possible": False,
                "active_convertible_bonds": 0,
                "convertible_bonds_outstanding_ntd": 0.0,
                "estimated_cb_conversion_shares": 0.0,
                "estimated_cb_dilution_pct": None,
                "convertible_bonds": [],
            },
            "catalyst_scenarios": (
                [
                    {
                        "scenario_id": "3363-cpo-fau-2027",
                        "stock_id": "3363",
                        "title": "CPO / FAU 2027量產爬坡",
                        "target_period": "2027",
                        "shipment_start_quarter": "2026Q3",
                        "source_type": "curated",
                        "review_status": "approved",
                        "diluted_shares": 100_000_000.0,
                        "asp": 500.0,
                        "fx_rate": 32.0,
                        "attribution_ratio": 1.0,
                        "net_margin": 0.088,
                        "units_low": 25000.0,
                        "units_base": 75000.0,
                        "units_high": 125000.0,
                        "warning": "研究情境，非公司財測；不影響自動推薦估值。",
                        "notes": "研究假設情境",
                        "source_name": "公開說明",
                        "source_url": "https://example.test/3363",
                        "published_at": "2026-04-20",
                        "updated_at": f"{as_of}T18:00:00",
                        "cases": {
                            "low": {"units": 25000, "incremental_revenue": 400_000_000, "incremental_eps": 0.352},
                            "base": {"units": 75000, "incremental_revenue": 1_200_000_000, "incremental_eps": 1.056},
                            "high": {"units": 125000, "incremental_revenue": 2_000_000_000, "incremental_eps": 1.76},
                        },
                    }
                ]
                if sid == "3363"
                else []
            ),
        }

        if sid == "8358":
            etf_sec = etf_8358
        elif sid == "2882":
            # Single-snapshot insufficient_history + null shares -> probes BOTH EtfToolSuite & ChartAnalysis "— 股"!
            item_2882 = {
                "etf_id": "00998A",
                "etf_name": "主動單日快照",
                "is_active": True,
                "as_of": as_of,
                "weight_pct": 8.5,
                "shares": None,
                "change_shares": None,
            }
            etf_sec = {
                "stock_id": "2882",
                "holder_count": 1,
                "total_weight_pct": 8.5,
                "net_change_shares": None,
                "buying_etf_count": 0,
                "selling_etf_count": 0,
                "exited_etf_count": 0,
                "signal": "insufficient_history",
                "items": [item_2882],
                "recent_exits": [],
                "top_holdings": [item_2882],
                "top_buying": [],
                "top_selling": [],
            }
        elif sid == "2330":
            etf_2330_items = [
                {"etf_id": "0050", "etf_name": "元大台灣50", "is_active": False, "as_of": as_of, "weight_pct": 55.0, "shares": 50000000, "change_shares": 100000},
                {"etf_id": "00981A", "etf_name": "主動統一台股增長", "is_active": True, "as_of": as_of, "weight_pct": 12.0, "shares": 2050000, "change_shares": 50000},
            ]
            etf_sec = {
                "stock_id": "2330",
                "holder_count": 2,
                "total_weight_pct": 67.0,
                "net_change_shares": 150000,
                "buying_etf_count": 2,
                "selling_etf_count": 0,
                "exited_etf_count": 0,
                "signal": "net_inflow",
                "items": etf_2330_items,
                "recent_exits": [],
                "top_holdings": etf_2330_items[:8],
                "top_buying": [etf_2330_items[0], etf_2330_items[1]],
                "top_selling": [],
            }
        else:
            etf_sec = {
                "stock_id": sid,
                "holder_count": 0,
                "total_weight_pct": 0.0,
                "net_change_shares": 0,
                "buying_etf_count": 0,
                "selling_etf_count": 0,
                "exited_etf_count": 0,
                "signal": "none",
                "items": [],
                "recent_exits": [],
                "top_holdings": [],
                "top_buying": [],
                "top_selling": [],
            }

        emit(
            f"/api/stocks/{sid}/analysis",
            {
                "stock_id": sid,
                "name": row["name"],
                "as_of": as_of,
                "valuation": val_detail,
                "chip": {
                    "as_of": as_of,
                    "main_force_ratio_pct": 12.4,
                    "custodian_change_rate_pct": -1.8,
                    "profit_ratio_pct": 4.2,
                    "custodian": {"snapshot_count": 3, "current_people": 42000, "previous_people": 42770, "current_date": as_of},
                },
                "chip_series": {"items": []},
                "patterns": {"tf": "D", "patterns": []},
                "key_branches": {
                    "stock_id": sid,
                    "name": row["name"],
                    "as_of": as_of,
                    "branches_total": 0,
                    "key_branch_count": 0,
                    "recent_buying": [],
                    "recent_selling": [],
                    "branches": [],
                    "coverage": {"days": 0},
                },
                "institutional": {"institutions": [], "signals": []},
                "chip_conclusion": {"level": "neutral", "label": "中性偏多", "reason": "法人持股穩定"},
                "strategy_decision": None,
                "etf": etf_sec,
                "derivatives": {"convertible_bonds": [], "stock_futures": []},
                "warrants": {},
                "supply_chain": {"segment_id": "ai-pcb", "segment_name": "PCB上游與銅箔", "map_link": "/industry-map?segment=ai-pcb"},
            },
        )

    # _manifest.json (with kline incremental update newer than valuation as_of for V-UX-04 lag notice!)
    manifest = {
        "generated_at": f"{as_of}T21:00:00+08:00",
        "as_of": as_of,
        "count": len(urls_manifest),
        "urls": urls_manifest,
        "incremental_updates": {
            "kline": {"as_of": kline_as_of, "generated_at": f"{kline_as_of}T18:30:00+08:00"},
            "etf": {"as_of": as_of, "generated_at": f"{as_of}T21:30:00+08:00"},
        },
        "kline_patch_as_of": kline_as_of,
        "kline_patch_generated_at": f"{kline_as_of}T18:30:00+08:00",
        "etf_patch_as_of": as_of,
        "etf_patch_generated_at": f"{as_of}T21:30:00+08:00",
        "production_freshness": {"ok": True, "target_date": as_of},
    }
    _write_strict_json(static_api_dir / "_manifest.json", manifest)
    return {
        "taipei_today": today_iso,
        "as_of": as_of,
        "kline_as_of": kline_as_of,
        "valuation_count": len(val_items),
        "manifest_count": len(urls_manifest),
    }


# ---------------------------------------------------------------------------
# 6. Isolated Live FastAPI (`uvicorn --loop asyncio`) Server Manager
# ---------------------------------------------------------------------------

def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class LiveFastApiServer:
    """Spawn an isolated `uvicorn backend.main:app --loop asyncio` against a temp SQLite DB."""

    def __init__(self, db_path: Path, *, startup_timeout: float = 25.0) -> None:
        self.db_path = Path(db_path).resolve()
        self.startup_timeout = startup_timeout
        self.port: int = 0
        self._proc: subprocess.Popen[str] | None = None

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> str:
        self.port = _pick_free_port()
        env = os.environ.copy()
        env["DATABASE_URL"] = f"sqlite:///{self.db_path}"
        env["SCHEDULER_ENABLED"] = "false"
        env["AUTO_BOOTSTRAP_ETF_ON_START"] = "false"
        env["AUTO_SYNC_SINOTRADE_ON_START"] = "false"
        env["PYTHONUNBUFFERED"] = "1"
        self._proc = subprocess.Popen(
            [
                str(VENV_UVICORN),
                "backend.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(self.port),
                "--loop",
                "asyncio",
                "--log-level",
                "warning",
            ],
            cwd=str(REPO_ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        deadline = time.monotonic() + self.startup_timeout
        last_err: Exception | None = None
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                out, err = self._proc.communicate(timeout=2)
                raise RuntimeError(f"uvicorn exited prematurely (rc={self._proc.returncode}):\n{out}\n{err}")
            try:
                status, data = self.request_json("GET", "/api/health", timeout=2.0)
                if status == 200 and isinstance(data, dict) and data.get("status") == "ok":
                    return self.base_url
            except Exception as exc:
                last_err = exc
            time.sleep(0.2)
        self.stop()
        raise RuntimeError(f"LiveFastApiServer failed to become healthy within {self.startup_timeout}s: {last_err}")

    def request_json(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        timeout: float = 15.0,
    ) -> tuple[int, Any]:
        url = f"{self.base_url}{path}"
        raw_body = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Accept": "application/json", "Accept-Encoding": "gzip"}
        if raw_body is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=raw_body, headers=headers, method=method.upper())
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = int(resp.status)
                data_bytes = resp.read()
                if resp.headers.get("Content-Encoding", "").lower() == "gzip":
                    data_bytes = gzip.decompress(data_bytes)
        except urllib.error.HTTPError as exc:
            status = int(exc.code)
            data_bytes = exc.read()
            if exc.headers and exc.headers.get("Content-Encoding", "").lower() == "gzip":
                data_bytes = gzip.decompress(data_bytes)
        text_body = data_bytes.decode("utf-8", errors="replace")
        try:
            parsed = json.loads(text_body) if text_body else None
        except json.JSONDecodeError:
            parsed = text_body
        return status, parsed

    def stop(self) -> None:
        if self._proc is not None:
            if self._proc.poll() is None:
                self._proc.terminate()
                try:
                    self._proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self._proc.kill()
                    self._proc.wait(timeout=5)
            if self._proc.stdout:
                self._proc.stdout.close()
            if self._proc.stderr:
                self._proc.stderr.close()
            self._proc = None

    def __enter__(self) -> "LiveFastApiServer":
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()


# ---------------------------------------------------------------------------
# 7. OCI 1,800-Stock Contract Directory Splice Helper
# ---------------------------------------------------------------------------

def build_oci_1800_site_dir(
    dest_site_dir: Path,
    real_static_dir: Path,
    *,
    expected_session: str,
    deployment_kind: str = "full",
) -> Path:
    """Splice real exported ETF, Valuation & 8358 static files into a valid 1,800-stock OCI site dir."""
    from scripts.ops.oci_pipeline import EXPECTED_STRATEGY_FAMILY_IDS, EXPECTED_STRATEGY_MODEL_VERSION

    dest_static = dest_site_dir / "static-api"
    if dest_site_dir.exists():
        shutil.rmtree(dest_site_dir)
    dest_static.mkdir(parents=True, exist_ok=True)

    real_manifest = json.loads((real_static_dir / "_manifest.json").read_text(encoding="utf-8"))
    real_by_url = {e["url"]: e for e in real_manifest.get("urls", []) if isinstance(e, dict) and e.get("url")}

    urls: list[dict[str, Any]] = []
    added_urls: set[str] = set()

    def copy_real_url(url: str, *, force_source: str | None = None) -> None:
        entry = real_by_url.get(url)
        if not entry:
            raise AssertionError(f"Expected exported URL missing from real static-api manifest: {url}")
        src_file = real_static_dir / entry["file"]
        shutil.copy2(src_file, dest_static / entry["file"])
        urls.append(
            {
                "url": url,
                "file": entry["file"],
                "source": force_source or entry.get("source") or "computed",
            }
        )
        added_urls.add(url)

    def write_synthetic_url(url: str, payload: Any, *, source: str = "computed") -> None:
        if url in added_urls:
            return
        fname = f"{_slug(url)}.json"
        _write_strict_json(dest_static / fname, payload)
        urls.append({"url": url, "file": fname, "source": source})
        added_urls.add(url)

    # 1. Splice real 8358 assets (4 files)
    for url in (
        "/api/stocks/8358/kline?limit=360&tf=D",
        "/api/stocks/8358/kline?limit=200&tf=W",
        "/api/stocks/8358/kline?limit=120&tf=M",
        "/api/stocks/8358/analysis",
    ):
        copy_real_url(url)

    # 2. Splice real ETF & Valuation assets (proves real exported payloads satisfy OCI gates!)
    for url in (
        "/api/etf/recommendations",
        "/api/etf/toolkit",
        "/api/etf/status",
        "/api/etf/overview",
        "/api/etf/top-holdings",
        "/api/valuation?sort=stock_id&direction=asc&limit=5000",
        "/api/valuation/detail-index?quarters=8",
        "/api/valuation/review-queue",
    ):
        if url in real_by_url:
            copy_real_url(url)
    # Also splice new ETF-F6 asset if present
    if "/api/etf/top-holdings?only_active=false" in real_by_url:
        copy_real_url("/api/etf/top-holdings?only_active=false")

    # 3. Core market computed assets (with valid Strategy Lab v9 9-family envelope)
    for url in ("/api/health", "/api/dashboard", "/api/market/supply-chain-map", "/api/market/stock-index"):
        if url in real_by_url:
            copy_real_url(url)
        else:
            write_synthetic_url(url, {"status": "ok"})

    write_synthetic_url(
        "/api/market/strategy-lab",
        {
            "status": "ready",
            "as_of": expected_session,
            "model_version": EXPECTED_STRATEGY_MODEL_VERSION,
            "families": [{"family": f, "metrics": {"sample_count": 40}} for f in EXPECTED_STRATEGY_FAMILY_IDS],
        },
    )

    # 4. Fill remaining 1,799 Taiwan stocks + 1 global stock to clear OCI's 1,800-stock contract
    placeholder_kline = json.dumps(
        {"count": 1, "bars": [{"date": expected_session, "open": 10.0, "high": 11.0, "low": 9.5, "close": 10.5, "volume": 100}]},
        separators=(",", ":"),
    ).encode("utf-8")
    placeholder_analysis = json.dumps({"as_of": expected_session}, separators=(",", ":")).encode("utf-8")

    for idx in range(1799):
        sid = f"T{idx:04d}"
        for tf, lim in (("D", 360), ("W", 200), ("M", 120)):
            u = f"/api/stocks/{sid}/kline?limit={lim}&tf={tf}"
            fn = f"{_slug(u)}.json"
            (dest_static / fn).write_bytes(placeholder_kline)
            urls.append({"url": u, "file": fn, "source": "computed"})
        ua = f"/api/stocks/{sid}/analysis"
        fna = f"{_slug(ua)}.json"
        (dest_static / fna).write_bytes(placeholder_analysis)
        urls.append({"url": ua, "file": fna, "source": "computed"})

    for tf, lim in (("D", 360), ("W", 200), ("M", 120)):
        u = f"/api/stocks/GLOB/kline?limit={lim}&tf={tf}"
        fn = f"{_slug(u)}.json"
        (dest_static / fn).write_bytes(placeholder_kline)
        urls.append({"url": u, "file": fn, "source": "computed"})

    manifest: dict[str, Any] = {
        "count": len(urls),
        "urls": urls,
        "market_stock_count": 1800,
        "exported_stock_count": 1800,
        "exported_global_stock_count": 1,
        "expected_taiwan_stock_asset_count": 1800 * 4,
        "expected_global_stock_asset_count": 3,
        "required_stock_asset_count": 4,
        "analysis_fallback_count": 0,
        "analysis_fallback_allowed": 5,
        "kline_affected_stock_count": 0,
        "kline_affected_stock_allowed": 5,
        "global_cache_missing_stock_count": 0,
        "global_cache_missing_stock_allowed": 1,
        "global_kline_affected_stock_count": 0,
        "global_kline_affected_stock_allowed": 1,
        "strategy_lab_family_count": len(EXPECTED_STRATEGY_FAMILY_IDS),
        "strategy_lab_family_ids": list(EXPECTED_STRATEGY_FAMILY_IDS),
        "strategy_lab_ready_variants": 12,
        "strategy_lab_actionable_long_family_count": 3,
        "production_freshness": {"ok": True, "target_date": expected_session},
    }
    if deployment_kind == "etf":
        manifest["incremental_updates"] = {
            "etf": {"as_of": expected_session, "generated_at": f"{expected_session}T21:30:00+08:00"}
        }

    _write_strict_json(dest_static / "_manifest.json", manifest)
    return dest_site_dir
