/** 来源/新鲜度纯函数（W3-04）：180s 阈值、缺失时间、时间展示。 */

import { describe, expect, it } from "vitest";
import {
  SNAPSHOT_STALE_MS,
  isSnapshotStale,
  parseSnapshotTime,
  snapshotTimeLabel,
} from "../src/lib/freshness";

const NOW = Date.parse("2026-11-05T10:00:00+08:00");

describe("快照新鲜度", () => {
  it("阈值 180s：等于阈值不陈旧，超过才陈旧", () => {
    expect(SNAPSHOT_STALE_MS).toBe(180_000);
    expect(isSnapshotStale(new Date(NOW - 180_000).toISOString(), NOW)).toBe(false);
    expect(isSnapshotStale(new Date(NOW - 180_001).toISOString(), NOW)).toBe(true);
  });

  it("时间缺失/非法按陈旧处理（无法证明新鲜）", () => {
    expect(isSnapshotStale(null, NOW)).toBe(true);
    expect(isSnapshotStale(undefined, NOW)).toBe(true);
    expect(isSnapshotStale("not-a-date", NOW)).toBe(true);
  });

  it("时间展示：合法时间 HH:mm:ss，缺失为 --", () => {
    expect(snapshotTimeLabel("2026-11-05T10:02:03+08:00")).toBe("10:02:03");
    expect(snapshotTimeLabel(null)).toBe("--");
    expect(snapshotTimeLabel("bad")).toBe("--");
    expect(parseSnapshotTime("2026-11-05T10:02:03+08:00")).toBe(
      Date.parse("2026-11-05T10:02:03+08:00"),
    );
  });
});
