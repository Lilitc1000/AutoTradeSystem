/** 详情页与工作台 K 线抽屉共享的当前周期（R-26 · F-116 前置）。
 *
 *  唯一真相源（设计页已归档；口径见 docs/agents/architecture.md INV-ARCH-11）：
 *  - `/market/:symbol` 与工作台 K 线抽屉读写同一个模块级 ref 与同一个
 *    localStorage key，不再各留默认值/白名单；
 *  - 可用值集合 = `DEFAULT_INTERVALS`（含 4h）；无存储、读取异常、非法值一律降级 `day`，
 *    绝不回退 60m，也不因读取失败阻断行情；
 *  - localStorage 不可用（隐私模式/配额/测试）时仅本次会话生效，不抛错。
 */
import { ref, type Ref } from "vue";
import type { MarketInterval } from "../../api/market";
import { DEFAULT_INTERVALS } from "../../lib/intervals";

export const KLINE_INTERVAL_STORAGE_KEY = "ats.market.interval.v1";
const KLINE_INTERVAL_FALLBACK = "day";

const VALID_INTERVAL_KEYS: ReadonlySet<string> = new Set(DEFAULT_INTERVALS.map((item) => item.key));

/** 是否为当前前端已知的合法周期 key（含 4h；不含后端偶发未知周期）。
 *  @public 单测通过动态 import 覆盖，保持公开导出。 */
export function isKnownInterval(value: unknown): value is string {
  return typeof value === "string" && VALID_INTERVAL_KEYS.has(value);
}

/** 读取持久化周期；storage 可注入便于纯函数单测。
 *  @public 单测通过动态 import 覆盖，保持公开导出。 */
export function readStoredInterval(storage: Storage | null): string {
  if (storage === null) return KLINE_INTERVAL_FALLBACK;
  try {
    const raw = storage.getItem(KLINE_INTERVAL_STORAGE_KEY);
    return isKnownInterval(raw) ? raw : KLINE_INTERVAL_FALLBACK;
  } catch {
    // 读取异常同样降级，不影响行情/K 线。
    return KLINE_INTERVAL_FALLBACK;
  }
}

/** 写入持久化周期；非法值不落盘，写入失败吞掉（仅本次会话生效）。
 *  @public 单测通过动态 import 覆盖，保持公开导出。 */
export function writeStoredInterval(storage: Storage | null, value: string): void {
  if (storage === null || !isKnownInterval(value)) return;
  try {
    storage.setItem(KLINE_INTERVAL_STORAGE_KEY, value);
  } catch {
    // 配额/隐私模式：内存 ref 已是新值，下次选择仍会重试写入。
  }
}

function _storage(): Storage | null {
  try {
    return typeof localStorage === "undefined" ? null : localStorage;
  } catch {
    return null;
  }
}

/** 模块单例：详情页与抽屉 import 同一模块，因此天然共享。 */
const interval = ref<string>(readStoredInterval(_storage()));
/** 详情页与抽屉共享的可用周期集合：初始内置默认，SymbolView 成功拿到后端列表后更新。
 *  接口失败/未访问详情页时保持 DEFAULT 兜底，抽屉不会出现空周期栏。 */
const availableIntervals = ref<MarketInterval[]>([...DEFAULT_INTERVALS]);

export function useKlineInterval(): {
  interval: Ref<string>;
  availableIntervals: Ref<MarketInterval[]>;
  setInterval: (value: string) => void;
  setAvailableIntervals: (list: MarketInterval[]) => void;
} {
  function setIntervalValue(value: string): void {
    const next = isKnownInterval(value) ? value : KLINE_INTERVAL_FALLBACK;
    interval.value = next;
    writeStoredInterval(_storage(), next);
  }

  function setAvailableIntervalsValue(list: MarketInterval[]): void {
    // 空列表不覆盖默认兜底（后端偶发空响应不能让周期栏消失）。
    if (list.length === 0) return;
    availableIntervals.value = [...list];
  }

  return {
    interval,
    availableIntervals,
    setInterval: setIntervalValue,
    setAvailableIntervals: setAvailableIntervalsValue,
  };
}
