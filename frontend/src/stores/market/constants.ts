/** 行情 store 的公开常量与类型（子模块共享，由 stores/market 统一出口）。
 *
 *  职责：把实时帧合并、批量订阅、Worker 超时等数值集中定义，避免各模块各抄一份。
 *  这些常量是页面/store 的既有契约，改名或改值需同步单测与文档。
 */

/** 详情页单品种分时序列上限。 */
export const TICK_SERIES_CAP = 3000;
/** 列表批量订阅每品种点数上限：86 品种同时实时，内存必须低于详情页单品种序列。 */
export const BULK_TICK_SERIES_CAP = 600;
/** 列表批量快照合并窗口（ms）：后端 batch 每 200–500ms 一条，一帧含全品种。
 *  逐帧写 quotes/tickSeries 会让 86 张卡片跟着刷新；这里只合并「响应式写入时机」，
 *  不丢数据——窗口内同品种的多帧按到达顺序全部应用。 */
export const BULK_TICK_FLUSH_MS = 250;
/** 单帧最多应用的列表品种数（16–32 区间）：86 品种一次性同步写入会形成长任务，
 *  拖住滚动/hover。超出部分顺延到下一 rAF 帧继续（价格最终全部应用，不丢更新）；
 *  页面通过 `setListQuotePriority` 把当前可见/搜索命中的品种排到前面。 */
export const BULK_TICK_MAX_SYMBOLS_PER_FRAME = 24;
/** 分时序列缓存驻留品种数上限：列表 86 品种 + 详情品种仍远低于该值；
 *  超出时按旧序列淘汰，防止长期运行后 tickSeries 无限增长。 */
export const TICK_SERIES_SYMBOL_CAP = 128;
/** 详情页实时 bar 默认只处理分时依赖的周期（1m/5m）；当前图表周期由页面补充。
 *  其他周期的实时帧直接丢弃，切回时由 REST 加载——避免 8 个周期同时增量更新主线程。 */
export const DEFAULT_REALTIME_INTERVALS: readonly string[] = ["1m", "5m"];
/** 实时帧合并 flush 的兜底间隔：后台标签页 rAF 不触发，靠该定时器保证数据不积压。 */
export const REALTIME_FLUSH_FALLBACK_MS = 100;
/** 单次 flush 最多应用的帧数：超出后丢弃 forming/旧帧，final 与末根顺延到下一帧。 */
export const REALTIME_FLUSH_MAX_ITEMS = 200;
/** 单次 flush 的同步预算（ms）：超出即停止应用，避免一帧长任务阻塞交互。 */
export const REALTIME_FLUSH_BUDGET_MS = 8;
/** batch 解析 Worker 单帧超时：超时即回退主线程（并从当前帧起停用 Worker），行情不丢。 */
export const QUOTE_WORKER_TIMEOUT_MS = 1_000;
/** canonical 缺口/冲突事件频道（CTP-B）：按 symbol 过滤后给详情页做非阻塞提示。
 *  事件是低频审计帧，不进入任何轮询/列表刷新路径。 */
export const BAR_EVENT_CHANNELS: readonly string[] = [
  "md.bar.final_conflict",
  "md.bar.persist_skipped_existing",
];

export interface TickPoint {
  ts: number;
  price: number;
  avg: number | null;
  volume?: number; // 分时成交量副图（tick/bar 均带）
}
