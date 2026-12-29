"""Opaque-box E2E contract guards, subprocess runners, schema validators, and math oracles.

Uses strictly Python stdlib + numpy (zero scipy, sklearn, statsmodels, pytest, or httpx).
Never imports private (_-prefixed) functions from backend/ or scripts/.
"""
from __future__ import annotations

import ast
import asyncio
import hashlib
import importlib
import inspect
import json
import math
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

import numpy as np


REPO_ROOT = Path(__file__).resolve().parents[2]
_VENV_PYTHON = REPO_ROOT / "venv" / "bin" / "python"
PYTHON_BIN = str(_VENV_PYTHON if _VENV_PYTHON.is_file() else Path(sys.executable))

# Taiwan statutory & Strategy Lab full-cost constants (PROJECT.md §2 & §4)
TW_BUY_COMMISSION_PCT = 0.1425
TW_SELL_COMMISSION_PCT = 0.1425
TW_SELL_TAX_PCT = 0.30
TW_ROUND_TRIP_COST_PCT = 0.585
TW_SLIPPAGE_BPS_PER_SIDE = 10.0
TW_STRESS_COST_PCT = 0.20

BASELINE_STRATEGY_FAMILIES: tuple[str, ...] = (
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

CANONICAL_STRATEGY_IDS: tuple[str, ...] = (
    "strategy_lab:breakout",
    "strategy_lab:boll_squeeze",
    "strategy_lab:ma20_pullback",
    "strategy_lab:floor_reversal",
    "strategy_lab:distribution_warning",
    "strategy_lab:persistent_momentum",
    "strategy_lab:signed_volume_continuation",
    "strategy_lab:trend_filtered_reversion",
    "strategy_lab:annual_high_proximity",
    "strategy_lab:market_view",
    "rising_storm",
    "high_risk",
    "triple_confirmation",
    "seven_factors",
    "generate_signal",
    "pattern_rankings",
    "next_day_pressure",
    "swing_main",
    "key_branch",
    "entry_signal",
    "valuation_engine",
    "etf_recommendations",
)

VALID_PROMOTION_DECISIONS: frozenset[str] = frozenset(
    {"promote", "retain_baseline", "diagnostic_only"}
)

VALID_VALUATION_TIERS: frozenset[str] = frozenset(
    {"特價", "便宜", "合理", "偏高", "昂貴", "瘋狂", "未知"}
)

VALID_DIRECTIONS: frozenset[str] = frozenset({"long", "avoid", "directional", "ranked"})
VALID_STATUSES: frozenset[str] = frozenset({"ready", "insufficient", "unavailable"})
REQUIRED_HORIZON_KEYS: tuple[str, ...] = ("1d", "3d", "5d", "10d", "20d")

FORBIDDEN_PACKAGES: frozenset[str] = frozenset(
    {"scipy", "sklearn", "scikit_learn", "scikit-learn", "statsmodels", "pytest", "httpx"}
)

_SHA256_HEX_RE = re.compile(r"\A[0-9a-f]{64}\Z")

CANONICAL_STATIC_API_URLS: tuple[str, ...] = (
    "/api/market/strategy-lab",
    "/api/market/entry-signals?limit=5000",
    "/api/screen/rising?min_volume=1000",
    "/api/screen/high-risk?min_volume=1000",
    "/api/screen/triple-confirm?min_volume=1500",
    "/api/screen/seven-factors?min_volume=1000",
    "/api/screen/pattern-rankings?top_n=200&force=false&min_volume=0",
    "/api/stocks/8358/analysis",
    "/api/stocks/8358/kline?limit=360&tf=D",
    "/api/stocks/8358/kline?limit=200&tf=W",
    "/api/stocks/8358/kline?limit=120&tf=M",
)


# ---------------------------------------------------------------------------
# Late-Import & Contract Verification Guards
# ---------------------------------------------------------------------------

def import_contract_module(test_case: unittest.TestCase, dotted_path: str) -> Any:
    """Import a contracted module late inside a test method.

    Fails the test cleanly with AssertionError instead of crashing unittest discovery.
    """
    try:
        return importlib.import_module(dotted_path)
    except (ImportError, ModuleNotFoundError) as exc:
        test_case.fail(
            f"Contract module '{dotted_path}' is not importable yet: {exc}"
        )


def require_contract_attr(test_case: unittest.TestCase, obj: Any, name: str) -> Any:
    """Fetch a required public attribute from a module/object or fail cleanly."""
    if not hasattr(obj, name):
        owner = getattr(obj, "__name__", repr(obj))
        test_case.fail(f"Contract attribute '{name}' is missing from '{owner}'")
    return getattr(obj, name)


def require_callable_params(
    test_case: unittest.TestCase,
    fn: Callable[..., Any],
    required_params: Iterable[str],
) -> inspect.Signature:
    """Assert that a public callable accepts all required keyword parameter names."""
    sig = inspect.signature(fn)
    params = sig.parameters
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    if not has_var_kw:
        missing = [name for name in required_params if name not in params]
        if missing:
            fn_name = getattr(fn, "__qualname__", getattr(fn, "__name__", repr(fn)))
            test_case.fail(
                f"Contract callable '{fn_name}' is missing required parameter(s) {missing}; "
                f"actual signature: {sig}"
            )
    return sig


def require_repo_file(test_case: unittest.TestCase, rel_path: str | Path) -> Path:
    """Resolve a repository-relative contract file and fail cleanly if absent."""
    path = REPO_ROOT / Path(rel_path)
    if not path.is_file():
        test_case.fail(f"Contract file does not exist: {rel_path} (expected at {path})")
    return path


# ---------------------------------------------------------------------------
# Subprocess & Node ESM Runners (Zero Network, SCHEDULER_ENABLED=false)
# ---------------------------------------------------------------------------

def run_python_cli(
    rel_script: str | Path,
    args: Sequence[str],
    *,
    env_overrides: dict[str, str] | None = None,
    timeout: int = 180,
) -> subprocess.CompletedProcess[str]:
    """Execute a repository Python CLI script via ./venv/bin/python."""
    script_path = Path(rel_script)
    if not script_path.is_absolute():
        script_path = REPO_ROOT / script_path
    env = os.environ.copy()
    env["SCHEDULER_ENABLED"] = "false"
    env["AUTO_BOOTSTRAP_ETF_ON_START"] = "false"
    env["PYTHONUNBUFFERED"] = "1"
    if env_overrides:
        env.update(env_overrides)
    return subprocess.run(
        [PYTHON_BIN, str(script_path), *[str(a) for a in args]],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def run_python_cli_or_fail(
    test_case: unittest.TestCase,
    rel_script: str | Path,
    args: Sequence[str],
    *,
    env_overrides: dict[str, str] | None = None,
    timeout: int = 180,
    context: str = "",
) -> subprocess.CompletedProcess[str]:
    """Run a repository Python CLI script and convert TimeoutExpired into an explicit AssertionError."""
    try:
        return run_python_cli(rel_script, args, env_overrides=env_overrides, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        label = context or str(rel_script)
        test_case.fail(f"{label} exceeded {timeout}s timeout: {exc}")
        raise AssertionError("unreachable")  # pragma: no cover


def run_node_eval(
    js_code: str,
    *,
    timeout: int = 60,
) -> subprocess.CompletedProcess[str]:
    """Execute an ES module snippet via Node 22 from repository root."""
    return subprocess.run(
        ["node", "--input-type=module", "-e", js_code],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def run_shell_cmd(
    cmd: Sequence[str],
    *,
    cwd: Path | None = None,
    env_overrides: dict[str, str] | None = None,
    timeout: int = 180,
) -> subprocess.CompletedProcess[str]:
    """Run an external command cleanly with captured UTF-8 output."""
    env = os.environ.copy()
    env["SCHEDULER_ENABLED"] = "false"
    if env_overrides:
        env.update(env_overrides)
    return subprocess.run(
        [str(c) for c in cmd],
        cwd=str(cwd or REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def asgi_request_json(
    app: Any,
    method: str,
    path: str,
    *,
    query_string: str = "",
) -> tuple[int, Any]:
    """Zero-dependency stdlib ASGI client (avoids fastapi.testclient/httpx)."""
    async def _call() -> tuple[int, bytes]:
        status_code = 500
        chunks: list[bytes] = []
        sent_request = False

        async def receive() -> dict[str, Any]:
            nonlocal sent_request
            if not sent_request:
                sent_request = True
                return {"type": "http.request", "body": b"", "more_body": False}
            return {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message["status"])
            elif message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method.upper(),
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("utf-8"),
            "query_string": query_string.encode("utf-8"),
            "headers": [(b"host", b"testserver")],
            "client": ("127.0.0.1", 12345),
            "server": ("testserver", 80),
        }
        await app(scope, receive, send)
        return status_code, b"".join(chunks)

    status, body = asyncio.run(_call())
    payload = json.loads(body.decode("utf-8")) if body else None
    return status, payload


# ---------------------------------------------------------------------------
# SQLite Immutability & Strict JSON / Schema Validation
# ---------------------------------------------------------------------------

def sha256_file(path: str | Path) -> str | None:
    """Return hex SHA-256 of a file, or None if the file does not exist."""
    p = Path(path)
    if not p.exists():
        return None
    h = hashlib.sha256()
    with p.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def snapshot_sqlite_hashes(db_path: str | Path) -> dict[str, str | None]:
    """Record SHA-256 hashes of <db>, <db>-wal, and <db>-shm sidecars."""
    p = Path(db_path)
    return {
        "db": sha256_file(p),
        "wal": sha256_file(Path(f"{p}-wal")),
        "shm": sha256_file(Path(f"{p}-shm")),
    }


def assert_sqlite_unchanged(
    test_case: unittest.TestCase,
    before: dict[str, str | None],
    db_path: str | Path,
    *,
    context: str = "",
) -> None:
    """Assert that a SQLite DB and its -wal/-shm sidecars remained byte-identical."""
    after = snapshot_sqlite_hashes(db_path)
    prefix = f"[{context}] " if context else ""
    test_case.assertEqual(
        before,
        after,
        f"{prefix}Read-only contract violated: SQLite file/sidecar hashes changed "
        f"(before={before}, after={after})",
    )


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"Non-standard JSON constant disallowed: {token}")


def load_strict_json(path: str | Path) -> Any:
    """Parse a JSON file rejecting NaN, Infinity, and -Infinity."""
    p = Path(path)
    raw = p.read_text(encoding="utf-8")
    return json.loads(raw, parse_constant=_reject_json_constant)


def assert_all_finite(
    test_case: unittest.TestCase,
    obj: Any,
    *,
    path: str = "$",
) -> None:
    """Recursively assert that every float (including np.floating) in a decoded structure is finite."""
    if isinstance(obj, (float, np.floating)):
        test_case.assertTrue(math.isfinite(float(obj)), f"Non-finite float at {path}: {obj!r}")
    elif isinstance(obj, dict):
        for k, v in obj.items():
            assert_all_finite(test_case, v, path=f"{path}.{k}")
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            assert_all_finite(test_case, item, path=f"{path}[{idx}]")


def _assert_sha256_hex(test_case: unittest.TestCase, value: Any, field_name: str) -> None:
    test_case.assertIsInstance(
        value,
        str,
        f"{field_name} must be a 64-char lowercase hex string; got {type(value).__name__}: {value!r}",
    )
    test_case.assertRegex(
        value,
        _SHA256_HEX_RE,
        f"{field_name} must be a 64-char lowercase hex SHA-256 string; got {value!r}",
    )


def _assert_optional_unit_prob(test_case: unittest.TestCase, value: Any, label: str) -> None:
    if value is None:
        return
    test_case.assertTrue(
        isinstance(value, (int, float, np.integer, np.floating)) and not isinstance(value, (bool, np.bool_)),
        f"{label} must be a real number in [0.0, 1.0] or None; got {value!r}",
    )
    vf = float(value)
    test_case.assertTrue(
        math.isfinite(vf) and 0.0 <= vf <= 1.0,
        f"{label} out of [0.0, 1.0]: {value!r}",
    )


def assert_regression_report_schema(
    test_case: unittest.TestCase,
    report: dict[str, Any],
    *,
    expected_strategies: Iterable[str] | None = None,
) -> None:
    """Validate regression_report.json against PROJECT.md §2 schema contract."""
    test_case.assertIsInstance(report, dict)
    assert_all_finite(test_case, report)

    required_top = (
        "schema_version",
        "generated_at",
        "as_of",
        "database_sha256_before",
        "database_sha256_after",
        "database_unchanged",
        "coverage",
        "methodology",
        "benchmark",
        "strategies",
        "strategy_lab_variants",
    )
    for key in required_top:
        test_case.assertIn(key, report, f"regression_report missing top-level key '{key}'")

    test_case.assertEqual(report["schema_version"], "strategy-regression-v1")
    test_case.assertIs(report["database_unchanged"], True)
    _assert_sha256_hex(test_case, report["database_sha256_before"], "database_sha256_before")
    _assert_sha256_hex(test_case, report["database_sha256_after"], "database_sha256_after")
    test_case.assertEqual(
        report["database_sha256_before"],
        report["database_sha256_after"],
    )
    test_case.assertIsInstance(report["coverage"], dict)

    meth = report["methodology"]
    test_case.assertIsInstance(meth, dict)
    for key in (
        "buy_commission_pct",
        "sell_commission_pct",
        "sell_tax_pct",
        "slippage_bps_per_side",
        "stress_cost_pct",
        "entry_timing",
        "horizons",
        "pit_rules",
    ):
        test_case.assertIn(key, meth, f"methodology missing key '{key}'")

    bench = report["benchmark"]
    test_case.assertIsInstance(bench, dict)
    test_case.assertIn("universe_rule", bench)
    test_case.assertIn("horizons", bench)
    bench_horizons = bench["horizons"]
    test_case.assertIsInstance(bench_horizons, dict)
    for hk in REQUIRED_HORIZON_KEYS:
        test_case.assertIn(hk, bench_horizons, f"benchmark.horizons missing key '{hk}'")
        test_case.assertIsInstance(bench_horizons[hk], dict, f"benchmark.horizons['{hk}'] must be dict")
    for b1_k in ("close_to_close_pct", "overnight_gap_pct", "open_to_close_pct"):
        test_case.assertIn(b1_k, bench_horizons["1d"], f"benchmark.horizons['1d'] missing '{b1_k}'")

    strategies = report["strategies"]
    test_case.assertIsInstance(strategies, dict)
    if expected_strategies is not None:
        expected_set = set(expected_strategies)
        missing = sorted(expected_set - set(strategies.keys()))
        test_case.assertEqual(
            missing,
            [],
            f"regression_report missing expected canonical strategy IDs: {missing}",
        )

    for sid, entry in strategies.items():
        test_case.assertIsInstance(entry, dict, f"strategy '{sid}' entry must be dict")
        for req_k in (
            "strategy_id",
            "display_name",
            "category",
            "direction",
            "status",
            "data_window",
            "skipped_counts",
            "horizons",
            "managed_metrics",
            "cross_sectional",
            "portfolio_diagnostics",
            "by_regime",
            "by_year",
            "positive_years",
            "years_tested",
        ):
            test_case.assertIn(req_k, entry, f"strategy '{sid}' missing key '{req_k}'")
        test_case.assertEqual(entry["strategy_id"], sid)
        test_case.assertIn(entry["direction"], VALID_DIRECTIONS, f"invalid direction on {sid}")
        test_case.assertIn(entry["status"], VALID_STATUSES, f"invalid status on {sid}")

        dw = entry["data_window"]
        test_case.assertIsInstance(dw, dict, f"{sid}.data_window must be dict")
        for dw_k in (
            "first_date",
            "last_date",
            "evaluated_dates",
            "signal_count",
            "distinct_stocks",
            "proxy_share_pct",
            "pit_caveats",
        ):
            test_case.assertIn(dw_k, dw, f"{sid}.data_window missing '{dw_k}'")
        test_case.assertIsInstance(dw["pit_caveats"], list)

        sk = entry["skipped_counts"]
        test_case.assertIsInstance(sk, dict, f"{sid}.skipped_counts must be dict")
        for sk_k in (
            "limit_locked",
            "exit_limit_down_locked",
            "insufficient_future",
            "discontinuity_quarantine",
            "invalid_entry",
        ):
            test_case.assertIn(sk_k, sk, f"{sid}.skipped_counts missing '{sk_k}'")

        horizons = entry["horizons"]
        test_case.assertIsInstance(horizons, dict, f"{sid}.horizons must be dict")
        if entry["status"] == "ready":
            for hk in REQUIRED_HORIZON_KEYS:
                test_case.assertIn(hk, horizons, f"{sid}.horizons missing required horizon '{hk}'")
                test_case.assertIsInstance(horizons[hk], dict, f"{sid}.horizons['{hk}'] must be dict")
            for h1_k in (
                "close_to_close_hit_rate_pct",
                "close_to_close_avg_pct",
                "overnight_gap_avg_pct",
                "open_to_close_gross_avg_pct",
            ):
                test_case.assertIn(h1_k, horizons["1d"], f"{sid}.horizons['1d'] missing '{h1_k}'")

        pdia = entry["portfolio_diagnostics"]
        test_case.assertIsInstance(pdia, dict, f"{sid}.portfolio_diagnostics must be dict")
        if entry["status"] == "ready":
            for pd_k in ("avg_daily_picks", "max_daily_picks", "turnover_pct", "distinct_stocks"):
                test_case.assertIn(pd_k, pdia, f"{sid}.portfolio_diagnostics missing '{pd_k}'")

    test_case.assertIsInstance(report["strategy_lab_variants"], list)


def assert_calibration_report_schema(
    test_case: unittest.TestCase,
    report: dict[str, Any],
) -> None:
    """Validate calibration_report.json against PROJECT.md §3 schema contract."""
    test_case.assertIsInstance(report, dict)
    assert_all_finite(test_case, report)

    required_top = (
        "schema_version",
        "generated_at",
        "as_of",
        "database_sha256_before",
        "database_sha256_after",
        "database_unchanged",
        "multiple_testing",
        "before_after",
        "market_view_calibration",
        "screener_calibration",
        "candidate_strategies",
        "ex_dividend_sensitivity",
    )
    for key in required_top:
        test_case.assertIn(key, report, f"calibration_report missing top-level key '{key}'")

    test_case.assertEqual(report["schema_version"], "strategy-calibration-v1")
    test_case.assertIs(report["database_unchanged"], True)
    _assert_sha256_hex(test_case, report["database_sha256_before"], "database_sha256_before")
    _assert_sha256_hex(test_case, report["database_sha256_after"], "database_sha256_after")
    test_case.assertEqual(
        report["database_sha256_before"],
        report["database_sha256_after"],
    )

    mt = report["multiple_testing"]
    test_case.assertIsInstance(mt, dict)
    for key in ("total_trials", "fdr_alpha", "bonferroni_t_threshold", "method"):
        test_case.assertIn(key, mt, f"multiple_testing missing '{key}'")
    raw_total_trials = mt["total_trials"]
    test_case.assertTrue(
        isinstance(raw_total_trials, (int, np.integer)) and not isinstance(raw_total_trials, (bool, np.bool_)),
        f"multiple_testing.total_trials must be an integer, not {type(raw_total_trials).__name__}: {raw_total_trials!r}",
    )
    total_trials = int(raw_total_trials)
    test_case.assertGreaterEqual(total_trials, 1)

    raw_fdr_alpha = mt["fdr_alpha"]
    test_case.assertTrue(
        isinstance(raw_fdr_alpha, (int, float, np.integer, np.floating))
        and not isinstance(raw_fdr_alpha, (bool, np.bool_)),
        f"multiple_testing.fdr_alpha must be numeric, not {type(raw_fdr_alpha).__name__}: {raw_fdr_alpha!r}",
    )
    fdr_alpha = float(raw_fdr_alpha)
    test_case.assertTrue(math.isfinite(fdr_alpha), f"multiple_testing.fdr_alpha must be finite: {raw_fdr_alpha!r}")
    test_case.assertGreater(fdr_alpha, 0.0)
    test_case.assertLessEqual(fdr_alpha, 0.25)

    raw_bonf_t = mt["bonferroni_t_threshold"]
    test_case.assertTrue(
        isinstance(raw_bonf_t, (int, float, np.integer, np.floating))
        and not isinstance(raw_bonf_t, (bool, np.bool_)),
        f"multiple_testing.bonferroni_t_threshold must be numeric, not {type(raw_bonf_t).__name__}: {raw_bonf_t!r}",
    )
    bonf_t = float(raw_bonf_t)
    test_case.assertTrue(math.isfinite(bonf_t), f"multiple_testing.bonferroni_t_threshold must be finite: {raw_bonf_t!r}")
    if total_trials == 1:
        test_case.assertGreaterEqual(bonf_t, 1.959)
    else:
        test_case.assertGreater(bonf_t, 1.96)

    test_case.assertIsInstance(report["before_after"], list)
    for idx, row in enumerate(report["before_after"]):
        test_case.assertIsInstance(row, dict, f"before_after[{idx}] must be dict")
        for key in (
            "strategy_id",
            "baseline",
            "calibrated",
            "calibrated_params",
            "delta",
            "plateau_stability",
            "fdr_q_value",
            "deflated_sharpe_prob",
            "promotion_decision",
            "reason_codes",
        ):
            test_case.assertIn(key, row, f"before_after[{idx}] missing '{key}'")
        test_case.assertIn(
            row["promotion_decision"],
            VALID_PROMOTION_DECISIONS,
            f"before_after[{idx}] invalid promotion_decision: {row['promotion_decision']!r}",
        )
        test_case.assertIsInstance(row["reason_codes"], list)
        _assert_optional_unit_prob(test_case, row.get("fdr_q_value"), f"before_after[{idx}].fdr_q_value")
        _assert_optional_unit_prob(
            test_case,
            row.get("deflated_sharpe_prob"),
            f"before_after[{idx}].deflated_sharpe_prob",
        )

    test_case.assertIsInstance(report["candidate_strategies"], list)
    for idx, cand in enumerate(report["candidate_strategies"]):
        test_case.assertIsInstance(cand, dict, f"candidate_strategies[{idx}] must be dict")
        test_case.assertIn("promotion_decision", cand)
        test_case.assertIn(cand["promotion_decision"], VALID_PROMOTION_DECISIONS)
        _assert_optional_unit_prob(test_case, cand.get("fdr_q_value"), f"candidate_strategies[{idx}].fdr_q_value")
        _assert_optional_unit_prob(
            test_case,
            cand.get("deflated_sharpe_prob"),
            f"candidate_strategies[{idx}].deflated_sharpe_prob",
        )
        for sub_key in ("oos_metrics", "metrics"):
            sub = cand.get(sub_key)
            if isinstance(sub, dict):
                if "fdr_q_value" in sub:
                    _assert_optional_unit_prob(
                        test_case, sub.get("fdr_q_value"), f"candidate_strategies[{idx}].{sub_key}.fdr_q_value"
                    )
                if "deflated_sharpe_prob" in sub:
                    _assert_optional_unit_prob(
                        test_case,
                        sub.get("deflated_sharpe_prob"),
                        f"candidate_strategies[{idx}].{sub_key}.deflated_sharpe_prob",
                    )


# ---------------------------------------------------------------------------
# Closed-Form Pure Math / NumPy Statistical Oracles
# ---------------------------------------------------------------------------

def tw_gross_return_pct(entry: float, exit_: float) -> float:
    """Gross long return in percentage points."""
    return (float(exit_) / float(entry) - 1.0) * 100.0


def tw_net_long_return_pct(
    entry: float,
    exit_: float,
    *,
    slippage_bps: float = TW_SLIPPAGE_BPS_PER_SIDE,
    round_trip_cost_pct: float = TW_ROUND_TRIP_COST_PCT,
) -> float:
    """Net long return (%) under Taiwan full fees, 0.30% sell tax & 10bps/side slippage.

    Exact flat trade (entry == exit_): ((0.999 / 1.001) - 1) * 100 - 0.585 == -0.7848001998%.
    """
    slip = float(slippage_bps) / 10000.0
    eff_entry = float(entry) * (1.0 + slip)
    eff_exit = float(exit_) * (1.0 - slip)
    return (eff_exit / eff_entry - 1.0) * 100.0 - float(round_trip_cost_pct)


def tw_stress_long_return_pct(
    entry: float,
    exit_: float,
    *,
    stress_cost_pct: float = TW_STRESS_COST_PCT,
) -> float:
    """Stressed net long return (%) with additional +0.20% round-trip haircut."""
    return tw_net_long_return_pct(entry, exit_) - float(stress_cost_pct)


def tw_avoidance_return_pct(entry: float, exit_: float) -> float:
    """Avoidance return (%) for bearish/risk signals without fabricated short costs."""
    return -(float(exit_) / float(entry) - 1.0) * 100.0


def wilson_ci95_oracle(
    wins: int,
    total: int,
    z: float = 1.96,
) -> tuple[float | None, float | None]:
    """Closed-form Wilson 95% confidence interval in percentage points [0, 100]."""
    if total <= 0:
        return None, None
    p = float(wins) / float(total)
    z2 = z * z
    denom = 1.0 + z2 / total
    centre = p + z2 / (2.0 * total)
    spread = z * math.sqrt((p * (1.0 - p) + z2 / (4.0 * total)) / total)
    lower = max(0.0, (centre - spread) / denom * 100.0)
    upper = min(100.0, (centre + spread) / denom * 100.0)
    return lower, upper


def profit_factor_oracle(returns: Sequence[float]) -> float | None:
    """Profit Factor = sum(positive) / abs(sum(negative)); None if zero losing trades."""
    arr = np.asarray(returns, dtype=np.float64)
    arr = arr[np.isfinite(arr)]
    if arr.size == 0:
        return None
    pos = float(arr[arr > 0.0].sum())
    neg = abs(float(arr[arr < 0.0].sum()))
    if neg > 0.0:
        return pos / neg
    return None


def average_ranks_oracle(values: Sequence[float]) -> np.ndarray:
    """Tie-safe 1-based average ranks (matches pandas.Series.rank(method='average'))."""
    arr = np.asarray(values, dtype=np.float64)
    n = arr.size
    if n == 0:
        return np.empty(0, dtype=np.float64)
    order = np.argsort(arr, kind="mergesort")
    sorted_vals = arr[order]
    ranks = np.empty(n, dtype=np.float64)
    i = 0
    while i < n:
        j = i + 1
        while j < n and sorted_vals[j] == sorted_vals[i]:
            j += 1
        avg_rank = 0.5 * ((i + 1) + j)
        ranks[order[i:j]] = avg_rank
        i = j
    return ranks


def pearson_ic_oracle(x: Sequence[float], y: Sequence[float]) -> float | None:
    """Cross-sectional Pearson correlation on finite paired observations."""
    xa = np.asarray(x, dtype=np.float64)
    ya = np.asarray(y, dtype=np.float64)
    if xa.shape != ya.shape:
        raise ValueError(f"pearson_ic_oracle inputs must have equal shape; got {xa.shape} vs {ya.shape}")
    mask = np.isfinite(xa) & np.isfinite(ya)
    xa, ya = xa[mask], ya[mask]
    if xa.size < 2:
        return None
    dx = xa - xa.mean()
    dy = ya - ya.mean()
    denom = math.sqrt(float(np.sum(dx * dx) * np.sum(dy * dy)))
    if denom <= 1e-18:
        return None
    return max(-1.0, min(1.0, float(np.sum(dx * dy)) / denom))


def spearman_rank_ic_oracle(x: Sequence[float], y: Sequence[float]) -> float | None:
    """Cross-sectional Spearman RankIC using tie-safe average ranks."""
    xa = np.asarray(x, dtype=np.float64)
    ya = np.asarray(y, dtype=np.float64)
    if xa.shape != ya.shape:
        raise ValueError(f"spearman_rank_ic_oracle inputs must have equal shape; got {xa.shape} vs {ya.shape}")
    mask = np.isfinite(xa) & np.isfinite(ya)
    xa, ya = xa[mask], ya[mask]
    if xa.size < 2:
        return None
    return pearson_ic_oracle(average_ranks_oracle(xa), average_ranks_oracle(ya))


def _is_missing_date(d: Any) -> bool:
    """Return True if d is None, NaN, NaT (pandas/numpy), or an empty/sentinel date string."""
    if d is None:
        return True
    try:
        if d != d:
            return True
    except Exception:
        pass
    s = str(d).strip().lower()
    return s in ("", "nat", "nan", "none", "<na>")


def petersen_daily_t_stat_oracle(
    returns: Sequence[float],
    exit_dates: Sequence[Any],
) -> float | None:
    """Petersen (2009) one-way exit-date cluster-robust t-statistic.

    Guarantees sign(t_stat) == sign(mean(returns)) whenever variance > 1e-24.
    """
    r = np.asarray(returns, dtype=np.float64)
    if r.size < 2 or len(exit_dates) != r.size:
        return None
    valid = [
        (float(ret), str(d).strip()[:10])
        for ret, d in zip(r, exit_dates)
        if math.isfinite(float(ret)) and not _is_missing_date(d)
    ]
    n = len(valid)
    if n < 2:
        return None
    r_valid = np.array([v[0] for v in valid], dtype=np.float64)
    avg_r = float(r_valid.mean())
    clusters: dict[str, float] = {}
    for ret, d_str in valid:
        clusters[d_str] = clusters.get(d_str, 0.0) + (ret - avg_r)
    g = len(clusters)
    if g < 2:
        return None
    sum_sq = sum(s * s for s in clusters.values())
    var_mean = sum_sq * (g / (g - 1.0)) / (float(n) * float(n))
    if var_mean <= 1e-24:
        return None
    return avg_r / math.sqrt(var_mean)


def sleeve_max_drawdown_oracle(
    returns: Sequence[float],
    exit_dates: Sequence[Any],
    avg_holding_days: float,
) -> float | None:
    """Equal-trade-notional 1 / (H * k_bar) daily sleeve max drawdown in [-100, 0]."""
    if len(returns) == 0 or len(returns) != len(exit_dates):
        return None
    daily_sums: dict[str, float] = {}
    n_dated = 0
    for ret, d in zip(returns, exit_dates):
        val = float(ret)
        if not math.isfinite(val) or _is_missing_date(d):
            continue
        key = str(d).strip()[:10]
        daily_sums[key] = daily_sums.get(key, 0.0) + val
        n_dated += 1
    if not daily_sums:
        return None
    g = len(daily_sums)
    k_bar = float(n_dated) / float(g)
    h_div = max(1.0, float(avg_holding_days))
    ordered_sums = np.array([daily_sums[k] for k in sorted(daily_sums)], dtype=np.float64)
    sleeve_daily = ordered_sums / (h_div * k_bar)
    equity = np.cumprod(np.maximum(0.0, 1.0 + sleeve_daily / 100.0))
    peaks = np.maximum(1.0, np.maximum.accumulate(equity))
    dd = np.where(peaks > 0.0, (equity / peaks - 1.0) * 100.0, np.nan)
    finite_dd = dd[np.isfinite(dd)]
    return float(finite_dd.min()) if finite_dd.size else None


def two_sided_normal_p_value(t_stat: float) -> float:
    """Two-sided standard normal p-value via stdlib math.erfc."""
    return math.erfc(abs(float(t_stat)) / math.sqrt(2.0))


def bh_fdr_qvalues_oracle(
    p_values: Sequence[float],
    total_trials: int | None = None,
) -> list[float]:
    """Benjamini-Hochberg (1995) step-up FDR q-values in [0, 1]."""
    m = len(p_values)
    if m == 0:
        return []
    big_m = int(total_trials) if total_trials is not None else m
    if big_m < m:
        raise ValueError(f"total_trials ({big_m}) must be >= len(p_values) ({m})")
    clean_p: list[tuple[int, float]] = []
    for idx, p in enumerate(p_values):
        pf = float(p)
        if not math.isfinite(pf) or pf < 0.0 or pf > 1.0:
            raise ValueError(f"p_values[{idx}] must be a finite probability in [0, 1]; got {p!r}")
        clean_p.append((idx, pf))
    indexed = sorted(clean_p, key=lambda pair: pair[1])
    raw_q = [0.0] * m
    running_min = 1.0
    for rank_idx in range(m - 1, -1, -1):
        orig_idx, p_val = indexed[rank_idx]
        rank = rank_idx + 1
        candidate = min(1.0, max(0.0, p_val * big_m / rank))
        running_min = min(running_min, candidate)
        raw_q[orig_idx] = running_min
    return raw_q


def extract_metric(entry: dict[str, Any], *keys: str) -> Any:
    """Resolve a metric from top-level or nested calibrated/oos_metrics/metrics/robustness/oos/summary dicts."""
    containers: list[dict[str, Any]] = [entry]
    for sub in ("calibrated", "oos_metrics", "metrics", "robustness", "oos", "summary"):
        val = entry.get(sub)
        if isinstance(val, dict):
            containers.append(val)
            if sub in ("calibrated", "oos_metrics"):
                for inner in ("metrics", "robustness"):
                    inner_val = val.get(inner)
                    if isinstance(inner_val, dict):
                        containers.append(inner_val)
    for container in containers:
        for k in keys:
            if k in container and container[k] is not None:
                return container[k]
    return None


def _finite_number(value: Any) -> float | None:
    if isinstance(value, (int, float, np.integer, np.floating)) and not isinstance(value, (bool, np.bool_)):
        f = float(value)
        if math.isfinite(f):
            return f
    return None


def _first_finite_in_dict(d: dict[str, Any], keys: tuple[str, ...]) -> float | None:
    for k in keys:
        if k in d:
            num = _finite_number(d[k])
            if num is not None:
                return num
    return None


def has_positive_exdiv_impact(adj_block: Any) -> bool:
    """Recursively verify an adjusted/ex-dividend audit block shows positive dividend uplift or stop-out distortion.

    Handles both flat schemas and nested schemas (e.g., M1's benchmark_raw_vs_adjusted -> horizon,
    by_family -> family, by_horizon, events). Returns False on empty dicts, unavailable blocks,
    or non-positive deltas with zero stop-out impact.
    """
    if not isinstance(adj_block, dict) or not adj_block:
        return False
    if adj_block.get("available") is False:
        return False

    raw_ret_keys = (
        "raw_avg_return_pct",
        "raw_avg_net_return_pct",
        "raw_mean_return_pct",
        "raw_return_pct",
    )
    adj_ret_keys = (
        "adjusted_avg_return_pct",
        "adjusted_avg_net_return_pct",
        "adjusted_mean_return_pct",
        "adjusted_return_pct",
    )
    delta_ret_keys = (
        "delta_pct",
        "avg_delta_pct",
        "return_delta_pct",
        "avg_return_delta_pct",
        "adjusted_minus_raw_pct",
        "dividend_drag_pct",
        "mean_dividend_drag_pct",
        "ex_div_return_delta_pct",
        "avg_dividend_yield_pct",
        "mean_gap_adjustment_pct",
    )
    raw_so_keys = ("raw_stop_outs", "raw_stop_out_count", "raw_stop_out_rate_pct")
    adj_so_keys = ("adjusted_stop_outs", "adjusted_stop_out_count", "adjusted_stop_out_rate_pct")
    pos_so_keys = ("stop_out_reduction", "false_stop_out_count", "spurious_stop_outs")

    def _visit(node: Any) -> bool:
        if isinstance(node, dict):
            if not node or node.get("available") is False:
                return False
            raw_r = _first_finite_in_dict(node, raw_ret_keys)
            adj_r = _first_finite_in_dict(node, adj_ret_keys)
            if raw_r is not None and adj_r is not None and adj_r > raw_r:
                return True
            delta_r = _first_finite_in_dict(node, delta_ret_keys)
            if delta_r is not None and delta_r > 0.0:
                return True

            ret_is_negative = (
                (raw_r is not None and adj_r is not None and adj_r < raw_r)
                or (delta_r is not None and delta_r < 0.0)
            )
            if not ret_is_negative:
                raw_so = _first_finite_in_dict(node, raw_so_keys)
                adj_so = _first_finite_in_dict(node, adj_so_keys)
                if raw_so is not None and adj_so is not None:
                    if adj_so < raw_so:
                        return True
                else:
                    so_delta = _first_finite_in_dict(node, ("stop_out_delta",))
                    if so_delta is not None and so_delta != 0.0:
                        return True
                pos_so = _first_finite_in_dict(node, pos_so_keys)
                if pos_so is not None and pos_so > 0.0:
                    return True

            for val in node.values():
                if isinstance(val, (dict, list, tuple)) and _visit(val):
                    return True
            return False

        if isinstance(node, (list, tuple)):
            for item in node:
                if isinstance(item, (dict, list, tuple)) and _visit(item):
                    return True
            return False

        return False

    return _visit(adj_block)


def bh_subset_bounds_ok(
    p_vals: Sequence[float],
    q_vals: Sequence[float],
    total_trials: Any,
    *,
    tol_raw: float = 2e-3,
    tol_mono: float = 1e-4,
    tol_bound: float = 0.05,
) -> tuple[bool, str]:
    """Verify mathematically sound BH-FDR invariants for a K-element subset of M >= K trials.

    Because hidden trials can place any subset item at full-grid rank r_full in
    [r_sub, r_sub + (M - K)], exact full-grid BH q-values MUST satisfy:
      1) raw bounds: p_i - tol_raw <= q_i <= min(1.0, M * p_i)
      2) monotonicity: p_i <= p_j => q_i <= q_j
      3) exact subset upper bound: q_i <= bh_fdr_qvalues_oracle(p_sorted, total_trials=M)[i]
      4) exact subset lower bound: q_i >= backward_cummin(p_sorted[j] * M / (j + 1 + M - K))[i]
      5) exact oracle match when M == K (all trials reported).
    """
    if len(p_vals) != len(q_vals):
        return False, f"p_vals length ({len(p_vals)}) != q_vals length ({len(q_vals)})"
    k = len(p_vals)
    if not isinstance(total_trials, (int, np.integer)) or isinstance(total_trials, bool):
        return False, f"total_trials must be an integer, not {type(total_trials).__name__} ({total_trials!r})"
    big_m = int(total_trials)
    if big_m < k:
        return False, f"total_trials ({big_m}) < observed subset size ({k})"
    if k == 0:
        return True, ""

    ordered = sorted(
        ((float(p), float(q)) for p, q in zip(p_vals, q_vals)),
        key=lambda pair: (pair[0], pair[1]),
    )
    p_sorted = [pair[0] for pair in ordered]
    q_sorted = [pair[1] for pair in ordered]

    for i, (p_i, q_i) in enumerate(ordered):
        if not (math.isfinite(p_i) and math.isfinite(q_i)):
            return False, f"idx={i}: non-finite p={p_i} or q={q_i}"
        if q_i + tol_raw < p_i:
            return False, f"idx={i}: q ({q_i}) < raw p ({p_i})"
        if q_i > min(1.0, big_m * p_i) + tol_bound:
            return False, f"idx={i}: q ({q_i}) > min(1, M*p) ({min(1.0, big_m * p_i)})"

    for i in range(k - 1):
        if p_sorted[i] <= p_sorted[i + 1] and q_sorted[i] > q_sorted[i + 1] + tol_mono:
            return (
                False,
                f"non-monotone at i={i}: p={p_sorted[i]}->{p_sorted[i + 1]}, q={q_sorted[i]}->{q_sorted[i + 1]}",
            )

    q_upper = bh_fdr_qvalues_oracle(p_sorted, total_trials=big_m)
    for i, (q_obs, q_hi) in enumerate(zip(q_sorted, q_upper)):
        if q_obs > min(q_hi, 1.0) + tol_bound:
            return False, f"idx={i}: q ({q_obs}) exceeds subset upper bound ({min(q_hi, 1.0)})"

    q_lower = [0.0] * k
    running = 1.0
    for idx in range(k - 1, -1, -1):
        r_max = (idx + 1) + (big_m - k)
        cand = min(1.0, max(0.0, p_sorted[idx] * big_m / r_max))
        running = min(running, cand)
        q_lower[idx] = running
    for i, (q_obs, q_lo) in enumerate(zip(q_sorted, q_lower)):
        if q_obs + tol_bound < q_lo:
            return False, f"idx={i}: q ({q_obs}) below subset lower bound ({q_lo})"

    if big_m == k:
        for i, (q_obs, q_exact) in enumerate(zip(q_sorted, q_upper)):
            if abs(q_obs - q_exact) > tol_bound:
                return False, f"idx={i}: M==K exact mismatch q={q_obs} vs oracle={q_exact}"

    return True, ""


# ---------------------------------------------------------------------------
# Static AST & JS Lockstep Parsers (Opaque-Box Contract Audits)
# ---------------------------------------------------------------------------

def find_forbidden_imports(py_path: Path) -> list[str]:
    """Scan a Python source file's AST for forbidden ML/stat/test packages."""
    tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root_pkg = alias.name.split(".")[0].lower()
                if root_pkg in FORBIDDEN_PACKAGES:
                    found.append(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            root_pkg = node.module.split(".")[0].lower()
            if root_pkg in FORBIDDEN_PACKAGES:
                found.append(node.module)
    return sorted(set(found))


def _skip_js_ws_and_comments(source: str, idx: int) -> int:
    """Advance idx past JS whitespace, // line comments, and /* ... */ block comments."""
    n = len(source)
    while idx < n:
        ch = source[idx]
        if ch.isspace():
            idx += 1
        elif ch == "/" and idx + 1 < n and source[idx + 1] == "/":
            nl = source.find("\n", idx + 2)
            idx = n if nl < 0 else nl + 1
        elif ch == "/" and idx + 1 < n and source[idx + 1] == "*":
            end = source.find("*/", idx + 2)
            if end < 0:
                raise ValueError("Unterminated JS block comment")
            idx = end + 2
        else:
            break
    return idx


def _consume_js_string(source: str, idx: int) -> tuple[str, int]:
    """Consume a JS quoted string literal starting at idx; return (unquoted_text, next_idx)."""
    quote_ch = source[idx]
    n = len(source)
    i = idx + 1
    chars: list[str] = []
    while i < n:
        ch = source[i]
        if ch == "\\":
            if i + 1 < n:
                chars.append(source[i + 1])
                i += 2
            else:
                i += 1
            continue
        if quote_ch == "`" and ch == "$" and i + 1 < n and source[i + 1] == "{":
            # Consume balanced template interpolation ${ ... }
            i += 2
            interp_depth = 1
            while i < n and interp_depth > 0:
                i = _skip_js_ws_and_comments(source, i)
                if i >= n:
                    break
                c2 = source[i]
                if c2 in ('"', "'", "`"):
                    _, i = _consume_js_string(source, i)
                elif c2 == "{":
                    interp_depth += 1
                    i += 1
                elif c2 == "}":
                    interp_depth -= 1
                    i += 1
                else:
                    i += 1
            continue
        if ch == quote_ch:
            return "".join(chars), i + 1
        chars.append(ch)
        i += 1
    raise ValueError(f"Unterminated JS string literal starting at index {idx}")


def extract_js_object_keys(source: str, anchor_pattern: str) -> set[str]:
    """Extract top-level (depth-1) identifier or quoted keys from a JS object literal.

    Skips // line comments, /* */ block comments, string literals (with escapes),
    and nested {...} / [...] / (...) structures.
    """
    match = re.search(anchor_pattern, source, flags=re.DOTALL)
    if not match:
        raise ValueError(f"Could not locate JS object literal for pattern: {anchor_pattern}")
    brace_start = source.rfind("{", match.start(), match.end())
    if brace_start < 0:
        brace_start = source.find("{", match.end())
    if brace_start < 0:
        raise ValueError(f"No opening '{{' after match for pattern: {anchor_pattern}")

    n = len(source)
    i = brace_start + 1
    brace_depth = 1
    paren_depth = 0
    bracket_depth = 0
    expect_key = True
    keys: set[str] = set()

    while i < n:
        i = _skip_js_ws_and_comments(source, i)
        if i >= n:
            break
        ch = source[i]

        if brace_depth == 1 and paren_depth == 0 and bracket_depth == 0 and expect_key:
            if ch == "}":
                brace_depth = 0
                break
            candidate_key: str | None = None
            after_key = i
            if ch.isalpha() or ch in ("_", "$"):
                j = i + 1
                while j < n and (source[j].isalnum() or source[j] in ("_", "$")):
                    j += 1
                candidate_key = source[i:j]
                after_key = j
            elif ch in ('"', "'"):
                candidate_key, after_key = _consume_js_string(source, i)

            if candidate_key is not None:
                colon_idx = _skip_js_ws_and_comments(source, after_key)
                if colon_idx < n and source[colon_idx] == ":":
                    keys.add(candidate_key)
                    i = colon_idx + 1
                    expect_key = False
                    continue
            expect_key = False

        if ch in ('"', "'", "`"):
            _, i = _consume_js_string(source, i)
            continue
        if ch == "{":
            brace_depth += 1
        elif ch == "}":
            brace_depth -= 1
            if brace_depth == 0:
                break
        elif ch == "(":
            paren_depth += 1
        elif ch == ")":
            paren_depth = max(0, paren_depth - 1)
        elif ch == "[":
            bracket_depth += 1
        elif ch == "]":
            bracket_depth = max(0, bracket_depth - 1)
        elif ch == "," and brace_depth == 1 and paren_depth == 0 and bracket_depth == 0:
            expect_key = True
        i += 1

    if brace_depth != 0:
        raise ValueError(f"Unbalanced JS object literal for pattern: {anchor_pattern}")
    return keys
