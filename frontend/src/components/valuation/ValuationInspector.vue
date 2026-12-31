<template>
  <section v-if="detail" class="valuation-inspector detail-panel valuation-terminal" aria-label="個股估值詳情">
    <div class="detail-head">
      <div class="detail-title-col">
        <div class="detail-kicker-row">
          <span class="detail-kicker">{{ detail.industry || "未分類" }}</span>
          <span class="method-pill" :class="{ 'is-ps': activeBandMetric === 'ps' }">
            {{ valuationMethodLabel(detail.primary_valuation || detail.snapshot) }}
          </span>
          <span v-if="loading" class="loading-pill" role="status">更新明細中…</span>
        </div>

        <div class="detail-title-bar">
          <h3>
            <router-link :to="chartLink(detail.stock_id)" class="detail-stock-link">
              {{ detail.name || "—" }}（{{ detail.stock_id }}）
            </router-link>
          </h3>
          <button
            v-if="drawerMode"
            type="button"
            class="drawer-close-btn"
            aria-label="關閉估值詳情"
            @click="$emit('close')"
          >
            ×
          </button>
        </div>

        <div class="inspector-quick-actions">
          <router-link :to="chartLink(detail.stock_id)" class="inspector-chip-link">K線圖</router-link>
          <button
            type="button"
            class="inspector-chip-btn"
            :class="{ active: isWatchlisted }"
            :disabled="watchlistPending"
            @click="$emit('toggle-watchlist', detail.stock_id)"
          >
            {{ isWatchlisted ? "已自選" : "+自選" }}
          </button>
          <button
            type="button"
            class="inspector-chip-btn"
            :class="{ active: isCompared }"
            @click="$emit('toggle-compare', detail.stock_id)"
          >
            {{ isCompared ? "已比較" : "比較" }}
          </button>
        </div>

        <div v-if="detail.precise_group || detail.hot_tags?.length" class="tag-row">
          <span v-if="detail.precise_group" class="group-chip">{{ detail.precise_group }}</span>
          <span v-for="tag in (detail.hot_tags || []).slice(0, 4)" :key="tag" class="topic-chip">{{ tag }}</span>
          <span v-if="(detail.hot_tags || []).length > 4" class="topic-chip muted-chip">
            +{{ detail.hot_tags.length - 4 }}
          </span>
        </div>
      </div>

      <div class="quote-box">
        <span>目前價</span>
        <strong class="num">{{ formatFixed(currentClose, 2) }}</strong>
        <em class="tier-pill" :class="tierClass(activeTier)">{{ activeTier || "—" }}</em>
      </div>
    </div>

    <div class="inspector-provenance num">
      <span>估值基準日 <b>{{ asOfDisplay }}</b></span>
      <span>最新財報 <b>{{ latestEpsQuarterDisplay }}</b></span>
      <span>歷史深度 <b>{{ monthsCoveredDisplay }} 月 / {{ epsQuartersDisplay }} 季</b></span>
      <span>EPS 來源 <b>{{ epsSourceDisplay }}</b></span>
    </div>

    <div v-if="qualityFlags.length" class="quality-flag-list" aria-label="資料品質提醒">
      <span
        v-for="flag in qualityFlags"
        :key="flag.key"
        class="quality-flag-chip"
        :class="`is-${flag.tone}`"
        :title="flag.detail || flag.label"
      >
        {{ flag.label }}
      </span>
    </div>

    <div v-if="scenarioOptions.length > 1" class="scenario-switch" role="group" aria-label="前瞻 EPS 算法">
      <button
        v-for="scenario in scenarioOptions"
        :key="scenario.id"
        type="button"
        :class="{ active: activeScenarioId === scenario.id }"
        @click="$emit('update:activeScenarioId', scenario.id)"
      >
        <span>{{ scenario.label }}</span>
        <strong class="num">
          {{ scenario.band_metric === "ps" ? "P/S" : (scenario.band_metric === "pb" ? "P/B" : formatFixed(scenario.eps, 2)) }}
        </strong>
        <small>{{ scenario.target_period || "—" }} · {{ forecastConfidenceLabel(scenario.confidence) }}</small>
      </button>
    </div>

    <div v-if="activeBandMetric === 'ps' && scenarioBounds.length === 5" class="valuation-reason is-ps-notice">
      <strong>同業 P/S 替代估值（不適用 PE）</strong>
      <span>{{ detail.primary_valuation?.reason || "因目前缺乏正 EPS，改採同業股價營收比建立估值帶。" }}</span>
    </div>
    <div v-else-if="activeBandMetric === 'pb' && scenarioBounds.length === 5" class="valuation-reason is-pb-notice">
      <strong>P/B 淨值主估值（不適用 PE）</strong>
      <span>{{ detail.primary_valuation?.reason || "屬淨值循環產業或景氣極端區間，改採股價淨值比建立主估值帶。" }}</span>
    </div>

    <div v-if="scenarioBounds.length === 5" class="tier-bar-section">
      <div v-if="markerPosition.valid" class="mobile-position-pill num" role="status">
        <span class="mobile-position-dot" :class="tierClass(markerPosition.tier)"></span>
        <span>{{ markerPosition.summaryText }}</span>
      </div>

      <div class="tier-bar">
        <div
          v-for="(t, i) in VALUATION_TIERS"
          :key="t"
          class="tier-seg"
          :class="['tier-' + i, { active: activeTier === t }]"
        >
          <span class="tier-label">{{ t }}</span>
          <span class="tier-price num">{{ formatTierRange(i, scenarioBounds) }}</span>
        </div>
        <div
          v-if="markerPosition.valid"
          class="price-marker"
          :class="{
            'is-edge-left': markerPosition.percent <= 16,
            'is-edge-right': markerPosition.percent >= 84,
          }"
          :style="{ left: markerPosition.percent + '%' }"
        >
          <span class="num">目前 {{ formatDynamicPrice(currentClose) }}</span>
        </div>
      </div>
    </div>

    <div class="headline-metrics">
      <div>
        <span>合理價空間 %</span>
        <strong class="num" :class="toneClass(upsidePct)">{{ formatSignedPercent(upsidePct, 1) }}</strong>
        <small class="metric-sub num">合理價 {{ formatDynamicPrice(fairPrice) }}</small>
      </div>
      <div>
        <span>合理價位區間</span>
        <strong class="num">{{ scenarioBounds.length === 5 ? formatTierRange(2, scenarioBounds) : "—" }}</strong>
        <small class="metric-sub num">估值帶 {{ activeTier || "—" }}</small>
      </div>
      <div>
        <span>
          {{ activeBandMetric === "ps" ? "目前股價營收比 (P/S)" : (activeBandMetric === "pb" ? "目前股價淨值比 (P/B)" : "目前本益比 (PE)") }}
        </span>
        <strong class="num" :class="{ 'ps-accent': activeBandMetric === 'ps', 'pb-accent': activeBandMetric === 'pb' }">{{ multipleDisplay }}</strong>
        <small class="metric-sub num">
          <template v-if="activeBandMetric === 'ps'">同業樣本 {{ peerCount }} 檔</template>
          <template v-else-if="activeBandMetric === 'pb'">
            {{ detail.primary_valuation?.band_source === "own_history" ? "自身歷史 P/B 口徑" : `同業樣本 ${peerCount} 檔` }}
          </template>
          <template v-else-if="officialPe !== null">官方 PE {{ formatPe(officialPe, 1) }}</template>
          <template v-else>{{ activeMethod === "ttm" ? "TTM PE 口徑" : "前瞻 PE 口徑" }}</template>
        </small>
      </div>
      <div>
        <span>P/B · 殖利率</span>
        <strong class="num">{{ formatPb(pbRatio) }} / {{ formatPercent(dividendYield, 2) }}</strong>
        <small class="metric-sub num">市值 {{ formatMarketCapBillion(marketCapBillion, 1) }}</small>
      </div>
      <div>
        <span>{{ activeBandMetric === "ps" ? "估值倍數基準" : (activeBandMetric === "pb" ? "淨值基準 (BVPS)" : "選用前瞻 EPS") }}</span>
        <strong class="accent-number num">
          {{
            activeBandMetric === "ps"
              ? "同業 P/S"
              : (activeBandMetric === "pb"
                  ? (pbReference?.implied_bps != null ? formatFixed(pbReference.implied_bps, 2) : "P/B 估值")
                  : formatFixed(activeValuation?.eps ?? detail.estimates?.forecast_eps, 2))
          }}
        </strong>
        <small class="metric-sub num">
          {{ forecastMethodLabel(activeMethod) }} · {{ forecastConfidenceLabel(activeConfidence) }}
          <template v-if="ttmDeltaPct !== null && activeBandMetric === 'pe'">
            · 較TTM {{ formatSignedPercent(ttmDeltaPct, 1) }}
          </template>
        </small>
      </div>
      <div>
        <span>近四季 EPS（TTM）</span>
        <strong class="num">{{ formatFixed(ttmEps, 2) }}</strong>
        <small class="metric-sub num">最新單季 {{ formatFixed(latestQuarterEps, 2) }}</small>
      </div>
      <div v-if="activeBandMetric === 'pe'">
        <span>{{ percentileLabel }}</span>
        <strong class="num">{{ formatPercent(effectivePercentile, 1) }}</strong>
        <div v-if="effectivePercentile !== null" class="mini-bar">
          <i :style="{ width: percentileWidth + '%' }"></i>
        </div>
        <small v-else class="metric-sub">歷史月數或樣本不足</small>
      </div>
      <div v-else>
        <span>{{ activeBandMetric === "pb" && detail.primary_valuation?.band_source === "own_history" ? "自身 P/B 歷史" : "同業樣本數" }}</span>
        <strong class="num">
          {{ activeBandMetric === "pb" && detail.primary_valuation?.band_source === "own_history" ? `${pbReference?.peer_count ?? 0} 月` : `${peerCount} 檔` }}
        </strong>
        <small class="metric-sub">{{ bandSourceLabel(detail.primary_valuation?.band_source || detail.snapshot?.band_source) }}</small>
      </div>
      <div>
        <span>近 3 月營收 YoY</span>
        <strong class="num" :class="toneClass(revenueAvgYoy)">{{ formatSignedPercent(revenueAvgYoy, 1) }}</strong>
        <small class="metric-sub num">近 {{ monthsCoveredDisplay }} 月歷史</small>
      </div>
    </div>

    <ValuationRiverChart :detail="detail" :active-scenario="activeValuation" />

    <div v-if="scenarioBounds.length === 5" class="valuation-matrix-wrap">
      <table class="valuation-matrix">
        <thead>
          <tr>
            <th>估值檔位</th>
            <th v-for="(tier, i) in VALUATION_TIERS" :key="tier" :class="'matrix-tier-' + i">{{ tier }}</th>
          </tr>
        </thead>
        <tbody>
          <tr>
            <th>{{ activeBandMetric.toUpperCase() }} 錨點</th>
            <td v-for="(_, i) in VALUATION_TIERS" :key="'metric-' + i" class="num">
              {{ formatMetricRange(i, metricAnchors) }}
            </td>
          </tr>
          <tr class="selected-row">
            <th>
              {{ activeValuation?.label || "選用模型" }}
              <small>
                {{
                  activeBandMetric === "ps"
                    ? "TTM 營收基準"
                    : (activeBandMetric === "pb" ? "每股淨值 BVPS 基準" : `EPS ${formatFixed(activeValuation?.eps, 2)}`)
                }}
              </small>
            </th>
            <td v-for="(_, i) in VALUATION_TIERS" :key="'active-' + i" class="num">
              {{ formatTierRange(i, scenarioBounds) }}
            </td>
          </tr>
          <tr v-if="activeBandMetric === 'pe'">
            <th>TTM 對照<small>EPS {{ formatFixed(ttmEps, 2) }}</small></th>
            <td v-for="(_, i) in VALUATION_TIERS" :key="'ttm-' + i" class="num">
              {{ formatTierRange(i, ttmBounds) }}
            </td>
          </tr>
        </tbody>
      </table>
    </div>

    <details class="ui-disclosure formula-disclosure">
      <summary>計算明細／公式拆解</summary>
      <div class="ui-disclosure__body formula-body">
        <div class="formula-block">
          <h4>估值公式拆解</h4>
          <p v-if="activeBandMetric === 'pe'" class="num">
            目前 PE = 目前價 {{ formatFixed(currentClose, 2) }} ÷ {{ activeMethod === "ttm" ? "TTM EPS" : "前瞻 EPS" }} {{ formatFixed(activeValuation?.eps ?? detail.estimates?.forecast_eps, 2) }} = <strong>{{ formatPe(activePe, 2) }}</strong>
          </p>
          <p v-else-if="activeBandMetric === 'pb'" class="num">
            目前 P/B = 收盤價 {{ formatFixed(currentClose, 2) }} ÷ 隱含每股淨值 {{ formatFixed(pbReference?.implied_bps, 2) }} = <strong>{{ multipleDisplay }}</strong>（採股價淨值比估值，不計算 PE）
          </p>
          <p v-else class="num">
            目前 P/S = 收盤價 × 總股數 ÷ 近 12 月營收 = <strong>{{ multipleDisplay }}</strong>（負或零 EPS 標的改採同業 P/S，不計算 PE）
          </p>
          <p class="num">
            合理價 = (便宜上緣 {{ formatDynamicPrice(scenarioBounds[1]) }} + 合理上緣 {{ formatDynamicPrice(scenarioBounds[2]) }}) ÷ 2 = <strong>{{ formatDynamicPrice(fairPrice) }}</strong>；
            合理價空間 = (合理價 ÷ 目前價 − 1) × 100% = <strong>{{ formatSignedPercent(upsidePct, 2) }}</strong>
          </p>
        </div>

        <dl class="formula-dl num">
          <div>
            <dt>EPS 推估區間（保守／基準／樂觀）</dt>
            <dd>
              {{ formatFixed(detail.estimates?.forecast_low_eps ?? detail.snapshot?.forecast_low_eps, 2) }} /
              {{ formatFixed(activeValuation?.eps ?? detail.estimates?.forecast_eps ?? detail.snapshot?.forecast_eps, 2) }} /
              {{ formatFixed(detail.estimates?.forecast_high_eps ?? detail.snapshot?.forecast_high_eps, 2) }}
            </dd>
          </div>
          <div>
            <dt>TTM vs 前瞻 EPS 差異</dt>
            <dd>
              TTM {{ formatFixed(ttmEps, 2) }} → 前瞻 {{ formatFixed(activeValuation?.eps ?? detail.estimates?.forecast_eps, 2) }}
              （{{ formatSignedPercent(ttmDeltaPct, 1) }}）
            </dd>
          </div>
          <div>
            <dt>景氣上緣位階（cycle_tier）</dt>
            <dd>{{ detail.snapshot?.cycle_tier || "—" }}</dd>
          </div>
          <div>
            <dt>歷史深度與財報來源</dt>
            <dd>{{ monthsCoveredDisplay }} 月 · {{ epsQuartersDisplay }} 季（最新 {{ latestEpsQuarterDisplay }} · {{ epsSourceDisplay }}）</dd>
          </div>
          <div>
            <dt>錨點來源與同業口徑</dt>
            <dd>
              {{ bandSourceLabel(detail.peer_basis?.source || detail.primary_valuation?.band_source || detail.snapshot?.band_source) }}
              <template v-if="peerCount > 0"> · 同業 {{ peerCount }} 檔</template>
              <template v-if="detail.peer_basis?.precise_group || detail.precise_group">
                （{{ detail.peer_basis?.precise_group || detail.precise_group }}）
              </template>
            </dd>
          </div>
          <div>
            <dt>六段倍數錨點</dt>
            <dd>{{ formatMetricAnchorsList(metricAnchors) }}</dd>
          </div>
          <div>
            <dt>百分位對照（自身／同業／官方 PE）</dt>
            <dd>
              自身 {{ activeBandMetric === "ps" ? "—" : formatPercent(detail.snapshot?.pe_percentile, 1) }} ·
              同業 {{ activeBandMetric === "ps" ? "—" : formatPercent(peerPePercentile, 1) }} ·
              官方 {{ formatPe(officialPe, 1) }}
            </dd>
          </div>
          <div>
            <dt>股本與發行股數</dt>
            <dd>
              <template v-if="detail.capital && issuedShares !== null">
                股本 {{ formatFixed(issuedShares / 1e7, 2) }} 億 · 發行股數 {{ formatShares(issuedShares) }}
                <template v-if="dilutedShares !== null && dilutedShares !== issuedShares">
                  · 稀釋後 {{ formatShares(dilutedShares) }}
                </template>
                <template v-if="detail.capital.date">（{{ detail.capital.date }}）</template>
              </template>
              <template v-else>
                市值 {{ formatMarketCapBillion(marketCapBillion, 1) }}（尚無股本快照明細）
              </template>
            </dd>
          </div>
          <div v-if="detail.capital?.convertible_dilution_possible">
            <dt>可轉債潛在稀釋</dt>
            <dd>
              流通 {{ detail.capital.active_convertible_bonds ?? "—" }} 檔 · 預估稀釋
              {{ formatPercent(detail.capital.estimated_cb_dilution_pct, 2) }}
            </dd>
          </div>
          <div v-if="pbReference">
            <dt>P/B 淨值比參考（附加參考）</dt>
            <dd>
              P/B {{ formatPb(pbReference.pb_ratio) }} · 隱含淨值 {{ formatDynamicPrice(pbReference.implied_bps) }} ·
              位階 {{ pbReference.pb_tier || "—" }} · 參考合理價 {{ formatDynamicPrice(pbReference.fair_price) }}
              <template v-if="pbReference.is_pb_preferred">（金融／資產型建議併用 P/B 判讀）</template>
            </dd>
          </div>
          <div v-if="hasConsensus">
            <dt>法人共識期間口徑</dt>
            <dd>
              {{ consensusSummaryLabel }}
              （{{ detail.consensus.source_count || 0 }} 家機構）
              <template v-if="alternateHorizons.length">
                · 其他年度：
                {{ alternateHorizons.map((h) => `${formatAltHorizonLabel(h)} EPS ${formatFixed(h.median_eps, 2)}`).join("；") }}
              </template>
            </dd>
          </div>
        </dl>

        <div class="formula-notes">
          <p v-if="detail.primary_valuation?.reason"><strong>採用依據：</strong>{{ detail.primary_valuation.reason }}</p>
          <p><strong>適用：</strong>{{ activeValuation?.applicability || "依目前可用資料選擇" }}</p>
          <p><strong>限制：</strong>{{ activeValuation?.limitations || "資料不足時不作推薦" }}</p>
          <p><strong>題材與共識治理：</strong>新產品／訂單題材屬研究情境，非公司財測；不影響自動推薦估值。法人共識少於 3 家僅供參考。</p>
        </div>
      </div>
    </details>

    <div class="eps-chart" v-if="epsBars.length">
      <div class="eps-chart-head">
        <h4>單季 EPS 與前瞻路徑</h4>
        <span><i></i>實績 <i class="estimated-key"></i>預估</span>
      </div>
      <div class="bars">
        <div v-for="q in epsBars" :key="q.key" class="bar-wrap">
          <span class="bar-value num">{{ formatFixed(q.eps, 2) }}</span>
          <div
            class="bar"
            :class="{ estimated: q.estimated, negative: Number(q.eps) < 0 }"
            :style="{ height: epsBarHeight(q.eps) + 'px' }"
            :title="`${q.label}: ${formatFixed(q.eps, 2)}`"
          ></div>
          <span class="bar-label">{{ q.label }}</span>
        </div>
      </div>
    </div>

    <div v-if="hasConsensus" class="evidence-section">
      <div class="evidence-head">
        <div>
          <h4>{{ consensusHeadingLabel }}</h4>
          <p class="muted evidence-sub num">
            區間 {{ formatFixed(detail.consensus.low_eps, 2) }}–{{ formatFixed(detail.consensus.high_eps, 2) }} ·
            {{ detail.consensus.source_count || 0 }} 家機構
            <template v-if="(detail.consensus.source_count || 0) < 3">（少於 3 家僅供參考，不影響自動推薦）</template>
          </p>
        </div>
        <strong class="num">{{ formatFixed(detail.consensus.median_eps, 2) }}</strong>
      </div>
      <div v-if="alternateHorizons.length" class="alt-horizon-row num">
        <span
          v-for="(alt, altIdx) in alternateHorizons"
          :key="`alt-${alt.target_year ?? altIdx}`"
          class="alt-horizon-chip"
        >
          {{ formatAltHorizonLabel(alt, true) }}：EPS {{ formatFixed(alt.median_eps, 2) }}（{{ alt.source_count || 0 }} 家）
        </span>
      </div>
      <div class="source-list">
        <template v-for="(source, srcIdx) in consensusSources" :key="source.estimate_id ?? `src-${srcIdx}`">
          <a
            v-if="isSafeHttpUrl(source.url)"
            :href="source.url.trim()"
            target="_blank"
            rel="noopener noreferrer"
          >
            <span>{{ source.institution }}</span>
            <strong class="num">EPS {{ formatFixed(source.eps, 2) }}</strong>
            <small class="num">{{ source.published_at || "—" }}</small>
          </a>
          <div v-else class="source-card-static">
            <span>{{ source.institution }}</span>
            <strong class="num">EPS {{ formatFixed(source.eps, 2) }}</strong>
            <small class="num">{{ source.published_at || "—" }}</small>
          </div>
        </template>
      </div>
    </div>

    <div v-if="catalystScenarios.length" class="evidence-section catalyst-section">
      <div class="evidence-head">
        <h4>新產品／訂單題材情境</h4>
        <span class="warning-chip">不納入自動推薦</span>
      </div>
      <p class="catalyst-disclaimer">研究情境，非公司財測；不影響自動推薦估值。</p>
      <article v-for="(scenario, catIdx) in catalystScenarios" :key="scenario.scenario_id ?? `cat-${catIdx}`" class="catalyst-row">
        <div>
          <strong>{{ scenario.title }}</strong>
          <span class="num">{{ scenario.target_period }} · 起始 {{ scenario.shipment_start_quarter || "—" }}</span>
        </div>
        <div class="case-grid">
          <div v-for="caseName in ['low', 'base', 'high']" :key="caseName">
            <span>{{ catalystCaseLabel(caseName) }}</span>
            <strong class="num">{{ formatCatalystIncrementalEps(scenario.cases?.[caseName]?.incremental_eps) }}</strong>
            <small class="num">增量營收 {{ formatRawTwdBillion(scenario.cases?.[caseName]?.incremental_revenue) }}</small>
          </div>
        </div>
        <p>{{ scenario.warning }} {{ scenario.notes }}</p>
        <a
          v-if="isSafeHttpUrl(scenario.source_url)"
          :href="scenario.source_url.trim()"
          target="_blank"
          rel="noopener noreferrer"
        >
          {{ scenario.source_name || "資料來源" }} · {{ scenario.published_at || "—" }}
        </a>
        <span v-else class="muted">{{ scenario.source_name || "資料來源" }} · {{ scenario.published_at || "—" }}</span>
      </article>
    </div>

    <div v-if="scenarioBounds.length !== 5" class="no-band">
      <strong>目前無法建立估值帶</strong>
      <span>{{ detail.primary_valuation?.reason || valuationStatusLabel(detail.snapshot?.status) }}</span>
    </div>
  </section>
</template>

<script setup>
import { computed } from "vue";
import ValuationRiverChart from "./ValuationRiverChart.vue";
import {
  EM_DASH,
  VALUATION_TIERS,
  bandSourceLabel,
  buildFallbackScenarios,
  computeFairPrice,
  computeMarkerPosition,
  computeRowPe,
  computeTtmBounds,
  computeTtmVsForwardDeltaPct,
  computeUpsidePct,
  describeQualityFlags,
  epsSourceLabel,
  extractValidPriceBounds,
  forecastConfidenceLabel,
  forecastMethodLabel,
  formatDynamicPrice,
  formatFixed,
  formatMarketCapBillion,
  formatMetricAnchorsList,
  formatMetricRange,
  formatPb,
  formatPe,
  formatPercent,
  formatRawTwdBillion,
  formatRowMultiple,
  formatSignedFixed,
  formatSignedPercent,
  formatTierRange,
  hasMeaningfulConsensus,
  isPbValuation,
  isPsValuation,
  isSafeHttpUrl,
  parseMetricAnchors,
  parseNumberList,
  valuationFinite,
  valuationMethodLabel,
  valuationStatusLabel,
} from "../../models/valuationModel.js";

const props = defineProps({
  detail: { type: Object, default: null },
  activeScenarioId: { type: String, default: "base" },
  loading: { type: Boolean, default: false },
  drawerMode: { type: Boolean, default: false },
  isWatchlisted: { type: Boolean, default: false },
  watchlistPending: { type: Boolean, default: false },
  isCompared: { type: Boolean, default: false },
});

defineEmits(["update:activeScenarioId", "close", "toggle-watchlist", "toggle-compare"]);

function isPlainRecord(value) {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

const scenarioOptions = computed(() => {
  const rows = Array.isArray(props.detail?.scenario_valuations)
    ? props.detail.scenario_valuations.filter(isPlainRecord)
    : [];
  if (rows.length) return rows;
  return buildFallbackScenarios(props.detail);
});

const activeValuation = computed(
  () => scenarioOptions.value.find((x) => x.id === props.activeScenarioId) || scenarioOptions.value[0] || null,
);

const scenarioBounds = computed(() => extractValidPriceBounds(activeValuation.value?.price_bounds));

const activeBandMetric = computed(() => {
  if (activeValuation.value?.band_metric) return activeValuation.value.band_metric;
  if (isPsValuation(props.detail?.primary_valuation) || isPsValuation(props.detail?.snapshot)) return "ps";
  if (isPbValuation(props.detail?.primary_valuation) || isPbValuation(props.detail?.snapshot)) return "pb";
  return props.detail?.primary_valuation?.band_metric || "pe";
});

const metricAnchors = computed(() =>
  parseMetricAnchors(
    activeValuation.value?.metric_anchors,
    props.detail?.primary_valuation?.metric_anchors,
  ),
);

const priceAnchors = computed(() => {
  const active = extractValidPriceBounds(activeValuation.value?.price_anchors);
  if (active.length >= 6 && active.every((v) => v > 0)) return active;
  const primary = extractValidPriceBounds(props.detail?.primary_valuation?.price_anchors);
  if (primary.length >= 6 && primary.every((v) => v > 0)) return primary;
  return parseNumberList(props.detail?.snapshot?.price_anchors_json);
});

const ttmBounds = computed(() =>
  computeTtmBounds(props.detail?.estimates?.ttm ?? props.detail?.snapshot?.ttm_eps, props.detail?.pe_quantiles),
);

const currentClose = computed(() => valuationFinite(props.detail?.snapshot?.current_close));

const activeTier = computed(() => activeValuation.value?.tier || props.detail?.snapshot?.tier || "未知");

const fairPrice = computed(() => {
  if (scenarioBounds.value.length === 5 && scenarioBounds.value[1] > 0 && scenarioBounds.value[2] > 0) {
    return (scenarioBounds.value[1] + scenarioBounds.value[2]) / 2;
  }
  return computeFairPrice(props.detail) ?? computeFairPrice(props.detail?.snapshot);
});

const upsidePct = computed(() => {
  if (
    scenarioBounds.value.length === 5
    && fairPrice.value !== null
    && fairPrice.value > 0
    && currentClose.value !== null
    && currentClose.value > 0
  ) {
    const pct = ((fairPrice.value / currentClose.value) - 1) * 100;
    return Number.isFinite(pct) ? (pct === 0 ? 0 : pct) : null;
  }
  return computeUpsidePct(props.detail) ?? computeUpsidePct(props.detail?.snapshot);
});

const markerPosition = computed(() =>
  computeMarkerPosition(currentClose.value, scenarioBounds.value, {
    priceAnchors: priceAnchors.value,
    upsideToFairPct: upsidePct.value,
  }),
);

const activePe = computed(() => {
  if (activeBandMetric.value === "ps" || activeBandMetric.value === "pb") return null;
  const scenPe = valuationFinite(activeValuation.value?.current_pe);
  if (scenPe !== null && scenPe > 0) return scenPe;
  return computeRowPe(props.detail?.snapshot);
});

const multipleDisplay = computed(() => {
  if (activeBandMetric.value === "ps") {
    return formatRowMultiple({
      ...(props.detail?.snapshot || {}),
      current_ps: props.detail?.current_ps ?? props.detail?.snapshot?.current_ps,
      band_metric: "ps",
    });
  }
  if (activeBandMetric.value === "pb") {
    return formatRowMultiple({
      ...(props.detail?.snapshot || {}),
      pb_ratio: pbRatio.value,
      band_metric: "pb",
    });
  }
  return formatPe(activePe.value, 1);
});

const pbRatio = computed(() => valuationFinite(props.detail?.pb_ratio ?? props.detail?.snapshot?.pb_ratio));
const dividendYield = computed(() => valuationFinite(props.detail?.dividend_yield ?? props.detail?.snapshot?.dividend_yield));
const officialPe = computed(() => valuationFinite(props.detail?.official_pe ?? props.detail?.snapshot?.official_pe));
const marketCapBillion = computed(() => valuationFinite(props.detail?.market_cap_billion ?? props.detail?.snapshot?.market_cap_billion));
const revenueAvgYoy = computed(() => valuationFinite(
  props.detail?.estimates?.revenue_avg_yoy ?? props.detail?.revenue_avg_yoy ?? props.detail?.snapshot?.revenue_avg_yoy,
));
const ttmEps = computed(() => valuationFinite(props.detail?.estimates?.ttm ?? props.detail?.snapshot?.ttm_eps));
const latestQuarterEps = computed(() => {
  const direct = valuationFinite(props.detail?.estimates?.latest_quarter_eps);
  if (direct !== null) return direct;
  const q = props.detail?.estimates?.recent_quarters;
  return Array.isArray(q) && q.length ? valuationFinite(q[q.length - 1]?.eps) : null;
});

const activeMethod = computed(
  () => activeValuation.value?.method || props.detail?.estimates?.forecast_method || props.detail?.snapshot?.forecast_method || "",
);
const activeConfidence = computed(
  () => activeValuation.value?.confidence || props.detail?.estimates?.forecast_confidence || props.detail?.snapshot?.forecast_confidence || "",
);

const ttmDeltaPct = computed(() =>
  computeTtmVsForwardDeltaPct({
    ttm_eps: ttmEps.value,
    forecast_eps: activeValuation.value?.eps ?? props.detail?.estimates?.forecast_eps ?? props.detail?.snapshot?.forecast_eps,
  }),
);

const peerPePercentile = computed(() =>
  activeBandMetric.value === "ps" || activeBandMetric.value === "pb"
    ? null
    : valuationFinite(props.detail?.peer_pe_percentile ?? props.detail?.snapshot?.peer_pe_percentile),
);

const ownPePercentile = computed(() =>
  activeBandMetric.value === "ps" || activeBandMetric.value === "pb"
    ? null
    : valuationFinite(props.detail?.snapshot?.pe_percentile),
);

const effectivePercentile = computed(() => ownPePercentile.value ?? peerPePercentile.value);
const percentileLabel = computed(() =>
  ownPePercentile.value !== null || peerPePercentile.value === null ? "歷史 PE 百分位" : "同業 PE 百分位",
);
const percentileWidth = computed(() => Math.min(100, Math.max(0, effectivePercentile.value ?? 0)));

const peerCount = computed(() =>
  valuationFinite(props.detail?.peer_basis?.sample_count ?? props.detail?.primary_valuation?.peer_count ?? props.detail?.snapshot?.peer_count) ?? 0,
);

const asOfDisplay = computed(() => props.detail?.as_of || props.detail?.snapshot?.as_of || EM_DASH);
const latestEpsQuarterDisplay = computed(
  () => props.detail?.latest_eps_quarter || props.detail?.estimates?.latest_eps_quarter || props.detail?.snapshot?.latest_eps_quarter || EM_DASH,
);
const monthsCoveredDisplay = computed(() => {
  const m = valuationFinite(props.detail?.snapshot?.months_covered);
  return m === null ? EM_DASH : String(Math.round(m));
});
const epsQuartersDisplay = computed(() => {
  const q = valuationFinite(
    props.detail?.eps_quarters_count ?? props.detail?.estimates?.eps_quarters_count ?? props.detail?.snapshot?.eps_quarters_count,
  );
  return q === null ? EM_DASH : String(Math.round(q));
});
const epsSourceDisplay = computed(() =>
  epsSourceLabel(props.detail?.eps_source || props.detail?.estimates?.eps_source || props.detail?.snapshot?.eps_source),
);

const qualityFlags = computed(() =>
  describeQualityFlags(
    Array.isArray(props.detail?.quality_flags)
      ? props.detail.quality_flags
      : props.detail?.snapshot?.quality_flags,
  ),
);

const hasConsensus = computed(() => hasMeaningfulConsensus(props.detail?.consensus));
const consensusPeriodLabel = computed(() => {
  const c = props.detail?.consensus;
  if (!c || typeof c !== "object") return "";
  const horizon = typeof c.horizon_label === "string" ? c.horizon_label.trim() : "";
  if (horizon) return horizon;
  const period = typeof c.target_period === "string" ? c.target_period.trim() : "";
  if (period) return period;
  const yr = valuationFinite(c.target_year);
  if (yr !== null) return `${Math.trunc(yr)} 年`;
  return "";
});
const consensusSummaryLabel = computed(() => {
  const base = consensusPeriodLabel.value;
  if (!base) return "法人共識";
  return base.includes("共識") ? base : `${base} 法人共識`;
});
const consensusHeadingLabel = computed(() => {
  const base = consensusPeriodLabel.value;
  if (!base) return "法人 EPS 共識";
  return base.includes("共識") ? base : `${base} 法人 EPS 共識`;
});

function formatAltHorizonLabel(alt, appendConsensus = false) {
  if (!alt || typeof alt !== "object") return appendConsensus ? "其他年度共識" : "其他年度";
  const horizon = typeof alt.horizon_label === "string" ? alt.horizon_label.trim() : "";
  if (horizon) return horizon;
  const yr = valuationFinite(alt.target_year);
  if (yr !== null) return appendConsensus ? `${Math.trunc(yr)} 共識` : `${Math.trunc(yr)}`;
  return appendConsensus ? "其他年度共識" : "其他年度";
}

const alternateHorizons = computed(() => (
  Array.isArray(props.detail?.consensus?.alternate_horizons)
    ? props.detail.consensus.alternate_horizons.filter(isPlainRecord)
    : []
));
const consensusSources = computed(() => (
  Array.isArray(props.detail?.consensus?.sources)
    ? props.detail.consensus.sources.filter(isPlainRecord)
    : []
));
const catalystScenarios = computed(() => (
  Array.isArray(props.detail?.catalyst_scenarios)
    ? props.detail.catalyst_scenarios.filter(isPlainRecord)
    : []
));

const pbReference = computed(() => props.detail?.pb_reference || props.detail?.snapshot?.pb_reference || null);
const issuedShares = computed(() => valuationFinite(props.detail?.capital?.issued_common_shares));
const dilutedShares = computed(() => valuationFinite(props.detail?.capital?.diluted_shares));

const epsBars = computed(() => {
  const actual = (Array.isArray(props.detail?.estimates?.recent_quarters)
    ? props.detail.estimates.recent_quarters
    : []
  ).filter(isPlainRecord).map((q, i) => ({
    ...q,
    key: `actual-${q.date || `${q.year}-${q.quarter}`}-${i}`,
    label: `${String(q.year || "").slice(-2)}\nQ${q.quarter || ""}`,
    estimated: false,
  }));
  const future = (Array.isArray(activeValuation.value?.future_quarters)
    ? activeValuation.value.future_quarters
    : []
  ).filter(isPlainRecord).map((q, i) => ({
    ...q,
    key: `forecast-${q.year}-${q.quarter}-${i}`,
    label: `${String(q.year || "").slice(-2)}\nQ${q.quarter || ""}E`,
    estimated: true,
  }));
  return [...actual, ...future];
});

function epsBarHeight(eps) {
  const max = Math.max(...epsBars.value.map((q) => Math.abs(valuationFinite(q.eps) || 0)), 1);
  return Math.max(5, (Math.abs(valuationFinite(eps) || 0) / max) * 96);
}

function formatShares(shares) {
  const n = valuationFinite(shares);
  if (n === null) return EM_DASH;
  return `${Math.round(n / 1000).toLocaleString("en-US")} 千股`;
}

function chartLink(stockId) {
  return { path: "/chart", query: { stock_id: String(stockId || "") } };
}

function catalystCaseLabel(value) {
  return { low: "保守", base: "基準", high: "樂觀" }[value] || value;
}

function formatCatalystIncrementalEps(value) {
  const formatted = formatSignedFixed(value, 2);
  return formatted === EM_DASH ? EM_DASH : `${formatted} EPS`;
}

function toneClass(val) {
  const n = valuationFinite(val);
  if (n === null || n === 0) return "";
  return n > 0 ? "positive" : "negative";
}

function tierClass(tier) {
  if (tier === "特價") return "tier-special";
  if (tier === "便宜") return "tier-cheap";
  if (tier === "合理") return "tier-fair";
  if (tier === "偏高") return "tier-high";
  if (tier === "昂貴") return "tier-expensive";
  if (tier === "瘋狂") return "tier-crazy";
  return "tier-unknown";
}
</script>

<style scoped>
.valuation-inspector {
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  padding: 0.95rem 1rem;
  box-shadow: var(--shadow);
  min-width: 0;
  max-width: 100%;
  overflow-x: hidden;
}

.num { font-variant-numeric: tabular-nums; }
.positive { color: var(--positive); }
.negative { color: var(--negative); }

.detail-head {
  display: flex;
  justify-content: space-between;
  gap: 0.75rem;
  align-items: flex-start;
}

.detail-title-col {
  min-width: 0;
  flex: 1 1 auto;
}

.detail-kicker-row {
  display: flex;
  align-items: center;
  gap: 0.4rem;
  flex-wrap: wrap;
  margin-bottom: 0.2rem;
}

.detail-kicker {
  color: var(--muted);
  font-size: 0.75rem;
  font-weight: 600;
}

.method-pill,
.loading-pill {
  padding: 0.12rem 0.45rem;
  border-radius: 999px;
  font-size: 0.72rem;
  font-weight: 700;
}

.method-pill {
  background: var(--panel);
  color: var(--text-2);
}

.method-pill.is-ps {
  background: var(--warn-weak);
  color: var(--warn);
}

.loading-pill {
  background: var(--accent-weak);
  color: var(--accent);
}

.detail-title-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 0.5rem;
}

.detail-title-bar h3 {
  margin: 0;
  font-size: 1.12rem;
  line-height: 1.25;
  overflow-wrap: anywhere;
}

.detail-stock-link {
  color: inherit;
  text-decoration: none;
}

.detail-stock-link:hover {
  color: var(--accent);
  text-decoration: underline;
}

.drawer-close-btn {
  flex: 0 0 auto;
  border: 1px solid var(--border);
  background: var(--panel);
  color: var(--text);
  border-radius: 7px;
  width: 30px;
  height: 30px;
  padding: 0;
  font-size: 1.15rem;
  line-height: 1;
  cursor: pointer;
  box-shadow: none;
}

.inspector-quick-actions {
  display: flex;
  gap: 0.35rem;
  flex-wrap: wrap;
  margin-top: 0.45rem;
}

.inspector-chip-link,
.inspector-chip-btn {
  display: inline-flex;
  align-items: center;
  padding: 0.22rem 0.56rem;
  border-radius: 6px;
  border: 1px solid var(--border);
  background: var(--panel);
  color: var(--text-2);
  font-size: 0.75rem;
  font-weight: 700;
  text-decoration: none;
  cursor: pointer;
  box-shadow: none;
}

.inspector-chip-link:hover,
.inspector-chip-btn:hover {
  border-color: var(--accent);
  color: var(--accent);
}

.inspector-chip-btn.active {
  background: var(--accent-weak);
  border-color: var(--accent);
  color: var(--accent);
}

.tag-row {
  display: flex;
  gap: 0.35rem;
  flex-wrap: wrap;
  margin-top: 0.4rem;
}

.group-chip,
.topic-chip,
.tier-pill {
  display: inline-flex;
  align-items: center;
  border-radius: 6px;
  font-style: normal;
  white-space: nowrap;
}

.group-chip {
  padding: 0.14rem 0.46rem;
  background: var(--accent-weak);
  color: var(--accent);
  font-size: 0.73rem;
  font-weight: 700;
}

.topic-chip {
  padding: 0.14rem 0.44rem;
  background: var(--panel);
  color: var(--text-2);
  font-size: 0.72rem;
}

.muted-chip { color: var(--muted); }

.quote-box {
  flex: 0 0 auto;
  min-width: 108px;
  text-align: right;
  background: var(--panel);
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  padding: 0.55rem 0.7rem;
}

.quote-box span {
  display: block;
  color: var(--muted);
  font-size: 0.73rem;
}

.quote-box strong {
  display: block;
  margin-top: 0.12rem;
  font-size: 1.2rem;
  line-height: 1.2;
}

.quote-box em {
  margin-top: 0.25rem;
}

.inspector-provenance {
  display: flex;
  flex-wrap: wrap;
  gap: 0.3rem 0.75rem;
  margin-top: 0.65rem;
  padding: 0.45rem 0.6rem;
  border-radius: 6px;
  background: var(--panel);
  border: 1px solid var(--border);
  font-size: 0.73rem;
  color: var(--muted);
}

.inspector-provenance b {
  color: var(--text);
  font-weight: 700;
}

.quality-flag-list {
  display: flex;
  flex-wrap: wrap;
  gap: 0.35rem;
  margin-top: 0.55rem;
}

.quality-flag-chip {
  display: inline-flex;
  align-items: center;
  padding: 0.2rem 0.5rem;
  border-radius: 6px;
  font-size: 0.73rem;
  font-weight: 700;
  line-height: 1.3;
}

.quality-flag-chip.is-warn {
  background: var(--warn-weak);
  color: var(--warn);
}

.quality-flag-chip.is-neg {
  background: var(--negative-weak);
  color: var(--negative);
}

.quality-flag-chip.is-info {
  background: var(--accent-weak);
  color: var(--accent);
}

.scenario-switch {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(120px, 1fr));
  margin-top: 0.7rem;
  border: 1px solid var(--border);
  border-radius: 8px;
  overflow: hidden;
}

.scenario-switch button {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 0.1rem;
  padding: 0.45rem 0.6rem;
  border: 0;
  border-right: 1px solid var(--border);
  border-radius: 0;
  background: var(--card);
  color: var(--text-2);
  box-shadow: none;
  cursor: pointer;
  text-align: left;
}

.scenario-switch button:last-child { border-right: 0; }
.scenario-switch button.active {
  background: var(--accent-weak);
  color: var(--accent);
  box-shadow: inset 0 -3px 0 var(--accent);
}
.scenario-switch button span { font-size: 0.74rem; }
.scenario-switch button strong { font-size: 0.92rem; }
.scenario-switch button small { font-size: 0.69rem; color: var(--muted); }

.valuation-reason {
  display: flex;
  flex-direction: column;
  gap: 0.2rem;
  padding: 0.55rem 0.7rem;
  margin-top: 0.7rem;
  border-radius: 6px;
  background: var(--warn-weak);
  border-left: 3px solid var(--warn);
  font-size: 0.78rem;
}

.valuation-reason span { color: var(--text-2); }
.valuation-reason.is-pb-notice {
  background: var(--accent-weak);
  border-left-color: var(--accent);
}

.tier-bar-section {
  margin-top: 0.75rem;
  min-width: 0;
  max-width: 100%;
}

.mobile-position-pill {
  display: none;
  align-items: center;
  gap: 0.42rem;
  margin-bottom: 0.5rem;
  padding: 0.36rem 0.65rem;
  border-radius: 999px;
  background: var(--panel);
  border: 1px solid var(--border-strong);
  color: var(--text);
  font-size: 0.76rem;
  font-weight: 700;
  line-height: 1.3;
  max-width: 100%;
}

.mobile-position-dot {
  flex: 0 0 auto;
  width: 8px;
  height: 8px;
  border-radius: 50%;
}

.tier-bar {
  position: relative;
  display: grid;
  grid-template-columns: repeat(6, minmax(0, 1fr));
  gap: 3px;
  margin-top: 1.85rem;
  min-height: 58px;
}

.tier-seg {
  padding: 0.44rem 0.16rem;
  text-align: center;
  border-radius: 6px;
  font-size: 0.73rem;
  color: #fff;
  min-width: 0;
}

.tier-0 { background: #1f8a4c; }
.tier-1 { background: #55a95e; }
.tier-2 { background: #798b3d; }
.tier-3 { background: #b7791f; }
.tier-4 { background: #b4535a; }
.tier-5 { background: #8f3a78; }
.tier-seg.active { outline: 2px solid var(--text); font-weight: 800; }

.tier-label,
.tier-price {
  display: block;
  overflow-wrap: anywhere;
}

.tier-price {
  margin-top: 0.12rem;
  font-size: 0.66rem;
  opacity: 0.96;
}

.price-marker {
  position: absolute;
  top: -1.65rem;
  transform: translateX(-50%);
  font-size: 0.72rem;
  font-weight: 700;
  white-space: nowrap;
  z-index: 2;
}

.price-marker.is-edge-left {
  transform: translateX(0);
}

.price-marker.is-edge-right {
  transform: translateX(-100%);
}

.price-marker span {
  display: block;
  padding: 0.14rem 0.4rem;
  border-radius: 5px;
  background: var(--text);
  color: #fff;
}

.price-marker::after {
  content: "";
  display: block;
  width: 0;
  height: 0;
  margin: 0 auto;
  border-left: 5px solid transparent;
  border-right: 5px solid transparent;
  border-top: 5px solid var(--text);
}

.price-marker.is-edge-left::after {
  margin: 0 auto 0 6px;
}

.price-marker.is-edge-right::after {
  margin: 0 6px 0 auto;
}

.headline-metrics {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 1px;
  margin: 0.75rem 0;
  background: var(--border);
  border: 1px solid var(--border);
  border-radius: 8px;
  overflow: hidden;
}

.headline-metrics > div {
  padding: 0.6rem 0.68rem;
  background: var(--panel);
  min-width: 0;
}

.headline-metrics span {
  display: block;
  color: var(--muted);
  font-size: 0.72rem;
}

.headline-metrics strong {
  display: block;
  margin-top: 0.18rem;
  font-size: 0.98rem;
  overflow-wrap: anywhere;
}

.headline-metrics .accent-number { color: var(--accent); }
.headline-metrics .ps-accent { color: var(--warn); }
.headline-metrics .pb-accent { color: var(--accent); }

.metric-sub {
  display: block;
  margin-top: 0.16rem;
  color: var(--muted);
  font-size: 0.7rem;
  line-height: 1.3;
}

.mini-bar {
  height: 5px;
  margin-top: 0.3rem;
  border-radius: 999px;
  background: var(--panel-3);
  overflow: hidden;
}

.mini-bar i {
  display: block;
  height: 100%;
  background: var(--accent);
  border-radius: inherit;
}

.valuation-matrix-wrap {
  min-width: 0;
  max-width: 100%;
  overflow-x: auto;
  border: 1px solid var(--border);
  border-radius: 8px;
  margin-top: 0.75rem;
}

.valuation-matrix {
  width: 100%;
  min-width: 500px;
  border-collapse: separate;
  border-spacing: 0;
  font-size: 0.78rem;
}

.valuation-matrix th,
.valuation-matrix td {
  padding: 0.5rem 0.35rem;
  text-align: center;
  border-bottom: 1px solid var(--border);
}

.valuation-matrix tbody tr:last-child th,
.valuation-matrix tbody tr:last-child td {
  border-bottom: 0;
}

.valuation-matrix th:first-child {
  width: 112px;
  text-align: left;
  padding-left: 0.55rem;
  background: var(--panel);
}

.valuation-matrix thead th {
  color: var(--text);
  font-weight: 800;
  background: var(--panel);
}

.valuation-matrix thead th:not(:first-child) { border-top: 3px solid transparent; }
.valuation-matrix thead .matrix-tier-0 { border-top-color: #1f8a4c; }
.valuation-matrix thead .matrix-tier-1 { border-top-color: #55a95e; }
.valuation-matrix thead .matrix-tier-2 { border-top-color: #798b3d; }
.valuation-matrix thead .matrix-tier-3 { border-top-color: #b7791f; }
.valuation-matrix thead .matrix-tier-4 { border-top-color: #b4535a; }
.valuation-matrix thead .matrix-tier-5 { border-top-color: #8f3a78; }
.valuation-matrix .selected-row td { background: var(--accent-weak); color: var(--accent); font-weight: 800; }
.valuation-matrix th small { display: block; margin-top: 0.1rem; color: var(--muted); font-size: 0.69rem; font-weight: 500; }

.formula-disclosure {
  margin-top: 0.75rem;
}

.formula-body {
  display: grid;
  gap: 0.65rem;
  font-size: 0.78rem;
  color: var(--text-2);
}

.formula-block h4 {
  margin: 0 0 0.28rem;
  font-size: 0.82rem;
  color: var(--text);
}

.formula-block p {
  margin: 0.22rem 0;
  line-height: 1.5;
}

.formula-dl {
  display: grid;
  gap: 0.4rem;
  margin: 0;
}

.formula-dl > div {
  padding: 0.42rem 0.55rem;
  border-radius: 6px;
  background: var(--panel);
  border: 1px solid var(--border);
}

.formula-dl dt {
  color: var(--muted);
  font-size: 0.72rem;
  font-weight: 600;
}

.formula-dl dd {
  margin: 0.12rem 0 0;
  color: var(--text);
  font-size: 0.78rem;
  line-height: 1.45;
  overflow-wrap: anywhere;
}

.formula-notes p {
  margin: 0.22rem 0;
  line-height: 1.48;
}

.formula-notes strong {
  color: var(--text);
}

.eps-chart {
  min-width: 0;
  margin-top: 0.75rem;
  padding: 0.75rem;
  border: 1px solid var(--border);
  border-radius: 8px;
  background: var(--panel);
}

.eps-chart-head {
  display: flex;
  justify-content: space-between;
  gap: 0.5rem;
  align-items: center;
}

.eps-chart h4 {
  margin: 0;
  font-size: 0.88rem;
}

.eps-chart-head > span {
  display: flex;
  gap: 0.35rem;
  align-items: center;
  color: var(--muted);
  font-size: 0.72rem;
}

.eps-chart-head i {
  width: 11px;
  height: 7px;
  background: var(--accent);
}

.eps-chart-head .estimated-key {
  background: transparent;
  border: 1px dashed var(--accent);
}

.bars {
  display: flex;
  align-items: flex-end;
  gap: 0.22rem;
  height: 148px;
  overflow-x: auto;
  padding: 1.25rem 0 0;
}

.bar {
  width: 16px;
  min-height: 5px;
  background: var(--accent);
  border-radius: 4px 4px 0 0;
}

.bar.estimated { background: rgba(0, 113, 227, 0.12); border: 2px dashed var(--accent); }
.bar.negative { background: var(--negative); }
.bar.estimated.negative { background: rgba(224, 39, 28, 0.08); border-color: var(--negative); }
.bar-wrap { position: relative; display: flex; min-width: 26px; flex: 1 0 26px; flex-direction: column; align-items: center; }
.bar-label { width: 26px; margin-top: 0.25rem; font-size: 0.66rem; line-height: 1.1; color: var(--muted); text-align: center; white-space: pre-line; }
.bar-value { font-size: 0.67rem; color: var(--text-2); }

.evidence-section {
  margin-top: 0.85rem;
  padding-top: 0.85rem;
  border-top: 1px solid var(--border);
}

.evidence-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 0.75rem;
}

.evidence-head h4 {
  margin: 0;
  font-size: 0.92rem;
}

.evidence-sub {
  margin: 0.2rem 0 0;
  font-size: 0.76rem;
}

.evidence-head > strong {
  color: var(--accent);
  font-size: 1.2rem;
}

.alt-horizon-row {
  display: flex;
  flex-wrap: wrap;
  gap: 0.35rem;
  margin-top: 0.5rem;
}

.alt-horizon-chip {
  padding: 0.18rem 0.48rem;
  border-radius: 6px;
  background: var(--panel);
  border: 1px solid var(--border);
  font-size: 0.73rem;
  color: var(--text-2);
}

.source-list {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
  gap: 0.45rem;
  margin-top: 0.55rem;
}

.source-list a,
.source-card-static {
  display: grid;
  grid-template-columns: 1fr auto;
  gap: 0.18rem 0.4rem;
  padding: 0.52rem 0.62rem;
  color: inherit;
  text-decoration: none;
  border: 1px solid var(--border);
  border-radius: 7px;
  font-size: 0.78rem;
}

.source-list a:hover {
  border-color: var(--accent);
  background: var(--accent-weak);
}

.source-list small {
  grid-column: 1 / -1;
  color: var(--muted);
  font-size: 0.72rem;
}

.warning-chip {
  padding: 0.2rem 0.48rem;
  color: #9a5b00;
  background: #fff4d6;
  border: 1px solid #e2bd69;
  border-radius: 6px;
  font-size: 0.72rem;
  font-weight: 700;
  white-space: nowrap;
}

.catalyst-disclaimer {
  margin: 0.35rem 0 0;
  color: var(--muted);
  font-size: 0.76rem;
}

.catalyst-row {
  margin-top: 0.55rem;
  padding: 0.7rem;
  border: 1px solid var(--border);
  border-radius: 8px;
}

.catalyst-row > div:first-child {
  display: flex;
  justify-content: space-between;
  gap: 0.5rem;
  flex-wrap: wrap;
  font-size: 0.82rem;
}

.catalyst-row > div:first-child span,
.catalyst-row p { color: var(--muted); }

.catalyst-row p {
  margin: 0.5rem 0 0.3rem;
  line-height: 1.5;
  font-size: 0.78rem;
}

.catalyst-row > a {
  color: var(--accent);
  font-size: 0.76rem;
}

.case-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 1px;
  margin-top: 0.55rem;
  background: var(--border);
  border: 1px solid var(--border);
  border-radius: 6px;
  overflow: hidden;
}

.case-grid > div {
  display: flex;
  flex-direction: column;
  gap: 0.12rem;
  padding: 0.48rem;
  background: var(--card);
}

.case-grid span,
.case-grid small { color: var(--muted); font-size: 0.71rem; }

.no-band {
  display: flex;
  flex-direction: column;
  gap: 0.25rem;
  padding: 0.75rem;
  margin-top: 0.75rem;
  color: var(--muted);
  background: var(--panel);
  border: 1px solid var(--border);
  border-radius: 8px;
  font-size: 0.82rem;
}

.no-band strong { color: var(--text); }

.tier-pill { padding: 0.16rem 0.46rem; font-weight: 700; font-size: 0.74rem; }
.tier-special { color: #0b6e3b; background: rgba(31, 138, 76, 0.12); }
.tier-cheap { color: #2f7d32; background: rgba(85, 169, 94, 0.14); }
.tier-fair { color: #6f7729; background: rgba(121, 139, 61, 0.16); }
.tier-high { color: #9a5d00; background: rgba(183, 121, 31, 0.14); }
.tier-expensive { color: #a13d44; background: rgba(180, 83, 90, 0.14); }
.tier-crazy { color: #7a2f68; background: rgba(143, 58, 120, 0.14); }
.tier-unknown { color: var(--muted); background: var(--panel); }

.mobile-position-dot.tier-special { background: #1f8a4c; }
.mobile-position-dot.tier-cheap { background: #55a95e; }
.mobile-position-dot.tier-fair { background: #798b3d; }
.mobile-position-dot.tier-high { background: #b7791f; }
.mobile-position-dot.tier-expensive { background: #b4535a; }
.mobile-position-dot.tier-crazy { background: #8f3a78; }
.mobile-position-dot.tier-unknown { background: var(--muted); }

@media (max-width: 640px) {
  .valuation-inspector {
    padding: 0.75rem 0.78rem;
  }

  .detail-head {
    flex-direction: column;
    align-items: stretch;
  }

  .quote-box {
    text-align: left;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 0.5rem;
  }

  .quote-box strong {
    margin-top: 0;
  }

  .quote-box em {
    margin-top: 0;
  }

  .mobile-position-pill {
    display: flex;
  }

  .tier-bar {
    grid-template-columns: repeat(3, minmax(0, 1fr));
    min-height: 100px;
    margin-top: 0;
  }

  .price-marker {
    display: none;
  }

  .case-grid {
    grid-template-columns: 1fr;
  }
}
</style>
