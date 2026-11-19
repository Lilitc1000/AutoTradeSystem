/** 静市判定（仅 closed 降频；unavailable 保持短恢复轮询，display_only 等常规节奏）。 */

import { describe, expect, it } from "vitest";
import {
  DETAIL_POLL_MS,
  DETAIL_POLL_QUIET_MS,
  DETAIL_POLL_RECOVER_MS,
  detailPollDelayMs,
  isQuietMarket,
  isQuietQuality,
} from "../src/lib/market_cadence";
import type { QuoteSnapshot } from "../src/api/market";

function quote(quality: QuoteSnapshot["quality"]): QuoteSnapshot {
  return { symbol: "rb", ts: null, last: "3000", quality, live: false };
}

describe("market cadence 静市判定", () => {
  it("仅 closed 视为安静；unavailable/display_only/stale/research_only 不降频", () => {
    expect(isQuietQuality("closed")).toBe(true);
    expect(isQuietQuality("unavailable")).toBe(false);
    expect(isQuietQuality("display_only")).toBe(false);
    expect(isQuietQuality("stale")).toBe(false);
    expect(isQuietQuality("research_only")).toBe(false);
    expect(isQuietQuality(undefined)).toBe(false);
    expect(isQuietQuality(null)).toBe(false);
  });

  it("全部品种 closed 才静市；含 unavailable 保持常规轮询等待恢复", () => {
    expect(isQuietMarket({ rb: quote("closed"), hc: quote("closed") }, ["rb", "hc"])).toBe(true);
    expect(
      isQuietMarket({ rb: quote("closed"), hc: quote("unavailable") }, ["rb", "hc"]),
    ).toBe(false);
    expect(isQuietMarket({ rb: quote("closed"), hc: quote("display_only") }, ["rb", "hc"])).toBe(
      false,
    );
  });

  it("缺快照/空列表不判静市：必须保留常规轮询等待行情恢复", () => {
    expect(isQuietMarket({ rb: quote("closed") }, ["rb", "hc"])).toBe(false);
    expect(isQuietMarket({}, ["rb"])).toBe(false);
    expect(isQuietMarket({}, [])).toBe(false);
  });

  it("详情页轮询间隔：closed 30s、unavailable 5s 短恢复、其余 10s", () => {
    expect(detailPollDelayMs("closed")).toBe(DETAIL_POLL_QUIET_MS);
    expect(detailPollDelayMs("unavailable")).toBe(DETAIL_POLL_RECOVER_MS);
    expect(detailPollDelayMs("executable")).toBe(DETAIL_POLL_MS);
    expect(detailPollDelayMs("display_only")).toBe(DETAIL_POLL_MS);
    expect(detailPollDelayMs(null)).toBe(DETAIL_POLL_MS);
  });
});
