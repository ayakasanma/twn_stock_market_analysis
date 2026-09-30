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
import math
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator
from zoneinfo import ZoneInfo

if __package__:
    from scripts.ops.mainforce_window import (
        MainforceWindowError,
        SUPERVISOR_PID_ENV,
        is_mainforce_window_child,
        supervise_mainforce,
    )
else:
    from mainforce_window import (  # type: ignore[no-redef]
        MainforceWindowError,
        SUPERVISOR_PID_ENV,
        is_mainforce_window_child,
        supervise_mainforce,
    )


DEFAULT_ROOT = Path(os.getenv("TWN_STOCK_DATA_ROOT", "/srv/twn-stock"))
CLOUDFLARE_ENV_KEYS = frozenset({"CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID"})
KLINE_URL_PATTERN = re.compile(
    r"^/api/stocks/(?P<symbol>[^/?]+)/kline\?limit=(?P<limit>360|200|120)&tf=(?P<tf>D|W|M)$"
)
ANALYSIS_URL_PATTERN = re.compile(r"^/api/stocks/(?P<symbol>[^/?]+)/analysis$")
EXPECTED_STRATEGY_FAMILY_IDS = (
    "annual_high_proximity",
    "boll_squeeze",
    "breakout",
    "distribution_warning",
    "floor_reversal",
    "ma20_pullback",
    "persistent_momentum",
    "signed_volume_continuation",
    "trend_filtered_reversion",
)
LEGACY_STRATEGY_FAMILY_IDS = tuple(
    family for family in EXPECTED_STRATEGY_FAMILY_IDS
    if family not in {"annual_high_proximity", "trend_filtered_reversion"}
)
LEGACY_STRATEGY_MODEL_VERSION = "warrant-brother-open-data-v7"
LEGACY_STRATEGY_MODEL_VERSIONS = (
    LEGACY_STRATEGY_MODEL_VERSION,
    "warrant-brother-open-data-v8",
)
EXPECTED_STRATEGY_MODEL_VERSION = "open-data-strategy-research-v9"
CUTOVER_QUIESCENT_TIMERS = (
    "twn-stock-market-close.timer",
    "twn-stock-mainforce.timer",
    "twn-stock-full.timer",
    "twn-stock-etf.timer",
    "twn-stock-kline-backfill.timer",
    "twn-stock-mainforce-backfill.timer",
    "twn-stock-verify.timer",
    "twn-stock-backup.timer",
    "twn-stock-release-sync.timer",
)
CUTOVER_QUIESCENT_SERVICES = (
    "twn-stock@market-close.service",
    "twn-stock@mainforce.service",
    "twn-stock@full.service",
    "twn-stock@etf.service",
    "twn-stock@kline-backfill.service",
    "twn-stock@mainforce-backfill.service",
    "twn-stock@verify.service",
    "twn-stock-backup.service",
    "twn-stock-release-sync.service",
)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_integer(path: Path) -> int | None:
    try:
        value = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not value or value == "max":
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _read_counter_file(path: Path) -> dict[str, int]:
    counters: dict[str, int] = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return counters
    for line in lines:
        key, separator, raw = line.strip().partition(" ")
        if not separator:
            continue
        try:
            counters[key] = int(raw)
        except ValueError:
            continue
    return counters


def _read_supervisor_peak_rss(proc_root: Path) -> tuple[int | None, str | None]:
    """Read the live outer mainforce supervisor's kernel RSS high-water mark.

    ``RUSAGE_CHILDREN`` in the coordinator cannot include its parent.  The
    supervisor therefore passes its PID, but that value is accepted only when
    it is the coordinator's current kernel parent and the matching ``/proc``
    status contains one bounded, positive ``VmHWM`` value in kB.  A malformed
    or stale identity is returned as an error so the Cloud Run process-only
    fallback remains unavailable instead of silently under-counting memory.
    """

    raw_pid = os.getenv(SUPERVISOR_PID_ENV)
    if raw_pid is None:
        return None, None
    if not re.fullmatch(r"[1-9][0-9]{0,9}", raw_pid):
        return None, "mainforce supervisor PID is malformed"
    supervisor_pid = int(raw_pid)
    if not is_mainforce_window_child():
        return None, "mainforce supervisor PID is present outside a supervised child"
    if supervisor_pid != os.getppid():
        return None, "mainforce supervisor PID does not match the live parent"

    status_path = proc_root / raw_pid / "status"
    try:
        with status_path.open("r", encoding="utf-8") as handle:
            raw_status = handle.read(64 * 1024 + 1)
    except OSError as exc:
        return None, f"cannot read mainforce supervisor status: {exc}"
    if len(raw_status) > 64 * 1024:
        return None, "mainforce supervisor status exceeds the bounded size"

    observed_pids: list[int] = []
    observed_peaks: list[int] = []
    for line in raw_status.splitlines():
        pid_match = re.fullmatch(r"Pid:\s+([0-9]+)", line.strip())
        if pid_match:
            observed_pids.append(int(pid_match.group(1)))
            continue
        peak_match = re.fullmatch(r"VmHWM:\s+([0-9]+)\s+kB", line.strip())
        if peak_match:
            observed_peaks.append(int(peak_match.group(1)) * 1024)
    if observed_pids != [supervisor_pid]:
        return None, "mainforce supervisor status PID is missing or inconsistent"
    if len(observed_peaks) != 1 or observed_peaks[0] <= 0:
        return None, "mainforce supervisor VmHWM is missing or invalid"
    return observed_peaks[0], None


def capture_resource_usage(
    *,
    proc_root: Path = Path("/proc"),
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    terminal_success: bool | None = None,
) -> dict[str, Any]:
    """Capture unit-wide cgroup-v2 peaks plus process CPU/RSS fallback evidence.

    systemd gives every pipeline invocation a fresh cgroup, so ``memory.peak``
    and ``memory.events`` cover the exporter, Wrangler and Chromium children as
    well as this coordinator.  A process-only fallback is recorded for local
    diagnostics, but the shadow acceptance gate deliberately requires cgroup
    evidence before approving the 6 GB acquisition fallback for production.
    Cloud Run does not expose ``memory.peak`` at the container cgroup root, so
    terminal-success jobs may instead record a deliberately conservative
    parent-plus-waited-child maxRSS upper bound.  A supervised mainforce child
    also adds its identity-checked live parent's kernel VmHWM.  That fallback
    is unavailable outside an authenticated Cloud Run runtime environment,
    when host swap is nonzero, or when required supervisor evidence is invalid.
    """
    report: dict[str, Any] = {
        "checked_at": utc_now(),
        "available": False,
        "scope": "unavailable",
        "host_cpu_count": os.cpu_count(),
    }

    meminfo: dict[str, int] = {}
    try:
        for line in (proc_root / "meminfo").read_text(encoding="utf-8").splitlines():
            key, separator, raw = line.partition(":")
            if not separator:
                continue
            token = raw.strip().split()[0]
            meminfo[key] = int(token) * 1024
    except (OSError, IndexError, ValueError):
        meminfo = {}
    host_memory_bytes = meminfo.get("MemTotal")
    if host_memory_bytes:
        report["host_memory_bytes"] = host_memory_bytes
    if meminfo.get("SwapTotal") is not None:
        report["host_swap_bytes"] = meminfo.get("SwapTotal", 0)

    try:
        import resource

        self_usage = resource.getrusage(resource.RUSAGE_SELF)
        child_usage = resource.getrusage(resource.RUSAGE_CHILDREN)
        rss_multiplier = 1 if sys.platform == "darwin" else 1024
        report["process"] = {
            "cpu_user_seconds": round(self_usage.ru_utime + child_usage.ru_utime, 3),
            "cpu_system_seconds": round(self_usage.ru_stime + child_usage.ru_stime, 3),
            "self_peak_rss_bytes": int(self_usage.ru_maxrss * rss_multiplier),
            "child_peak_rss_bytes": int(child_usage.ru_maxrss * rss_multiplier),
        }
    except (ImportError, OSError, ValueError):  # pragma: no cover - platform fallback
        report["process"] = {"available": False}

    supervisor_peak, supervisor_error = _read_supervisor_peak_rss(proc_root)
    if supervisor_peak is not None:
        report["process"]["supervisor_peak_rss_bytes"] = supervisor_peak
        report["process"]["supervisor_pid"] = int(os.environ[SUPERVISOR_PID_ENV])
    elif supervisor_error is not None:
        report["process"]["supervisor_error"] = supervisor_error

    def unavailable_or_cloud_run_fallback(error: str) -> dict[str, Any]:
        report["error"] = error[:500]
        is_cloud_run = bool(
            os.getenv("CLOUD_RUN_JOB")
            or os.getenv("CLOUD_RUN_EXECUTION")
            or os.getenv("K_SERVICE")
        )
        process = report.get("process") or {}
        self_peak = process.get("self_peak_rss_bytes")
        child_peak = process.get("child_peak_rss_bytes")
        supervisor_pid_present = os.getenv(SUPERVISOR_PID_ENV) is not None
        supervisor_peak_rss = process.get("supervisor_peak_rss_bytes")
        host_swap = report.get("host_swap_bytes")
        if (
            not is_cloud_run
            or terminal_success is not True
            or not isinstance(host_memory_bytes, int)
            or host_memory_bytes <= 0
            or host_swap != 0
            or not isinstance(self_peak, int)
            or self_peak <= 0
            or not isinstance(child_peak, int)
            or child_peak < 0
            or (
                supervisor_pid_present
                and (
                    supervisor_error is not None
                    or not isinstance(supervisor_peak_rss, int)
                    or supervisor_peak_rss <= 0
                )
            )
        ):
            return report
        memory_peak = self_peak + child_peak
        memory_semantics = "parent_maxrss_plus_max_waited_child_maxrss_upper_bound"
        if supervisor_pid_present:
            memory_peak += supervisor_peak_rss
            memory_semantics = (
                "supervisor_maxrss_plus_parent_maxrss_plus_"
                "max_waited_child_maxrss_upper_bound"
            )
        report.update(
            {
                "available": True,
                "scope": "process-tree-rusage-upper-bound",
                "memory_peak_semantics": memory_semantics,
                "memory_peak_bytes": memory_peak,
                "memory_limit_bytes": host_memory_bytes,
                "effective_memory_bytes": host_memory_bytes,
                "memory_peak_ratio": round(memory_peak / host_memory_bytes, 6),
                "swap_peak_bytes": 0,
                "memory_events_available": False,
                "memory_events": {},
                "oom_count": None,
                "oom_kill_count": None,
                "terminal_success_observed": True,
                "cgroup_memory_peak_available": False,
                "cgroup_error": error[:500],
            }
        )
        report.pop("error", None)
        return report

    try:
        cgroup_lines = (proc_root / "self" / "cgroup").read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        return unavailable_or_cloud_run_fallback(f"cannot read process cgroup: {exc}")

    relative: str | None = None
    for line in cgroup_lines:
        parts = line.split(":", 2)
        if len(parts) != 3:
            continue
        hierarchy, controllers, path = parts
        if hierarchy == "0" and controllers == "":
            relative = path
            break
    if relative is None:
        return unavailable_or_cloud_run_fallback("unified cgroup-v2 membership is unavailable")

    base = cgroup_root.resolve()
    group = (base / relative.lstrip("/")).resolve()
    if group != base and base not in group.parents:
        return unavailable_or_cloud_run_fallback(
            "resolved cgroup path escapes the cgroup-v2 root"
        )

    memory_peak = _read_integer(group / "memory.peak")
    memory_current = _read_integer(group / "memory.current")
    memory_limit = _read_integer(group / "memory.max")
    swap_peak = _read_integer(group / "memory.swap.peak")
    memory_events = _read_counter_file(group / "memory.events")
    cpu_stats = _read_counter_file(group / "cpu.stat")
    effective_candidates = [
        value for value in (host_memory_bytes, memory_limit) if value is not None and value > 0
    ]
    effective_memory = min(effective_candidates) if effective_candidates else None
    report.update(
        {
            "scope": "cgroup-v2",
            "cgroup_path": relative,
            "memory_current_bytes": memory_current,
            "memory_peak_bytes": memory_peak,
            "memory_limit_bytes": memory_limit,
            "effective_memory_bytes": effective_memory,
            "swap_peak_bytes": swap_peak,
            "oom_count": int(memory_events.get("oom", 0)),
            "oom_kill_count": int(memory_events.get("oom_kill", 0)),
            "memory_events": memory_events,
            "cpu_usage_seconds": (
                round(cpu_stats["usage_usec"] / 1_000_000, 3)
                if "usage_usec" in cpu_stats
                else None
            ),
        }
    )
    if memory_peak is not None and effective_memory:
        report["memory_peak_ratio"] = round(memory_peak / effective_memory, 6)
        report["available"] = True
    else:
        return unavailable_or_cloud_run_fallback(
            "cgroup memory peak or effective memory capacity is unavailable"
        )
    return report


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
    if os.name == "nt":
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = path.open("a+b")
    else:
        descriptor = os.open(
            path,
            os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
        )
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
            os.close(descriptor)
            raise RuntimeError(f"pipeline lock is not a single-link regular file: {path}")
        handle = os.fdopen(descriptor, "r+b", buffering=0)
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
    # Wrangler 4 creates a project-local `.wrangler/tmp` directory even when
    # the deployed asset path is absolute.  The container image deliberately
    # keeps `repo` read-only, so run Wrangler from the per-run writable log
    # directory instead of `/app`.  Keeping this directory separate from the
    # site candidate also prevents Wrangler's own files from entering Pages.
    wrangler_cwd = log_path.parent
    wrangler_cwd.mkdir(parents=True, exist_ok=True)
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
        cwd=wrangler_cwd,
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


def _validated_minimum_free_gb(value: object | None) -> float:
    raw_value = os.getenv("TWN_STOCK_MIN_FREE_GB", "8") if value is None else value
    try:
        required_gb = float(raw_value)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("TWN_STOCK_MIN_FREE_GB must be a finite number of at least 8") from exc
    if not math.isfinite(required_gb) or required_gb < 8.0:
        raise RuntimeError("TWN_STOCK_MIN_FREE_GB must be finite and may not be below 8")
    return required_gb


def _validate_data_volume_identity(root: Path) -> dict[str, str]:
    """Bind the persistent mount sentinel to the mounted ext4 UUID and label."""

    import grp
    import pwd

    sentinel = root / ".twn-stock-data-volume"
    try:
        metadata = sentinel.lstat()
    except OSError as exc:
        raise RuntimeError(f"persistent data-volume sentinel is missing: {root}") from exc
    if not stat.S_ISREG(metadata.st_mode) or sentinel.is_symlink():
        raise RuntimeError("persistent data-volume sentinel is not a regular non-symlink file")
    expected_uid = pwd.getpwnam("twnstock").pw_uid
    expected_gid = grp.getgrnam("twnstock").gr_gid
    if (
        metadata.st_uid != expected_uid
        or metadata.st_gid != expected_gid
        or stat.S_IMODE(metadata.st_mode) != 0o640
    ):
        raise RuntimeError("persistent data-volume sentinel ownership/mode is not twnstock:twnstock 0640")
    if metadata.st_size <= 0 or metadata.st_size > 1024:
        raise RuntimeError("persistent data-volume sentinel has an invalid size")

    try:
        probe = subprocess.run(
            ["findmnt", "-rn", "-o", "FSTYPE,UUID,LABEL", "--target", str(root)],
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
            env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError("unable to probe the mounted data-volume filesystem identity") from exc
    lines = [line for line in probe.stdout.splitlines() if line.strip()]
    if probe.returncode != 0 or len(lines) != 1:
        raise RuntimeError("unable to prove the mounted data-volume filesystem identity")
    fields = lines[0].split(None, 2)
    if len(fields) != 3:
        raise RuntimeError("mounted data-volume filesystem identity is incomplete")
    filesystem_type, filesystem_uuid, filesystem_label = fields
    if filesystem_type != "ext4" or not filesystem_uuid or filesystem_label != "twn-stock-data":
        raise RuntimeError("mounted data volume is not the expected labeled ext4 filesystem")
    try:
        sentinel_lines = sentinel.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as exc:
        raise RuntimeError("persistent data-volume sentinel is unreadable") from exc
    expected_lines = [
        f"filesystem_uuid={filesystem_uuid}",
        f"filesystem_label={filesystem_label}",
    ]
    if sentinel_lines != expected_lines:
        raise RuntimeError("persistent data-volume sentinel does not match the mounted UUID/label")
    return {
        "filesystem_type": filesystem_type,
        "filesystem_uuid": filesystem_uuid,
        "filesystem_label": filesystem_label,
    }


def _validate_lock_layout(root: Path) -> dict[str, Any]:
    """Require immutable-parent, non-followed authority lock files."""

    import grp
    import pwd

    locks = root / "locks"
    metadata = locks.lstat()
    expected_gid = grp.getgrnam("twnstock").gr_gid
    expected_uid = pwd.getpwnam("twnstock").pw_uid
    if (
        locks.is_symlink()
        or not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid != 0
        or metadata.st_gid != expected_gid
        or stat.S_IMODE(metadata.st_mode) != 0o750
    ):
        raise RuntimeError("persistent lock directory must be root:twnstock 0750 and non-symlink")
    checked: list[str] = []
    for name in ("pipeline.lock", "backup.lock"):
        path = locks / name
        file_metadata = path.lstat()
        if (
            path.is_symlink()
            or not stat.S_ISREG(file_metadata.st_mode)
            or file_metadata.st_nlink != 1
            or file_metadata.st_uid != expected_uid
            or file_metadata.st_gid != expected_gid
            or stat.S_IMODE(file_metadata.st_mode) != 0o660
        ):
            raise RuntimeError(f"persistent lock identity is invalid: {path}")
        checked.append(name)
    return {"directory": str(locks), "files": checked}


def validate_data_root(root: Path, *, minimum_free_gb: float | None = None) -> dict[str, Any]:
    root = root.resolve()
    volume_identity: dict[str, str] | None = None
    if os.name != "nt":
        if not os.path.ismount(root):
            raise RuntimeError(f"persistent data root is not a mount point: {root}")
        if sys.platform.startswith("linux"):
            volume_identity = _validate_data_volume_identity(root)
            lock_layout = _validate_lock_layout(root)
        elif not (root / ".twn-stock-data-volume").is_file():
            raise RuntimeError(f"persistent data-volume sentinel is missing: {root}")
    usage = shutil.disk_usage(root)
    required_gb = _validated_minimum_free_gb(minimum_free_gb)
    free_gb = usage.free / (1024**3)
    if free_gb < required_gb:
        raise RuntimeError(
            f"persistent data root has only {free_gb:.2f} GiB free; "
            f"requires {required_gb:.2f} GiB"
        )
    report: dict[str, Any] = {
        "path": str(root),
        "free_gb": round(free_gb, 2),
        "total_gb": round(usage.total / (1024**3), 2),
        "required_free_gb": required_gb,
    }
    if volume_identity is not None:
        report["volume_identity"] = volume_identity
        report["lock_layout"] = lock_layout
    return report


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
    contracted_taiwan_count = int(
        manifest.get("static_taiwan_chart_stock_count") or market_stock_count
    )
    raw_anchor_ids = manifest.get("static_taiwan_chart_anchor_ids") or []
    if not isinstance(raw_anchor_ids, list):
        raise RuntimeError("manifest Taiwan chart anchor IDs are invalid")
    anchor_ids = {
        str(value).strip().upper()
        for value in raw_anchor_ids
        if str(value).strip()
    }
    if market_stock_count < 1800 or exported_stock_count < market_stock_count:
        raise RuntimeError("manifest Taiwan stock counts are incomplete")
    if not market_stock_count <= contracted_taiwan_count <= exported_stock_count:
        raise RuntimeError("manifest contracted Taiwan chart stock count is inconsistent")
    if contracted_taiwan_count > market_stock_count + len(anchor_ids):
        raise RuntimeError("manifest contracted Taiwan chart anchors are inconsistent")
    if expected_taiwan_assets != contracted_taiwan_count * 4:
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
    allow_legacy_strategy_families: bool = False,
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

    strategy_payload: dict[str, Any] | None = None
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
        if url == "/api/market/strategy-lab":
            strategy_payload = payload

    if int(manifest.get("strategy_lab_family_count") or 0) < 7:
        raise RuntimeError("strategy lab family gate failed")
    # A pre-v9 site can still receive an incremental patch before the first
    # v9 full export, or be validated as the sealed bootstrap source. This is
    # a precise legacy signature, never a general override of the new gate.
    # The sealed Cloud Run authority also contains v8 stop-limit research;
    # accepting only v7 would prevent restoring it to produce the first v9
    # full export. Neither version can authorize a new full candidate.
    families = (strategy_payload or {}).get("families")
    asset_ids = (
        sorted(str(item.get("family") or "") for item in families if isinstance(item, dict))
        if isinstance(families, list) else []
    )
    legacy_signature = (
        "strategy_lab_family_ids" not in manifest
        and (strategy_payload or {}).get("model_version") in LEGACY_STRATEGY_MODEL_VERSIONS
        and isinstance(families, list)
        and len(families) == len(LEGACY_STRATEGY_FAMILY_IDS)
        and asset_ids == list(LEGACY_STRATEGY_FAMILY_IDS)
    )
    legacy_source_allowed = allow_legacy_strategy_families and legacy_signature
    transitional_incremental = deployment_kind in {"kline", "etf"} and legacy_signature
    if deployment_kind != "rollback" and not (legacy_source_allowed or transitional_incremental):
        expected_ids = list(EXPECTED_STRATEGY_FAMILY_IDS)
        if manifest.get("strategy_lab_family_ids") != expected_ids:
            raise RuntimeError("strategy lab exact family IDs gate failed")
        if (strategy_payload or {}).get("model_version") != EXPECTED_STRATEGY_MODEL_VERSION:
            raise RuntimeError("strategy lab model version gate failed")
        if not isinstance(families, list) or len(families) != len(expected_ids) or asset_ids != expected_ids:
            raise RuntimeError("strategy lab asset family IDs gate failed")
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
    allow_legacy_strategy_families: bool = False,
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
        allow_legacy_strategy_families=allow_legacy_strategy_families,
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
    attempts: int = 18,
    retry_delay_seconds: float = 10,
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
            manifest_sha256 = hashlib.sha256(manifest_body).hexdigest()
            if expected_manifest_sha256 and manifest_sha256 != expected_manifest_sha256:
                raise RuntimeError("deployed manifest bytes do not match the candidate snapshot")
            manifest = json.loads(manifest_body.decode("utf-8"))
            contract = _validate_site_contract(
                manifest,
                lambda filename: _fetch_json(f"{base}/static-api/{filename}?oci_smoke={cache_buster}"),
                expected_session=expected_session,
                deployment_kind=deployment_kind,
                required_stock_id=required_stock_id,
            )
            return {
                "ok": True,
                "base_url": base,
                "attempt": attempt,
                "manifest_sha256": manifest_sha256,
                **contract,
            }
        except (OSError, KeyError, ValueError, RuntimeError, urllib.error.URLError) as exc:
            last_error = exc
            if attempt < attempts:
                time.sleep(retry_delay_seconds)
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


def _mainforce_backfill_limit(now: datetime | None = None) -> str:
    taipei_now = now or datetime.now(ZoneInfo("Asia/Taipei"))
    if taipei_now.tzinfo is None:
        raise ValueError("mainforce backfill clock must be timezone-aware")
    return "240" if taipei_now.astimezone(ZoneInfo("Asia/Taipei")).weekday() == 6 else "60"


def stage_command(stage: str, python: str, run_dir: Path) -> tuple[list[str], Path | None]:
    report = run_dir / f"{stage}.json"
    if stage == "market-close":
        return [
            python,
            "scripts/refresh_daily_stage.py",
            "--stage", "market-close",
            "--attempts", "3",
            "--retry-seconds", "300",
            "--output", str(report),
        ], report
    if stage == "mainforce":
        return [
            python,
            "scripts/refresh_daily_stage.py",
            "--stage", "mainforce",
            "--attempts", "1",
            "--retry-seconds", "0",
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
        limit = _mainforce_backfill_limit()
        return [python, "scripts/backfill_mainforce.py", "--limit", limit, "--history-days", "60", "--min-days", "60"], None
    raise ValueError(f"unsupported stage: {stage}")


def run_pipeline(
    args: argparse.Namespace,
    *,
    storage_validator: Callable[[Path], dict[str, Any]] | None = None,
) -> int:
    """Run one local-authority pipeline transaction.

    OCI callers always use the default persistent-volume validator.  The
    explicit injection point exists only for the GCP Cloud Run wrapper, which
    first reconstructs the authority on a dedicated ephemeral ext4 volume and
    protects it with a generation-matched Cloud Storage lease.  Keeping the
    alternate validator out of this CLI preserves the fail-closed systemd
    contract for every persistent-host writer.
    """
    pipeline_started = time.monotonic()
    root = args.root.resolve()
    repo = args.repo.resolve()
    validate_storage = storage_validator or validate_data_root
    storage_before = validate_storage(root)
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
        "lock_wait_seconds": round(float(getattr(args, "_lock_wait_seconds", 0.0)), 3),
    }
    cutover_fingerprint = getattr(args, "_shadow_cutover_fingerprint", None)
    if args.publish == "production" and isinstance(cutover_fingerprint, dict):
        # The aggregate acceptance report is intentionally mutable. Preserve
        # the exact evidence consumed by this one-shot cutover in the per-run
        # report so later collection cannot erase the audit trail.
        record["cutover_acceptance_fingerprint"] = dict(cutover_fingerprint)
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
            full_freshness = full_manifest.get("production_freshness") or {}
            record["manifest_evidence"] = {
                "generated_at": full_manifest.get("generated_at"),
                "as_of": full_manifest.get("as_of"),
                "production_freshness": {
                    "ok": full_freshness.get("ok"),
                    "target_date": full_freshness.get("target_date"),
                    "market_session": full_freshness.get("market_session"),
                    "market": {
                        key: (full_freshness.get("market") or {}).get(key)
                        for key in ("ok", "errors")
                    },
                    "mainforce": {
                        key: (full_freshness.get("mainforce") or {}).get(key)
                        for key in ("ok", "errors")
                    },
                    "snapshot": {
                        key: (full_freshness.get("snapshot") or {}).get(key)
                        for key in (
                            "latest_valid_kline_date",
                            "target_kline_stocks",
                            "latest_institutional_date",
                            "target_institutional_stocks",
                            "latest_mainforce_date",
                            "target_mainforce_stocks",
                            "target_mainforce_full_density_stocks",
                            "target_mainforce_sparse_valid_stocks",
                            "target_mainforce_below_required_stocks",
                        )
                    },
                    "errors": full_freshness.get("errors"),
                },
                "quality": {
                    key: full_manifest.get(key)
                    for key in (
                        "analysis_fallback_count",
                        "analysis_fallback_allowed",
                        "kline_affected_stock_count",
                        "kline_affected_stock_allowed",
                        "global_cache_missing_stock_count",
                        "global_cache_missing_stock_allowed",
                        "global_kline_affected_stock_count",
                        "global_kline_affected_stock_allowed",
                        "strategy_lab_family_count",
                        "strategy_lab_family_ids",
                        "strategy_lab_ready_variants",
                        "strategy_lab_actionable_long_family_count",
                    )
                },
                "export": {
                    key: full_manifest.get(key)
                    for key in (
                        "static_export_stock_workers",
                        "static_export_stock_phase_seconds",
                        "static_export_total_seconds",
                    )
                },
            }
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
                    record.update(
                        status="cacheable_partial",
                        database_promoted=True,
                    )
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
        record["status"] = "success"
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
        try:
            record["storage_after"] = validate_storage(root)
        except Exception as exc:
            record["storage_after_error"] = str(exc)[:1000]
        record["elapsed_seconds"] = round(time.monotonic() - pipeline_started, 3)
        try:
            record["resource_usage"] = capture_resource_usage(
                terminal_success=record.get("status") == "success"
            )
        except Exception as exc:  # resource evidence must never hide the pipeline result
            record["resource_usage"] = {
                "checked_at": utc_now(),
                "available": False,
                "scope": "unavailable",
                "error": str(exc)[:1000],
            }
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
    subparsers.add_parser(
        "validate-root",
        help="validate the persistent mount, UUID-bound sentinel, and free-space floor only",
    )
    return parser.parse_args(argv)


def require_shadow_cutover_quiescence() -> None:
    """Require every normal shadow writer timer and service to be stopped."""

    failures: list[str] = []
    for unit in (*CUTOVER_QUIESCENT_TIMERS, *CUTOVER_QUIESCENT_SERVICES):
        completed = subprocess.run(
            [
                "systemctl",
                "show",
                unit,
                "--property=LoadState",
                "--property=ActiveState",
                "--property=UnitFileState",
                "--property=Job",
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        fields: dict[str, str] = {}
        if completed.returncode == 0:
            for line in completed.stdout.splitlines():
                key, separator, value = line.partition("=")
                if separator:
                    fields[key] = value
        if (
            completed.returncode != 0
            or fields.get("LoadState") != "loaded"
            or "Job" not in fields
            or fields.get("Job")
        ):
            failures.append(f"{unit}=unavailable")
            continue
        active_state = fields.get("ActiveState")
        if unit.endswith(".timer"):
            if active_state != "inactive" or fields.get("UnitFileState") != "disabled":
                failures.append(
                    f"{unit}={active_state or 'unknown'}/{fields.get('UnitFileState') or 'unknown'}"
                )
        elif active_state not in {"inactive", "failed"}:
            failures.append(f"{unit}={active_state or 'unknown'}")
    if failures:
        raise RuntimeError(
            "Oracle production cutover refused: disable and stop every normal writer before cutover ("
            + ", ".join(failures)
            + ")"
        )


def require_shadow_cutover_systemd_identity() -> None:
    resource = capture_resource_usage()
    cgroup_path = str(resource.get("cgroup_path") or "").rstrip("/")
    if (
        not resource.get("available")
        or resource.get("scope") != "cgroup-v2"
        or cgroup_path.rsplit("/", 1)[-1] != "twn-stock@cutover.service"
    ):
        raise RuntimeError(
            "Oracle production cutover refused: invoke the dedicated twn-stock@cutover.service unit"
        )


def _cutover_report_fingerprint(root: Path, *, not_older_than_ns: int) -> dict[str, str]:
    report_path = root / "state" / "shadow-acceptance.json"
    if report_path.is_symlink():
        raise RuntimeError("fresh shadow acceptance report is missing or unsafe")
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(report_path, flags)
    except OSError as exc:
        raise RuntimeError("fresh shadow acceptance report is missing or unsafe") from exc
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size <= 0 or metadata.st_size > 4 * 1024 * 1024:
            raise RuntimeError("fresh shadow acceptance report is not a bounded regular file")
        with os.fdopen(descriptor, "rb", closefd=False) as handle:
            report_bytes = handle.read()
    finally:
        os.close(descriptor)
    if metadata.st_mtime_ns + 2_000_000_000 < not_older_than_ns:
        raise RuntimeError("shadow acceptance report was not freshly rebuilt for cutover")
    try:
        report = json.loads(report_bytes)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError("fresh shadow acceptance report is malformed") from exc
    if not isinstance(report, dict):
        raise RuntimeError("fresh shadow acceptance report is not an object")
    current = report.get("current_authority") or {}
    if (
        report.get("status") != "ready"
        or report.get("errors")
        or current.get("status") != "success"
        or not current.get("remote_verified")
    ):
        raise RuntimeError("fresh shadow acceptance report has no exact ready current authority")
    fingerprint = {
        "acceptance_report_sha256": hashlib.sha256(report_bytes).hexdigest(),
        "expected_latest_session": str(report.get("expected_latest_session") or ""),
        "database_release": str(current.get("database_release") or ""),
        "database_sha256": str(current.get("database_sha256") or ""),
        "site_release": str(current.get("site_release") or ""),
        "site_manifest_sha256": str(current.get("site_manifest_sha256") or ""),
    }
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", fingerprint["expected_latest_session"]):
        raise RuntimeError("shadow acceptance latest official session is invalid")
    try:
        datetime.strptime(fingerprint["expected_latest_session"], "%Y-%m-%d")
    except ValueError as exc:
        raise RuntimeError("shadow acceptance latest official session is invalid") from exc
    if not re.fullmatch(r"[A-Za-z0-9._-]+", fingerprint["database_release"]):
        raise RuntimeError("shadow acceptance database release is invalid")
    if not re.fullmatch(r"[A-Za-z0-9._-]+", fingerprint["site_release"]):
        raise RuntimeError("shadow acceptance site release is invalid")
    for key in ("database_sha256", "site_manifest_sha256"):
        if not re.fullmatch(r"[0-9a-f]{64}", fingerprint[key]):
            raise RuntimeError(f"shadow acceptance {key} is invalid")
    return fingerprint


def verify_cutover_authority_fingerprint(root: Path, expected: dict[str, str]) -> None:
    """Prove the authority did not change between the gate and writer lock."""

    db_link = root / "db" / "current"
    site_link = root / "site" / "current"
    for label, link in (("database", db_link), ("site", site_link)):
        if not link.is_symlink() or os.path.isabs(os.readlink(link)):
            raise RuntimeError(f"cutover {label} authority is not a relative symlink")
    db_release = db_link.resolve(strict=True)
    site_dist = site_link.resolve(strict=True)
    if db_release.parent != (root / "db" / "releases").resolve(strict=True):
        raise RuntimeError("cutover database authority escapes db/releases")
    if site_dist.name != "dist" or site_dist.parent.parent != (
        root / "site" / "releases"
    ).resolve(strict=True):
        raise RuntimeError("cutover site authority escapes site/releases")
    database = db_release / "chip_strategy.db"
    manifest = site_dist / "static-api" / "_manifest.json"
    if database.is_symlink() or not database.is_file() or database.resolve().parent != db_release:
        raise RuntimeError("cutover database file is missing or unsafe")
    if manifest.is_symlink() or not manifest.is_file() or manifest.resolve().parent != manifest.parent:
        raise RuntimeError("cutover site manifest is missing or unsafe")
    report_fingerprint = _cutover_report_fingerprint(root, not_older_than_ns=0)
    observed = {
        "acceptance_report_sha256": report_fingerprint["acceptance_report_sha256"],
        "expected_latest_session": report_fingerprint["expected_latest_session"],
        "database_release": db_release.name,
        "database_sha256": _sha256_file(database),
        "site_release": site_dist.parent.name,
        "site_manifest_sha256": _sha256_file(manifest),
    }
    expected_subset = {key: expected.get(key) for key in observed}
    if observed != expected_subset:
        raise RuntimeError(
            "Oracle production cutover refused: current DB/site authority changed after shadow acceptance"
        )


def verify_cutover_runtime_fingerprint(args: argparse.Namespace, expected: dict[str, str]) -> None:
    observed = {
        "repo_path": str(Path(args.repo).resolve()),
        "python_path": str(Path(args.python).resolve()),
    }
    if observed != {key: expected.get(key) for key in observed}:
        raise RuntimeError(
            "Oracle production cutover refused: code or runtime changed after shadow acceptance"
        )


def _persistent_publish_mode(
    controls: Path = Path("/etc/twn-stock/pipeline.env"),
) -> str:
    persistent_mode = os.getenv("TWN_STOCK_PUBLISH", "shadow")
    if controls.exists() or controls.is_symlink():
        if controls.is_symlink() or not controls.is_file():
            raise RuntimeError("root-controlled pipeline.env is missing or unsafe")
        declared: list[str] = []
        for raw_line in controls.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            if key.strip() == "TWN_STOCK_PUBLISH":
                declared.append(value.strip().strip("\"'"))
        if len(declared) != 1 or declared[0] not in {"none", "shadow", "production"}:
            raise RuntimeError("root-controlled pipeline.env has no unique valid TWN_STOCK_PUBLISH")
        persistent_mode = declared[0]
    return persistent_mode


def require_shadow_cutover_acceptance(args: argparse.Namespace) -> None:
    """Fail closed before the one-shot shadow -> production cutover.

    Once the persistent environment itself is changed to ``production`` the
    normal daily writers no longer need this guard.  While it remains
    ``shadow``, an explicit production publish is the irreversible cutover
    attempt and must consume a freshly rebuilt five-session report before the
    coordinator acquires its own writer lock.
    """

    if getattr(args, "command", None) != "run" or getattr(args, "publish", None) != "production":
        return
    persistent_mode = _persistent_publish_mode()
    if persistent_mode == "production":
        return
    if persistent_mode != "shadow":
        raise RuntimeError(
            "Oracle production cutover refused: persistent publish mode must be shadow"
        )
    if getattr(args, "stage", None) != "full":
        raise RuntimeError(
            "Oracle production cutover refused: shadow-to-production publication must use the full stage"
        )
    require_shadow_cutover_systemd_identity()
    require_shadow_cutover_quiescence()
    repo = Path(args.repo).resolve()
    command = [
        str(Path(args.python).resolve()),
        str(repo / "scripts" / "ops" / "oci_shadow_acceptance.py"),
        "require-ready",
        "--root",
        str(Path(args.root).resolve()),
    ]
    gate_started_ns = time.time_ns()
    completed = subprocess.run(command, cwd=repo, check=False)
    if completed.returncode != 0:
        raise RuntimeError(
            "Oracle production cutover refused: the fresh five-session shadow acceptance gate is not ready"
        )
    fingerprint = _cutover_report_fingerprint(
        Path(args.root).resolve(),
        not_older_than_ns=gate_started_ns,
    )
    fingerprint["repo_path"] = str(repo)
    fingerprint["python_path"] = str(Path(args.python).resolve())
    verify_cutover_authority_fingerprint(Path(args.root).resolve(), fingerprint)
    verify_cutover_runtime_fingerprint(args, fingerprint)
    args._shadow_cutover_fingerprint = fingerprint


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    args = parse_args(raw_argv)
    root = args.root.resolve()
    if (
        args.command == "run"
        and getattr(args, "stage", None) == "mainforce"
        and not is_mainforce_window_child()
    ):
        try:
            # Fail fast on an unmounted or identity-mismatched authority volume,
            # but do not take pipeline.lock during the publication wait. The
            # supervised child repeats this validation immediately before lock.
            validate_data_root(root)
            return supervise_mainforce(
                [sys.executable, str(Path(__file__).resolve()), *raw_argv]
            )
        except MainforceWindowError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
    # Validate the mount before exclusive_lock creates/opens anything below it;
    # otherwise an unmounted /srv path could receive state on the boot disk.
    storage = validate_data_root(root)
    if args.command == "validate-root":
        print(json.dumps(storage, ensure_ascii=False, indent=2))
        return 0
    require_shadow_cutover_acceptance(args)
    lock_started = time.monotonic()
    with exclusive_lock(root / "locks" / "pipeline.lock"):
        args._lock_wait_seconds = time.monotonic() - lock_started
        fingerprint = getattr(args, "_shadow_cutover_fingerprint", None)
        if fingerprint is not None:
            require_shadow_cutover_quiescence()
            verify_cutover_authority_fingerprint(root, fingerprint)
            verify_cutover_runtime_fingerprint(args, fingerprint)
        if args.command == "run":
            return run_pipeline(args)
        return verify_authority(args)


if __name__ == "__main__":
    raise SystemExit(main())
