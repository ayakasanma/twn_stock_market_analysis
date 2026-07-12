# AGENTS.md

## Cursor Cloud specific instructions

This repo is a Taiwan stock "chip strategy" screener: a **FastAPI backend** (`backend/`, Python) plus a **Vue 3 + Vite frontend** (`frontend/`). Data lives in an embedded SQLite file (`chip_strategy.db`). Standard setup/run commands are in `README.md`; only the non-obvious caveats are captured here.

Before changing production data refresh, valuation, static export, or theme-label behavior, read `docs/backend-maintenance.md`. It documents the GitHub Actions -> SQLite cache -> static API -> Cloudflare Pages flow and the handoff rules for later agents.

### Handover documentation (keep in sync)

When you change production behavior, data contracts, workflows, env vars, troubleshooting steps, or operational runbooks, **update the handover docs in the same PR/commit** so the next agent inherits accurate context. Do not leave behavior changes undocumented.

| Doc | Update when you change… |
| --- | --- |
| `docs/backend-maintenance.md` | Refresh pipeline, static export URLs/slugs, valuation/branch/pattern logic, data-quality rules, schedule/concurrency, env vars (`DATA_REFRESH_*`), incident root causes, troubleshooting table |
| `AGENTS.md` | Dev-only gotchas, local run commands, static-pipeline contracts, exporter/analysis payload shape |
| `README.md` | User-facing setup, high-level feature list, manual data-load endpoints |
| `docs/deployment.md` | Cloudflare Pages / GitHub Actions secrets, deploy steps, production URLs |

Minimum bar for `backend-maintenance.md`: new/changed data sources, API/static URL contracts, pipeline stages, env vars with defaults, known failure modes, and any "do not do X" constraints (e.g. volume units, Pages 20k asset budget). Prefer concrete examples (stock IDs, endpoint paths, cron times) over vague summaries.

### Services

| Service | Dev command (from repo root) | Port | Notes |
| --- | --- | --- | --- |
| Backend API | `./venv/bin/uvicorn backend.main:app --host 0.0.0.0 --port 8000 --loop asyncio` | 8000 | Swagger UI at `/docs`. Serves the built SPA if `frontend/dist` exists. |
| Frontend (Vite dev) | `npm run dev` in `frontend/` | 5173 | Proxies `/api` → `http://localhost:8000` (see `frontend/vite.config.js`). |

The Python virtualenv lives at `./venv` (created by the startup update script). Activate with `source venv/bin/activate` or call binaries directly as `./venv/bin/...`.

### Critical caveat: run uvicorn with `--loop asyncio`

`uvicorn[standard]` defaults to **uvloop**, but `FinMind` calls `nest_asyncio.apply()`, which cannot patch a uvloop event loop. If you start the backend without `--loop asyncio`, every FinMind-backed endpoint (`/api/data/load-stock-list`, `/api/data/load-institutional`, `/api/data/load-kline`, etc.) returns HTTP 500 with `Can't patch loop of type <class 'uvloop.Loop'>`. Always start the backend with `--loop asyncio`.

### Loading data (the DB starts empty)

Screeners return empty results until data is loaded. Order that works without any API token:
1. `curl -X POST http://localhost:8000/api/data/load-stock-list` (FinMind free tier; needs `--loop asyncio`).
2. `curl -X POST "http://localhost:8000/api/data/load-public-twse?start=YYYY-MM-DD&end=YYYY-MM-DD"` — pulls whole-market K-line + institutional data from TWSE public API (no token, one request per date; load ~3–4 months so moving averages compute).
3. Verify: `GET /api/dashboard`, `GET /api/screen/rising`, `GET /api/screen/high-risk`.

External data source notes: TWSE public API and FinMind free tier are reachable. The Yahoo K-line endpoint (`/api/data/load-yahoo-kline`) is frequently rate-limited (HTTP 429); prefer `load-public-twse`. All API keys in `.env` (FinMind sponsor token, Gemini, OpenAI) are optional enhancements only.

### Production static pipeline

Production uses `.github/workflows/deploy-cloudflare-pages.yml` and `scripts/export_static_api.py`. The static site reads JSON from `frontend/public/static-api`; browser-side writes and long-running refresh buttons are disabled in `VITE_STATIC_API=true` mode, except the watchlist which is intentionally browser-local. The valuation page depends on `/api/valuation?sort=stock_id&direction=asc&limit=5000`, `/api/valuation/detail-index?quarters=8`, `/api/valuation/review-queue`, `/api/market/entry-signals?limit=5000`, `/api/market/strategy-lab`, and per-stock `/api/stocks/{stock_id}/analysis`. Shared stock-name autocomplete reads the single `/api/market/stock-index` asset, including overseas listed leaders that already have stored K-lines. If a frontend URL changes, update the exporter too. The exporter deliberately includes all Taiwan market K-line / chip / ETF reverse-lookup / integrated-analysis files (seven files per stock) plus D/W/M K-lines only (three files per symbol) for overseas listed leaders. Overseas K-lines use `/api/stocks/{symbol}/kline`; they do not get Taiwan chip, branch, TDCC, ETF, valuation, strategy decisions, or integrated-analysis files. Keep the total below the Cloudflare Pages Free 20,000 asset limit.

Static fallback is not a substitute for production correctness. Manifest fallback entries include an `error`; when at least 100 Taiwan stocks are exported, `/analysis` fallback count must remain at or below `max(5, ceil(stock_count * 1%))`. `validate_static_analysis_coverage()` intentionally fails the workflow above that threshold so a broken wide deployment cannot replace the last good Pages version. Preserve its tests.

Strategy research has one market-wide static master at `/api/market/strategy-lab`; never add per-stock × per-strategy files. `strategy_lab_snapshot` contains five OHLCV-reconstructable families with base/optimized variants, annual/regime metrics, walk-forward next-year tests, current active signals, and one `stock_decisions` row per covered Taiwan stock. Signal is known after day-t close and must enter at t+1 open; walk-forward training may use only trades exited before the test-year cutoff. Preserve full commission/tax/slippage, conservative same-bar stop-first handling, locked-limit skips, Wilson intervals, missing-as-unknown semantics, and exclude incomplete/non-positive OHLC or zero-volume placeholders. Five-year numbers are technical baselines only: the roughly 45-session branch overlay is not five-year validation. A long technical trigger remains `wait_chip_confirmation` unless recent branch 5-day net buy, TDCC small-account decrease, and TDCC total-account decrease are all available and pass; branch plus investment-trust selling is an exit veto. Snapshot reuse compares value-sensitive K-line/branch/institutional/TDCC source watermarks, and the static exporter must still call it with `force=True` after mutating refresh stages. The static gate requires at least four ready variants, four distinct ready families, and 90% decision coverage.

Per-stock `/api/stocks/{stock_id}/analysis` also includes `institutional`, `chip_conclusion`, `strategy_decision`, `etf`, `derivatives`, `warrants`, and `supply_chain`. `strategy_decision` preserves the technical decision/backtest plus recent `chip_confirmation`, `exit_alert`, and the valuation/price/chip `integrated` final verdict. The `supply_chain` payload includes legacy `upstream/peers/downstream` fields plus `segments[]`, `primary_segment`, `active_path`, `map_link`, structured `transmission[]`, `chokepoint`, and segment events/metrics inside `views`. Keep the fallback in `scripts/export_static_api.py` in sync whenever this contract changes. `/api/market/supply-chain-map` v2 is one market-wide asset with topics, 70 segment nodes, 147 relation edges, stock memberships, company profiles/themes/evidence, segment metrics, five-day institutional capital flow, persisted composite signals, events, source policy, and taxonomy audit. Homepage and industry map share this asset; do not add per-topic, per-company, heatmap, or per-edge static files.

Industry automation is open-data-only. `backend/services/industry_sources.py` is the allow/deny registry. Never add automated requests to StatementDog, `ic.tpex.org.tw`, or AI Stock Map; their pages may be used for manual spot checks only and their content must not be copied into the repository. New curated stock memberships must include primary evidence in `stock_segments.json`; legacy rows without evidence intentionally remain `needs_primary_evidence` and appear in the taxonomy review queue.

Curated company metadata in `stock_segments.json` may include `profile` and `themes[]`. Keep confirmed business, confirmed product exposure, and qualification/ramp themes distinct. A theme such as Innolux TGV glass substrate must not be described as current material revenue without a company filing. `segment_capital_flows()` expects institutional `buy/sell` in shares and K-line `volume` in board lots; changing either unit silently creates a 1,000x heatmap error.

`segment_signal_snapshot` is the production authority for industry-map signals. `refresh_segment_metrics()` persists one explainable signal per segment from institutional flow, 20-day momentum, revenue YoY/acceleration, overseas leaders, and fresh events. Warm deploys must call it with `scan_news=False`; daily/full modes may additionally scan allowed news feeds. Never replace missing components with zero or present a one-component signal as directional.

`global_indicator_kline` is the separate overseas OHLCV authority. A new or underfilled symbol fetches five years; established symbols refresh a six-month overlap on every `daily/full/bootstrap` run. Keep overseas volume in the source market's native unit and never run Taiwan's board-lot x1000 repair against this table. `full/bootstrap` forces the five-year window. Search/static export excludes Taiwan duplicates and commodity futures, while those indicators may remain available to segment-signal calculations.

`semiconductor_fabless` is an abstract IC-design overview and must never own stock memberships or render as a graph node. Use the detailed IC segments such as `asic_design_service`, `mcu_embedded_ic`, `power_management_ic`, `display_driver_ic`, `high_speed_interface_ic`, and `networking_ic`. Capital flow, segment metrics, and signals use only curated mappings with confidence at least 0.8, a `verified*` review status, and a source URL. Bottleneck scoring is separate from the composite market signal: structural profiles live in `backend/data/bottleneck_profiles.json`, use exactly the four ordinal factors `supplier_concentration`, `qualification_barrier`, `capacity_expansion_lead_time`, and `substitution_difficulty`, and must cite primary evidence. Fresh supply/demand evidence is layered on top; absent structural evidence returns `insufficient`. Do not tune decimal scores to fit a desired stock conclusion.

It also embeds up to 60 daily history points for each of the top 20 key branches plus `recent_battle`. Keep this inside the existing per-stock analysis asset; exporting one asset per stock/branch pair would exceed the Cloudflare Pages Free asset budget. The chart combines pattern and branch markers, so never call `setMarkers([])` for one overlay without preserving the other marker set.

Pattern rankings use one canonical static master (`top_n=200`, `min_volume=0`); static-mode volume, timeframe, and direction filters run in the browser. Do not add one exported file per filter combination.

Valuation v2 has a strict data-governance boundary. `backend/data/valuation_estimates.json` and `backend/data/valuation_catalysts.json` are the production authority for approved inputs. Automated public-news discovery only inserts `pending` rows into `forward_eps_estimate`; pending, expired, duplicate-institution, or fewer-than-three estimates never drive the recommended EPS. Do not approve a number without a public URL that identifies the stock, institution, target year, and EPS. Catalyst scenarios are always separate and must never mutate `valuation_snapshot.forecast_eps`.

`valuation_snapshot.status` is now one of `ok_own_pe`, `ok_peer_pe`, `ok_peer_ps`, `no_eps`, `no_shares`, `insufficient_peers`, or `no_price`. A P/S row has `band_metric=ps`, leaves all `pe_q1..pe_q5` null, and must not be labeled as PE in any consumer. Never call JavaScript `Number()` on nullable boundaries before checking for null; `Number(null)` is zero.

Daily deploys fetch the latest broker flow for every four-digit stock. `.github/workflows/backfill-mainforce.yml` progressively targets 45 actual K-line trading sessions for 240 stocks each week (about two months); recent listings use `min(45, valid K-line sessions)` so impossible pre-listing history does not starve the rotation. A valid session requires complete positive OHLC and positive volume; zero-volume suspension placeholders, market holidays, pre-listing dates and existing stock/date rows are skipped. SQLite text dates must be normalized to Python `date` before building fetch tasks. TWSE institutional data alone is incomplete: TPEx stocks rely on `_fetch_tpex_institutional()`.

`institutional_daily.buy/sell` is stored in shares and every screening/strategy/UI payload converts the net to board lots by dividing once by 1000. `daily_chip.buy/sell` is already in board lots and must not be divided again. Rising/high-risk/seven-factor production cache keys and calls use branch data by default. Seven-factor availability is explicit; high-risk keeps a fixed three-of-four threshold and must not lower it when the retail/TDCC factor is unknown.

`kline_technical.volume` is always board lots. TWSE `MI_INDEX` and TPEx `TradingShares` are shares and must be divided by 1000 at ingestion; Sinotrade DJ and existing chart/API contracts are lots. `data_quality.audit_and_repair_kline_data()` runs in every market refresh and records `data_quality_audit`. Full/bootstrap scans 2,000 days; daily scans 60 days. Preserve the conservative x1000 detector and its tests in `tests/test_data_quality.py`.

`get_kline_series()` excludes rows with any NULL OHLC field before applying its limit. Public feeds may emit zero-volume placeholder rows for suspended/no-quote sessions; these are retained in the database for audit but are not valid candles and must never reach charts, pattern arithmetic, or the stock-analysis `as_of` date.

### Gotchas

- `scripts/seed_sample_data.py` has a broken import (`from backend.models import Base` — `Base` lives in `backend.database`) and fails immediately. Load data via the API endpoints above instead.
- There is no pytest/eslint config. Standard-library regression tests run with `python -m unittest discover -s tests -v`; frontend verification remains `npm run build` in `frontend/`.
- The PowerShell scripts under `scripts/` are Windows-only operational automation and are not used in this Linux dev environment.
