# Cloudflare Workers Free Precision Scheduler

Zero-cost ($0/month) precision cron dispatcher that triggers GitHub Actions
`workflow_dispatch` runs at exact Asia/Taipei market-close minutes.

## Why This Exists

GitHub Actions free `schedule:` triggers can lag by **6–8 hours** during busy
UTC windows (for example, 13:45 Taipei post-close K-lines landing at 20:00–22:00
Taipei). Cloudflare Workers Free provides **5 Cron Triggers** and **100,000
requests/day** at $0 with exact-minute execution and no credit card required.

Before dispatching any weekday workflow, the Worker queries the official TWSE
holiday calendar (falling back to TWSE's official year-parameterized RWD
endpoint when OpenAPI rolls over to the next year in late December) so Taiwan
market holidays burn **zero** GitHub Actions minutes.

## Cron Schedule (5 triggers — within Workers Free limit)

| UTC Cron | Asia/Taipei | Workflow Dispatched | Trading-Day Gate |
| --- | --- | --- | --- |
| `55 5 * * 1-5` | 13:55 Mon–Fri | `refresh-market-close.yml` | Yes |
| `25 8 * * 1-5` | 16:25 Mon–Fri | `refresh-mainforce-latest.yml` | Yes |
| `15 9 * * 1-5` | 17:15 Mon–Fri | `deploy-cloudflare-pages.yml` (`daily`) | Yes |
| `15 14 * * 1-5` | 22:15 Mon–Fri | `refresh-etf-holdings.yml` | Yes |
| `30 1 * * 6` | 09:30 Sat | `deploy-cloudflare-pages.yml` (`daily`, TDCC) | No |

## Deployment

1. Create a **fine-grained GitHub Personal Access Token** scoped ONLY to
   `ayakasanma/twn_stock_market_analysis` with `Actions: Read and write`
   (no code write, no secrets access).
2. Store the token as an encrypted Wrangler secret (never commit tokens to git):
   ```bash
   cd ops/cloudflare-scheduler
   npx wrangler@4.112.0 secret put GITHUB_TOKEN
   ```
3. Deploy the Worker:
   ```bash
   npx wrangler@4.112.0 deploy
   ```
4. Verify unit tests locally anytime:
   ```bash
   node --test ops/cloudflare-scheduler/test/scheduler.test.js
   ```

## Security Notes

- `workers_dev = false` and `fetch()` always returns `404` (`Cache-Control: no-store`),
  so no public HTTP endpoint can trigger workflows.
- `GITHUB_TOKEN` is stored exclusively as a Cloudflare Worker secret, never in
  `wrangler.toml` or repository files.
- Keep this scheduler disabled once the persistent Oracle A1 systemd host cuts
  over to `TWN_STOCK_PUBLISH=production`.
