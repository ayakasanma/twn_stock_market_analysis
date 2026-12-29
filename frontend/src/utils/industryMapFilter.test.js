import assert from "node:assert/strict";
import test from "node:test";
import {
  cleanStockPositioning,
  cleanStockSummary,
  filterVerifiedSegmentStocks,
  hasSourceUrl,
  isVerifiedIndustryStock,
  isVerifiedMapStock,
  sanitizeMapSegments,
  segmentDisplayStockCount,
  verifiedSegmentStocks,
  verifiedStockThemes,
} from "./industryMapFilter.js";

const verifiedPrimaryStock = {
  stock_id: "2330",
  name: "台積電",
  source: "curated",
  confidence: 0.98,
  review_status: "verified_primary",
  product_role: "先進邏輯晶圓代工龍頭",
  sources: [{ title: "TSMC", url: "https://www.tsmc.com" }],
  profile_source_status: "curated",
  profile: {
    positioning: "全球先進邏輯晶圓代工領導廠商",
    summary: "專注先進製程與特殊製程晶圓製造服務。",
    products: ["晶圓代工", "先進封裝"],
    sources: [{ title: "TSMC IR", url: "https://investor.tsmc.com" }],
    external_reference_summary: "【外部參考，未逐檔覆核】AI 摘要不應出現在產業地圖",
    external_reference_classifications: [{ name: "AI 晶片", exposure: "高" }],
    tpex_reference_classifications: [{ code: "1001", path_label: "半導體業 > 晶圓代工" }],
  },
  themes: [
    {
      name: "CoWoS 先進封裝",
      status: "confirmed_product_exposure",
      note: "第一方法說會與年報揭露先進封裝產能。",
      sources: [{ title: "TSMC", url: "https://investor.tsmc.com" }],
    },
    {
      name: "半導體-綜合概念",
      status: "market_narrative_watch",
      note: "市場題材觀察標籤",
      sources: [],
    },
  ],
};

const verifiedSecondaryLowConfStock = {
  stock_id: "5483",
  name: "中美晶",
  source: "curated",
  confidence: 0.78,
  review_status: "verified_secondary",
  product_role: "透過子公司環球晶具矽晶圓間接持股曝險",
  sources: [{ title: "中美晶官網", url: "https://www.saswafer.com/" }],
  profile_source_status: "curated",
  profile: {
    positioning: "太陽能與半導體集團控股",
    summary: "本業為太陽能電池模組，並透過子公司環球晶參與矽晶圓供應鏈。",
    products: ["太陽能", "矽晶圓持股"],
    sources: [{ title: "中美晶官網", url: "https://www.saswafer.com/" }],
  },
  themes: [],
};

const verifiedCpoThemeStock = {
  stock_id: "6588",
  name: "東典光電",
  source: "curated",
  confidence: 0.72,
  review_status: "verified_theme_not_revenue",
  product_role: "光通訊濾光片本業與矽光子研發觀察",
  sources: [{ title: "東典光電官網", url: "https://www.ezconn.com/" }],
  profile_source_status: "official_website",
  profile: {
    positioning: "光通訊鍍膜濾光片廠商",
    summary: "專注光通訊薄膜濾光片與光學鍍膜元件研發製造。",
    products: ["光通訊濾光片"],
    sources: [{ title: "官網", url: "https://www.ezconn.com/" }],
  },
  themes: [],
};

const needsPrimaryEvidenceStock = {
  stock_id: "6281",
  name: "全國電",
  source: "curated",
  confidence: 0.65,
  review_status: "needs_primary_evidence",
  product_role: "",
  sources: [],
};

const keywordFallbackStock = {
  stock_id: "2646",
  name: "星宇航空",
  source: "keyword_fallback",
  confidence: 0.35,
  review_status: "automatic_unverified",
  product_role: "",
  sources: [],
};

const aiReferenceStock = {
  stock_id: "2489",
  name: "瑞軒",
  source: "aistockmap_reference",
  confidence: 0.55,
  review_status: "external_unverified",
  product_role: "外部候選",
  sources: [],
};

test("hasSourceUrl requires a valid http(s) url", () => {
  assert.equal(hasSourceUrl([{ title: "OK", url: "https://www.tsmc.com" }]), true);
  assert.equal(hasSourceUrl([{ title: "HTTP", url: "http://example.com/a" }]), true);
  assert.equal(hasSourceUrl([{ title: "Empty", url: "   " }]), false);
  assert.equal(hasSourceUrl([{ title: "Bad scheme", url: "javascript:alert(1)" }]), false);
  assert.equal(hasSourceUrl([]), false);
  assert.equal(hasSourceUrl(null), false);
});

test("isVerifiedMapStock accepts curated verified >=0.7 with URL and rejects fallback/external/NPE", () => {
  assert.equal(isVerifiedMapStock(verifiedPrimaryStock), true);
  assert.equal(isVerifiedIndustryStock(verifiedPrimaryStock), true);
  assert.equal(isVerifiedMapStock(verifiedSecondaryLowConfStock), true);
  assert.equal(isVerifiedMapStock(verifiedCpoThemeStock), true);

  assert.equal(isVerifiedMapStock(needsPrimaryEvidenceStock), false);
  assert.equal(isVerifiedMapStock(keywordFallbackStock), false);
  assert.equal(isVerifiedMapStock(aiReferenceStock), false);
  assert.equal(
    isVerifiedMapStock({
      ...verifiedPrimaryStock,
      confidence: 0.69,
    }),
    false,
  );
  assert.equal(
    isVerifiedMapStock({
      ...verifiedPrimaryStock,
      sources: [{ title: "missing url" }],
    }),
    false,
  );
  assert.equal(
    isVerifiedMapStock({
      ...verifiedPrimaryStock,
      review_status: "unverified",
    }),
    false,
  );
});

test("verifiedSegmentStocks and segmentDisplayStockCount ignore unverified cached rows", () => {
  const segment = {
    id: "semiconductor_foundry",
    name: "晶圓代工",
    mapped_stock_count: 10,
    verified_stock_count: 1,
    stocks: [
      verifiedPrimaryStock,
      verifiedSecondaryLowConfStock,
      needsPrimaryEvidenceStock,
      keywordFallbackStock,
      aiReferenceStock,
    ],
  };

  assert.deepEqual(
    verifiedSegmentStocks(segment).map((item) => item.stock_id),
    ["2330", "5483"],
  );
  assert.deepEqual(
    filterVerifiedSegmentStocks(segment).map((item) => item.stock_id),
    ["2330", "5483"],
  );
  assert.equal(segmentDisplayStockCount(segment), 2);
  assert.equal(segmentDisplayStockCount({ display_stock_count: 4, verified_stock_count: 3 }), 4);
  assert.equal(segmentDisplayStockCount({ verified_stock_count: 3 }), 3);
});

test("verifiedStockThemes excludes market_narrative_watch and sourceless or offline snapshot tags", () => {
  const themes = verifiedStockThemes({
    themes: [
      ...verifiedPrimaryStock.themes,
      {
        name: "離線題材",
        status: "confirmed_product_exposure",
        source_kind: "user_supplied_offline_snapshot",
        sources: [{ title: "ref", url: "https://example.com" }],
      },
      {
        name: "無來源題材",
        status: "confirmed_product_exposure",
        sources: [],
      },
    ],
  });

  assert.deepEqual(themes.map((item) => item.name), ["CoWoS 先進封裝"]);
});

test("cleanStockSummary and cleanStockPositioning strip reference/taxonomy_fallback unverified prose", () => {
  assert.equal(cleanStockSummary(verifiedPrimaryStock), "專注先進製程與特殊製程晶圓製造服務。");
  assert.equal(cleanStockPositioning(verifiedPrimaryStock, "晶圓代工"), "全球先進邏輯晶圓代工領導廠商");

  const referenceLeakStock = {
    ...verifiedPrimaryStock,
    product_role: "驅動 IC 設計廠商",
    profile_source_status: "reference",
    profile: {
      positioning: "產業定位待覆核",
      summary: "【外部參考，未逐檔覆核】驅動 IC 設計公司。",
    },
  };
  assert.equal(cleanStockSummary(referenceLeakStock), "驅動 IC 設計廠商");
  assert.equal(cleanStockPositioning(referenceLeakStock, "顯示驅動IC"), "驅動 IC 設計廠商");

  const taxonomyFallbackStock = {
    ...verifiedPrimaryStock,
    product_role: "",
    profile_source_status: "taxonomy_fallback",
    profile: {
      positioning: "業務定位待補",
      summary: "義隆（2458）目前依公開市場資料歸屬於「觸控IC」；未覆核題材不視為已實現營收。",
    },
  };
  assert.equal(cleanStockSummary(taxonomyFallbackStock), "");
  assert.equal(cleanStockPositioning(taxonomyFallbackStock, "感測與人機介面IC"), "感測與人機介面IC");
});

test("sanitizeMapSegments returns immutable verified-only segments with external references stripped", () => {
  const rawSegments = [
    {
      id: "semiconductor_foundry",
      name: "晶圓代工",
      stocks: [verifiedPrimaryStock, keywordFallbackStock, aiReferenceStock],
    },
  ];
  const sanitized = sanitizeMapSegments(rawSegments);
  assert.equal(sanitized.length, 1);
  assert.equal(sanitized[0].display_stock_count, 1);
  assert.deepEqual(sanitized[0].stocks.map((item) => item.stock_id), ["2330"]);
  assert.equal(sanitized[0].stocks[0].profile.external_reference_summary, undefined);
  assert.equal(sanitized[0].stocks[0].profile.external_reference_classifications, undefined);
  assert.equal(sanitized[0].stocks[0].profile.tpex_reference_classifications, undefined);
  assert.deepEqual(sanitized[0].stocks[0].themes.map((item) => item.name), ["CoWoS 先進封裝"]);
  // Verify original payload is not mutated.
  assert.equal(rawSegments[0].stocks.length, 3);
  assert.ok(verifiedPrimaryStock.profile.external_reference_summary);
});

test("isVerifiedMapStock rejects boolean and non-finite confidence while accepting finite >= 0.7", () => {
  const base = {
    stock_id: "2330",
    source: "curated",
    review_status: "verified_primary",
    sources: [{ title: "TSMC", url: "https://www.tsmc.com" }],
  };
  assert.equal(isVerifiedMapStock({ ...base, confidence: true }), false);
  assert.equal(isVerifiedMapStock({ ...base, confidence: false }), false);
  assert.equal(isVerifiedMapStock({ ...base, confidence: Infinity }), false);
  assert.equal(isVerifiedMapStock({ ...base, confidence: -Infinity }), false);
  assert.equal(isVerifiedMapStock({ ...base, confidence: NaN }), false);
  assert.equal(isVerifiedMapStock({ ...base, confidence: "" }), false);
  assert.equal(isVerifiedMapStock({ ...base, confidence: null }), false);
  assert.equal(isVerifiedMapStock({ ...base, confidence: 0.69 }), false);
  // Positive controls
  assert.equal(isVerifiedMapStock({ ...base, confidence: 0.7 }), true);
  assert.equal(isVerifiedMapStock({ ...base, confidence: 0.95 }), true);
});

