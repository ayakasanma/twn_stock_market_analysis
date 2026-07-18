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

## ETF Explorer Workbench QA

### Comparison Target

- Source visual truth: `C:\Users\jay92\.codex\generated_images\019f56d5-de74-7a81-8fe2-36af0fa3f234\exec-fbe691d3-7e7c-4eae-9c09-20dd6b698838.png`
- Implementation screenshot: `.artifacts/design-qa/etf-workbench-desktop.png`
- Mobile screenshot: `.artifacts/design-qa/etf-workbench-mobile.png`
- Five-ETF comparison screenshot: `.artifacts/design-qa/etf-workbench-comparison.png`
- Same-input reference/implementation evidence: `.artifacts/design-qa/etf-reference-comparison.png`
- Viewports: desktop `1488 × 1024`; mobile `390 × 844`.
- Desktop state: official production recommendation/holding fixtures, list mode, `00713` selected, detail disclosures collapsed.

### Findings

- No actionable P0/P1/P2 difference remains. The integrated page preserves the selected split-pane hierarchy, five-row shortlist, sticky detail, compact filters, top-holdings bars, insights/risks and comparison flow while reusing the product's existing sidebar, SF/PingFang typography and Apple-like blue/semantic tokens.
- The initial component title was removed from the integrated route after the combined comparison exposed a redundant third title band. This recovered vertical space and now keeps the complete five-row ranking plus decision detail above the desktop fold.
- Desktop and mobile both have zero document-level horizontal overflow. At `390 × 844`, the sidebar stays off-canvas, filters stack, the two workbench panes become one column, the retirement form becomes one column, and wide analytical tables scroll only inside their own wrappers.
- The selected mock's synthetic sparklines/radar were not reproduced as decorative art. The implementation uses actual recommendation metrics in the shortlist and official ETF performance metrics in the dedicated comparison tab; unavailable values stay unknown instead of being drawn or coerced to zero.
- The compact overview keeps the former 1/5/20/60-session allocation controls, active-only filter and cross-ETF top-holdings ranking below the primary decision flow, so feature parity does not make the landing view long again.
- Icons use the existing Lucide library. No custom SVG, CSS illustration, placeholder image or copied asset from the reference site was introduced.

### Comparison History

- Iteration 1 — [P2] Mobile full-bleed spacing exceeded the component width, and a filtered ETF could disagree with the detail pane. Removed the negative margin, constrained the component to `width: 100%`, and synchronized detail selection to the first valid filtered result.
- Iteration 2 — [P2] The combined screenshot showed repeated page/workbench title bands. Added the reusable `showHeader` contract and disabled the inner title on the integrated route.
- Iteration 2 — [P2] The similarity tab initially selected the first two recommendation IDs even when the toolkit had no pair for them. It now starts with the highest-overlap available canonical pair unless the user explicitly carries two comparison selections from the tray.
- Iteration 3 — [P3] Mobile tool tabs exposed a native horizontal scrollbar below the active underline. Kept keyboard/touch horizontal scrolling but hid the decorative scrollbar.
- Iteration 4 — [P1] The five-item tray previously opened a two-item holdings comparison. It now opens a true two-to-five-item performance, market-match and concentration table while the holdings-overlap tool remains an explicit two-fund analysis.
- Iteration 4 — [P1] Restored compact 1/5/20/60-session allocation controls, active-only filtering and top-holdings ranking; nullable financial fields now remain `—` instead of becoming zero.
- Iteration 5 — [P2/P3] Added per-pair holding dates, coverage and quality gating, normalized common-holding weights, keyboard stock lookup, three-year retirement auto-fill protection, filtered-dividend empty states, bounded dividend scrolling and complete tab/tabpanel keyboard semantics.
- Iteration 6 — [P1/P2] Rejected duplicate A/B ETF selectors, matched only the exact unordered holdings pair, repaired the hidden-title accessibility label and removed zero-valued progress semantics when data is unknown.
- Iteration 6 — [P2] Bound volatility and maximum drawdown to the selected price/total-return basis, and clarified that short-history retirement returns remain user assumptions with history shown only as a reference.
- Iteration 6 — no remaining P0/P1/P2 findings in the same-viewport comparison.
- Iteration 7 — [P2] Production data placed newly listed, short-history active ETFs first in the performance selector. Default comparison now prioritizes `ready` funds with actual return history, using limited-history funds only as fallbacks.

### Interaction Checks

- Search narrowed the result/detail together to `0056`; clearing restored the list. Five ETFs were added to the comparison tray, and “開啟完整比較” opened the five-slot performance table with market-match and concentration columns.
- Overview rendered 51 tracked ETFs; switching to 20 sessions plus active-only loaded the matching allocation ranking, and the cross-ETF top-holdings table remained visible in the same compact view.
- The official dividend calendar exposed the TWSE ETF e添富 source, showed a useful no-match state, and bounded the full history list. Performance switched from total return to unadjusted price return without substituting missing values.
- Similarity rendered same-date/coverage status, normalized weighted overlap, cosine and Jaccard metrics plus five common holdings. Typing `2330` and pressing Enter returned 36 ETF holders from the existing integrated analysis asset.
- A short-history ETF did not overwrite the retirement form's editable 6% assumption. Changing monthly input from `10,000` to `20,000` immediately changed the projected value.
- Backend: 208 tests passed. Frontend: 16 tests and the static production build passed. Browser console warnings/errors: none.

final result: passed
