# backend/services/db_migrations.py - DB pragmas, indexes, and schema migrations
import logging

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

logger = logging.getLogger(__name__)


def apply_sqlite_pragmas(dbapi_conn, _connection_record, *, read_only: bool = False):
    if dbapi_conn is None:
        return
    cursor = dbapi_conn.cursor()
    try:
        cursor.execute("PRAGMA busy_timeout=30000")
        if read_only:
            cursor.execute("PRAGMA query_only=ON")
        else:
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA cache_size=-64000")
        cursor.execute("PRAGMA temp_store=MEMORY")
        cursor.execute("PRAGMA mmap_size=268435456")
    finally:
        cursor.close()


def apply_sqlite_readonly_pragmas(dbapi_conn, _connection_record):
    apply_sqlite_pragmas(dbapi_conn, _connection_record, read_only=True)


def register_sqlite_pragmas(engine: Engine) -> None:
    url_text = str(engine.url)
    if url_text.startswith("sqlite"):
        from sqlalchemy import event

        if "mode=ro" in url_text:
            event.listen(engine, "connect", apply_sqlite_readonly_pragmas)
        else:
            event.listen(engine, "connect", apply_sqlite_pragmas)


INDEXES = [
    "CREATE INDEX IF NOT EXISTS idx_kline_stock_date ON kline_technical(stock_id, date)",
    "CREATE INDEX IF NOT EXISTS idx_kline_date ON kline_technical(date)",
    "CREATE INDEX IF NOT EXISTS idx_inst_stock_date ON institutional_daily(stock_id, date)",
    "CREATE INDEX IF NOT EXISTS idx_inst_name_date ON institutional_daily(name, date)",
    "CREATE INDEX IF NOT EXISTS idx_chip_stock_date ON daily_chip(stock_id, date)",
    "CREATE INDEX IF NOT EXISTS idx_chip_trader_date ON daily_chip(securities_trader_id, date)",
    "CREATE INDEX IF NOT EXISTS idx_custodian_stock_level_date ON custodian_shareholders(stock_id, holding_shares_level, date)",
    "CREATE INDEX IF NOT EXISTS idx_custodian_stock_date ON custodian_shareholders(stock_id, date)",
    "CREATE INDEX IF NOT EXISTS idx_monthly_revenue_stock_date ON monthly_revenue(stock_id, date)",
    "CREATE INDEX IF NOT EXISTS idx_quarterly_eps_stock_date ON quarterly_eps(stock_id, date)",
    "CREATE INDEX IF NOT EXISTS idx_monthly_pe_stock_ym ON monthly_pe(stock_id, ym)",
    "CREATE INDEX IF NOT EXISTS idx_valuation_tier ON valuation_snapshot(tier)",
    "CREATE INDEX IF NOT EXISTS idx_valuation_grade ON valuation_snapshot(eps_grade)",
    "CREATE INDEX IF NOT EXISTS idx_forward_eps_stock_year ON forward_eps_estimate(stock_id, target_year, review_status)",
    "CREATE INDEX IF NOT EXISTS idx_catalyst_stock_status ON catalyst_scenario(stock_id, review_status)",
    "CREATE INDEX IF NOT EXISTS idx_capital_stock_date ON stock_capital_snapshot(stock_id, date)",
    "CREATE INDEX IF NOT EXISTS idx_daily_market_val_stock_date ON daily_market_valuation(stock_id, date)",
    "CREATE INDEX IF NOT EXISTS idx_screen_cache_lookup ON screen_result_cache(screen_type, as_of, params_hash)",
    "CREATE INDEX IF NOT EXISTS idx_etf_holdings_etf_date ON etf_holdings(etf_id, date)",
    "CREATE INDEX IF NOT EXISTS idx_etf_holdings_stock_date ON etf_holdings(stock_id, date)",
    "CREATE INDEX IF NOT EXISTS idx_etf_dividend_ex_date ON etf_dividend_calendar(ex_date, etf_id)",
    "CREATE INDEX IF NOT EXISTS idx_etf_dividend_etf_date ON etf_dividend_calendar(etf_id, ex_date)",
    "CREATE INDEX IF NOT EXISTS idx_etf_dividend_coverage_end ON etf_dividend_coverage(coverage_end, etf_id)",
    "CREATE INDEX IF NOT EXISTS idx_cb_stock_date ON convertible_bond_snapshot(stock_id, date)",
    "CREATE INDEX IF NOT EXISTS idx_futures_stock_date ON stock_futures_snapshot(stock_id, date)",
    "CREATE INDEX IF NOT EXISTS idx_warrant_flow_stock_date ON warrant_flow_snapshot(stock_id, date)",
    "CREATE INDEX IF NOT EXISTS idx_global_indicator_symbol_date ON global_indicator_snapshot(symbol, date)",
    "CREATE INDEX IF NOT EXISTS idx_global_indicator_kline_symbol_date ON global_indicator_kline(symbol, date)",
    "CREATE INDEX IF NOT EXISTS idx_stock_segment_map_segment ON stock_segment_map(segment_id, stock_id)",
    "CREATE INDEX IF NOT EXISTS idx_segment_metrics_segment_date ON segment_metrics(segment_id, date)",
    "CREATE INDEX IF NOT EXISTS idx_segment_signal_segment_date ON segment_signal_snapshot(segment_id, date)",
    "CREATE INDEX IF NOT EXISTS idx_segment_news_segment_date ON segment_news_signal(segment_id, date)",
    "CREATE INDEX IF NOT EXISTS idx_industry_event_segment_date ON industry_event(segment_id, published_at)",
    "CREATE INDEX IF NOT EXISTS idx_industry_event_type_date ON industry_event(event_type, published_at)",
    "CREATE INDEX IF NOT EXISTS idx_data_quality_type_run ON data_quality_audit(check_type, run_at)",
]


def ensure_indexes(conn) -> None:
    for stmt in INDEXES:
        try:
            conn.execute(text(stmt))
        except Exception as exc:
            if "no such table" in str(exc).lower():
                logger.debug("Skipping index on absent table (%s): %s", stmt, exc)
            else:
                logger.warning("Skipping index statement (%s): %s", stmt, exc)


def _column_exists(conn, table: str, column: str) -> bool:
    inspector = inspect(getattr(conn, "bind", conn))
    if not inspector.has_table(table):
        return False
    return any(str(c["name"]) == column for c in inspector.get_columns(table))


def _table_exists(conn, table: str) -> bool:
    return inspect(getattr(conn, "bind", conn)).has_table(table)


def migrate_quarterly_eps_columns(conn) -> None:
    if not _table_exists(conn, "quarterly_eps"):
        conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS quarterly_eps (
                  date TEXT NOT NULL,
                  stock_id TEXT NOT NULL,
                  eps_basic REAL,
                  eps_diluted REAL,
                  source TEXT,
                  year INTEGER,
                  quarter INTEGER,
                  updated_at TEXT,
                  PRIMARY KEY (date, stock_id)
                )
                """
            )
        )
        return
    cols = [
        ("source", "TEXT"),
        ("year", "INTEGER"),
        ("quarter", "INTEGER"),
    ]
    for name, typ in cols:
        if not _column_exists(conn, "quarterly_eps", name):
            conn.execute(text(f"ALTER TABLE quarterly_eps ADD COLUMN {name} {typ}"))


def ensure_valuation_tables(conn) -> None:
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS monthly_pe (
              ym TEXT NOT NULL,
              stock_id TEXT NOT NULL,
              close_avg REAL,
              ttm_eps REAL,
              pe REAL,
              updated_at TEXT,
              PRIMARY KEY (ym, stock_id)
            )
            """
        )
    )
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS valuation_snapshot (
              stock_id TEXT PRIMARY KEY,
              as_of TEXT,
              forecast_eps REAL,
              forecast_method TEXT,
              forecast_low_eps REAL,
              forecast_high_eps REAL,
              forecast_confidence TEXT,
              forecast_signal_count INTEGER,
              ttm_eps REAL,
              annual_eps_est REAL,
              pe_q1 REAL, pe_q2 REAL, pe_q3 REAL, pe_q4 REAL, pe_q5 REAL,
              price_b1 REAL, price_b2 REAL, price_b3 REAL, price_b4 REAL, price_b5 REAL,
              current_close REAL,
              tier TEXT,
              cycle_tier TEXT,
              eps_grade TEXT,
              pe_percentile REAL,
              months_covered INTEGER,
              status TEXT,
              updated_at TEXT
            )
            """
        )
    )
    for name, typ in [
        ("forecast_low_eps", "REAL"),
        ("forecast_high_eps", "REAL"),
        ("forecast_confidence", "TEXT"),
        ("forecast_signal_count", "INTEGER"),
        ("cycle_tier", "TEXT"),
        ("valuation_method", "TEXT"),
        ("band_metric", "TEXT"),
        ("target_period", "TEXT"),
        ("band_source", "TEXT"),
        ("anchor_values_json", "TEXT"),
        ("price_anchors_json", "TEXT"),
        ("peer_count", "INTEGER"),
        ("status_reason", "TEXT"),
        ("fair_price", "REAL"),
        ("upside_to_fair_pct", "REAL"),
        ("current_ps", "REAL"),
        ("peer_pe_percentile", "REAL"),
        ("pb_ratio", "REAL"),
        ("dividend_yield", "REAL"),
        ("official_pe", "REAL"),
        ("market_cap_billion", "REAL"),
        ("revenue_avg_yoy", "REAL"),
        ("latest_eps_quarter", "TEXT"),
        ("eps_quarters_count", "INTEGER"),
        ("eps_source", "TEXT"),
        ("has_consensus", "INTEGER"),
        ("has_catalyst", "INTEGER"),
        ("quality_flags_json", "TEXT"),
        ("pb_reference_json", "TEXT"),
    ]:
        if not _column_exists(conn, "valuation_snapshot", name):
            conn.execute(text(f"ALTER TABLE valuation_snapshot ADD COLUMN {name} {typ}"))
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS screen_result_cache (
              screen_type TEXT NOT NULL,
              as_of TEXT NOT NULL,
              params_hash TEXT NOT NULL,
              payload_json TEXT NOT NULL,
              updated_at TEXT NOT NULL,
              PRIMARY KEY (screen_type, as_of, params_hash)
            )
            """
        )
    )
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS forward_eps_estimate (
              estimate_id TEXT PRIMARY KEY,
              stock_id TEXT NOT NULL,
              target_year INTEGER NOT NULL,
              eps REAL NOT NULL,
              institution TEXT NOT NULL,
              source_url TEXT NOT NULL,
              source_title TEXT,
              published_at TEXT NOT NULL,
              discovered_at TEXT NOT NULL,
              review_status TEXT NOT NULL DEFAULT 'pending',
              reviewed_at TEXT,
              notes TEXT,
              updated_at TEXT NOT NULL
            )
            """
        )
    )
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS catalyst_scenario (
              scenario_id TEXT PRIMARY KEY,
              stock_id TEXT NOT NULL,
              title TEXT NOT NULL,
              target_period TEXT,
              shipment_start_quarter TEXT,
              units_low REAL,
              units_base REAL,
              units_high REAL,
              asp REAL,
              fx_rate REAL,
              attribution_ratio REAL,
              net_margin REAL,
              diluted_shares REAL,
              source_type TEXT,
              source_name TEXT,
              source_url TEXT,
              published_at TEXT,
              review_status TEXT NOT NULL DEFAULT 'pending',
              notes TEXT,
              updated_at TEXT NOT NULL
            )
            """
        )
    )
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS stock_capital_snapshot (
              date TEXT NOT NULL,
              stock_id TEXT NOT NULL,
              issued_common_shares REAL NOT NULL,
              diluted_shares REAL,
              source_name TEXT NOT NULL,
              source_url TEXT NOT NULL,
              updated_at TEXT NOT NULL,
              PRIMARY KEY (date, stock_id)
            )
            """
        )
    )
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS daily_market_valuation (
              date TEXT NOT NULL,
              stock_id TEXT NOT NULL,
              official_pe REAL,
              pb_ratio REAL,
              dividend_yield REAL,
              dividend_year INTEGER,
              fiscal_yq TEXT,
              source TEXT NOT NULL,
              updated_at TEXT NOT NULL,
              PRIMARY KEY (date, stock_id)
            )
            """
        )
    )


def ensure_etf_tables(conn) -> None:
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS etf_basic (
              etf_id TEXT PRIMARY KEY,
              name TEXT,
              full_name TEXT,
              issuer TEXT,
              fund_type TEXT,
              is_active INTEGER DEFAULT 0,
              is_domestic INTEGER DEFAULT 1,
              listed_date TEXT,
              units_outstanding REAL,
              updated_at TEXT
            )
            """
        )
    )
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS etf_dividend_calendar (
              ex_date TEXT NOT NULL,
              etf_id TEXT NOT NULL,
              etf_name TEXT,
              record_date TEXT,
              payment_date TEXT,
              cash_distribution REAL,
              announced_year INTEGER,
              source_url TEXT NOT NULL,
              updated_at TEXT NOT NULL,
              PRIMARY KEY (ex_date, etf_id)
            )
            """
        )
    )
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS etf_dividend_sync_state (
              source_key TEXT PRIMARY KEY,
              coverage_start TEXT NOT NULL,
              coverage_end TEXT NOT NULL,
              row_count INTEGER NOT NULL DEFAULT 0,
              source_row_count INTEGER NOT NULL DEFAULT 0,
              tracked_etf_count INTEGER NOT NULL DEFAULT 0,
              covered_etf_count INTEGER NOT NULL DEFAULT 0,
              tracked_etf_ids_json TEXT NOT NULL DEFAULT '[]',
              source_url TEXT NOT NULL,
              updated_at TEXT NOT NULL
            )
            """
        )
    )
    for name, typ in [
        ("source_row_count", "INTEGER NOT NULL DEFAULT 0"),
        ("tracked_etf_count", "INTEGER NOT NULL DEFAULT 0"),
        ("covered_etf_count", "INTEGER NOT NULL DEFAULT 0"),
        ("tracked_etf_ids_json", "TEXT NOT NULL DEFAULT '[]'"),
    ]:
        if not _column_exists(conn, "etf_dividend_sync_state", name):
            conn.execute(text(f"ALTER TABLE etf_dividend_sync_state ADD COLUMN {name} {typ}"))
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS etf_dividend_coverage (
              etf_id TEXT PRIMARY KEY,
              coverage_start TEXT NOT NULL,
              coverage_end TEXT NOT NULL,
              event_count INTEGER NOT NULL DEFAULT 0,
              source_url TEXT NOT NULL,
              updated_at TEXT NOT NULL
            )
            """
        )
    )
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS etf_holdings (
              date TEXT NOT NULL,
              etf_id TEXT NOT NULL,
              stock_id TEXT NOT NULL,
              stock_name TEXT,
              weight_pct REAL,
              shares REAL,
              updated_at TEXT,
              PRIMARY KEY (date, etf_id, stock_id)
            )
            """
        )
    )


def ensure_financial_tables_inline(conn) -> None:
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS monthly_revenue (
              date TEXT NOT NULL,
              stock_id TEXT NOT NULL,
              revenue REAL,
              revenue_year INTEGER,
              revenue_month INTEGER,
              yoy_pct REAL,
              updated_at TEXT,
              PRIMARY KEY (date, stock_id)
            )
            """
        )
    )
    migrate_quarterly_eps_columns(conn)


def ensure_derivative_tables(conn) -> None:
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS convertible_bond_snapshot (
              date TEXT NOT NULL,
              stock_id TEXT NOT NULL,
              bond_code TEXT NOT NULL,
              short_name TEXT,
              issue_date TEXT,
              maturity_date TEXT,
              issue_amount REAL,
              outstanding_amount REAL,
              conversion_price REAL,
              listing_status TEXT,
              updated_at TEXT,
              PRIMARY KEY (date, bond_code)
            )
            """
        )
    )
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS stock_futures_snapshot (
              date TEXT NOT NULL,
              stock_id TEXT NOT NULL,
              contract TEXT NOT NULL,
              contract_month TEXT NOT NULL,
              settlement_price REAL,
              last_price REAL,
              volume INTEGER,
              open_interest INTEGER,
              spot_close REAL,
              basis_pct REAL,
              updated_at TEXT,
              PRIMARY KEY (date, contract, contract_month)
            )
            """
        )
    )


def ensure_market_intelligence_tables(conn) -> None:
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS warrant_flow_snapshot (
              date TEXT NOT NULL,
              stock_id TEXT NOT NULL,
              call_amount REAL,
              put_amount REAL,
              call_volume REAL,
              put_volume REAL,
              active_call_count INTEGER,
              active_put_count INTEGER,
              total_warrant_count INTEGER,
              updated_at TEXT,
              PRIMARY KEY (date, stock_id)
            )
            """
        )
    )
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS data_quality_audit (
              audit_id TEXT PRIMARY KEY,
              run_at TEXT NOT NULL,
              check_type TEXT NOT NULL,
              rows_checked INTEGER DEFAULT 0,
              affected_count INTEGER DEFAULT 0,
              fixed_count INTEGER DEFAULT 0,
              details_json TEXT
            )
            """
        )
    )
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS global_indicator_snapshot (
              date TEXT NOT NULL,
              symbol TEXT NOT NULL,
              name TEXT,
              price REAL,
              change_pct REAL,
              currency TEXT,
              market_time TEXT,
              headlines_json TEXT,
              updated_at TEXT,
              PRIMARY KEY (date, symbol)
            )
            """
        )
    )
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS global_indicator_kline (
              symbol TEXT NOT NULL,
              date TEXT NOT NULL,
              name TEXT,
              market TEXT,
              currency TEXT,
              open REAL,
              high REAL,
              low REAL,
              close REAL,
              volume REAL,
              ret_5d REAL,
              ret_20d REAL,
              ret_60d REAL,
              ma20 REAL,
              ma60 REAL,
              drawdown_60d REAL,
              consecutive_down_weeks INTEGER,
              trend TEXT,
              updated_at TEXT,
              PRIMARY KEY (symbol, date)
            )
            """
        )
    )
    for name, typ in [
        ("name", "TEXT"),
        ("market", "TEXT"),
        ("currency", "TEXT"),
        ("open", "REAL"),
        ("high", "REAL"),
        ("low", "REAL"),
    ]:
        if not _column_exists(conn, "global_indicator_kline", name):
            conn.execute(text(f"ALTER TABLE global_indicator_kline ADD COLUMN {name} {typ}"))
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS stock_segment_map (
              stock_id TEXT NOT NULL,
              segment_id TEXT NOT NULL,
              is_primary INTEGER NOT NULL DEFAULT 0,
              source TEXT,
              product_role TEXT,
              confidence REAL,
              review_status TEXT,
              sources_json TEXT,
              updated_at TEXT,
              PRIMARY KEY (stock_id, segment_id)
            )
            """
        )
    )
    for name, typ in [
        ("product_role", "TEXT"),
        ("confidence", "REAL"),
        ("review_status", "TEXT"),
        ("sources_json", "TEXT"),
    ]:
        if not _column_exists(conn, "stock_segment_map", name):
            conn.execute(text(f"ALTER TABLE stock_segment_map ADD COLUMN {name} {typ}"))
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS segment_metrics (
              segment_id TEXT NOT NULL,
              date TEXT NOT NULL,
              revenue_yoy_median REAL,
              revenue_yoy_accel REAL,
              tw_momentum_20d REAL,
              leader_trend_summary TEXT,
              updated_at TEXT,
              PRIMARY KEY (segment_id, date)
            )
            """
        )
    )
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS segment_news_signal (
              segment_id TEXT NOT NULL,
              date TEXT NOT NULL,
              hit_count INTEGER DEFAULT 0,
              headlines_json TEXT,
              updated_at TEXT,
              PRIMARY KEY (segment_id, date)
            )
            """
        )
    )
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS industry_event (
              event_id TEXT PRIMARY KEY,
              segment_id TEXT NOT NULL,
              event_type TEXT NOT NULL,
              direction TEXT NOT NULL,
              title TEXT NOT NULL,
              source_name TEXT,
              source_url TEXT,
              published_at TEXT,
              effective_date TEXT,
              confidence REAL NOT NULL DEFAULT 0,
              magnitude_text TEXT,
              updated_at TEXT
            )
            """
        )
    )


def ensure_auxiliary_tables(conn) -> None:
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS segment_signal_snapshot (
              segment_id TEXT NOT NULL,
              date TEXT NOT NULL,
              direction TEXT NOT NULL,
              score REAL NOT NULL DEFAULT 0,
              confidence REAL NOT NULL DEFAULT 0,
              signal_types_json TEXT,
              drivers_json TEXT,
              updated_at TEXT,
              PRIMARY KEY (segment_id, date)
            )
            """
        )
    )
    if inspect(conn).has_table("stock_basic"):
        conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS stock_theme_cache (
                  stock_id TEXT PRIMARY KEY,
                  name TEXT,
                  industry TEXT,
                  precise_group TEXT,
                  hot_tags TEXT,
                  updated_at TEXT
                )
                """
            )
        )
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS company_profile_cache (
              stock_id TEXT PRIMARY KEY,
              profile_json TEXT NOT NULL,
              themes_json TEXT NOT NULL,
              source_status TEXT NOT NULL,
              updated_at TEXT NOT NULL
            )
            """
        )
    )
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS stock_profile (
              stock_id TEXT PRIMARY KEY,
              symbol TEXT,
              summary TEXT,
              source TEXT,
              official_url TEXT,
              updated_at TEXT
            )
            """
        )
    )
    if not _column_exists(conn, "stock_profile", "official_url"):
        conn.execute(text("ALTER TABLE stock_profile ADD COLUMN official_url TEXT"))
    conn.execute(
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
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS stock_external_class (
              stock_id TEXT PRIMARY KEY,
              source TEXT,
              ext_group TEXT,
              ext_market TEXT,
              ext_type TEXT,
              ext_cfi TEXT,
              updated_at TEXT
            )
            """
        )
    )
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS watchlist (
              stock_id TEXT PRIMARY KEY,
              added_at TEXT NOT NULL
            )
            """
        )
    )
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS kline_history_backfill (
              stock_id TEXT PRIMARY KEY,
              source TEXT NOT NULL,
              start_date TEXT NOT NULL,
              end_date TEXT NOT NULL,
              rows_before INTEGER NOT NULL,
              rows_after INTEGER NOT NULL,
              status TEXT NOT NULL,
              attempted_at TEXT NOT NULL
            )
            """
        )
    )


def run_migrations(engine: Engine) -> None:
    with engine.begin() as conn:
        ensure_financial_tables_inline(conn)
        ensure_valuation_tables(conn)
        ensure_etf_tables(conn)
        ensure_derivative_tables(conn)
        ensure_market_intelligence_tables(conn)
        ensure_auxiliary_tables(conn)
        ensure_indexes(conn)
