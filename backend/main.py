# backend/main.py
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from hmac import compare_digest
import math
from typing import Any
from fastapi import FastAPI, Depends, Query, UploadFile, File, HTTPException, BackgroundTasks, Header
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
from pathlib import Path
from sqlalchemy import text, select
from sqlalchemy.orm import Session

from backend.services.intraday_feed import (
    IntradayFeedError,
    MIS_SOURCE,
    TPEX_SOURCE,
    YAHOO_SOURCE,
    fetch_intraday_chart,
    fetch_intraday_market_board,
    fetch_intraday_quotes,
    fetch_tpex_board,
)

from backend.database import get_db, init_database_schema
from backend.config import get_settings
from backend.services.data_loader import (
    load_stock_list,
    load_institutional,
    load_kline,
    load_daily_chip_for_date,
    load_custodian,
    load_daily_chip_from_tpex_csv,
    load_daily_chip_auto,
    import_tpex_broker_csv_folder,
)
from backend.services.public_data_loader import (
    load_twse_public_data,
    load_custodian_tdcc,
    load_custodian_tdcc_history,
    delete_kline_before,
    select_active_stock_ids,
    load_yahoo_kline,
    clean_kline_spikes,
    reconcile_stock_kline_from_official,
)
from backend.services.screening_engine import (
    screening_rising_storm,
    screening_high_risk,
    screening_seven_factors,
    screening_triple_confirmation,
    generate_signal,
)
from backend.services.branch_classifier import (
    get_branch_recent_trades,
    list_branches_with_volume,
    next_day_pressure_stocks,
    swing_main_stocks,
    classify_branch_from_history,
    key_branch_stocks,
)
from backend.services.chip_strength import chip_strength_summary, chip_strength_series
from backend.services.backtest import backtest_strong_buy
from backend.services.alert_check import run_alert_check
from backend.services.kline_read import get_kline_metadata, get_kline_series, get_stock_name
from backend.services.chart_ai import openai_chart_analysis
from backend.services.ai_availability import ai_availability_summary
from backend.services.pattern_catalog import get_catalog as pattern_catalog_all
from backend.services.pattern_detector import detect_patterns, detect_all_rule
from backend.services.pattern_ranker import get_pattern_rankings, get_pattern_rank_history_dates
from backend.services.pattern_backtester import run_pattern_rank_backtest, list_pattern_backtest_runs
from backend.services.sinotrade_chip_loader import (
    load_sinotrade_daily_chip,
    load_sinotrade_daily_chip_history,
)
from backend.services.key_branch_analyzer import (
    analyze_stock_key_branches,
    history_coverage,
    DEFAULT_LOOKBACK_DAYS,
    scan_watchlist_build_candidates,
)
from backend.services.branch_overlay import get_stock_branch_overlay
from backend.services.watchlist_store import (
    list_watchlist,
    add_watchlist_stock,
    remove_watchlist_stock,
    clear_watchlist,
    import_watchlist,
)
from backend.services.sql_compat import FOUR_DIGIT_STOCK_SQL
from backend.services.financial_loader import (
    load_financial_two_years,
    ensure_financial_tables,
)
from backend.services.eps_loader import load_real_eps
from backend.services.sinotrade_market_loader import (
    load_stock_list_free,
    load_sinotrade_kline,
    load_real_eps_sinotrade,
    bootstrap_free_data,
)
from backend.services.valuation_engine import (
    build_monthly_pe,
    rebuild_valuation_snapshot,
    get_valuation,
    list_valuations,
    valuation_detail_index,
)
from backend.services.valuation_inputs import valuation_review_queue
from backend.services.entry_signal import build_entry_signals, integrate_strategy_decision
from backend.services.strategy_lab import (
    get_cached_strategy_decision,
    get_strategy_lab_snapshot,
)
from backend.services.industry_taxonomy import stock_search_index, supply_chain_map_payload
from backend.services.stock_analysis import stock_analysis_payload
from backend.services.screen_cache import cached_screen, invalidate_as_of
from backend.services.etf_holdings_loader import (
    load_etf_list,
    load_etf_holdings,
    etf_data_status,
    etf_overview,
    etf_holdings_diff,
    stock_flow_ranking,
    stock_etf_exposure,
    stock_etf_reverse_lookup,
    etf_top_holdings_ranking,
    select_tracked_etf_ids,
    import_github_active_etf_history,
    daily_etf_changes,
    ensure_etf_history_ready,
    etf_recommendations,
)
from backend.services.etf_toolkit import (
    etf_toolkit_payload,
    load_etf_dividend_calendar,
    refresh_etf_price_history,
)
from backend.services.data_status import database_status, stock_data_coverage
from backend.services.data_quality import audit_and_repair_kline_data
from backend.services.job_registry import create_job, get_job, run_in_background, update_job
from backend.services.refresh_pipeline import run_refresh_pipeline
from backend.services.stock_theme import rebuild_stock_theme_cache
from backend.services.stock_theme import list_stock_themes, upsert_stock_theme
from backend.services.stock_theme import get_stock_theme
from backend.services.stock_theme import secondary_refine_theme_cache
from backend.services.stock_profile_loader import enrich_stock_profiles_from_yahoo
from backend.services.stock_profile_loader import enrich_stock_profiles_from_twse_openapi
from backend.services.stock_profile_web_loader import enrich_stock_profiles_from_websites
from backend.services.stock_external_class_loader import enrich_from_twstock_codes
from backend.services.stock_theme_ai_labeler import ai_label_remaining_others
from backend.models import AlertLog

from contextlib import asynccontextmanager
import logging

from backend.services.scheduled_refresh import taipei_today

logger = logging.getLogger(__name__)

_VALID_KLINE_WHERE = (
    "date IS NOT NULL AND typeof(date) = 'text' "
    "AND date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*' "
    "AND open IS NOT NULL AND high IS NOT NULL AND low IS NOT NULL AND close IS NOT NULL "
    "AND volume IS NOT NULL "
    "AND typeof(open) IN ('integer', 'real') AND typeof(high) IN ('integer', 'real') "
    "AND typeof(low) IN ('integer', 'real') AND typeof(close) IN ('integer', 'real') "
    "AND typeof(volume) IN ('integer', 'real') "
    "AND open > 0 AND open < 9e999 AND high > 0 AND high < 9e999 "
    "AND low > 0 AND low < 9e999 AND close > 0 AND close < 9e999 "
    "AND volume > 0 AND volume < 9e999"
)
_DEFAULT_CORS_ORIGINS = [
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:8000",
    "http://127.0.0.1:8000",
]
_MAX_TPEX_CSV_UPLOAD_BYTES = 20 * 1024 * 1024  # 20 MiB


def _resolve_cors_config() -> tuple[list[str], bool]:
    raw = (get_settings().cors_allow_origins or "").strip()
    if not raw:
        return list(_DEFAULT_CORS_ORIGINS), True
    origins = [origin.strip() for origin in raw.split(",") if origin.strip()]
    if not origins:
        return list(_DEFAULT_CORS_ORIGINS), True
    if "*" in origins:
        return ["*"], False
    return origins, True


def _resolve_tpex_import_root() -> Path:
    configured = (get_settings().tpex_csv_import_dir or "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    return (Path(__file__).resolve().parent.parent / "data" / "tpex_csv").resolve()


def _to_date_or_today(value: date | datetime | str | None) -> date:
    """將 DB 查詢回來的日期值（可能是 str/datetime）統一轉為 date。"""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return datetime.strptime(value[:10], "%Y-%m-%d").date()
        except ValueError:
            return taipei_today()
    return taipei_today()


def _latest_valid_kline_date(db: Session, stock_id: str | None = None) -> date | None:
    if stock_id is not None:
        rows = db.execute(
            text(
                f"SELECT DISTINCT date FROM kline_technical "
                f"WHERE stock_id = :sid AND {_VALID_KLINE_WHERE} ORDER BY date DESC"
            ),
            {"sid": stock_id},
        ).fetchall()
    else:
        rows = db.execute(
            text(f"SELECT DISTINCT date FROM kline_technical WHERE {_VALID_KLINE_WHERE} ORDER BY date DESC")
        ).fetchall()
    for r in rows:
        if not r or r[0] is None or isinstance(r[0], (bytes, bytearray, bool)):
            continue
        if isinstance(r[0], datetime):
            return r[0].date()
        if isinstance(r[0], date):
            return r[0]
        raw_full = str(r[0]).strip()
        if len(raw_full) < 10 or (len(raw_full) > 10 and raw_full[10] not in ("T", "t", " ")):
            continue
        raw_d = raw_full[:10]
        if raw_d[4] != "-" or raw_d[7] != "-":
            continue
        if not (
            raw_d[:4].isascii()
            and raw_d[:4].isdigit()
            and raw_d[5:7].isascii()
            and raw_d[5:7].isdigit()
            and raw_d[8:10].isascii()
            and raw_d[8:10].isdigit()
        ):
            continue
        try:
            return date.fromisoformat(raw_d)
        except (TypeError, ValueError, OverflowError):
            continue
    return None


def _latest_common_kline_institutional_date(db: Session) -> date:
    """
    以 K 線最新有效交易日為主（排除 NULL / 0 量佔位列）。
    先前採「K線+法人共同日期」會導致法人晚一天時，篩選頁永遠停在前一日。
    各篩選函式本身已可容忍法人缺口（會使用 <= as_of 的近幾日資料），
    因此直接用 K 線最新日可讓飆風向上/高危險出貨與 K 線同步更新。
    """
    latest = _latest_valid_kline_date(db)
    return latest if latest is not None else taipei_today()


def _collect_page_stock_ids(
    db: Session,
    as_of: date | None = None,
    min_volume: int = 1000,
    limit: int = 300,
) -> list[str]:
    """
    取「其他頁面常用」股票池：
    - 飆風向上
    - 高危險出貨
    - 七因子
    - 隔日賣壓股
    - 波段主力佈局
    - 關鍵分點
    """
    as_of = as_of or _latest_common_kline_institutional_date(db)
    ids: list[str] = []

    def add(items: list[dict], key: str = "stock_id"):
        for it in items:
            v = str(it.get(key, "")).strip()
            if v:
                ids.append(v)

    for label, loader in (
        ("rising", lambda: screening_rising_storm(db, as_of, min_volume=min_volume)[:limit]),
        ("high_risk", lambda: screening_high_risk(db, as_of, rise_threshold_pct=10.0, min_volume=min_volume)[:limit]),
        ("seven_factors", lambda: screening_seven_factors(db, as_of, min_volume=min_volume)[:limit]),
        ("next_day_pressure", lambda: next_day_pressure_stocks(db, as_of, min_net_buy=500)[:limit]),
        ("swing_main", lambda: swing_main_stocks(db, as_of, lookback=20, min_net=2000)[:limit]),
        ("key_branch", lambda: key_branch_stocks(db, as_of, lookback=5, min_total_net=50)[:limit]),
    ):
        try:
            add(loader())
        except Exception as exc:
            logger.warning("Failed collecting %s stock pool on %s: %s", label, as_of, exc)

    # 去重且保留順序
    uniq = list(dict.fromkeys(ids))
    return uniq[:limit]


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """單一啟動/關閉生命週期：執行一次遷移、可選排程與啟動同步，並在關閉時停止排程。"""
    import threading
    from backend.database import SessionLocal

    init_database_schema()
    settings = get_settings()

    if settings.auto_bootstrap_etf_on_start:
        def _startup_etf_bootstrap():
            db = SessionLocal()
            try:
                ensure_etf_history_ready(db)
            except Exception as exc:
                logger.warning("Startup ETF bootstrap failed: %s", exc)
            finally:
                db.close()

        threading.Thread(target=_startup_etf_bootstrap, daemon=True).start()

    scheduler = None
    if settings.scheduler_enabled:
        try:
            from apscheduler.schedulers.background import BackgroundScheduler

            scheduler = BackgroundScheduler(timezone=settings.scheduler_timezone)

            def _daily_post_close():
                db = SessionLocal()
                try:
                    run_refresh_pipeline(db, mode="daily")
                except Exception as exc:
                    logger.warning("Scheduled daily post-close refresh failed: %s", exc)
                finally:
                    db.close()

            scheduler.add_job(_daily_post_close, "cron", day_of_week="mon-fri", hour=15, minute=45, id="daily_post_close")
            # ETF 揭露較晚，晚間再補一次；外部 GitHub Actions 可作為冷啟動平台的主要觸發器。
            scheduler.add_job(_daily_post_close, "cron", day_of_week="mon-fri", hour=21, minute=40, id="daily_post_close_retry")
            scheduler.start()
        except Exception as exc:
            logger.warning("Failed to start background scheduler: %s", exc)
            scheduler = None

    if getattr(settings, "auto_sync_sinotrade_on_start", False):
        db = SessionLocal()
        try:
            ids_cfg = (getattr(settings, "auto_sync_sinotrade_stock_ids", "") or "").strip()
            if ids_cfg:
                stock_ids = [s.strip() for s in ids_cfg.split(",") if s.strip()]
            else:
                stock_ids = _collect_page_stock_ids(
                    db=db,
                    min_volume=getattr(settings, "auto_sync_sinotrade_min_volume", 1000),
                    limit=getattr(settings, "auto_sync_sinotrade_limit", 200),
                )
                if not stock_ids:
                    stock_ids = select_active_stock_ids(
                        db,
                        min_volume=getattr(settings, "auto_sync_sinotrade_min_volume", 1000),
                        limit=getattr(settings, "auto_sync_sinotrade_limit", 200),
                    )
            if stock_ids:
                load_sinotrade_daily_chip(db, stock_ids)
        except Exception as exc:
            logger.warning("Startup Sinotrade auto-sync failed: %s", exc)
        finally:
            db.close()

    try:
        yield
    finally:
        if scheduler is not None:
            try:
                scheduler.shutdown(wait=False)
            except Exception as exc:
                logger.warning("Scheduler shutdown failed: %s", exc)


app = FastAPI(title="籌碼策略選股軟體", version="0.2.0", lifespan=lifespan)
app.add_middleware(GZipMiddleware, minimum_size=500)
_cors_origins, _cors_credentials = _resolve_cors_config()
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=_cors_credentials,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/api/health")
def health():
    return {"status": "ok"}


@app.get("/api/ai/availability")
def api_ai_availability():
    """檢測 Gemini / OpenAI相容 / OpenRouter 免費模型可用性。"""
    return ai_availability_summary()


@app.post("/api/data/load-stock-list")
def api_load_stock_list(db: Session = Depends(get_db)):
    n = load_stock_list(db)
    theme = rebuild_stock_theme_cache(db)
    return {"loaded": n, "theme_rebuilt": theme.get("count", 0), "theme_updated_at": theme.get("updated_at")}


@app.post("/api/data/load-institutional")
def api_load_institutional(
    start: date = Query(..., description="start date"),
    end: date | None = Query(None, description="end date"),
    db: Session = Depends(get_db),
):
    if end is not None and end < start:
        raise HTTPException(status_code=400, detail="end 不可早於 start")
    n = load_institutional(db, start, end)
    return {"loaded": n}


@app.post("/api/data/load-kline")
def api_load_kline(
    stock_id: str = Query(..., description="stock id"),
    start: date = Query(..., description="start date"),
    end: date | None = Query(None, description="end date"),
    db: Session = Depends(get_db),
):
    if end is not None and end < start:
        raise HTTPException(status_code=400, detail="end 不可早於 start")
    n = load_kline(db, stock_id, start, end)
    return {"loaded": n}


@app.post("/api/data/load-custodian")
def api_load_custodian(
    d: date = Query(..., description="date"),
    db: Session = Depends(get_db),
):
    n = load_custodian(db, d)
    return {"loaded": n}


@app.post("/api/data/load-public-twse")
def api_load_public_twse(
    start: date = Query(..., description="start date"),
    end: date | None = Query(None, description="end date"),
    max_workers: int = Query(6, ge=1, le=8, description="並行抓取上限"),
    db: Session = Depends(get_db),
):
    """公開資料備援：用 TWSE 公開 API 匯入 K 線與三大法人（不依賴 FinMind 額度）。"""
    end = end or start
    if end < start:
        raise HTTPException(status_code=400, detail="end 不可早於 start")
    return load_twse_public_data(db, start, end, max_workers=max_workers)


@app.post("/api/data/load-yahoo-kline")
def api_load_yahoo_kline(
    start: date = Query(..., description="起始日（含）"),
    end: date | None = Query(None, description="結束日（含）；不給則等於 start"),
    stock_ids: str | None = Query(None, description="逗號分隔代號；若省略則抓 stock_basic 全部"),
    max_workers: int = Query(10, ge=1, le=16),
    db: Session = Depends(get_db),
):
    """Yahoo Finance 日線載入（不含法人、不含分點籌碼）。
    注意：Yahoo 常回 HTTP 429 封鎖，建議改用 load-public-twse 或永豐 DJ K 線。
    """
    end = end or start
    if end < start:
        raise HTTPException(status_code=400, detail="end 不可早於 start")
    ids = [s.strip() for s in (stock_ids or "").split(",") if s.strip()] if stock_ids else []
    return load_yahoo_kline(db, ids, start, end, max_workers=max_workers)


@app.post("/api/data/load-financials")
def api_load_financials(
    years: int = Query(2, ge=1, le=5, description="回補近幾年（月營收與EPS）"),
    batch_size: int = Query(120, ge=20, le=300, description="保留參數（相容舊版）"),
    db: Session = Depends(get_db),
):
    """
    建立並載入財務資料表：
    - monthly_revenue（含 yoy_pct）
    - quarterly_eps（PE 反推近似值；真實 EPS 請用 /api/data/load-real-eps）
    """
    ensure_financial_tables(db)
    return load_financial_two_years(db, years=years, batch_size=batch_size)


@app.post("/api/data/bootstrap-free")
def api_bootstrap_free(
    limit: int = Query(0, ge=0, description="只處理前 N 檔（0=全市場）"),
    bars: int = Query(1280, ge=240, le=1280, description="每檔抓幾根日K（1280≈5年）"),
    max_workers: int = Query(6, ge=1, le=10),
    db: Session = Depends(get_db),
):
    """
    全免費資料一鍵初始化（不需任何付費 token）：
    1. TWSE/TPEx OpenAPI 股票清單
    2. 永豐證券(DJ) 日 K 約 5 年 + 技術指標
    3. 永豐證券(DJ) 季 EPS 20 季
    4. 月均 PE + 六階估值快照
    以背景 job 執行，回傳 job_id 供輪詢 /api/jobs/{id}。
    """
    job_id = create_job("bootstrap_free")

    def _work():
        from backend.database import SessionLocal
        from backend.services.job_registry import update_job
        session = SessionLocal()
        try:
            return bootstrap_free_data(
                session,
                limit=limit,
                bars=bars,
                max_workers=max_workers,
                progress_cb=lambda stage, pct: update_job(job_id, message=stage, progress=pct),
            )
        finally:
            session.close()

    run_in_background(job_id, _work)
    return {"job_id": job_id, "status": "pending"}


@app.post("/api/data/load-stock-list-free")
def api_load_stock_list_free(db: Session = Depends(get_db)):
    """TWSE/TPEx OpenAPI 股票清單（免 FinMind）。"""
    return load_stock_list_free(db)


@app.post("/api/data/load-sinotrade-kline")
def api_load_sinotrade_kline(
    stock_ids: str | None = Query(None, description="逗號分隔；空=全部 stock_basic"),
    bars: int = Query(1280, ge=60, le=1280),
    max_workers: int = Query(6, ge=1, le=10),
    db: Session = Depends(get_db),
):
    """永豐(DJ) 日 K 載入，一次最多約 5 年。"""
    if stock_ids:
        ids = [s.strip() for s in stock_ids.split(",") if s.strip()]
    else:
        rows = db.execute(
            text(f"SELECT stock_id FROM stock_basic WHERE {FOUR_DIGIT_STOCK_SQL}")
        ).fetchall()
        ids = [str(r[0]) for r in rows]
    return load_sinotrade_kline(db, ids, bars=bars, max_workers=max_workers)


@app.post("/api/data/load-sinotrade-kline-job")
def api_load_sinotrade_kline_job(
    stock_ids: str | None = Query(None, description="逗號分隔；空=全部 stock_basic"),
    bars: int = Query(240, ge=60, le=1280),
    limit: int = Query(0, ge=0, le=5000, description="最多處理前 N 檔；0=全市場"),
    only_missing_or_partial: bool = Query(True, description="只補 K 線少於 bars 的股票"),
    max_workers: int = Query(6, ge=1, le=10),
):
    """
    背景補抓永豐(DJ) 日 K，回傳 job_id 供 /api/jobs/{id} 輪詢。
    預設用 240 根，適合免費靜態版維持全市場近一年 K 線。
    """
    job_id = create_job("load_sinotrade_kline")

    def _work():
        from backend.database import SessionLocal

        session = SessionLocal()
        try:
            update_job(job_id, message="準備股票清單", progress=3)
            if session.execute(text("SELECT COUNT(*) FROM stock_basic")).fetchone()[0] == 0:
                stock_list_result = load_stock_list_free(session)
                if stock_list_result.get("error"):
                    raise RuntimeError(str(stock_list_result["error"]))

            if stock_ids:
                ids = [s.strip() for s in stock_ids.split(",") if s.strip()]
            else:
                rows = session.execute(
                    text(f"SELECT stock_id FROM stock_basic WHERE {FOUR_DIGIT_STOCK_SQL} ORDER BY stock_id")
                ).fetchall()
                ids = [str(r[0]) for r in rows]

            if only_missing_or_partial:
                counts = {
                    str(r[0]): int(r[1] or 0)
                    for r in session.execute(
                        text("SELECT stock_id, COUNT(*) FROM kline_technical GROUP BY stock_id")
                    ).fetchall()
                }
                ids = [sid for sid in ids if counts.get(sid, 0) < bars]

            if limit > 0:
                ids = ids[:limit]

            if not ids:
                return {"status": "already_ready", "bars": bars, "stocks_requested": 0}

            update_job(job_id, message=f"補抓 K 線 0/{len(ids)}", progress=8)
            return load_sinotrade_kline(
                session,
                ids,
                bars=bars,
                max_workers=max_workers,
                progress_cb=lambda i, n: update_job(
                    job_id,
                    message=f"補抓 K 線 {i}/{n}",
                    progress=8 + int(i / max(n, 1) * 88),
                ),
            )
        finally:
            session.close()

    run_in_background(job_id, _work)
    return {"job_id": job_id, "status": "pending"}


@app.post("/api/data/load-eps-sinotrade")
def api_load_eps_sinotrade(
    stock_ids: str | None = Query(None, description="逗號分隔；空=全部 stock_basic"),
    max_workers: int = Query(6, ge=1, le=10),
    db: Session = Depends(get_db),
):
    """永豐(DJ) 季損益頁抓真實單季 EPS（20 季）。"""
    if stock_ids:
        ids = [s.strip() for s in stock_ids.split(",") if s.strip()]
    else:
        rows = db.execute(
            text(f"SELECT stock_id FROM stock_basic WHERE {FOUR_DIGIT_STOCK_SQL}")
        ).fetchall()
        ids = [str(r[0]) for r in rows]
    return load_real_eps_sinotrade(db, ids, max_workers=max_workers)


@app.post("/api/data/load-real-eps")
def api_load_real_eps(
    years: int = Query(5, ge=1, le=10),
    source: str = Query("auto", description="auto | mops | finmind | openapi"),
    background: bool = Query(False),
    db: Session = Depends(get_db),
):
    """載入真實季 EPS（MOPS 優先，FinMind 備援）。"""
    source_norm = (source or "auto").strip().lower()
    if source_norm not in {"auto", "mops", "finmind", "openapi"}:
        raise HTTPException(status_code=400, detail="source 僅支援 auto、mops、finmind、openapi")
    if background:
        job_id = create_job("load_real_eps")

        def _work():
            from backend.database import SessionLocal
            session = SessionLocal()
            try:
                return load_real_eps(session, years=years, source=source_norm)
            finally:
                session.close()

        run_in_background(job_id, _work)
        return {"job_id": job_id, "status": "pending"}
    return load_real_eps(db, years=years, source=source_norm)


@app.post("/api/data/build-monthly-pe")
def api_build_monthly_pe(
    years: int = Query(5, ge=1, le=10),
    background: bool = Query(False),
    db: Session = Depends(get_db),
):
    if background:
        job_id = create_job("build_monthly_pe")

        def _work():
            from backend.database import SessionLocal
            session = SessionLocal()
            try:
                return build_monthly_pe(session, years=years)
            finally:
                session.close()

        run_in_background(job_id, _work)
        return {"job_id": job_id, "status": "pending"}
    return build_monthly_pe(db, years=years)


@app.post("/api/valuation/rebuild")
def api_valuation_rebuild(
    as_of: date | None = Query(None),
    background: bool = Query(True),
    db: Session = Depends(get_db),
):
    if background:
        job_id = create_job("valuation_rebuild")

        def _work():
            from backend.database import SessionLocal
            session = SessionLocal()
            try:
                effective_as_of = as_of or _latest_valid_kline_date(session) or taipei_today()
                pe = build_monthly_pe(session, years=5, as_of=effective_as_of)
                snapshot = rebuild_valuation_snapshot(session, as_of=effective_as_of)
                return {"monthly_pe": pe, "valuation": snapshot}
            finally:
                session.close()

        run_in_background(job_id, _work)
        return {"job_id": job_id, "status": "pending"}
    effective_as_of = as_of or _latest_valid_kline_date(db) or taipei_today()
    pe = build_monthly_pe(db, years=5, as_of=effective_as_of)
    snapshot = rebuild_valuation_snapshot(db, as_of=effective_as_of)
    return {"monthly_pe": pe, "valuation": snapshot}


@app.get("/api/valuation")
def api_valuation_list(
    tier: str | None = Query(None),
    min_eps: float | None = Query(None, ge=-1e6, le=1e6, allow_inf_nan=False),
    grade: str | None = Query(None),
    status: str | None = Query(None),
    industry: str | None = Query(None),
    precise_group: str | None = Query(None),
    forecast_method: str | None = Query(None),
    confidence: str | None = Query(None),
    q: str | None = Query(None),
    stock_ids: str | None = Query(None),
    sort: str = Query("annual_eps_est"),
    direction: str = Query("desc"),
    limit: int = Query(200, ge=1, le=5000),
    offset: int = Query(0, ge=0, le=100_000),
    db: Session = Depends(get_db),
):
    items = list_valuations(
        db,
        tier=(tier or "").strip() or None,
        min_eps=min_eps,
        grade=(grade or "").strip() or None,
        status=(status or "").strip() or None,
        q=(q or "").strip() or None,
        stock_ids=(stock_ids or "").strip() or None,
        sort=(sort or "annual_eps_est").strip() or "annual_eps_est",
        direction=(direction or "desc").strip() or "desc",
        limit=limit,
        offset=offset,
        industry=(industry or "").strip() or None,
        precise_group=(precise_group or "").strip() or None,
        forecast_method=(forecast_method or "").strip() or None,
        confidence=(confidence or "").strip() or None,
    )
    return {"count": len(items), "items": items}


@app.get("/api/valuation/detail-index")
def api_valuation_detail_index(
    quarters: int = Query(8, ge=4, le=12),
    db: Session = Depends(get_db),
):
    """All-market recent quarterly EPS for static valuation cards."""
    return valuation_detail_index(db, quarters=quarters)


@app.get("/api/valuation/review-queue")
def api_valuation_review_queue(db: Session = Depends(get_db)):
    return valuation_review_queue(db)


@app.get("/api/valuation/{stock_id}")
def api_valuation_stock(
    stock_id: str,
    as_of: date | None = Query(None),
    db: Session = Depends(get_db),
):
    return get_valuation(db, stock_id, as_of=as_of)


def _sanitize_json_finite(value: Any) -> Any:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, dict):
        return {
            (k if isinstance(k, str) else str(k)): _sanitize_json_finite(v)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple, set)):
        return [_sanitize_json_finite(v) for v in value]
    if hasattr(value, "item") and callable(value.item):
        try:
            return _sanitize_json_finite(value.item())
        except Exception:
            pass
    return value


@app.get("/api/jobs/{job_id}")
def api_job_status(job_id: str):
    job = get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="job not found")
    return _sanitize_json_finite(job)


@app.get("/api/data/status")
def api_data_status(db: Session = Depends(get_db)):
    """資料庫整體狀態摘要：各資料分類、日期範圍、覆蓋率與儲存量。"""
    return database_status(db)


@app.get("/api/data/coverage/stocks")
def api_stock_data_coverage(
    q: str = Query("", description="搜尋代號/名稱/產業"),
    market: str = Query("", description="all | twse | tpex"),
    kline_status: str = Query("", description="all | ready | partial | missing | stale"),
    limit: int = Query(500, ge=1, le=5000),
    offset: int = Query(0, ge=0, le=100_000),
    db: Session = Depends(get_db),
):
    """逐股資料覆蓋率，供資料管理頁篩選缺 K 線或資料不足的股票。"""
    return stock_data_coverage(
        db,
        q=q,
        market=market,
        kline_status=kline_status,
        limit=limit,
        offset=offset,
    )


@app.post("/api/data/audit-kline-job")
def api_audit_kline_job(
    fix: bool = Query(True),
    lookback_days: int = Query(45, ge=14, le=3650),
):
    """Run recent all-market K-line QA in the background; safe repairs only affect x1000 volume rows."""
    job_id = create_job("audit_kline")

    def _work():
        from backend.database import SessionLocal

        session = SessionLocal()
        try:
            update_job(job_id, progress=25, message="掃描同股成交量單位與 OHLC")
            return audit_and_repair_kline_data(session, fix=fix, lookback_days=lookback_days)
        finally:
            session.close()

    run_in_background(job_id, _work)
    return {"job_id": job_id, "status": "pending", "fix": fix, "lookback_days": lookback_days}


def _require_admin_refresh_token(x_admin_token: str | None) -> None:
    expected = (get_settings().admin_refresh_token or "").strip()
    if not expected:
        raise HTTPException(status_code=503, detail="ADMIN_REFRESH_TOKEN 未設定，拒絕執行雲端刷新")
    if not x_admin_token or not compare_digest(str(x_admin_token), expected):
        raise HTTPException(status_code=403, detail="invalid admin token")


def _require_admin_if_configured(x_admin_token: str | None) -> None:
    expected = (get_settings().admin_refresh_token or "").strip()
    if not expected:
        return
    if not x_admin_token or not compare_digest(str(x_admin_token), expected):
        raise HTTPException(status_code=403, detail="invalid admin token")


@app.post("/api/admin/refresh-data")
def api_admin_refresh_data(
    mode: str = Query("daily", description="daily | full | bootstrap | warm"),
    background: bool = Query(True),
    x_admin_token: str | None = Header(None),
    db: Session = Depends(get_db),
):
    _require_admin_refresh_token(x_admin_token)
    mode = (mode or "daily").strip().lower()
    if mode not in {"daily", "full", "bootstrap", "warm"}:
        raise HTTPException(status_code=400, detail="mode must be daily, full, bootstrap, or warm")

    if not background:
        return run_refresh_pipeline(db, mode=mode)

    job_id = create_job(f"refresh_{mode}")

    def _work():
        from backend.database import SessionLocal

        session = SessionLocal()
        try:
            return run_refresh_pipeline(
                session,
                mode=mode,
                progress_cb=lambda message, progress: update_job(job_id, message=message, progress=progress),
            )
        finally:
            session.close()

    run_in_background(job_id, _work)
    return {"job_id": job_id, "status": "pending", "mode": mode}


@app.post("/api/data/rebuild-stock-themes")
def api_rebuild_stock_themes(
    db: Session = Depends(get_db),
):
    """
    全量重建 stock_theme_cache，讓所有股票都有精細族群與熱門標籤。
    """
    return rebuild_stock_theme_cache(db)


@app.post("/api/data/bootstrap-stock-themes")
def api_bootstrap_stock_themes(
    refresh_stock_list: bool = Query(True, description="是否先更新 stock_basic 後再重建主題"),
    db: Session = Depends(get_db),
):
    """
    自動抓取股票主檔並建立精細族群/熱門標籤資料庫（可再到維護頁手動修正）。
    """
    loaded = 0
    if refresh_stock_list:
        loaded = load_stock_list(db)
    rebuilt = rebuild_stock_theme_cache(db)
    return {
        "ok": True,
        "stock_list_loaded": loaded,
        "themes_rebuilt": rebuilt.get("count", 0),
        "updated_at": rebuilt.get("updated_at"),
    }


@app.post("/api/data/refine-stock-themes")
def api_refine_stock_themes(
    db: Session = Depends(get_db),
):
    """
    全市場二次細分批次：針對 *-其他 群組再依名稱/標籤/題材關鍵字細分。
    """
    return secondary_refine_theme_cache(db)


@app.post("/api/data/enrich-stock-profiles")
def api_enrich_stock_profiles(
    only_missing: bool = Query(True),
    max_workers: int = Query(12, ge=1, le=24),
    limit: int | None = Query(None, ge=1, le=5000),
    db: Session = Depends(get_db),
):
    """
    從 Yahoo 補抓公司描述文字到 stock_profile，供主題細分使用。
    """
    return enrich_stock_profiles_from_yahoo(
        db,
        only_missing=only_missing,
        max_workers=max_workers,
        limit=limit,
    )


@app.post("/api/data/enrich-stock-profiles-twse")
def api_enrich_stock_profiles_twse(
    db: Session = Depends(get_db),
):
    """
    以 TWSE OpenAPI 公司基本資料補齊 stock_profile（名稱/簡稱/網址）。
    """
    return enrich_stock_profiles_from_twse_openapi(db)


@app.post("/api/data/enrich-stock-profiles-web")
def api_enrich_stock_profiles_web(
    only_other_group: bool = Query(True, description="是否只處理 *-其他 的股票"),
    max_workers: int = Query(10, ge=1, le=20),
    limit: int | None = Query(None, ge=1, le=5000),
    db: Session = Depends(get_db),
):
    """
    從公司網址抓首頁 title/meta/關鍵字文字，補強細分語意。
    """
    return enrich_stock_profiles_from_websites(
        db,
        only_other_group=only_other_group,
        max_workers=max_workers,
        limit=limit,
    )


@app.post("/api/data/enrich-stock-classes-external")
def api_enrich_stock_classes_external(
    db: Session = Depends(get_db),
):
    """
    匯入外部股票平台分類資料（twstock 公開分類庫）。
    """
    return enrich_from_twstock_codes(db)


@app.post("/api/data/ai-label-remaining-themes")
def api_ai_label_remaining_themes(
    max_items: int = Query(100, ge=1, le=500),
    db: Session = Depends(get_db),
):
    """
    將目前 *-其他 的股票丟給 AI 補上精細族群（只更新這批，不動其他）。
    """
    return ai_label_remaining_others(db, max_items=max_items)


@app.get("/api/themes/stocks")
def api_list_stock_themes(
    q: str = Query("", description="可搜尋代號/名稱/精細族群/標籤"),
    limit: int = Query(200, ge=1, le=1000),
    offset: int = Query(0, ge=0, le=100_000),
    db: Session = Depends(get_db),
):
    return list_stock_themes(db, q=q, limit=limit, offset=offset)


@app.get("/api/stocks/{stock_id}/theme")
def api_stock_theme(
    stock_id: str,
    db: Session = Depends(get_db),
):
    try:
        return get_stock_theme(db, stock_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.post("/api/themes/stocks/upsert")
def api_upsert_stock_theme(
    stock_id: str = Query(..., description="股票代號"),
    precise_group: str = Query("", description="精細族群"),
    hot_tags: str = Query("", description="逗號分隔熱門標籤"),
    db: Session = Depends(get_db),
):
    tags = [x.strip() for x in (hot_tags or "").split(",") if x.strip()]
    try:
        return upsert_stock_theme(
            db,
            stock_id=stock_id,
            precise_group=precise_group,
            hot_tags=tags,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/data/clean-kline-spikes")
def api_clean_kline_spikes(
    spike_ratio: float = Query(1.40, ge=1.15, le=3.0, description="孤立尖峰倍率門檻"),
    dry_run: bool = Query(False, description="True=僅回報不刪除"),
    db: Session = Depends(get_db),
):
    """清除資料庫中由 Yahoo 還原價切換造成的孤立 spike K 棒（該日暴漲/暴跌但次日恢復）。"""
    return clean_kline_spikes(db, spike_ratio=spike_ratio, dry_run=dry_run)


def _catch_up_latest_impl(db: Session, end: date, max_workers: int) -> dict:
    """
    自動從 kline_technical 當前最新日期 +1 補到指定日期（預設今天）。
    使用 TWSE/TPEX 公開 API（K 線 + 三大法人），不依賴 Yahoo（常被 429 封鎖）。
    若 K 線已最新但法人資料缺失，會自動回補近 35 日法人。
    適合每日盤後呼叫；若已經是最新則回 skipped。
    """
    last_d = _latest_valid_kline_date(db)
    if last_d is None:
        return {"status": "empty_db", "message": "資料庫尚未有任何 K 線，請先執行初始載入"}
    inst_max_row = db.execute(text("SELECT MAX(date) FROM institutional_daily")).fetchone()
    inst_max = _to_date_or_today(inst_max_row[0]) if inst_max_row and inst_max_row[0] else None
    if inst_max is None:
        inst_start = last_d - timedelta(days=35)
        result = load_twse_public_data(db, inst_start, last_d, max_workers=max_workers)
        result.update({
            "status": "institutional_backfilled",
            "latest_in_db": str(last_d),
            "message": "K 線已最新，已回補三大法人資料",
            "source": "twse_tpex_public",
        })
        return result
    start = last_d + timedelta(days=1)
    if start > end:
        return {
            "status": "already_latest",
            "latest_in_db": str(last_d),
            "target": str(end),
            "message": "資料庫已是最新，無需補抓",
        }
    result = load_twse_public_data(db, start, end, max_workers=max_workers)
    result.update({
        "status": "catched_up",
        "latest_before": str(last_d),
        "latest_target": str(end),
        "source": "twse_tpex_public",
        "note": "含 K 線與三大法人；分點請用永豐/SinoTrade 或櫃買 CSV",
    })
    return result


@app.post("/api/data/catch-up-latest")
def api_catch_up_latest(
    until: date | None = Query(None, description="補到哪一天（含）；預設=今天"),
    max_workers: int = Query(6, ge=1, le=8),
    db: Session = Depends(get_db),
):
    return _catch_up_latest_impl(db, until or taipei_today(), max_workers=max_workers)


@app.post("/api/data/catch-up-latest-job")
def api_catch_up_latest_job(
    until: date | None = Query(None, description="補到哪一天（含）；預設=今天"),
    max_workers: int = Query(6, ge=1, le=8),
):
    """背景補到最新交易資料，回傳 job_id 供 /api/jobs/{id} 輪詢。"""
    job_id = create_job("catch_up_latest")
    end = until or taipei_today()

    def _work():
        from backend.database import SessionLocal

        session = SessionLocal()
        try:
            update_job(job_id, message="檢查最新 K 線日期", progress=8)
            result = _catch_up_latest_impl(session, end, max_workers=max_workers)
            update_job(job_id, message=result.get("message") or "補抓完成", progress=96)
            return result
        finally:
            session.close()

    run_in_background(job_id, _work)
    return {"job_id": job_id, "status": "pending"}


@app.post("/api/data/invalidate-screen-cache")
def api_invalidate_screen_cache(
    as_of: date | None = Query(None, description="只清除指定基準日；省略則全清"),
    db: Session = Depends(get_db),
):
    """清除篩選結果快取（法人/K 線補抓後若頁面仍顯示空，可手動呼叫）。"""
    deleted = invalidate_as_of(db, as_of=as_of)
    return {"deleted": deleted, "as_of": str(as_of) if as_of else None}


# ---------------------------------------------------------------------------
# ETF 每日持股進出（免費來源：TWSE OpenAPI 清單 + MoneyDJ 持股明細）
# ---------------------------------------------------------------------------

@app.get("/api/etf/status")
def api_etf_status(db: Session = Depends(get_db)):
    """ETF 資料狀態：是否已載入持股、最新日期、能否計算進出。"""
    return etf_data_status(db)


@app.post("/api/etf/ensure-history")
def api_etf_ensure_history(db: Session = Depends(get_db)):
    """回補歷史快照（GitHub CSV）並抓取最新 MoneyDJ，讓每日加減倉可計算。"""
    return ensure_etf_history_ready(db)


def _strict_int_or_zero(value: Any) -> int:
    if value is None or isinstance(value, bool):
        return 0
    try:
        fv = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    return int(fv) if math.isfinite(fv) else 0


def _run_etf_toolkit_sync(
    session: Session,
    *,
    job_id: str,
    tracked_ids: list[str],
    target_date: date,
    max_workers: int,
    price_progress: int,
    dividend_progress: int,
) -> dict[str, Any]:
    """Run tracked ETF price history + official dividend calendar sync with fail-closed gates."""
    if not tracked_ids:
        err = "no tracked ETFs available for toolkit refresh"
        return {
            "tracked_etf_count": 0,
            "target_date": target_date.isoformat(),
            "price_history": {"status": "failed", "coverage_ok": False, "error": err, "errors": [err]},
            "dividend_calendar": {"status": "failed", "covered_etfs": 0, "error": err, "errors": [err]},
            "errors": [err],
            "status": "failed",
        }

    update_job(job_id, message="更新 ETF 歷史價格", progress=price_progress)
    try:
        price_history = refresh_etf_price_history(
            session,
            etf_ids=tracked_ids,
            as_of=target_date,
            max_workers=max_workers,
        )
    except Exception as exc:
        session.rollback()
        err = str(exc)[:300]
        price_history = {
            "status": "failed",
            "coverage_ok": False,
            "error": err,
            "errors": [err],
        }

    update_job(job_id, message="更新 ETF 官方配息行事曆", progress=dividend_progress)
    try:
        dividend_calendar = load_etf_dividend_calendar(
            session,
            etf_ids=tracked_ids,
            as_of=target_date,
        )
    except Exception as exc:
        session.rollback()
        err = str(exc)[:300]
        dividend_calendar = {
            "status": "failed",
            "covered_etfs": 0,
            "error": err,
            "errors": [err],
        }

    price_res = price_history if isinstance(price_history, dict) else {}
    div_res = dividend_calendar if isinstance(dividend_calendar, dict) else {}
    price_ok = price_res.get("coverage_ok") is True and price_res.get("status") != "failed"
    covered_etfs = _strict_int_or_zero(div_res.get("covered_etfs"))
    dividend_ok = bool(
        tracked_ids
        and div_res.get("status") == "success"
        and covered_etfs >= len(tracked_ids)
    )

    errors: list[str] = []
    if not price_ok:
        p_errs = price_res.get("errors")
        if isinstance(p_errs, list) and p_errs:
            errors.extend(str(e) for e in p_errs)
        elif price_res.get("error"):
            errors.append(str(price_res["error"]))
        else:
            errors.append("ETF price freshness gate failed")
    if not dividend_ok:
        d_errs = div_res.get("errors")
        if isinstance(d_errs, list) and d_errs:
            errors.extend(str(e) for e in d_errs)
        elif div_res.get("error"):
            errors.append(str(div_res["error"]))
        else:
            errors.append(
                f"ETF dividend coverage gate failed: {covered_etfs}/{len(tracked_ids)}"
            )

    return _sanitize_json_finite(
        {
            "tracked_etf_count": len(tracked_ids),
            "target_date": target_date.isoformat(),
            "price_history": price_history,
            "dividend_calendar": dividend_calendar,
            "errors": errors,
            "status": "success" if not errors else "failed",
        }
    )


@app.post("/api/etf/ensure-history-job")
def api_etf_ensure_history_job(
    passive_limit: int = Query(30, ge=0, le=100),
    max_workers: int = Query(4, ge=1, le=6),
    include_toolkit: bool = Query(True, description="是否一併更新 ETF 歷史價格與官方配息行事曆"),
    as_of: date | None = Query(None, description="目標交易日 YYYY-MM-DD；省略=最新有效 K 線日"),
):
    """背景回補 ETF 歷史快照、抓取最新持股並同步工具箱價格/配息，回傳 job_id 供 /api/jobs/{id} 輪詢。"""
    job_id = create_job("etf_ensure_history")

    def _work():
        from backend.database import SessionLocal

        session = SessionLocal()
        try:
            out: dict[str, Any] = {"status_before": etf_data_status(session)}
            update_job(job_id, message="載入 ETF 清單", progress=8)
            if session.execute(text("SELECT COUNT(*) FROM etf_basic")).fetchone()[0] == 0:
                out["list"] = load_etf_list(session)

            if int(out["status_before"].get("snapshot_days") or 0) < 2:
                update_job(job_id, message="回補主動式 ETF 歷史快照", progress=20)
                out["github_import"] = import_github_active_etf_history(session)

            update_job(job_id, message="抓取 ETF 最新持股 0/0", progress=35)
            out["moneydj_load"] = load_etf_holdings(
                session,
                include_passive=True,
                passive_limit=passive_limit,
                max_workers=max_workers,
                progress_cb=lambda i, n: update_job(
                    job_id,
                    message=f"抓取 ETF 最新持股 {i}/{n}",
                    progress=35 + int(i / max(n, 1) * 33),
                ),
            )
            holdings_errors: list[str] = []
            moneydj_res = out.get("moneydj_load")
            if isinstance(moneydj_res, dict):
                etf_requested = _strict_int_or_zero(moneydj_res.get("etf_requested"))
                etf_loaded = _strict_int_or_zero(moneydj_res.get("etf_loaded"))
                if etf_requested > 0 and etf_loaded == 0:
                    failed_raw = moneydj_res.get("failed")
                    sample = ""
                    if isinstance(failed_raw, list) and failed_raw:
                        first = failed_raw[0]
                        if isinstance(first, dict):
                            sample = f" ({first.get('etf_id')}: {first.get('error')})"
                        else:
                            sample = f" ({first})"
                    holdings_errors.append(
                        f"ETF holdings load failed for all {etf_requested} requested ETFs{sample}"
                    )

            if include_toolkit:
                tracked_ids = select_tracked_etf_ids(
                    session,
                    include_passive=True,
                    passive_limit=passive_limit,
                )
                target_date = as_of or _latest_valid_kline_date(session) or taipei_today()
                toolkit_out = _run_etf_toolkit_sync(
                    session,
                    job_id=job_id,
                    tracked_ids=tracked_ids,
                    target_date=target_date,
                    max_workers=max_workers,
                    price_progress=72,
                    dividend_progress=86,
                )
                out.update(toolkit_out)
                combined_errors = holdings_errors + list(out.get("errors") or [])
                out["errors"] = combined_errors
                out["status"] = "failed" if combined_errors else "success"
                out["status_after"] = etf_data_status(session)
                out = _sanitize_json_finite(out)
                if out["errors"]:
                    update_job(job_id, result=out)
                    raise RuntimeError("; ".join(out["errors"]))
            else:
                out["errors"] = list(holdings_errors)
                out["status"] = "failed" if out["errors"] else "success"
                out["status_after"] = etf_data_status(session)
                out = _sanitize_json_finite(out)
                if out["errors"]:
                    update_job(job_id, result=out)
                    raise RuntimeError("; ".join(out["errors"]))
            return out
        finally:
            session.close()

    run_in_background(job_id, _work)
    return {"job_id": job_id, "status": "pending"}


@app.post("/api/etf/refresh-toolkit-job")
def api_etf_refresh_toolkit_job(
    passive_limit: int = Query(30, ge=0, le=100),
    max_workers: int = Query(4, ge=1, le=6),
    as_of: date | None = Query(None, description="目標交易日 YYYY-MM-DD；省略=最新有效 K 線日"),
):
    """背景同步追蹤 ETF 歷史價格與官方配息行事曆，回傳 job_id 供 /api/jobs/{id} 輪詢。"""
    job_id = create_job("etf_refresh_toolkit")

    def _work():
        from backend.database import SessionLocal

        session = SessionLocal()
        try:
            out: dict[str, Any] = {"status_before": etf_data_status(session)}
            if session.execute(text("SELECT COUNT(*) FROM etf_basic")).fetchone()[0] == 0:
                update_job(job_id, message="載入 ETF 清單", progress=10)
                out["list"] = load_etf_list(session)
            tracked_ids = select_tracked_etf_ids(
                session,
                include_passive=True,
                passive_limit=passive_limit,
            )
            target_date = as_of or _latest_valid_kline_date(session) or taipei_today()
            toolkit_out = _run_etf_toolkit_sync(
                session,
                job_id=job_id,
                tracked_ids=tracked_ids,
                target_date=target_date,
                max_workers=max_workers,
                price_progress=25,
                dividend_progress=65,
            )
            out.update(toolkit_out)
            out["status_after"] = etf_data_status(session)
            out = _sanitize_json_finite(out)
            if out["errors"]:
                update_job(job_id, result=out)
                raise RuntimeError("; ".join(out["errors"]))
            return out
        finally:
            session.close()

    run_in_background(job_id, _work)
    return {"job_id": job_id, "status": "pending"}


@app.post("/api/etf/import-github-history")
def api_etf_import_github_history(
    etf_ids: str | None = Query(None, description="逗號分隔；省略=00981A,00991A,00992A,00403A"),
    max_files: int = Query(60, ge=1, le=120),
    db: Session = Depends(get_db),
):
    """從 GitHub active-etf-crawler 回補歷史每日持股 CSV。"""
    ids = [s.strip() for s in (etf_ids or "").split(",") if s.strip()] or None
    return import_github_active_etf_history(db, etf_ids=ids, max_files_per_etf=max_files)


@app.get("/api/etf/daily-changes")
def api_etf_daily_changes(
    as_of: date | None = Query(None, description="快照日 YYYY-MM-DD；省略=各 ETF 最新"),
    only_active: bool = Query(True),
    limit: int = Query(200, ge=1, le=1000),
    db: Session = Depends(get_db),
):
    """每日 ETF 加減倉明細（所有 ETF 相對前一快照日的持股異動）。"""
    return daily_etf_changes(
        db,
        as_of=as_of.isoformat() if as_of is not None else None,
        only_active=only_active,
        limit=limit,
    )


@app.post("/api/etf/load-list")
def api_etf_load_list(db: Session = Depends(get_db)):
    """從 TWSE OpenAPI 載入上市 ETF 清單（含主動式標記）。"""
    return load_etf_list(db)


@app.post("/api/etf/load-holdings-sync")
def api_etf_load_holdings_sync(
    limit: int = Query(10, ge=1, le=50, description="同步抓取前 N 檔（測試/快速預覽用）"),
    include_passive: bool = Query(False),
    db: Session = Depends(get_db),
):
    """同步抓取少量 ETF 持股（不需輪詢 job，適合首次測試）。"""
    if db.execute(text("SELECT COUNT(*) FROM etf_basic")).fetchone()[0] == 0:
        load_etf_list(db)
    ids = select_tracked_etf_ids(db, include_passive=include_passive, passive_limit=limit)[:limit]
    return load_etf_holdings(db, etf_ids=ids, include_passive=False, passive_limit=0, max_workers=4)


@app.post("/api/etf/load-holdings")
def api_etf_load_holdings(
    etf_ids: str | None = Query(None, description="逗號分隔；省略=全部追蹤清單"),
    include_passive: bool = Query(True, description="是否含規模前 N 大被動 ETF"),
    passive_limit: int = Query(30, ge=0, le=100),
    max_workers: int = Query(4, ge=1, le=6),
    db: Session = Depends(get_db),
):
    """
    抓取 ETF 最新持股快照（MoneyDJ，每日更新）。
    以背景 job 執行，回傳 job_id 供輪詢 /api/jobs/{id}。
    首次執行只建立快照；隔日再執行即可比較進出。
    """
    ids = [s.strip() for s in (etf_ids or "").split(",") if s.strip()] or None
    if db.execute(text("SELECT COUNT(*) FROM etf_basic")).fetchone()[0] == 0:
        load_etf_list(db)
    job_id = create_job("etf_holdings")

    def _work():
        from backend.database import SessionLocal
        session = SessionLocal()
        try:
            res = load_etf_holdings(
                session,
                etf_ids=ids,
                include_passive=include_passive,
                passive_limit=passive_limit,
                max_workers=max_workers,
                progress_cb=lambda i, n: update_job(
                    job_id, message=f"ETF 持股 {i}/{n}", progress=int(i / max(n, 1) * 100)
                ),
            )
            res = _sanitize_json_finite(res)
            if isinstance(res, dict):
                etf_requested = _strict_int_or_zero(res.get("etf_requested"))
                etf_loaded = _strict_int_or_zero(res.get("etf_loaded"))
                if etf_requested > 0 and etf_loaded == 0:
                    failed_raw = res.get("failed")
                    sample = ""
                    if isinstance(failed_raw, list) and failed_raw:
                        first = failed_raw[0]
                        if isinstance(first, dict):
                            sample = f" ({first.get('etf_id')}: {first.get('error')})"
                        else:
                            sample = f" ({first})"
                    update_job(job_id, result=res)
                    raise RuntimeError(
                        f"ETF holdings load failed for all {etf_requested} requested ETFs{sample}"
                    )
            return res
        finally:
            session.close()

    run_in_background(job_id, _work)
    return {"job_id": job_id, "status": "pending"}


@app.get("/api/etf/overview")
def api_etf_overview(
    only_active: bool | None = Query(None, description="true=只看主動式；false=只看被動；省略=全部"),
    db: Session = Depends(get_db),
):
    """ETF 卡片列表：最新持股日、當日持股淨買賣估值、前三大買賣。"""
    return {"items": etf_overview(db, only_active=only_active)}


@app.get("/api/etf/recommendations")
def api_etf_recommendations(
    only_active: bool | None = Query(None, description="true=只看主動式；false=只看被動；省略=全部"),
    limit: int = Query(200, ge=1, le=500),
    db: Session = Depends(get_db),
):
    """依成分股多空、20 日動能、廣度、分散度與新鮮度排序 ETF。"""
    strategy = get_strategy_lab_snapshot(db, force=False)
    decisions = {
        str(row.get("stock_id")): row
        for row in (strategy.get("stock_decisions") or [])
        if row.get("stock_id")
    }
    return etf_recommendations(
        db,
        strategy_decisions=decisions,
        strategy_as_of=strategy.get("as_of"),
        only_active=only_active,
        limit=limit,
    )


@app.get("/api/etf/toolkit")
def api_etf_toolkit(db: Session = Depends(get_db)):
    """ETF 績效比較、持股相似度、官方配息行事曆與退休試算輸入。"""
    return etf_toolkit_payload(db)


@app.get("/api/etf/{etf_id}/diff")
def api_etf_diff(
    etf_id: str,
    as_of: date | None = Query(None, description="快照日 YYYY-MM-DD；省略=最新"),
    db: Session = Depends(get_db),
):
    """單一 ETF 最新持股 vs 前一快照的增減明細（含估值）。"""
    return etf_holdings_diff(
        db,
        etf_id,
        as_of=as_of.isoformat() if as_of is not None else None,
    )


@app.get("/api/etf/flow-ranking")
def api_etf_flow_ranking(
    days: int = Query(1, ge=1, le=60, description="回看幾個快照日"),
    only_active: bool = Query(True),
    limit: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db),
):
    """跨 ETF 個股買賣超排行（增減股數 × 收盤價估值合計）。"""
    return stock_flow_ranking(db, days=days, only_active=only_active, limit=limit)


@app.get("/api/etf/stock/{stock_id}")
def api_etf_stock_lookup(stock_id: str, db: Session = Depends(get_db)):
    """用個股反查持有它的 ETF 曝險摘要（權重、股數、最近增減、近期清倉與淨進出訊號）。"""
    return stock_etf_exposure(db, stock_id)


@app.get("/api/etf/top-holdings")
def api_etf_top_holdings(
    only_active: bool = Query(True),
    limit: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db),
):
    """ETF 重倉股排行：被最多 ETF 持有的個股。"""
    return etf_top_holdings_ranking(db, only_active=only_active, limit=limit)


@app.post("/api/data/reconcile-stock-kline")
def api_reconcile_stock_kline(
    stock_id: str = Query(..., description="股票代號"),
    start: date = Query(..., description="起始日（含）"),
    end: date | None = Query(None, description="結束日（含）；不給則等於 start"),
    db: Session = Depends(get_db),
):
    """用官方來源（TWSE/TPEX）對帳單一股票 K 線。"""
    end = end or start
    if end < start:
        raise HTTPException(status_code=400, detail="end 不可早於 start")
    return reconcile_stock_kline_from_official(db, stock_id=stock_id, start=start, end=end)


@app.post("/api/data/load-custodian-tdcc")
def api_load_custodian_tdcc(db: Session = Depends(get_db)):
    """抓取集保中心公開資料，匯入集保戶股權分散（每週五更新）。"""
    return load_custodian_tdcc(db)


@app.post("/api/data/load-custodian-tdcc-job")
def api_load_custodian_tdcc_job():
    """背景抓取 TDCC 最新集保戶股權分散表，回傳 job_id 供 /api/jobs/{id} 輪詢。"""
    job_id = create_job("custodian_tdcc")

    def _work():
        from backend.database import SessionLocal

        session = SessionLocal()
        try:
            update_job(job_id, message="下載 TDCC 最新全市場 CSV", progress=15)
            result = load_custodian_tdcc(session)
            update_job(job_id, message="TDCC 匯入完成", progress=96)
            return result
        finally:
            session.close()

    run_in_background(job_id, _work)
    return {"job_id": job_id, "status": "pending"}


@app.post("/api/data/load-custodian-history")
def api_load_custodian_history(
    weeks: int = Query(4, ge=1, le=20, description="要抓取最近幾週"),
    min_volume: int = Query(2000, ge=0, description="活躍股成交量門檻(張)"),
    limit: int = Query(500, ge=1, le=2000, description="最多抓幾檔"),
    stock_ids: str | None = Query(None, description="逗號分隔的股票清單；若給值忽略 min_volume/limit"),
    max_workers: int = Query(4, ge=1, le=6),
    db: Session = Depends(get_db),
):
    """從 TDCC 個股查詢頁抓取指定股票近 N 週的股權分散表，讓集保戶數與變化可用。"""
    if stock_ids:
        ids = [s for s in (stock_ids or "").split(",") if s.strip()]
    else:
        ids = select_active_stock_ids(db, min_volume=min_volume, limit=limit)
    if not ids:
        raise HTTPException(status_code=400, detail="找不到可抓取的股票清單")
    return load_custodian_tdcc_history(db, ids, weeks=weeks, max_workers=max_workers)


@app.post("/api/data/clear-kline-before")
def api_clear_kline_before(
    cutoff: date = Query(..., description="刪除此日期之前的 K 線與法人"),
    x_admin_token: str | None = Header(None),
    db: Session = Depends(get_db),
):
    _require_admin_if_configured(x_admin_token)
    removed = delete_kline_before(db, cutoff)
    return {"removed": removed, "cutoff": str(cutoff)}


@app.post("/api/data/import-tpex-broker-csv")
async def api_import_tpex_broker_csv(
    file: UploadFile = File(..., description="櫃買券商買賣日報 CSV"),
    trade_date: date = Query(..., description="該 CSV 的交易日"),
    volume_in_shares: bool = Query(True, description="True=欄位為股數會除1000轉張"),
    x_admin_token: str | None = Header(None),
    db: Session = Depends(get_db),
):
    """免費分點：上傳櫃買中心下載的券商買賣日報 CSV 匯入 daily_chip（僅上櫃）。"""
    _require_admin_if_configured(x_admin_token)
    import tempfile

    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(65536)
        if not chunk:
            break
        total += len(chunk)
        if total > _MAX_TPEX_CSV_UPLOAD_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"CSV 檔案過大，上限為 {_MAX_TPEX_CSV_UPLOAD_BYTES // (1024 * 1024)} MiB",
            )
        chunks.append(chunk)
    content = b"".join(chunks)

    raw_suffix = Path(file.filename or "").suffix
    suffix = raw_suffix if (len(raw_suffix) <= 8 and raw_suffix.startswith(".") and raw_suffix[1:].isalnum()) else ".csv"
    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
        tmp.write(content)
        tmp_path = tmp.name
    try:
        n = load_daily_chip_from_tpex_csv(db, tmp_path, trade_date, volume_in_shares=volume_in_shares)
        return {"loaded": n, "trade_date": str(trade_date)}
    finally:
        Path(tmp_path).unlink(missing_ok=True)


@app.post("/api/data/load-daily-chip-auto")
def api_load_daily_chip_auto(
    start: date = Query(..., description="起始日（含）"),
    end: date | None = Query(None, description="結束日（含），不填則等於 start"),
    stock_ids: str | None = Query(None, description="逗號分隔股票代號；空值=全市場"),
    db: Session = Depends(get_db),
):
    """
    自動抓取每日盤後分點（DailyChip）。
    來源：FinMind `taiwan_stock_trading_daily_report`（需 sponsor token）。
    """
    end = end or start
    if end < start:
        raise HTTPException(status_code=400, detail="end 不可早於 start")
    ids = [s.strip() for s in (stock_ids or "").split(",") if s.strip()] if stock_ids else None
    return load_daily_chip_auto(db, start, end_date=end, stock_ids=ids)


@app.post("/api/data/import-tpex-broker-csv-folder")
def api_import_tpex_broker_csv_folder(
    folder: str = Query(..., description="允許匯入根目錄內的資料夾路徑，內含櫃買分點 CSV"),
    trade_date: date | None = Query(None, description="可選，指定全部檔案同一交易日"),
    volume_in_shares: bool = Query(True, description="True=欄位為股數會除1000轉張"),
    recursive: bool = Query(False, description="是否遞迴子資料夾"),
    x_admin_token: str | None = Header(None),
    db: Session = Depends(get_db),
):
    """免費替代方案：批次匯入允許目錄中的櫃買分點 CSV（免 Sponsor）。"""
    _require_admin_if_configured(x_admin_token)
    allowed_root = _resolve_tpex_import_root()
    resolved = Path(folder).expanduser().resolve()
    if not resolved.is_relative_to(allowed_root):
        raise HTTPException(
            status_code=400,
            detail=f"folder 必須位於允許的匯入目錄內：{allowed_root}",
        )
    return import_tpex_broker_csv_folder(
        db=db,
        folder=resolved,
        trade_date=trade_date,
        volume_in_shares=volume_in_shares,
        recursive=recursive,
        allowed_root=allowed_root,
    )


@app.post("/api/data/load-sinotrade-mainforce")
def api_load_sinotrade_mainforce(
    stock_ids: str = Query(..., description="逗號分隔股票代號，例如 1303,2330"),
    trade_date: date | None = Query(None, description="可選：要求來源頁符合指定交易日"),
    db: Session = Depends(get_db),
):
    """
    從永豐主力進出頁（zco_{stock}.djhtm）抓取券商買賣，寫入 daily_chip。
    """
    ids = [s.strip() for s in (stock_ids or "").split(",") if s.strip()]
    if not ids:
        raise HTTPException(status_code=400, detail="stock_ids 不可為空")
    return load_sinotrade_daily_chip(
        db,
        ids,
        trade_date_override=trade_date,
        expected_trade_date=trade_date,
    )


@app.post("/api/data/load-sinotrade-mainforce-latest")
def api_load_sinotrade_mainforce_latest(
    stock_ids: str | None = Query(None, description="可選：逗號分隔股票代號；空值則自動選活躍股"),
    use_page_pool: bool = Query(True, description="stock_ids 空值時，是否優先用其他頁面股票池"),
    min_volume: int = Query(1000, ge=0, description="自動選股時的成交量門檻"),
    limit: int = Query(200, ge=1, le=2000, description="自動選股時的最多檔數"),
    trade_date: date | None = Query(None, description="可選：要求來源頁符合指定交易日"),
    db: Session = Depends(get_db),
):
    """
    抓取最新可得交易日的永豐主力進出。
    """
    if stock_ids:
        ids = [s.strip() for s in stock_ids.split(",") if s.strip()]
    else:
        ids = _collect_page_stock_ids(db, min_volume=min_volume, limit=limit) if use_page_pool else []
        if not ids:
            ids = select_active_stock_ids(db, min_volume=min_volume, limit=limit)
    if not ids:
        raise HTTPException(status_code=400, detail="找不到可抓取的股票清單")
    return load_sinotrade_daily_chip(
        db,
        ids,
        trade_date_override=trade_date,
        expected_trade_date=trade_date,
    )


@app.post("/api/data/load-sinotrade-mainforce-history")
def api_load_sinotrade_mainforce_history(
    stock_ids: str = Query(..., description="逗號分隔股票代號，例如 1303,2330"),
    start: date = Query(..., description="起始日（含）"),
    end: date = Query(..., description="結束日（含）"),
    weekdays_only: bool = Query(True, description="是否只抓週一到週五"),
    db: Session = Depends(get_db),
):
    """
    從永豐主力進出歷史查詢回補區間資料（逐日寫入 daily_chip）。
    """
    ids = [s.strip() for s in (stock_ids or "").split(",") if s.strip()]
    if not ids:
        raise HTTPException(status_code=400, detail="stock_ids 不可為空")
    if end < start:
        raise HTTPException(status_code=400, detail="end 不可早於 start")
    return load_sinotrade_daily_chip_history(
        db=db,
        stock_ids=ids,
        start_date=start,
        end_date=end,
        weekdays_only=weekdays_only,
    )


@app.get("/api/screen/rising")
def api_screen_rising(
    as_of: date | None = Query(None, description="as of date (default: latest)"),
    min_volume: int = Query(1000, ge=0),
    use_branch: bool = Query(True, description="use branch chip data for main force"),
    db: Session = Depends(get_db),
):
    if as_of is None:
        as_of = _latest_common_kline_institutional_date(db)
    params = {"min_volume": min_volume, "use_branch": use_branch}
    items = cached_screen(
        db,
        "rising",
        as_of,
        params,
        lambda: screening_rising_storm(
            db, as_of, min_volume=min_volume, use_branch_for_main=use_branch
        ),
    )
    return {"as_of": str(as_of), "count": len(items), "items": items}


@app.get("/api/screen/high-risk")
def api_screen_high_risk(
    as_of: date | None = Query(None),
    lookback: int = Query(5, ge=1, le=120),
    rise_threshold: float = Query(10.0, ge=0, le=1000.0, allow_inf_nan=False),
    min_volume: int = Query(1000, ge=0, le=100_000_000),
    use_branch: bool = Query(True),
    db: Session = Depends(get_db),
):
    if as_of is None:
        as_of = _latest_common_kline_institutional_date(db)
    params = {
        "lookback": lookback,
        "rise_threshold": rise_threshold,
        "min_volume": min_volume,
        "use_branch": use_branch,
    }
    items = cached_screen(
        db,
        "high_risk",
        as_of,
        params,
        lambda: screening_high_risk(
            db,
            as_of,
            lookback_short=lookback,
            rise_threshold_pct=rise_threshold,
            min_volume=min_volume,
            use_branch_for_main=use_branch,
        ),
    )
    return {"as_of": str(as_of), "count": len(items), "items": items}


@app.get("/api/screen/triple-confirm")
def api_screen_triple_confirm(
    as_of: date | None = Query(None),
    min_volume: int = Query(1500, ge=0, le=100_000_000),
    breakout_lookback: int = Query(100, ge=60, le=180),
    min_industry_breadth: float = Query(0.35, ge=0.3, le=1.0, allow_inf_nan=False),
    db: Session = Depends(get_db),
):
    if as_of is None:
        as_of = _latest_common_kline_institutional_date(db)
    items = screening_triple_confirmation(
        db,
        as_of=as_of,
        min_volume=min_volume,
        breakout_lookback=breakout_lookback,
        min_industry_breadth=min_industry_breadth,
    )
    return {"as_of": str(as_of), "count": len(items), "items": items}


@app.get("/api/screen/pattern-rankings")
def api_screen_pattern_rankings(
    force: bool = Query(False, description="是否強制重算全市場技術型態排行"),
    top_n: int = Query(20, ge=1, le=200),
    min_volume: float = Query(0.0, ge=0.0, le=1e9, allow_inf_nan=False, description="最低成交量門檻（張）"),
    db: Session = Depends(get_db),
):
    """
    全市場技術型態排行：
    - 自動判斷今天是否交易日
    - 以資料庫最新 K 線日作為 as_of
    - 若該 as_of 尚無排行快取，或 force=true，則重算日線/週線所有型態排行
    """
    return get_pattern_rankings(db, force=force, top_n=top_n, min_volume=min_volume)


@app.get("/api/screen/pattern-rankings/history-dates")
def api_screen_pattern_rank_history_dates(
    limit: int = Query(60, ge=1, le=500),
    db: Session = Depends(get_db),
):
    """回傳已保存的每日技術型態排行日期清單，供後續回測挑選樣本。"""
    return get_pattern_rank_history_dates(db, limit=limit)


@app.post("/api/screen/pattern-rankings/backtest")
def api_screen_pattern_rank_backtest(
    start_date: date | None = Query(None, description="回測起始排行日期；空值代表全部歷史"),
    end_date: date | None = Query(None, description="回測結束排行日期；空值代表全部歷史"),
    hold_days: int = Query(5, ge=1, le=60, description="持有交易日數"),
    min_score: float = Query(0.0, ge=0.0, le=1.0, allow_inf_nan=False, description="最低符合分數"),
    rank_limit: int = Query(20, ge=1, le=50, description="每型態取前幾名"),
    confirmed_only: bool = Query(False, description="僅回測已突破/動能確認訊號"),
    apply_costs: bool = Query(False, description="計入台股來回手續費、證交稅與滑價"),
    avoidance_for_bearish: bool = Query(False, description="空方型態以避險效果評估（不扣放空券費）"),
    db: Session = Depends(get_db),
):
    """一鍵型態回測：讀取每日型態排行歷史，隔日開盤進場，持有 N 個交易日後以收盤出場。"""
    if start_date and end_date and end_date < start_date:
        raise HTTPException(status_code=400, detail="end_date 不可早於 start_date")
    return run_pattern_rank_backtest(
        db,
        start_date=start_date,
        end_date=end_date,
        hold_days=hold_days,
        min_score=min_score,
        rank_limit=rank_limit,
        confirmed_only=confirmed_only,
        apply_costs=apply_costs,
        avoidance_for_bearish=avoidance_for_bearish,
    )


@app.get("/api/screen/pattern-rankings/backtest-runs")
def api_screen_pattern_rank_backtest_runs(
    limit: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
):
    """回傳最近的一鍵型態回測紀錄。"""
    return list_pattern_backtest_runs(db, limit=limit)


@app.get("/api/screen/seven-factors")
def api_screen_seven_factors(
    as_of: date | None = Query(None),
    min_volume: int = Query(1000, ge=0, le=100_000_000),
    consecutive_days: int = Query(3, ge=1, le=30),
    use_branch: bool = Query(True),
    min_bull: int = Query(0, ge=0, le=7),
    db: Session = Depends(get_db),
):
    if as_of is None:
        as_of = _latest_common_kline_institutional_date(db)
    params = {
        "min_volume": min_volume,
        "consecutive_days": consecutive_days,
        "use_branch": use_branch,
        "min_bull": 0,
    }
    items = cached_screen(
        db,
        "seven_factors",
        as_of,
        params,
        lambda: screening_seven_factors(
            db,
            as_of,
            min_volume=min_volume,
            consecutive_days=consecutive_days,
            use_branch=use_branch,
        ),
    )
    if min_bull > 0:
        items = [x for x in items if x.get("count_bull", 0) >= min_bull]
    return {"as_of": str(as_of), "count": len(items), "items": items}


@app.get("/api/screen/signal/{stock_id}")
def api_signal(
    stock_id: str,
    as_of: date | None = Query(None),
    stop_loss_pct: float = Query(6.0, ge=0, le=20),
    db: Session = Depends(get_db),
):
    if as_of is None:
        as_of = _latest_common_kline_institutional_date(db)
    seven_items = cached_screen(
        db,
        "seven_factors",
        as_of,
        {"min_volume": 0, "consecutive_days": 3, "use_branch": True, "min_bull": 0},
        lambda: screening_seven_factors(db, as_of, min_volume=0, use_branch=True),
    )
    seven_result = next((x for x in seven_items if x["stock_id"] == stock_id), None)
    high_items = cached_screen(
        db,
        "high_risk",
        as_of,
        {"lookback": 5, "rise_threshold": 10.0, "min_volume": 0, "use_branch": True},
        lambda: screening_high_risk(
            db,
            as_of,
            lookback_short=5,
            rise_threshold_pct=10.0,
            min_volume=0,
            use_branch_for_main=True,
        ),
    )
    high_risk_result = next((x for x in high_items if x["stock_id"] == stock_id), None)
    sig = generate_signal(
        db, stock_id, as_of,
        seven_result=seven_result,
        high_risk_result=high_risk_result,
        stop_loss_pct=stop_loss_pct,
    )
    return sig


@app.get("/api/stocks/{stock_id}/kline")
def api_stock_kline(
    stock_id: str,
    start: date | None = Query(None),
    end: date | None = Query(None),
    limit: int = Query(240, ge=1, le=2000),
    tf: str = Query("D", description="時間框架 D=日線 W=週線 M=月線"),
    db: Session = Depends(get_db),
):
    """讀取 DB 內技術 K 線。tf=D/W/M，週/月線由日線聚合產生。"""
    tf_norm = (tf or "D").strip().upper()
    if tf_norm not in {"D", "W", "M"}:
        raise HTTPException(status_code=400, detail="tf 僅支援 D、W、M")
    if start is not None and end is not None and end < start:
        raise HTTPException(status_code=400, detail="end 不可早於 start")
    bars = get_kline_series(db, stock_id, start=start, end=end, limit=limit, tf=tf_norm)
    name = get_stock_name(db, stock_id)
    metadata = get_kline_metadata(db, stock_id)
    if not bars:
        raise HTTPException(status_code=404, detail="查無 K 線資料，請先載入該股 K 線")
    theme = None
    valuation_tier = None
    if not metadata["is_global"]:
        try:
            theme = get_stock_theme(db, stock_id)
        except ValueError:
            theme = None
        val_row = db.execute(
            text("SELECT tier FROM valuation_snapshot WHERE stock_id=:sid"),
            {"sid": stock_id},
        ).fetchone()
        valuation_tier = str(val_row[0]) if val_row and val_row[0] else None
    return {
        "stock_id": stock_id.upper() if metadata["is_global"] else stock_id,
        "name": name,
        **metadata,
        "tf": tf_norm,
        "count": len(bars),
        "theme": theme,
        "valuation_tier": valuation_tier,
        "bars": bars,
    }


@app.get("/api/patterns/catalog")
def api_patterns_catalog():
    """回傳全部型態目錄：可供前端 UI 建立型態說明書。"""
    return {"items": pattern_catalog_all()}


@app.get("/api/stocks/{stock_id}/analysis")
def api_stock_analysis(stock_id: str, db: Session = Depends(get_db)):
    """個股完整分析：估值、籌碼、集保、型態、分點與衍生商品。"""
    decision = get_cached_strategy_decision(db, stock_id)
    if decision:
        try:
            entry_payload = build_entry_signals(
                db,
                stock_ids=[stock_id],
                limit=1,
                strategy_decisions={str(stock_id): decision},
            )
            entry_item = next(iter(entry_payload.get("items") or []), None)
            decision = integrate_strategy_decision(decision, entry_item)
        except Exception as exc:
            # The integrated card is optional; a valuation/table regression must
            # not hide the rest of a stock's already-computed analysis payload.
            logger.warning("Entry signal integration failed for %s: %s", stock_id, exc)
    try:
        return stock_analysis_payload(db, stock_id, strategy_decision=decision)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.post("/api/stocks/{stock_id}/patterns")
def api_stock_patterns(
    stock_id: str,
    tf: str = Query("D", description="D=日線 W=週線 M=月線"),
    bars: int = Query(180, ge=40, le=600, description="送入偵測的 bar 數量"),
    use_ai: bool = Query(True, description="是否啟用 AI 輔助（Gemini/OpenAI）"),
    db: Session = Depends(get_db),
):
    """偵測指定股票在目標時間框架上的技術型態，附帶錨點座標與預期走勢。"""
    tf_norm = (tf or "D").strip().upper()
    if tf_norm not in {"D", "W", "M"}:
        raise HTTPException(status_code=400, detail="tf 僅支援 D、W、M")
    series = get_kline_series(db, stock_id, limit=bars, tf=tf_norm)
    if not series or len(series) < 40:
        raise HTTPException(status_code=400, detail="K 線資料不足，至少需要 40 根")
    name = get_stock_name(db, stock_id)
    result = detect_patterns(series, tf=tf_norm, use_ai=use_ai)
    result.update({"stock_id": stock_id, "name": name, "bars_used": len(series)})
    return result


@app.get("/api/stocks/{stock_id}/ai-chart-analysis")
def api_stock_ai_chart(
    stock_id: str,
    limit: int = Query(180, ge=30, le=2000, description="讀取最近 K 線根數上限"),
    tail_for_prompt: int = Query(72, ge=20, le=200, description="餵給模型的尾部濃縮筆數"),
    db: Session = Depends(get_db),
):
    """
    以 AI（或無金鑰時之規則引擎）依最近 K 線/指標產出型態描述與短中長線 stance。
    可於 .env 設定 OPENAI_API_KEY、OPENAI_API_BASE、OPENAI_MODEL。
    """
    bars = get_kline_series(db, stock_id, limit=limit)
    if not bars:
        raise HTTPException(status_code=404, detail="查無 K 線資料，請先載入該股 K 線")
    name = get_stock_name(db, stock_id)
    analysis = openai_chart_analysis(stock_id, name, bars, tail_for_prompt=tail_for_prompt, db=db)
    try:
        theme = get_stock_theme(db, stock_id)
    except ValueError:
        theme = None
    return {"as_of": bars[-1]["date"], "bars_used": len(bars), "theme": theme, **analysis}


# --- Phase 3: 分點探索、大戶搜密、儀表板 ---
@app.get("/api/branch/list")
def api_branch_list(
    as_of: date | None = Query(None),
    min_volume: int = Query(1000, ge=0, le=100_000_000),
    limit: int = Query(100, ge=1, le=500),
    db: Session = Depends(get_db),
):
    if as_of is None:
        r = db.execute(text("SELECT MAX(date) FROM daily_chip")).fetchone()
        as_of = _to_date_or_today(r[0] if r else None)
    items = list_branches_with_volume(db, as_of, min_volume=min_volume, limit=limit)
    return {"as_of": str(as_of), "items": items}


@app.get("/api/branch/explore/{securities_trader_id}")
def api_branch_explore(
    securities_trader_id: str,
    as_of: date | None = Query(None),
    days: int = Query(5, ge=1, le=120),
    db: Session = Depends(get_db),
):
    if as_of is None:
        r = db.execute(text("SELECT MAX(date) FROM daily_chip")).fetchone()
        as_of = _to_date_or_today(r[0] if r else None)
    items = get_branch_recent_trades(db, securities_trader_id, as_of, days=days)
    nature = classify_branch_from_history(db, securities_trader_id)
    return {"as_of": str(as_of), "securities_trader_id": securities_trader_id, "nature": nature, "trades": items}


@app.get("/api/screen/next-day-pressure")
def api_next_day_pressure(
    as_of: date | None = Query(None),
    min_net_buy: int = Query(500, ge=0, le=100_000_000, description="法人單日淨買門檻(張)"),
    min_rise_pct: float = Query(4.0, ge=-100.0, le=100.0, allow_inf_nan=False, description="當日漲幅下限(%)"),
    min_volume_ratio: float = Query(1.8, ge=0.0, le=1000.0, allow_inf_nan=False, description="量能相對 5 日均量倍數下限"),
    db: Session = Depends(get_db),
):
    if as_of is None:
        as_of = _latest_common_kline_institutional_date(db)
    items = next_day_pressure_stocks(
        db,
        as_of,
        min_net_buy=min_net_buy,
        min_rise_pct=min_rise_pct,
        min_volume_ratio=min_volume_ratio,
    )
    return {"as_of": str(as_of), "count": len(items), "items": items}


@app.get("/api/screen/swing-main")
def api_swing_main(
    as_of: date | None = Query(None),
    lookback: int = Query(20, ge=5, le=60),
    min_net: int = Query(2000, ge=0, le=100_000_000, description="近 lookback 日法人累積淨買門檻(張)"),
    db: Session = Depends(get_db),
):
    if as_of is None:
        as_of = _latest_common_kline_institutional_date(db)
    items = swing_main_stocks(db, as_of, lookback=lookback, min_net=min_net)
    return {"as_of": str(as_of), "count": len(items), "items": items}


@app.get("/api/screen/key-branch")
def api_key_branch(
    as_of: date | None = Query(None),
    lookback: int = Query(10, ge=5, le=30),
    min_total_net: int = Query(50, ge=50, description="近 lookback 日累積淨買門檻(張)"),
    min_concentration: float = Query(0.25, ge=0.05, le=0.95, description="Top3 分點淨買集中度下限(0~1)"),
    limit: int = Query(80, ge=10, le=300),
    db: Session = Depends(get_db),
):
    if as_of is None:
        as_of = _latest_common_kline_institutional_date(db)
    items = key_branch_stocks(
        db,
        as_of,
        lookback=lookback,
        min_total_net=min_total_net,
        min_concentration=min_concentration,
        limit=limit,
    )
    return {"as_of": str(as_of), "count": len(items), "items": items}


@app.get("/api/stocks/{stock_id}/key-branches")
def api_stock_key_branches(
    stock_id: str,
    as_of: date | None = Query(None, description="基準日，不給則取該股 K 線最後一日"),
    lookback_days: int = Query(
        DEFAULT_LOOKBACK_DAYS,
        ge=30,
        le=720,
        description="回看歷史日曆日（建議 120~365 以有穩定樣本）",
    ),
    fwd_short: int = Query(5, ge=1, le=20, description="前瞻短線報酬天數"),
    fwd_long: int = Query(10, ge=1, le=40, description="前瞻中線報酬天數"),
    limit: int = Query(20, ge=5, le=80, description="回傳 Top N 分點"),
    min_total_net_shares: int = Query(
        1,
        ge=0,
        description="單一分點全期累積淨買下限（張，daily_chip 張制），0=不過濾",
    ),
    db: Session = Depends(get_db),
):
    """
    個股「關鍵分點」回測分析（依權證小哥心法）：

    - 對該股回看 `lookback_days` 日內所有分點交易，
      逐分點算：隔日沖率、前瞻報酬（T+短 / T+長）、勝率、近成本分數、近期淨買、集中度。
    - 綜合打分後回傳真正「關鍵分點」（含隔日沖扣分）。
    - 若 daily_chip 歷史不足，前端會提示補抓永豐主力進出歷史。
    """
    fwd_days = tuple(sorted({fwd_short, fwd_long}))
    result = analyze_stock_key_branches(
        db,
        stock_id=stock_id,
        as_of=as_of,
        lookback_days=lookback_days,
        fwd_days=fwd_days,
        limit=limit,
        min_total_net_shares=min_total_net_shares,
    )
    result["coverage"] = history_coverage(db, stock_id, lookback_days=lookback_days)
    return result


@app.get("/api/stocks/{stock_id}/key-branches/coverage")
def api_stock_key_branches_coverage(
    stock_id: str,
    lookback_days: int = Query(DEFAULT_LOOKBACK_DAYS, ge=30, le=720),
    db: Session = Depends(get_db),
):
    """查該股 daily_chip 的歷史覆蓋程度，用於提示回補歷史。"""
    return history_coverage(db, stock_id, lookback_days=lookback_days)


@app.get("/api/market/entry-signals")
def api_market_entry_signals(
    stock_ids: str | None = Query(None, description="逗號分隔股票代號；省略=全市場"),
    as_of: date | None = Query(None),
    limit: int = Query(5000, ge=1, le=5000),
    db: Session = Depends(get_db),
):
    ids = [s.strip() for s in (stock_ids or "").split(",") if s.strip()] or None
    cached_lab = get_strategy_lab_snapshot(db)
    decisions = {
        str(item.get("stock_id")): item
        for item in (cached_lab.get("stock_decisions") or cached_lab.get("current_signals") or [])
        if item.get("stock_id")
    }
    return build_entry_signals(
        db,
        stock_ids=ids,
        as_of=as_of,
        limit=limit,
        strategy_decisions=decisions,
    )


@app.get("/api/market/strategy-lab")
def api_market_strategy_lab(
    force: bool = Query(False, description="rebuild the available-history strategy snapshot (up to ten years)"),
    db: Session = Depends(get_db),
):
    """Cost-aware technical baselines with annual/regime walk-forward validation."""
    return get_strategy_lab_snapshot(db, force=force)


@app.get("/api/market/supply-chain-map")
def api_market_supply_chain_map(db: Session = Depends(get_db)):
    """全市場產業 segment 總表（單一靜態資產）。"""
    return supply_chain_map_payload(db)


@app.get("/api/market/stock-index")
def api_market_stock_index(db: Session = Depends(get_db)):
    """共用個股搜尋索引；靜態版只匯出一份。"""
    return stock_search_index(db)


@app.get("/api/watchlist/build-candidates")
def api_watchlist_build_candidates(
    stock_ids: str = Query(..., description="逗號分隔股票代號"),
    as_of: date | None = Query(None, description="基準日（預設各股最新K線日）"),
    lookback_days: int = Query(DEFAULT_LOOKBACK_DAYS, ge=60, le=720),
    limit: int = Query(30, ge=1, le=100),
    db: Session = Depends(get_db),
):
    ids = [s.strip() for s in (stock_ids or "").split(",") if s.strip()]
    if not ids:
        raise HTTPException(status_code=400, detail="stock_ids 不可為空")
    lab = get_strategy_lab_snapshot(db)
    decisions = {
        str(item.get("stock_id")): item
        for item in (lab.get("stock_decisions") or lab.get("current_signals") or [])
        if item.get("stock_id")
    }
    return scan_watchlist_build_candidates(
        db,
        stock_ids=ids,
        as_of=as_of,
        lookback_days=lookback_days,
        limit=limit,
        strategy_decisions=decisions,
    )


@app.get("/api/watchlist")
def api_watchlist_list(db: Session = Depends(get_db)):
    items = list_watchlist(db)
    return {"count": len(items), "items": items}


@app.post("/api/watchlist/add")
def api_watchlist_add(
    stock_id: str = Query(..., description="股票代號"),
    db: Session = Depends(get_db),
):
    res = add_watchlist_stock(db, stock_id=stock_id)
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("detail") or "無效的股票代號")
    return res


@app.post("/api/watchlist/remove")
def api_watchlist_remove(
    stock_id: str = Query(..., description="股票代號"),
    db: Session = Depends(get_db),
):
    res = remove_watchlist_stock(db, stock_id=stock_id)
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("detail") or "無效的股票代號")
    return res


@app.post("/api/watchlist/clear")
def api_watchlist_clear(db: Session = Depends(get_db)):
    return clear_watchlist(db)


@app.post("/api/watchlist/import")
def api_watchlist_import(
    stock_ids: str = Query(..., description="逗號分隔股票代號"),
    db: Session = Depends(get_db),
):
    ids = [x.strip() for x in (stock_ids or "").split(",") if x.strip()]
    return import_watchlist(db, ids)


@app.get("/api/stocks/{stock_id}/branch-overlay")
def api_stock_branch_overlay(
    stock_id: str,
    securities_trader_id: str = Query(..., description="分點代號"),
    as_of: date | None = Query(None, description="基準日，不給則取該股 K 線最後一日"),
    lookback_days: int = Query(180, ge=30, le=720, description="回看日曆天數"),
    db: Session = Depends(get_db),
):
    """
    單一分點疊圖資料：
    - K 線（同區間）
    - 分點日買/賣/淨買
    - 明顯異常標註（低檔囤貨、破線防守大買）
    """
    return get_stock_branch_overlay(
        db=db,
        stock_id=stock_id,
        securities_trader_id=securities_trader_id,
        as_of=as_of,
        lookback_days=lookback_days,
    )


@app.post("/api/data/load-sinotrade-mainforce-history-bulk")
def api_load_sinotrade_mainforce_history_bulk(
    months: int = Query(6, ge=1, le=24, description="要回補最近幾個月的分點資料"),
    stock_ids: str | None = Query(
        None,
        description="可選：逗號分隔股票代號；留空則自動用其他頁面常用股票池",
    ),
    use_page_pool: bool = Query(True),
    min_volume: int = Query(1000, ge=0),
    limit: int = Query(60, ge=1, le=300, description="自動選股上限（歷史批次較慢，請節制）"),
    weekdays_only: bool = Query(True),
    db: Session = Depends(get_db),
):
    """
    批量回補分點歷史（供關鍵分點回測使用）。
    """
    if stock_ids:
        ids = [s.strip() for s in stock_ids.split(",") if s.strip()]
    else:
        ids = _collect_page_stock_ids(db, min_volume=min_volume, limit=limit) if use_page_pool else []
        if not ids:
            ids = select_active_stock_ids(db, min_volume=min_volume, limit=limit)
    if not ids:
        raise HTTPException(status_code=400, detail="找不到可抓取的股票清單")
    end_d = taipei_today()
    start_d = end_d - timedelta(days=months * 31)
    return load_sinotrade_daily_chip_history(
        db=db,
        stock_ids=ids,
        start_date=start_d,
        end_date=end_d,
        weekdays_only=weekdays_only,
    )


@app.get("/api/dashboard")
def api_dashboard(
    as_of: date | None = Query(None),
    db: Session = Depends(get_db),
):
    """全方位監控：彙總飆風、高危險、七因子多頭前幾名、隔日賣壓、波段主力。"""
    if as_of is None:
        as_of = _latest_common_kline_institutional_date(db)
    rising = cached_screen(
        db, "rising", as_of, {"min_volume": 1000, "use_branch": True},
        lambda: screening_rising_storm(db, as_of, min_volume=1000, use_branch_for_main=True),
    )[:20]
    high_risk = cached_screen(
        db, "high_risk", as_of,
        {"lookback": 5, "rise_threshold": 10.0, "min_volume": 1000, "use_branch": True},
        lambda: screening_high_risk(
            db,
            as_of,
            lookback_short=5,
            rise_threshold_pct=10.0,
            min_volume=1000,
            use_branch_for_main=True,
        ),
    )[:20]
    seven = cached_screen(
        db, "seven_factors", as_of,
        {"min_volume": 1000, "consecutive_days": 3, "use_branch": True, "min_bull": 0},
        lambda: screening_seven_factors(db, as_of, min_volume=1000, use_branch=True),
    )
    seven_top = sorted(
        [x for x in seven if x.get("count_bull", 0) > 0],
        key=lambda x: x.get("count_bull", 0),
        reverse=True,
    )[:15]
    pressure = next_day_pressure_stocks(db, as_of, min_net_buy=500)[:15]
    swing = swing_main_stocks(db, as_of, lookback=20, min_net=2000)[:15]
    return {
        "as_of": str(as_of),
        "rising_storm": rising,
        "high_risk": high_risk,
        "seven_factors_top": seven_top,
        "next_day_pressure": pressure,
        "swing_main": swing,
    }


# --- Phase 4: 籌碼強弱、回測、告警 ---
@app.get("/api/chip-strength/{stock_id}")
def api_chip_strength(
    stock_id: str,
    as_of: date | None = Query(None),
    db: Session = Depends(get_db),
):
    if as_of is None:
        as_of = _latest_valid_kline_date(db, stock_id=stock_id) or taipei_today()
    return chip_strength_summary(db, stock_id, as_of)


@app.get("/api/chip-strength/{stock_id}/series")
def api_chip_strength_series(
    stock_id: str,
    days: int = Query(20, ge=5, le=120, description="交易日根數"),
    as_of: date | None = Query(None, description="基準日（K 線最後一根）"),
    db: Session = Depends(get_db),
):
    if as_of is None:
        as_of = _latest_valid_kline_date(db, stock_id=stock_id) or taipei_today()
    return chip_strength_series(db, stock_id, as_of, days=days)


@app.get("/api/backtest/strong-buy")
def api_backtest(
    start: date = Query(..., description="start date"),
    end: date = Query(..., description="end date"),
    hold_days: int = Query(5, ge=1, le=20),
    min_volume: int = Query(1000, ge=0, le=100_000_000),
    db: Session = Depends(get_db),
):
    if end < start:
        raise HTTPException(status_code=400, detail="end 不可早於 start")
    items = backtest_strong_buy(db, start, end, hold_days=hold_days, min_volume=min_volume)
    total = len(items)
    finite_rets = [
        float(val)
        for x in items
        for val in (x.get("return_pct", 0),)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))
    ]
    win = sum(1 for r in finite_rets if r > 0)
    if finite_rets:
        raw_sum = sum(finite_rets)
        if math.isfinite(raw_sum):
            avg_ret = raw_sum / len(finite_rets)
        else:
            avg_ret = sum(r / float(len(finite_rets)) for r in finite_rets)
        avg_ret_out: float | None = round(avg_ret, 2) if math.isfinite(avg_ret) else None
    else:
        avg_ret_out = 0.0
    return {
        "start": str(start),
        "end": str(end),
        "hold_days": hold_days,
        "count": total,
        "win_count": win,
        "win_rate_pct": round(win / total * 100, 1) if total else 0,
        "avg_return_pct": avg_ret_out,
        "trades": items,
    }


@app.post("/api/alerts/check")
def api_alerts_check(
    as_of: date | None = Query(None),
    db: Session = Depends(get_db),
):
    if as_of is None:
        as_of = _latest_common_kline_institutional_date(db)
    n = run_alert_check(db, as_of)
    return {"as_of": str(as_of), "alerts_created": n}


@app.get("/api/alerts/recent")
def api_alerts_recent(
    limit: int = Query(50, ge=1, le=500),
    alert_type: str | None = Query(None),
    db: Session = Depends(get_db),
):
    stmt = select(AlertLog).order_by(AlertLog.id.desc()).limit(limit)
    if alert_type:
        stmt = stmt.where(AlertLog.alert_type == alert_type)
    rows = db.execute(stmt).scalars().all()
    return {
        "items": [
            {"id": r.id, "created_at": str(r.created_at), "alert_type": r.alert_type, "stock_id": r.stock_id, "message": r.message, "sent": r.sent}
            for r in rows
        ]
    }


def _intraday_json(body: dict[str, Any], status_code: int, cache_control: str) -> JSONResponse:
    return JSONResponse(
        content=body,
        status_code=status_code,
        headers={
            "Cache-Control": cache_control,
            "X-Content-Type-Options": "nosniff",
        },
    )


def _intraday_error_response(exc: IntradayFeedError, source: str) -> JSONResponse:
    if exc.status == 400:
        return _intraday_json({"status": "error", "code": exc.code}, 400, "no-store")
    checked_at = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    return _intraday_json(
        {
            "status": "unavailable",
            "source": source,
            "checked_at": checked_at,
            "code": exc.code,
        },
        exc.status,
        "no-store",
    )


@app.get("/intraday/quotes", include_in_schema=False)
def api_intraday_quotes(symbols: str | None = Query(None)):
    try:
        payload, cache_control = fetch_intraday_quotes(symbols)
        return _intraday_json(payload, 200, cache_control)
    except IntradayFeedError as exc:
        return _intraday_error_response(exc, MIS_SOURCE)
    except Exception:
        return _intraday_error_response(IntradayFeedError("upstream_unavailable", 503), MIS_SOURCE)


@app.get("/intraday/chart", include_in_schema=False)
def api_intraday_chart(symbol: str | None = Query(None)):
    try:
        payload, cache_control = fetch_intraday_chart(symbol)
        return _intraday_json(payload, 200, cache_control)
    except IntradayFeedError as exc:
        return _intraday_error_response(exc, YAHOO_SOURCE)
    except Exception:
        return _intraday_error_response(IntradayFeedError("upstream_unavailable", 503), YAHOO_SOURCE)


@app.get("/intraday/market-board", include_in_schema=False)
def api_intraday_market_board():
    try:
        payload, cache_control = fetch_intraday_market_board()
        return _intraday_json(payload, 200, cache_control)
    except IntradayFeedError as exc:
        return _intraday_error_response(exc, "TWSE / TPEx OpenAPI")
    except Exception:
        return _intraday_error_response(IntradayFeedError("upstream_unavailable", 503), "TWSE / TPEx OpenAPI")


@app.get("/intraday/tpex-board", include_in_schema=False)
def api_intraday_tpex_board():
    try:
        payload, cache_control = fetch_tpex_board()
        return _intraday_json(payload, 200, cache_control)
    except IntradayFeedError as exc:
        return _intraday_error_response(exc, TPEX_SOURCE)
    except Exception:
        return _intraday_error_response(IntradayFeedError("internal_error", 503), TPEX_SOURCE)


# --- 靜態 SPA：必須註冊在所有 /api 路由之後，避免攔截 API ---
_FRONT_DIST = Path(__file__).resolve().parent.parent / "frontend" / "dist"
if _FRONT_DIST.exists() and (_FRONT_DIST / "index.html").is_file():
    _index = _FRONT_DIST / "index.html"
    _assets_dir = _FRONT_DIST / "assets"
    if _assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=_assets_dir), name="assets")

    @app.get("/", include_in_schema=False)
    def _spa_root():
        return FileResponse(_index)

    @app.get("/{spa_path:path}", include_in_schema=False)
    def _spa_history_fallback(spa_path: str):
        # 僅排除會與後端路徑衝突之前綴；/docs、/openapi.json 由 FastAPI 先註冊者優先
        if spa_path.startswith("api") or spa_path.startswith("assets"):
            raise HTTPException(status_code=404, detail="Not Found")
        return FileResponse(_index)
