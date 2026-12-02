/** R-26 共享 K 线周期：key、默认 day、合法值持久化、非法/读取失败降级。 */

import { beforeEach, describe, expect, it, vi } from "vitest";
import { DEFAULT_INTERVALS } from "../src/lib/intervals";

const MODULE = "../src/shared/composables/useKlineInterval";

function memoryStorage(initial: Record<string, string> = {}): Storage {
  const data = new Map(Object.entries(initial));
  return {
    get length() {
      return data.size;
    },
    clear: () => data.clear(),
    getItem: (key: string) => data.get(key) ?? null,
    key: (index: number) => Array.from(data.keys())[index] ?? null,
    removeItem: (key: string) => {
      data.delete(key);
    },
    setItem: (key: string, value: string) => {
      data.set(key, value);
    },
  };
}

async function loadModule() {
  return import(MODULE);
}

beforeEach(() => {
  localStorage.clear();
  vi.resetModules();
});

describe("K 线周期共享 key 与合法集合", () => {
  it("localStorage key 固定为 ats.market.interval.v1", async () => {
    const mod = await loadModule();
    expect(mod.KLINE_INTERVAL_STORAGE_KEY).toBe("ats.market.interval.v1");
  });

  it("合法集合来自 DEFAULT_INTERVALS（含 4h），未知值不合法", async () => {
    const mod = await loadModule();
    expect(mod.isKnownInterval("4h")).toBe(true);
    expect(mod.isKnownInterval("60m")).toBe(true);
    expect(mod.isKnownInterval("day")).toBe(true);
    expect(mod.isKnownInterval("7m")).toBe(false);
    expect(mod.isKnownInterval(null)).toBe(false);
  });
});

describe("读取与降级", () => {
  it("无存储/空值一律 day", async () => {
    const mod = await loadModule();
    expect(mod.readStoredInterval(null)).toBe("day");
    expect(mod.readStoredInterval(memoryStorage())).toBe("day");
  });

  it("合法存储值原样读出", async () => {
    const mod = await loadModule();
    expect(mod.readStoredInterval(memoryStorage({ "ats.market.interval.v1": "4h" }))).toBe("4h");
    expect(mod.readStoredInterval(memoryStorage({ "ats.market.interval.v1": "15m" }))).toBe("15m");
  });

  it("非法值与读取异常都降级 day，不抛错", async () => {
    const mod = await loadModule();
    expect(mod.readStoredInterval(memoryStorage({ "ats.market.interval.v1": "7m" }))).toBe("day");
    expect(mod.readStoredInterval(memoryStorage({ "ats.market.interval.v1": "60" }))).toBe("day");

    const broken = memoryStorage();
    broken.getItem = () => {
      throw new Error("storage denied");
    };
    expect(mod.readStoredInterval(broken)).toBe("day");
  });
});

describe("写入持久化", () => {
  it("合法值写入固定 key", async () => {
    const mod = await loadModule();
    const storage = memoryStorage();
    mod.writeStoredInterval(storage, "4h");
    expect(storage.getItem("ats.market.interval.v1")).toBe("4h");
  });

  it("非法值不落盘；写入失败不抛错", async () => {
    const mod = await loadModule();
    const storage = memoryStorage();
    mod.writeStoredInterval(storage, "7m");
    expect(storage.getItem("ats.market.interval.v1")).toBeNull();

    const full = memoryStorage();
    full.setItem = () => {
      throw new Error("quota exceeded");
    };
    expect(() => mod.writeStoredInterval(full, "day")).not.toThrow();
  });
});

describe("模块单例", () => {
  it("无存储时初始为 day", async () => {
    const mod = await loadModule();
    expect(mod.useKlineInterval().interval.value).toBe("day");
  });

  it("刷新后从存储恢复合法周期", async () => {
    localStorage.setItem("ats.market.interval.v1", "4h");
    const mod = await loadModule();
    expect(mod.useKlineInterval().interval.value).toBe("4h");
  });

  it("setInterval 更新共享 ref 并持久化；非法值降级 day", async () => {
    const mod = await loadModule();
    const { interval, setInterval } = mod.useKlineInterval();
    setInterval("15m");
    expect(interval.value).toBe("15m");
    expect(localStorage.getItem("ats.market.interval.v1")).toBe("15m");

    setInterval("7m");
    expect(interval.value).toBe("day");
    expect(localStorage.getItem("ats.market.interval.v1")).toBe("day");
  });
});

describe("共享可用周期集合", () => {
  it("初始为 DEFAULT_INTERVALS（含 4h）", async () => {
    const mod = await loadModule();
    const { availableIntervals } = mod.useKlineInterval();
    expect(availableIntervals.value.map((item: { key: string }) => item.key)).toEqual(
      DEFAULT_INTERVALS.map((item) => item.key),
    );
  });

  it("SymbolView 更新后多个调用方共享同一列表", async () => {
    const mod = await loadModule();
    const a = mod.useKlineInterval();
    a.setAvailableIntervals([
      { key: "1m", minutes: 1 },
      { key: "30m", minutes: 30 },
    ]);

    const b = mod.useKlineInterval();
    expect(b.availableIntervals.value.map((item: { key: string }) => item.key)).toEqual(["1m", "30m"]);
    expect(a.availableIntervals.value).toBe(b.availableIntervals.value);
  });

  it("空列表不覆盖 DEFAULT 兜底", async () => {
    const mod = await loadModule();
    const { availableIntervals, setAvailableIntervals } = mod.useKlineInterval();
    const before = availableIntervals.value;
    setAvailableIntervals([]);
    expect(availableIntervals.value).toBe(before);
    expect(availableIntervals.value.map((item: { key: string }) => item.key)).toEqual(
      DEFAULT_INTERVALS.map((item) => item.key),
    );
  });
});
