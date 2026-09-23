import test from "node:test";
import assert from "node:assert/strict";
import { formatRankNumber, formatTaipeiTime, snapshotState, stockMarket, taipeiDate } from "./intradayBoard.js";

test("stock market is resolved from the official site index, never guessed from a code", () => {
  const items = [{ stock_id: "2330", market: "twse" }, { stock_id: "8358", market: "tpex" }];
  assert.equal(stockMarket(items, "2330"), "twse");
  assert.equal(stockMarket(items, "8358"), "tpex");
  assert.equal(stockMarket(items, "9999"), "");
  assert.equal(stockMarket(items, "8358<script>"), "");
});

test("snapshot dates use Taipei and never call an old day intraday", () => {
  const inSession = new Date("2026-09-23T02:15:00Z");
  assert.equal(taipeiDate(inSession), "2026-09-23");
  assert.equal(snapshotState("2026-09-23", inSession), "session");
  assert.equal(snapshotState("2026-09-22", inSession), "historical");
  assert.equal(snapshotState("2026-09-23", new Date("2026-09-23T07:00:00Z")), "today");
  assert.equal(snapshotState("bad", inSession), "unavailable");
});

test("formatters reject missing and invalid values", () => {
  assert.equal(formatRankNumber(null), "—");
  assert.equal(formatRankNumber("not-a-number"), "—");
  assert.match(formatRankNumber(1234.5), /1,234/);
  assert.equal(formatTaipeiTime("bad"), "—");
  assert.equal(formatTaipeiTime(null), "—");
  assert.match(formatTaipeiTime("2026-09-23T06:02:15Z"), /14:02/);
});
