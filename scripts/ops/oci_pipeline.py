#!/usr/bin/env python3
"""Run the production refresh pipeline on one persistent OCI host.

Every mutating stage works on a SQLite online-backup candidate.  A validated
candidate becomes the database authority via an atomic symlink replacement;
the Pages snapshot has its own, later promotion point after deploy and smoke.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from zoneinfo import ZoneInfo


DEFAULT_ROOT = Path(os.getenv("TWN_STOCK_DATA_ROOT", "/srv/twn-stock"))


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


def _fetch_json(url: str) -> dict[str, Any]:
    request = urllib.request.Request(url, headers={"User-Agent": "twn-stock-oci-smoke/1"})
    with urllib.request.urlopen(request, timeout=30) as response:
        payload = json.loads(response.read().decode("utf-8"))
    if not isinstance(payload, dict):
        raise RuntimeError(f"expected object from {url}")
    return payload


def smoke_pages(base_url: str, *, required_stock_id: str = "8358", attempts: int = 6) -> dict[str, Any]:
    base = base_url.rstrip("/")
    last_error: Exception | None = None
    for attempt in range(1, max(1, attempts) + 1):
        try:
            manifest = _fetch_json(f"{base}/static-api/_manifest.json")
            if int(manifest.get("exported_stock_count") or 0) < 1800:
                raise RuntimeError("deployed manifest has fewer than 1,800 Taiwan stocks")
            expected_urls = [
                f"/api/stocks/{required_stock_id}/kline?limit=360&tf=D",
                f"/api/stocks/{required_stock_id}/kline?limit=200&tf=W",
                f"/api/stocks/{required_stock_id}/kline?limit=120&tf=M",
                f"/api/stocks/{required_stock_id}/analysis",
            ]
            entries = {str(row.get("url")): row for row in manifest.get("urls") or []}
            for url in expected_urls:
                entry = entries.get(url)
                if not entry or entry.get("source") != "computed" or entry.get("empty"):
                    raise RuntimeError(f"required deployed asset failed manifest gate: {url}")
                payload = _fetch_json(f"{base}/static-api/{entry['file']}")
                if "/kline?" in url and (int(payload.get("count") or 0) <= 0 or not payload.get("bars")):
                    raise RuntimeError(f"required deployed K-line is empty: {url}")
            return {"ok": True, "base_url": base, "attempt": attempt}
        except (OSError, KeyError, ValueError, RuntimeError, urllib.error.URLError) as exc:
            last_error = exc
            if attempt < attempts:
                time.sleep(10)
    raise RuntimeError(f"Cloudflare smoke test failed after {attempts} attempts: {last_error}")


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
    }
    record_state(root, record)
    try:
        db_authority = root / "db" / "current" / "chip_strategy.db"
        candidate = root / "db" / "releases" / run_id / "chip_strategy.db"
        sqlite_backup(db_authority, candidate)
        env = dict(os.environ)
        env.update(
            {
                "DATABASE_URL": f"sqlite:///{candidate}",
                "SCHEDULER_ENABLED": "false",
                "AUTO_BOOTSTRAP_ETF_ON_START": "false",
                "PYTHONUNBUFFERED": "1",
            }
        )
        python = str(args.python.resolve())
        site_candidate: Path | None = None
        report_path: Path | None = None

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
        else:
            command, report_path = stage_command(args.stage, python, run_dir)
            code = run_command(
                command,
                cwd=repo,
                env=env,
                log_path=run_dir / f"{args.stage}.log",
                allow_failure=args.stage == "etf",
            )
            if args.stage == "etf" and report_path:
                etf_report = read_json(report_path)
                record["etf_persistence"] = etf_report.get("persistence_class", "reject")
                if code and etf_report.get("persistence_class") != "cacheable_partial":
                    raise RuntimeError("ETF refresh failed with a non-persistable candidate")
                if etf_report.get("persistence_class") == "cacheable_partial":
                    validate_database(candidate)
                    atomic_symlink(candidate.parent, root / "db" / "current")
                    record.update(status="cacheable_partial", database_promoted=True)
                    return 0

            if args.stage in {"market-close", "etf"}:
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

        validate_database(candidate)
        atomic_symlink(candidate.parent, root / "db" / "current")
        record["database_promoted"] = True

        if site_candidate is not None and args.publish != "none":
            branch = "main" if args.publish == "production" else args.shadow_branch
            deploy_pages(
                site_candidate,
                project=args.cloudflare_project,
                branch=branch,
                repo=repo,
                env=env,
                log_path=run_dir / "cloudflare-deploy.log",
            )
            base_url = args.production_url if args.publish == "production" else args.shadow_url
            record["smoke"] = smoke_pages(base_url)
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
        record["finished_at"] = utc_now()
        record_state(root, record)
        (run_dir / "result.json").write_text(
            json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8"
        )


def verify_authority(args: argparse.Namespace) -> int:
    root = args.root.resolve()
    db_path = root / "db" / "current" / "chip_strategy.db"
    validate_database(db_path)
    site = root / "site" / "current"
    manifest = read_json(site / "static-api" / "_manifest.json") if site.exists() else {}
    report = {
        "status": "success",
        "checked_at": utc_now(),
        "database": str(db_path.resolve()),
        "site": str(site.resolve()) if site.exists() else None,
        "exported_stock_count": int(manifest.get("exported_stock_count") or 0),
    }
    if site.exists() and report["exported_stock_count"] < 1800:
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
                "SELECT finished_at,status FROM pipeline_runs WHERE stage=? ORDER BY finished_at DESC",
                (required_stage,),
            ).fetchall()
        matching = []
        for finished_at, status in rows:
            if not finished_at:
                continue
            finished = datetime.fromisoformat(str(finished_at).replace("Z", "+00:00"))
            if finished.astimezone(ZoneInfo("Asia/Taipei")).date() == today and status == "success":
                matching.append(finished_at)
        if not matching:
            raise RuntimeError(f"no successful {required_stage} pipeline run was recorded for {today}")
        report["required_stage"] = required_stage
        report["required_stage_finished_at"] = matching[0]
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
    with exclusive_lock(args.root / "state" / "pipeline.lock"):
        if args.command == "run":
            return run_pipeline(args)
        return verify_authority(args)


if __name__ == "__main__":
    raise SystemExit(main())
