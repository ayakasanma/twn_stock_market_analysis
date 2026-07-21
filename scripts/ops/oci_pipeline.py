#!/usr/bin/env python3
"""Run the production refresh pipeline on one persistent OCI host.

Every mutating stage works on a SQLite online-backup candidate.  A validated
candidate becomes the database authority via an atomic symlink replacement;
the Pages snapshot has its own, later promotion point after deploy and smoke.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator
from zoneinfo import ZoneInfo


DEFAULT_ROOT = Path(os.getenv("TWN_STOCK_DATA_ROOT", "/srv/twn-stock"))
CLOUDFLARE_ENV_KEYS = frozenset({"CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID"})
KLINE_URL_PATTERN = re.compile(
    r"^/api/stocks/(?P<symbol>[^/?]+)/kline\?limit=(?P<limit>360|200|120)&tf=(?P<tf>D|W|M)$"
)
ANALYSIS_URL_PATTERN = re.compile(r"^/api/stocks/(?P<symbol>[^/?]+)/analysis$")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def read_json(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise RuntimeError(f"expected JSON object at {path}")
    return payload


def atomic_symlink(target: Path, link: Path) -> None:
    """Atomically replace a relative directory symlink (Linux production)."""
    link.parent.mkdir(parents=True, exist_ok=True)
    temporary = link.with_name(f".{link.name}.new-{os.getpid()}")
    temporary.unlink(missing_ok=True)
    temporary.symlink_to(os.path.relpath(target, link.parent), target_is_directory=True)
    os.replace(temporary, link)


@contextlib.contextmanager
def exclusive_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+b")
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            with contextlib.suppress(OSError):
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


def sqlite_backup(source: Path, destination: Path) -> None:
    if not source.exists():
        raise RuntimeError(f"database authority is missing: {source}")
    destination.parent.mkdir(parents=True, exist_ok=False)
    source_uri = f"file:{source.resolve().as_posix()}?mode=ro"
    with contextlib.closing(sqlite3.connect(source_uri, uri=True)) as src, contextlib.closing(
        sqlite3.connect(destination)
    ) as dst:
        with dst:
            src.backup(dst, pages=4096)
            dst.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    validate_database(destination)


def validate_database(path: Path) -> None:
    with contextlib.closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        result = db.execute("PRAGMA quick_check").fetchone()
    if not result or result[0] != "ok":
        raise RuntimeError(f"SQLite quick_check failed for {path}: {result}")


def record_state(root: Path, record: dict[str, Any]) -> None:
    state_path = root / "state" / "ops.db"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(state_path)) as db:
        with db:
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS pipeline_runs(
                  run_id TEXT PRIMARY KEY,
                  stage TEXT NOT NULL,
                  started_at TEXT NOT NULL,
                  finished_at TEXT,
                  status TEXT NOT NULL,
                  database_promoted INTEGER NOT NULL DEFAULT 0,
                  site_promoted INTEGER NOT NULL DEFAULT 0,
                  publish_target TEXT NOT NULL,
                  report_json TEXT NOT NULL
                )
                """
            )
            db.execute(
                """
                INSERT OR REPLACE INTO pipeline_runs(
                  run_id,stage,started_at,finished_at,status,database_promoted,
                  site_promoted,publish_target,report_json
                ) VALUES(?,?,?,?,?,?,?,?,?)
                """,
                (
                    record["run_id"],
                    record["stage"],
                    record["started_at"],
                    record.get("finished_at"),
                    record["status"],
                    int(bool(record.get("database_promoted"))),
                    int(bool(record.get("site_promoted"))),
                    record.get("publish_target", "none"),
                    json.dumps(record, ensure_ascii=False, default=str),
                ),
            )


def run_command(
    command: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    log_path: Path,
    allow_failure: bool = False,
) -> int:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    print("+", " ".join(command), flush=True)
    with log_path.open("a", encoding="utf-8") as log:
        process = subprocess.Popen(
            command,
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        assert process.stdout is not None
        for line in process.stdout:
            print(line, end="", flush=True)
            log.write(line)
        code = process.wait()
    if code and not allow_failure:
        raise RuntimeError(f"command exited {code}: {' '.join(command)}")
    return code


def clone_site(source: Path, destination: Path) -> None:
    if not (source / "static-api" / "_manifest.json").exists():
        raise RuntimeError(f"validated Pages authority is missing at {source}")
    shutil.copytree(source, destination)


def prune_releases(parent: Path, *, keep: int, protected: Path | None = None) -> None:
    """Bound immutable release storage without ever deleting the active target."""
    if not parent.exists():
        return
    root = parent.resolve()
    protected_resolved = protected.resolve() if protected and protected.exists() else None
    children = sorted(
        (item for item in parent.iterdir() if item.is_dir()),
        key=lambda item: item.stat().st_mtime,
        reverse=True,
    )
    for child in children[max(1, keep) :]:
        resolved = child.resolve()
        if root not in resolved.parents:
            raise RuntimeError(f"refusing to prune release outside {root}: {resolved}")
        if protected_resolved and (
            protected_resolved == resolved or resolved in protected_resolved.parents
        ):
            continue
        shutil.rmtree(resolved)


def prune_old_directories(parent: Path, *, max_age_days: int, protected: Path | None = None) -> None:
    if not parent.exists():
        return
    root = parent.resolve()
    protected_resolved = protected.resolve() if protected and protected.exists() else None
    cutoff = time.time() - max(1, max_age_days) * 86400
    for child in parent.iterdir():
        if not child.is_dir() or child.stat().st_mtime >= cutoff:
            continue
        resolved = child.resolve()
        if root not in resolved.parents:
            raise RuntimeError(f"refusing to prune directory outside {root}: {resolved}")
        if protected_resolved and (resolved == protected_resolved or resolved in protected_resolved.parents):
            continue
        shutil.rmtree(resolved)


def prepare_frontend_workspace(repo: Path, run_dir: Path) -> Path:
    source = repo / "frontend"
    destination = run_dir / "frontend"
    shutil.copytree(
        source,
        destination,
        ignore=shutil.ignore_patterns("node_modules", "dist", "static-api"),
    )
    node_modules = source / "node_modules"
    if not node_modules.exists():
        raise RuntimeError("frontend/node_modules missing; run the release synchronizer first")
    (destination / "node_modules").symlink_to(node_modules, target_is_directory=True)
    return destination


def deploy_pages(
    site_dir: Path,
    *,
    project: str,
    branch: str,
    repo: Path,
    env: dict[str, str],
    log_path: Path,
) -> None:
    if not env.get("CLOUDFLARE_API_TOKEN") or not env.get("CLOUDFLARE_ACCOUNT_ID"):
        raise RuntimeError("Cloudflare credentials are missing from the protected environment file")
    run_command(
        [
            "wrangler",
            "pages",
            "deploy",
            str(site_dir),
            f"--project-name={project}",
            f"--branch={branch}",
            "--commit-dirty=true",
        ],
        cwd=repo,
        env=env,
        log_path=log_path,
    )


def _fetch_bytes(url: str) -> tuple[bytes, str]:
    request = urllib.request.Request(url, headers={"User-Agent": "twn-stock-oci-smoke/1"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return response.read(), str(response.headers.get("Content-Type") or "")


def _fetch_json(url: str) -> dict[str, Any]:
    body, _ = _fetch_bytes(url)
    payload = json.loads(body.decode("utf-8"))
    if not isinstance(payload, dict):
        raise RuntimeError(f"expected object from {url}")
    return payload


def without_cloudflare_credentials(source: dict[str, str]) -> dict[str, str]:
    return {key: value for key, value in source.items() if key not in CLOUDFLARE_ENV_KEYS}


@contextlib.contextmanager
def cloudflare_sanitized_process_environment(
    source: dict[str, str] | None = None,
) -> Iterator[dict[str, str]]:
    """Keep Cloudflare credentials out of Playwright's driver and browser children."""
    browser_env = without_cloudflare_credentials(dict(os.environ if source is None else source))
    previous = {key: os.environ.get(key) for key in CLOUDFLARE_ENV_KEYS}
    for key in CLOUDFLARE_ENV_KEYS:
        os.environ.pop(key, None)
    try:
        yield browser_env
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def build_runtime_environments(
    candidate: Path,
    *,
    source: dict[str, str] | None = None,
) -> tuple[dict[str, str], dict[str, str]]:
    """Separate refresh/build variables from Cloudflare deployment credentials."""
    deploy_env = dict(os.environ if source is None else source)
    work_env = without_cloudflare_credentials(deploy_env)
    work_env.update(
        {
            "DATABASE_URL": f"sqlite:///{candidate}",
            "SCHEDULER_ENABLED": "false",
            "AUTO_BOOTSTRAP_ETF_ON_START": "false",
            "PYTHONUNBUFFERED": "1",
        }
    )
    return work_env, deploy_env


def validate_data_root(root: Path, *, minimum_free_gb: float | None = None) -> dict[str, Any]:
    root = root.resolve()
    if os.name != "nt":
        if not os.path.ismount(root):
            raise RuntimeError(f"persistent data root is not a mount point: {root}")
        if not (root / ".twn-stock-data-volume").is_file():
            raise RuntimeError(f"persistent data-volume sentinel is missing: {root}")
    usage = shutil.disk_usage(root)
    required_gb = minimum_free_gb
    if required_gb is None:
        required_gb = float(os.getenv("TWN_STOCK_MIN_FREE_GB", "8"))
    free_gb = usage.free / (1024**3)
    if free_gb < max(1.0, required_gb):
        raise RuntimeError(
            f"persistent data root has only {free_gb:.2f} GiB free; "
            f"requires {max(1.0, required_gb):.2f} GiB"
        )
    return {
        "path": str(root),
        "free_gb": round(free_gb, 2),
        "total_gb": round(usage.total / (1024**3), 2),
    }


def _manifest_entry_file(entry: Any, *, index: int) -> tuple[str, str]:
    if not isinstance(entry, dict):
        raise RuntimeError(f"manifest URL entry {index} is not an object")
    url = str(entry.get("url") or "")
    filename = str(entry.get("file") or "")
    if not url.startswith("/api/"):
        raise RuntimeError(f"manifest URL entry {index} has an invalid API URL")
    if (
        not filename
        or filename in {".", ".."}
        or "/" in filename
        or "\\" in filename
        or Path(filename).is_absolute()
        or Path(filename).name != filename
        or not filename.endswith(".json")
    ):
        raise RuntimeError(f"manifest URL entry {index} has an unsafe asset file: {filename!r}")
    return url, filename


def _validate_symbol_asset_completeness(
    manifest: dict[str, Any],
    by_url: dict[str, dict[str, Any]],
) -> dict[str, int]:
    exported_stock_count = int(manifest.get("exported_stock_count") or 0)
    market_stock_count = int(manifest.get("market_stock_count") or 0)
    exported_global_count = int(manifest.get("exported_global_stock_count") or 0)
    expected_taiwan_assets = int(manifest.get("expected_taiwan_stock_asset_count") or 0)
    expected_global_assets = int(manifest.get("expected_global_stock_asset_count") or 0)
    if market_stock_count < 1800 or exported_stock_count < market_stock_count:
        raise RuntimeError("manifest Taiwan stock counts are incomplete")
    if expected_taiwan_assets != market_stock_count * 4:
        raise RuntimeError("manifest expected Taiwan asset count is inconsistent")
    if expected_global_assets != exported_global_count * 3:
        raise RuntimeError("manifest expected global asset count is inconsistent")
    if int(manifest.get("required_stock_asset_count") or 0) < 4:
        raise RuntimeError("manifest required-stock asset count is incomplete")

    analysis_symbols: set[str] = set()
    kline_variants: dict[str, set[tuple[str, str]]] = {}
    per_symbol_url_count = 0
    for url in by_url:
        if not url.startswith("/api/stocks/"):
            continue
        per_symbol_url_count += 1
        analysis_match = ANALYSIS_URL_PATTERN.fullmatch(url)
        if analysis_match:
            analysis_symbols.add(analysis_match.group("symbol"))
            continue
        kline_match = KLINE_URL_PATTERN.fullmatch(url)
        if not kline_match:
            raise RuntimeError(f"manifest contains an unknown per-symbol static URL: {url}")
        symbol = kline_match.group("symbol")
        kline_variants.setdefault(symbol, set()).add(
            (kline_match.group("limit"), kline_match.group("tf"))
        )

    if len(analysis_symbols) != exported_stock_count:
        raise RuntimeError(
            "manifest per-symbol analysis count does not match exported_stock_count"
        )
    required_variants = {("360", "D"), ("200", "W"), ("120", "M")}
    for symbol in analysis_symbols:
        if kline_variants.get(symbol, set()) != required_variants:
            raise RuntimeError(f"manifest Taiwan per-symbol assets are incomplete: {symbol}")
    global_symbols = set(kline_variants) - analysis_symbols
    if len(global_symbols) != exported_global_count:
        raise RuntimeError(
            "manifest global K-line symbol count does not match exported_global_stock_count"
        )
    for symbol in global_symbols:
        if kline_variants.get(symbol, set()) != required_variants:
            raise RuntimeError(f"manifest global per-symbol assets are incomplete: {symbol}")

    actual_taiwan_assets = len(analysis_symbols) * 4
    actual_global_assets = len(global_symbols) * 3
    if actual_taiwan_assets < expected_taiwan_assets:
        raise RuntimeError("manifest Taiwan per-symbol asset count is below the declared contract")
    if actual_global_assets < expected_global_assets:
        raise RuntimeError("manifest global per-symbol asset count is below the declared contract")
    if per_symbol_url_count != actual_taiwan_assets + actual_global_assets:
        raise RuntimeError("manifest per-symbol URL count is inconsistent")
    return {
        "taiwan_asset_count": actual_taiwan_assets,
        "global_asset_count": actual_global_assets,
    }


def _validate_local_manifest_files(static_dir: Path, urls: list[Any]) -> int:
    try:
        static_root = static_dir.resolve(strict=True)
    except OSError as exc:
        raise RuntimeError(f"static API directory is missing: {static_dir}") from exc
    seen_files: set[Path] = set()
    for index, entry in enumerate(urls):
        _, filename = _manifest_entry_file(entry, index=index)
        try:
            asset_path = (static_root / filename).resolve(strict=True)
        except OSError as exc:
            raise RuntimeError(f"manifest asset file is missing: {filename}") from exc
        if asset_path.parent != static_root or not asset_path.is_file():
            raise RuntimeError(f"manifest asset escapes static API directory: {filename}")
        if asset_path in seen_files:
            raise RuntimeError(f"manifest reuses an asset file: {filename}")
        seen_files.add(asset_path)
        if asset_path.stat().st_size <= 0:
            raise RuntimeError(f"manifest asset file is empty: {filename}")
        try:
            with asset_path.open("r", encoding="utf-8") as handle:
                json.load(handle)
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"manifest asset file is not valid JSON: {filename}") from exc
    return len(seen_files)


def _validate_site_contract(
    manifest: dict[str, Any],
    load_asset: Callable[[str], dict[str, Any]],
    *,
    expected_session: str | None,
    deployment_kind: str,
    required_stock_id: str,
) -> dict[str, Any]:
    urls = list(manifest.get("urls") or [])
    if int(manifest.get("count") or 0) != len(urls):
        raise RuntimeError("manifest count does not match urls")
    if int(manifest.get("exported_stock_count") or 0) < 1800:
        raise RuntimeError("deployed manifest has fewer than 1,800 Taiwan stocks")
    normalized_entries = [_manifest_entry_file(row, index=index) for index, row in enumerate(urls)]
    by_url = {url: row for (url, _), row in zip(normalized_entries, urls)}
    if len(by_url) != len(urls):
        raise RuntimeError("deployed manifest contains duplicate URLs")
    filenames = [filename for _, filename in normalized_entries]
    if len(set(filenames)) != len(filenames):
        raise RuntimeError("deployed manifest contains duplicate asset files")
    symbol_quality = _validate_symbol_asset_completeness(manifest, by_url)

    for count_key, allowed_key in (
        ("analysis_fallback_count", "analysis_fallback_allowed"),
        ("kline_affected_stock_count", "kline_affected_stock_allowed"),
        ("global_cache_missing_stock_count", "global_cache_missing_stock_allowed"),
        ("global_kline_affected_stock_count", "global_kline_affected_stock_allowed"),
    ):
        if int(manifest.get(count_key) or 0) > int(manifest.get(allowed_key) or 0):
            raise RuntimeError(f"manifest quality gate failed: {count_key}")

    required_kline_sources = (
        {"computed"}
        if deployment_kind == "full"
        else ({"incremental_kline"} if deployment_kind == "kline" else {"computed", "incremental_kline"})
    )
    expected_urls = [
        (f"/api/stocks/{required_stock_id}/kline?limit=360&tf=D", required_kline_sources),
        (f"/api/stocks/{required_stock_id}/kline?limit=200&tf=W", required_kline_sources),
        (f"/api/stocks/{required_stock_id}/kline?limit=120&tf=M", required_kline_sources),
        (f"/api/stocks/{required_stock_id}/analysis", {"computed"}),
    ]
    required_payloads: dict[str, dict[str, Any]] = {}
    for url, allowed_sources in expected_urls:
        entry = by_url.get(url)
        if not entry or entry.get("source") not in allowed_sources or entry.get("empty") or entry.get("error"):
            raise RuntimeError(f"required deployed asset failed manifest gate: {url}")
        payload = load_asset(str(entry.get("file") or ""))
        if not isinstance(payload, dict):
            raise RuntimeError(f"required deployed asset is not a JSON object: {url}")
        if payload.get("_static_export_error"):
            raise RuntimeError(f"required deployed asset is a fallback payload: {url}")
        required_payloads[url] = payload
        if "/kline?" in url:
            bars = list(payload.get("bars") or [])
            if int(payload.get("count") or 0) <= 0 or not bars:
                raise RuntimeError(f"required deployed K-line is empty: {url}")
            latest = bars[-1]
            values = [latest.get(key) for key in ("open", "high", "low", "close")]
            if any(value is None or float(value) <= 0 for value in values):
                raise RuntimeError(f"required deployed K-line has invalid OHLC: {url}")
            if float(latest["high"]) < max(float(latest["open"]), float(latest["close"])):
                raise RuntimeError(f"required deployed K-line has invalid high: {url}")
            if float(latest["low"]) > min(float(latest["open"]), float(latest["close"])):
                raise RuntimeError(f"required deployed K-line has invalid low: {url}")
            if expected_session and str(latest.get("date") or "")[:10] != expected_session:
                raise RuntimeError(f"required deployed K-line is not current for {expected_session}: {url}")

    analysis_url = f"/api/stocks/{required_stock_id}/analysis"
    analysis = required_payloads[analysis_url]
    if str(analysis.get("stock_id") or "") != required_stock_id:
        raise RuntimeError("required analysis stock ID does not match")
    if deployment_kind == "full" and expected_session and str(analysis.get("as_of") or "")[:10] != expected_session:
        raise RuntimeError("required analysis is not current after a full export")

    for url in (
        "/api/health",
        "/api/dashboard",
        "/api/market/supply-chain-map",
        "/api/market/stock-index",
        "/api/market/strategy-lab",
    ):
        entry = by_url.get(url)
        if not entry or entry.get("source") != "computed" or entry.get("empty") or entry.get("error"):
            raise RuntimeError(f"market-wide deployed asset failed manifest gate: {url}")
        payload = load_asset(str(entry.get("file") or ""))
        if not isinstance(payload, dict):
            raise RuntimeError(f"market-wide deployed asset is not a JSON object: {url}")
        if payload.get("_static_export_error"):
            raise RuntimeError(f"market-wide deployed asset is a fallback payload: {url}")

    if int(manifest.get("strategy_lab_family_count") or 0) < 7:
        raise RuntimeError("strategy lab family gate failed")
    if int(manifest.get("strategy_lab_ready_variants") or 0) < 4:
        raise RuntimeError("strategy lab ready-variant gate failed")
    if int(manifest.get("strategy_lab_actionable_long_family_count") or 0) < 1:
        raise RuntimeError("strategy lab actionable-long gate failed")

    recommendations_entry = by_url.get("/api/etf/recommendations")
    toolkit_entry = by_url.get("/api/etf/toolkit")
    for label, entry in (("recommendations", recommendations_entry), ("toolkit", toolkit_entry)):
        if not entry or entry.get("source") != "computed" or entry.get("empty") or entry.get("error"):
            raise RuntimeError(f"ETF {label} failed manifest gate")
    recommendations = load_asset(str(recommendations_entry.get("file") or ""))
    toolkit = load_asset(str(toolkit_entry.get("file") or ""))
    if not isinstance(recommendations, dict) or not isinstance(toolkit, dict):
        raise RuntimeError("ETF recommendations/toolkit assets must be JSON objects")
    if int(recommendations.get("count") or 0) < 20 or len(recommendations.get("items") or []) < 20:
        raise RuntimeError("ETF recommendations contain fewer than 20 items")
    availability = toolkit.get("availability") or {}
    for key in ("performance", "similarity", "dividend_calendar", "retirement_calculator"):
        if availability.get(key) != "ready":
            raise RuntimeError(f"ETF toolkit {key} is not ready")
    if float(availability.get("performance_current_ratio") or 0) < 0.90:
        raise RuntimeError("ETF toolkit current-price ratio is below 90%")
    if int(availability.get("dividend_covered_etf_count") or 0) < int(
        availability.get("dividend_tracked_etf_count") or 0
    ):
        raise RuntimeError("ETF toolkit dividend coverage is incomplete")

    if expected_session:
        if deployment_kind == "full":
            freshness = manifest.get("production_freshness") or {}
            if not freshness.get("ok") or str(freshness.get("target_date") or "")[:10] != expected_session:
                raise RuntimeError("full deployment freshness target does not match the expected session")
        elif deployment_kind in {"kline", "etf"}:
            update = ((manifest.get("incremental_updates") or {}).get(deployment_kind) or {})
            if str(update.get("as_of") or update.get("target_date") or "")[:10] != expected_session:
                raise RuntimeError(f"incremental {deployment_kind} target does not match {expected_session}")
        if deployment_kind in {"full", "etf"}:
            if str(recommendations.get("as_of") or "")[:10] != expected_session:
                raise RuntimeError("ETF recommendations are not current")
            if str(availability.get("performance_expected_date") or "")[:10] != expected_session:
                raise RuntimeError("ETF toolkit expected price date is not current")

    return {
        "exported_stock_count": int(manifest.get("exported_stock_count") or 0),
        "url_count": len(urls),
        "expected_session": expected_session,
        "deployment_kind": deployment_kind,
        "recommendation_count": int(recommendations.get("count") or 0),
        **symbol_quality,
    }


def validate_site_directory(
    site_dir: Path,
    *,
    expected_session: str | None,
    deployment_kind: str,
    required_stock_id: str = "8358",
) -> dict[str, Any]:
    try:
        site_root = site_dir.resolve(strict=True)
    except OSError as exc:
        raise RuntimeError(f"site directory is missing: {site_dir}") from exc
    if not site_root.is_dir():
        raise RuntimeError(f"site path is not a directory: {site_dir}")
    static_path = site_root / "static-api"
    if static_path.is_symlink():
        raise RuntimeError("static API directory may not be a symlink")
    try:
        static_dir = static_path.resolve(strict=True)
    except OSError as exc:
        raise RuntimeError(f"static API directory is missing: {static_path}") from exc
    if static_dir != static_path or static_dir.parent != site_root or not static_dir.is_dir():
        raise RuntimeError("static API directory escapes the resolved site root")
    manifest_path = static_dir / "_manifest.json"
    if manifest_path.is_symlink():
        raise RuntimeError("static API manifest may not be a symlink")
    try:
        resolved_manifest = manifest_path.resolve(strict=True)
    except OSError as exc:
        raise RuntimeError(f"static API manifest is missing: {manifest_path}") from exc
    if resolved_manifest != manifest_path or resolved_manifest.parent != static_dir:
        raise RuntimeError("static API manifest escapes the static API directory")
    manifest = read_json(resolved_manifest)
    urls = list(manifest.get("urls") or [])
    local_asset_file_count = _validate_local_manifest_files(static_dir, urls)
    result = _validate_site_contract(
        manifest,
        lambda filename: read_json(static_dir / filename),
        expected_session=expected_session,
        deployment_kind=deployment_kind,
        required_stock_id=required_stock_id,
    )
    result["local_asset_file_count"] = local_asset_file_count
    return result


def smoke_pages(
    base_url: str,
    *,
    expected_session: str | None = None,
    expected_manifest_sha256: str | None = None,
    deployment_kind: str = "full",
    required_stock_id: str = "8358",
    attempts: int = 6,
) -> dict[str, Any]:
    base = base_url.rstrip("/")
    last_error: Exception | None = None
    for attempt in range(1, max(1, attempts) + 1):
        try:
            cache_buster = int(time.time())
            index_body, index_type = _fetch_bytes(f"{base}/?oci_smoke={cache_buster}")
            index_text = index_body.decode("utf-8", errors="replace")
            if "text/html" not in index_type.lower() or 'id="app"' not in index_text:
                raise RuntimeError("deployed homepage is not the expected SPA shell")
            for route in (f"/chart?stock_id={required_stock_id}&auto=1", "/etf-flow"):
                body, content_type = _fetch_bytes(f"{base}{route}{'&' if '?' in route else '?'}oci_smoke={cache_buster}")
                if "text/html" not in content_type.lower() or 'id="app"' not in body.decode("utf-8", errors="replace"):
                    raise RuntimeError(f"deployed SPA route did not return the application shell: {route}")
            asset_paths = set(re.findall(r'(?:src|href)="(/assets/[^"]+)"', index_text))
            if not asset_paths:
                raise RuntimeError("deployed homepage references no hashed assets")
            for asset_path in sorted(asset_paths):
                body, _ = _fetch_bytes(f"{base}{asset_path}")
                if not body:
                    raise RuntimeError(f"deployed hashed asset is empty: {asset_path}")

            manifest_body, _ = _fetch_bytes(f"{base}/static-api/_manifest.json?oci_smoke={cache_buster}")
            if expected_manifest_sha256 and hashlib.sha256(manifest_body).hexdigest() != expected_manifest_sha256:
                raise RuntimeError("deployed manifest bytes do not match the candidate snapshot")
            manifest = json.loads(manifest_body.decode("utf-8"))
            contract = _validate_site_contract(
                manifest,
                lambda filename: _fetch_json(f"{base}/static-api/{filename}?oci_smoke={cache_buster}"),
                expected_session=expected_session,
                deployment_kind=deployment_kind,
                required_stock_id=required_stock_id,
            )
            return {"ok": True, "base_url": base, "attempt": attempt, **contract}
        except (OSError, KeyError, ValueError, RuntimeError, urllib.error.URLError) as exc:
            last_error = exc
            if attempt < attempts:
                time.sleep(10)
    raise RuntimeError(f"Cloudflare smoke test failed after {attempts} attempts: {last_error}")


def browser_smoke_pages(
    base_url: str,
    *,
    required_stock_id: str = "8358",
    process_env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Render the three critical SPA routes in a real headless Chromium."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:  # pragma: no cover - production dependency gate
        raise RuntimeError("Playwright is unavailable for the browser smoke test") from exc

    base = base_url.rstrip("/")
    with cloudflare_sanitized_process_environment(process_env) as browser_env:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, env=browser_env)
            page = browser.new_page(viewport={"width": 1440, "height": 1000})
            try:
                page.goto(f"{base}/?oci_browser_smoke={int(time.time())}", wait_until="domcontentloaded", timeout=90000)
                page.get_by_text("先看資金，再找機會", exact=True).wait_for(timeout=60000)
                if page.get_by_text("首頁資料載入失敗", exact=False).count():
                    raise RuntimeError("homepage rendered its data-load failure state")

                page.goto(
                    f"{base}/chart?stock_id={required_stock_id}&auto=1&oci_browser_smoke={int(time.time())}",
                    wait_until="domcontentloaded",
                    timeout=90000,
                )
                page.locator("h2", has_text=f"（{required_stock_id}）").wait_for(timeout=60000)
                page.locator("canvas").first.wait_for(state="attached", timeout=60000)
                chart_canvas_count = page.locator("canvas").count()
                if page.locator(".data-note.error").count():
                    messages = page.locator(".data-note.error").all_inner_texts()
                    raise RuntimeError(f"chart rendered an analysis error: {messages[:3]}")

                page.goto(f"{base}/etf-flow?oci_browser_smoke={int(time.time())}", wait_until="domcontentloaded", timeout=90000)
                page.get_by_text("ETF 探索工作台", exact=True).first.wait_for(timeout=60000)
                body_text = page.locator("body").inner_text(timeout=30000)
                for expected_text in ("盤面", "績效", "配息", "退休"):
                    if expected_text not in body_text:
                        raise RuntimeError(f"ETF workbench is missing rendered section text: {expected_text}")
                if page.locator(".error").count():
                    errors = [text for text in page.locator(".error").all_inner_texts() if text.strip()]
                    if errors:
                        raise RuntimeError(f"ETF workbench rendered errors: {errors[:3]}")
                return {
                    "ok": True,
                    "base_url": base,
                    "chart_canvas_count": chart_canvas_count,
                    "checked_routes": ["/", f"/chart?stock_id={required_stock_id}&auto=1", "/etf-flow"],
                }
            finally:
                browser.close()


def deploy_candidate_with_rollback(
    site_candidate: Path,
    previous_site: Path,
    *,
    project: str,
    branch: str,
    base_url: str,
    repo: Path,
    env: dict[str, str],
    run_dir: Path,
    expected_session: str | None,
    expected_manifest_sha256: str | None,
    deployment_kind: str,
    record: dict[str, Any],
) -> None:
    """Deploy a candidate and restore the prior snapshot after any indeterminate attempt."""
    if not env.get("CLOUDFLARE_API_TOKEN") or not env.get("CLOUDFLARE_ACCOUNT_ID"):
        raise RuntimeError("Cloudflare credentials are missing from the protected environment file")
    try:
        rollback_site = previous_site.resolve(strict=True)
    except OSError as exc:
        raise RuntimeError(f"rollback site authority is missing: {previous_site}") from exc
    if not rollback_site.is_dir():
        raise RuntimeError(f"rollback site authority is not a directory: {rollback_site}")
    rollback_contract = validate_site_directory(
        rollback_site,
        expected_session=None,
        deployment_kind="rollback",
    )
    rollback_manifest = rollback_site / "static-api" / "_manifest.json"
    rollback_sha256 = hashlib.sha256(rollback_manifest.read_bytes()).hexdigest()
    record["rollback_authority"] = {
        "site": str(rollback_site),
        "manifest_sha256": rollback_sha256,
        "contract": rollback_contract,
    }
    deploy_attempted = False
    try:
        # Wrangler can create a deployment and still return non-zero if its
        # final API/network step fails.  From this point onward the remote
        # state is indeterminate, so every exception must attempt rollback.
        deploy_attempted = True
        deploy_pages(
            site_candidate,
            project=project,
            branch=branch,
            repo=repo,
            env=env,
            log_path=run_dir / "cloudflare-deploy.log",
        )
        record["smoke"] = smoke_pages(
            base_url,
            expected_session=expected_session,
            expected_manifest_sha256=expected_manifest_sha256,
            deployment_kind=deployment_kind,
        )
        if env.get("TWN_STOCK_BROWSER_SMOKE", "true").strip().lower() not in {
            "0",
            "false",
            "no",
        }:
            record["browser_smoke"] = browser_smoke_pages(base_url, process_env=env)
    except Exception as deploy_error:
        if deploy_attempted:
            try:
                deploy_pages(
                    rollback_site,
                    project=project,
                    branch=branch,
                    repo=repo,
                    env=env,
                    log_path=run_dir / "cloudflare-rollback.log",
                )
                rollback_smoke = smoke_pages(
                    base_url,
                    expected_manifest_sha256=rollback_sha256,
                    deployment_kind="rollback",
                )
                record["cloudflare_rollback"] = {
                    "status": "success",
                    "smoke": rollback_smoke,
                }
            except Exception as rollback_error:
                record["cloudflare_rollback"] = {
                    "status": "failed",
                    "error": str(rollback_error)[:2000],
                }
                raise RuntimeError(
                    f"candidate deployment failed ({deploy_error}); "
                    f"automatic rollback also failed ({rollback_error})"
                ) from rollback_error
        raise


def stage_command(stage: str, python: str, run_dir: Path) -> tuple[list[str], Path | None]:
    report = run_dir / f"{stage}.json"
    if stage == "market-close":
        return [python, "scripts/refresh_daily_stage.py", "--stage", "market-close", "--output", str(report)], report
    if stage == "mainforce":
        return [
            python,
            "scripts/refresh_daily_stage.py",
            "--stage", "mainforce",
            "--attempts", "2",
            "--retry-seconds", "600",
            "--output", str(report),
        ], report
    if stage == "etf":
        return [
            python,
            "scripts/refresh_etf_stage.py",
            "--passive-limit", "30",
            "--max-workers", "4",
            "--min-loaded-ratio", "0.80",
            "--output", str(report),
        ], report
    if stage == "kline-backfill":
        return [python, "scripts/backfill_kline_history.py", "--limit", "240", "--target-bars", "2520", "--years", "10"], None
    if stage == "mainforce-backfill":
        limit = "240" if datetime.now().weekday() == 6 else "60"
        return [python, "scripts/backfill_mainforce.py", "--limit", limit, "--history-days", "60", "--min-days", "60"], None
    raise ValueError(f"unsupported stage: {stage}")


def run_pipeline(args: argparse.Namespace) -> int:
    root = args.root.resolve()
    repo = args.repo.resolve()
    storage_before = validate_data_root(root)
    run_id = f"{datetime.now().strftime('%Y%m%dT%H%M%S')}-{args.stage}-{os.getpid()}"
    run_dir = root / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=False)
    record: dict[str, Any] = {
        "run_id": run_id,
        "stage": args.stage,
        "started_at": utc_now(),
        "status": "running",
        "publish_target": args.publish,
        "database_promoted": False,
        "site_promoted": False,
        "storage_before": storage_before,
    }
    record_state(root, record)
    candidate: Path | None = None
    site_candidate: Path | None = None
    try:
        db_authority = root / "db" / "current" / "chip_strategy.db"
        candidate = root / "db" / "releases" / run_id / "chip_strategy.db"
        sqlite_backup(db_authority, candidate)
        env, deploy_env = build_runtime_environments(candidate)
        python = str(args.python.resolve())
        report_path: Path | None = None
        deployment_kind = "full" if args.stage == "full" else args.stage
        expected_session: str | None = None

        if args.stage == "full":
            frontend = prepare_frontend_workspace(repo, run_dir)
            run_command(
                [
                    python,
                    "scripts/export_static_api.py",
                    "--refresh-mode", args.refresh_mode,
                    "--out", str(frontend / "public" / "static-api"),
                    "--min-stock-count", "1800",
                    "--required-stock-id", "8358",
                    "--require-production-freshness",
                    "--stock-workers", "1",
                ],
                cwd=repo,
                env=env,
                log_path=run_dir / "full-export.log",
            )
            run_command(
                ["npm", "run", "build"],
                cwd=frontend,
                env={**env, "VITE_STATIC_API": "true"},
                log_path=run_dir / "frontend-build.log",
            )
            site_candidate = frontend / "dist"
            full_manifest = read_json(site_candidate / "static-api" / "_manifest.json")
            expected_session = str(
                ((full_manifest.get("production_freshness") or {}).get("target_date"))
                or full_manifest.get("as_of")
                or ""
            )[:10] or None
        else:
            command, report_path = stage_command(args.stage, python, run_dir)
            code = run_command(
                command,
                cwd=repo,
                env=env,
                log_path=run_dir / f"{args.stage}.log",
                allow_failure=args.stage == "etf",
            )
            if report_path and report_path.exists():
                stage_report = read_json(report_path)
                record["stage_report"] = stage_report
                expected_session = str(stage_report.get("target_date") or "")[:10] or None
            if args.stage == "etf" and report_path:
                etf_report = record.get("stage_report") or read_json(report_path)
                record["etf_persistence"] = etf_report.get("persistence_class", "reject")
                if code and etf_report.get("persistence_class") != "cacheable_partial":
                    raise RuntimeError("ETF refresh failed with a non-persistable candidate")
                if etf_report.get("persistence_class") == "cacheable_partial":
                    validate_database(candidate)
                    atomic_symlink(candidate.parent, root / "db" / "current")
                    record.update(status="cacheable_partial", database_promoted=True)
                    return 0

            if args.stage in {"market-close", "etf"}:
                deployment_kind = "kline" if args.stage == "market-close" else "etf"
                site_candidate = root / "site" / "releases" / run_id / "dist"
                clone_site(root / "site" / "current", site_candidate)
                run_command(
                    [
                        python,
                        "scripts/export_incremental_static.py",
                        "--kind", "kline" if args.stage == "market-close" else "etf",
                        "--site-dir", str(site_candidate),
                        "--min-stock-count", "1800",
                        "--required-stock-id", "8358",
                    ],
                    cwd=repo,
                    env=env,
                    log_path=run_dir / "incremental-export.log",
                )

        manifest_sha256: str | None = None
        if site_candidate is not None:
            local_contract = validate_site_directory(
                site_candidate,
                expected_session=expected_session,
                deployment_kind=deployment_kind,
            )
            manifest_path = site_candidate / "static-api" / "_manifest.json"
            manifest_sha256 = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
            record["site_contract"] = local_contract
            record["candidate_manifest_sha256"] = manifest_sha256
            record["expected_session"] = expected_session

        validate_database(candidate)
        atomic_symlink(candidate.parent, root / "db" / "current")
        record["database_promoted"] = True

        if site_candidate is not None and args.publish != "none":
            branch = "main" if args.publish == "production" else args.shadow_branch
            base_url = args.production_url if args.publish == "production" else args.shadow_url
            previous_site = root / "site" / "current"
            deploy_candidate_with_rollback(
                site_candidate,
                previous_site,
                project=args.cloudflare_project,
                branch=branch,
                base_url=base_url,
                repo=repo,
                env=deploy_env,
                run_dir=run_dir,
                expected_session=expected_session,
                expected_manifest_sha256=manifest_sha256,
                deployment_kind=deployment_kind,
                record=record,
            )
            # A smoke-tested shadow snapshot is also a valid local base for the
            # next incremental shadow run.  This does not alter the production
            # Pages branch; it only advances the host's independent site authority.
            final_site = root / "site" / "releases" / run_id / "dist"
            if site_candidate != final_site:
                final_site.parent.mkdir(parents=True, exist_ok=False)
                shutil.copytree(site_candidate, final_site)
            atomic_symlink(final_site, root / "site" / "current")
            record["site_promoted"] = True

        record["status"] = "success"
        prune_releases(
            root / "db" / "releases",
            keep=14,
            protected=root / "db" / "current",
        )
        prune_releases(
            root / "site" / "releases",
            keep=5,
            protected=root / "site" / "current",
        )
        return 0
    except Exception as exc:
        record["status"] = "failed"
        record["error"] = str(exc)[:2000]
        print(f"ERROR: {exc}", file=sys.stderr, flush=True)
        return 1
    finally:
        if candidate is not None and not record.get("database_promoted"):
            candidate_parent = candidate.parent
            with contextlib.suppress(OSError):
                if candidate_parent.exists():
                    shutil.rmtree(candidate_parent)
        if site_candidate is not None and not record.get("site_promoted"):
            site_release = root / "site" / "releases" / run_id
            with contextlib.suppress(OSError):
                if site_release.exists():
                    shutil.rmtree(site_release)
        with contextlib.suppress(OSError):
            frontend_workspace = run_dir / "frontend"
            if frontend_workspace.exists():
                shutil.rmtree(frontend_workspace)
        record["finished_at"] = utc_now()
        record_state(root, record)
        (run_dir / "result.json").write_text(
            json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        with contextlib.suppress(OSError):
            prune_old_directories(root / "runs", max_age_days=30, protected=run_dir)


def verify_authority(args: argparse.Namespace) -> int:
    root = args.root.resolve()
    storage = validate_data_root(root)
    db_path = root / "db" / "current" / "chip_strategy.db"
    validate_database(db_path)
    site = root / "site" / "current"
    if not site.is_dir():
        raise RuntimeError(f"site authority is missing or broken: {site}")
    manifest_path = site / "static-api" / "_manifest.json"
    if not manifest_path.is_file():
        raise RuntimeError(f"site authority manifest is missing: {manifest_path}")
    manifest = read_json(manifest_path)
    site_contract = validate_site_directory(
        site,
        expected_session=None,
        deployment_kind="rollback",
    )
    manifest_sha256 = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    report = {
        "status": "success",
        "checked_at": utc_now(),
        "database": str(db_path.resolve()),
        "site": str(site.resolve()),
        "exported_stock_count": int(manifest.get("exported_stock_count") or 0),
        "storage": storage,
        "site_contract": site_contract,
        "manifest_sha256": manifest_sha256,
    }
    if report["exported_stock_count"] < 1800:
        raise RuntimeError("site authority does not satisfy the 1,800-stock manifest gate")
    required_stage = args.required_stage
    if required_stage == "auto":
        hour = datetime.now(ZoneInfo("Asia/Taipei")).hour
        if hour < 16:
            required_stage = "market-close"
        elif hour < 18:
            required_stage = "mainforce"
        elif hour < 23:
            required_stage = "full"
        else:
            required_stage = "etf"
    if required_stage != "none":
        today = datetime.now(ZoneInfo("Asia/Taipei")).date()
        state_path = root / "state" / "ops.db"
        with contextlib.closing(sqlite3.connect(state_path)) as db:
            rows = db.execute(
                """
                SELECT run_id,finished_at,status,database_promoted,site_promoted,report_json
                FROM pipeline_runs WHERE stage=? ORDER BY finished_at DESC
                """,
                (required_stage,),
            ).fetchall()
        matching: list[dict[str, Any]] = []
        site_stage = required_stage in {"market-close", "full", "etf"}
        current_db_release = db_path.resolve().parent.name
        for run_id, finished_at, status, database_promoted, site_promoted, report_json in rows:
            if not finished_at:
                continue
            finished = datetime.fromisoformat(str(finished_at).replace("Z", "+00:00"))
            if (
                finished.astimezone(ZoneInfo("Asia/Taipei")).date() != today
                or status != "success"
                or not database_promoted
            ):
                continue
            try:
                run_report = json.loads(str(report_json or "{}"))
            except json.JSONDecodeError:
                continue
            if site_stage:
                if (
                    not site_promoted
                    or str(run_report.get("candidate_manifest_sha256") or "")
                    != manifest_sha256
                ):
                    continue
            elif required_stage == "mainforce" and current_db_release != str(run_id):
                continue
            matching.append(
                {
                    "run_id": str(run_id),
                    "finished_at": str(finished_at),
                }
            )
        if not matching:
            raise RuntimeError(
                f"no successful promoted {required_stage} pipeline run matches the current authority for {today}"
            )
        report["required_stage"] = required_stage
        report["required_stage_run_id"] = matching[0]["run_id"]
        report["required_stage_finished_at"] = matching[0]["finished_at"]
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Persistent OCI production pipeline")
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--repo", type=Path, default=Path(os.getenv("TWN_STOCK_REPO", "/opt/twn-stock/current")))
    parser.add_argument("--python", type=Path, default=Path(os.getenv("TWN_STOCK_PYTHON", "/opt/twn-stock/runtime/venv/bin/python")))
    subparsers = parser.add_subparsers(dest="command", required=True)
    run = subparsers.add_parser("run")
    run.add_argument("stage", choices=["market-close", "mainforce", "full", "etf", "kline-backfill", "mainforce-backfill"])
    run.add_argument("--publish", choices=["none", "shadow", "production"], default=os.getenv("TWN_STOCK_PUBLISH", "shadow"))
    run.add_argument("--refresh-mode", choices=["daily", "full", "bootstrap", "warm"], default="daily")
    run.add_argument("--cloudflare-project", default=os.getenv("CLOUDFLARE_PAGES_PROJECT", "twn-stock-market-analysis"))
    run.add_argument("--shadow-branch", default=os.getenv("CLOUDFLARE_SHADOW_BRANCH", "oracle-shadow"))
    run.add_argument("--shadow-url", default=os.getenv("CLOUDFLARE_SHADOW_URL", "https://oracle-shadow.twn-stock-market-analysis.pages.dev"))
    run.add_argument("--production-url", default=os.getenv("CLOUDFLARE_PRODUCTION_URL", "https://twn-stock-market-analysis.pages.dev"))
    verify = subparsers.add_parser("verify")
    verify.add_argument(
        "--required-stage",
        choices=["auto", "none", "market-close", "mainforce", "full", "etf"],
        default="none",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    root = args.root.resolve()
    # Validate the mount before exclusive_lock creates/opens anything below it;
    # otherwise an unmounted /srv path could receive state on the boot disk.
    validate_data_root(root)
    with exclusive_lock(root / "state" / "pipeline.lock"):
        if args.command == "run":
            return run_pipeline(args)
        return verify_authority(args)


if __name__ == "__main__":
    raise SystemExit(main())
