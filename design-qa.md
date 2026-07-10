# Design QA

## Scope

- Reference: `/var/folders/j6/__9782md1vj7r8k1ccxsvhb40000gn/T/codex-clipboard-5157c217-9d18-4bd4-826b-467480cfcfe4.png`
- Implementations: `frontend/src/views/Valuation.vue`, `frontend/src/views/ChartAnalysis.vue`, `frontend/src/views/KeyBranch.vue`
- Test stock and state: Nanya Technology (`2408`), base EPS scenario
- Desktop viewport: `1440x1000`
- Mobile viewport: `390x844`

## Evidence

- Reference capture: `output/design-qa/valuation-reference.png`
- Valuation implementation: `output/design-qa/valuation-viewport-final.png`
- Stock workbench implementation: `output/design-qa/chart-implementation.png`
- Full-view comparison: `output/design-qa/valuation-comparison.png`

## Findings And Fixes

- Preserved the product's existing light visual system while adopting the reference's dense information hierarchy, valuation matrix, headline metrics, and six clearly bounded valuation tiers.
- Replaced the price marker calculation with segment-aware interpolation so unequal price ranges map to the correct tier and position.
- Added scenario controls for base, TTM, reported run-rate, revenue run-rate, and high estimates; the selected scenario updates EPS, boundaries, tier, PE, marker, and forecast bars together.
- Split quarterly labels into year and quarter lines and constrained chart dimensions to prevent forecast labels from colliding.
- Consolidated technical, chip, fundamental, TDCC, pattern, key-branch, and derivative summaries into the stock workbench without nested cards or page overflow.
- Verified desktop and mobile layouts have no incoherent overlaps or horizontal document overflow.

## Interaction Checks

- Switching to the high EPS scenario changed Nanya's tier to `特價`, EPS to `66.49`, and moved the marker into the first valuation segment.
- The average valuation overlay toggle updated the K-line chart and rendered all five boundary lines.
- The key-branch link opened the stock-specific detail view in static mode.
- Static API mode loaded precomputed patterns, TDCC, chip, valuation, and derivative data without console errors.

final result: passed
