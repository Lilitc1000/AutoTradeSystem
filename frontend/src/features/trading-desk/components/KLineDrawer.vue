<script setup lang="ts">
/** 工作台 · K 线抽屉（R-26）：成交行 K 线定位，URL/history 不变。
 *
 *  约束：
 *  - 抽屉由父组件 `v-if` 控制，关闭即卸载 KLineChart（销毁 canvas/监听）；
 *  - 同 `(contract, bar_ts)` 多成交聚合成一个标记（`buildTradeMarkers` 可选聚合，
 *    仅抽屉启用；SymbolView/回测维持逐笔标记）；
 *  - 点聚合标记 → 该 bar 成交列表，目标成交高亮并滚动可见；点列表项打开成交详情；
 *    详情打开期间暂停 KLineChart 的几何/hover rAF，避免图表继续重绘抢占主线程；
 *    抽屉关闭自身 focus trap，由 TradeDetailModal 的 NModal 管理焦点，避免两层焦点陷阱互相抢占；
 *    不要在 detailOpen 上动态切 trap-focus——那会重建抽屉内容并让详情弹窗空白；
 *  - 保护线只读（editable=false），不提供拖线；
 *  - 成交数据按 symbol+contract 拉取（limit 500），达到上限明确提示，不伪装完整。
 *  - 周期与品种详情页共享（`useKlineInterval`）：打开/切成交只读取当前共享周期，
 *    不重置；点周期按钮才写回共享状态。抽屉开关本身仍不写 URL/history。
 *  - 不传 start/end：与 SymbolView 口径一致，避免后端无时区时间解释与 bars 本地
 *    naive 时间错位（docs/agents/frontend.md 已知坑）。
 */
import { computed, nextTick, ref, watch } from "vue";
import {
  NAlert,
  NButton,
  NDrawer,
  NDrawerContent,
  NEmpty,
  NSpin,
  NTag,
} from "naive-ui";
import { marketApi, type BarRow } from "../../../api/market";
import { protectiveOrdersApi, type ProtectiveOrderView } from "../../../api/protective_orders";
import { tradesApi, type TradeListItem } from "../../../api/trades";
import KLineChart from "../../../components/KLineChart.vue";
import TradeDetailModal from "../../../components/TradeDetailModal.vue";
import { errorText } from "../../../lib/errors";
import { intervalLabel } from "../../../lib/intervals";
import { focusAround } from "../../../lib/kline_window";
import { fmt } from "../../../lib/format";
import type { ProtectiveLine } from "../../../lib/protective";
import { orderOffsetLabel } from "../../../lib/status_text";
import { brokerTradeTime } from "../../../lib/time_display";
import { useKlineInterval } from "../../../shared/composables/useKlineInterval";
import {
  alignTradeTsToBar,
  buildTradeMarkers,
  locateTradeBar,
  type ChartMarker,
} from "../../../lib/trade_markers";

const props = defineProps<{
  show: boolean;
  trade: TradeListItem | null;
  accountId: number | null;
  ownerId: number | null;
}>();

const emit = defineEmits<{
  "update:show": [value: boolean];
}>();

/** 抽屉 bars 上限：覆盖足够长的定位窗口，又不把 20k 全历史画进图表。 */
const KLINE_DRAWER_BARS = 2000;
/** 成交上限：后端 limit 1–500；达到上限时提示“仅显示最近 N 笔”。 */
const TRADE_LIMIT = 500;

/** 打开/切成交沿用共享周期；只有用户点按钮才持久化（INV-4）。 */
const {
  interval,
  availableIntervals,
  setInterval: setKlineInterval,
} = useKlineInterval();
const bars = ref<BarRow[]>([]);
const trades = ref<TradeListItem[]>([]);
const protectiveRows = ref<ProtectiveOrderView[]>([]);
const loading = ref(false);
const error = ref<string | null>(null);
const tradesTruncated = ref(false);
const focusTs = ref<string | null>(null);
const outOfRangeHint = ref<string | null>(null);
/** 抽屉加载目标成交附近的一页；由后端 `around` 按 bar 序号居中，
 *  不依赖周期时间偏移，日线/4h 也能看到成交后的 K 线。 */
function _barPageAround(trade: TradeListItem): string | null {
  return focusAround(trade.ts);
}
const selectedBarTrades = ref<TradeListItem[]>([]);
const selectedBarTs = ref<string | null>(null);
const highlightId = ref<number | null>(null);
const detailOpen = ref(false);
const detailTradeId = ref<number | null>(null);
let _seq = 0;
/** 打开/切成交的 loadAll 在途：此期间 interval 变化只排队，避免旧响应覆盖新 bars。 */
let _loadAllInFlight = false;
let _pendingIntervalLoad = false;

/** 抽屉与详情页使用同一共享可用集合（后端成功列表；未加载/失败为 DEFAULT 兜底），
 *  不再维护独立白名单。 */
const intervalOptions = computed(() =>
  availableIntervals.value.map((item) => ({
    label: intervalLabel(item),
    value: item.key,
  })),
);

const symbol = computed(() => props.trade?.symbol ?? "");
const contract = computed(() => props.trade?.contract ?? "");

/** 当前合约成交：目标成交可能不在“最近 500 笔”内，但它是用户正在定位的那一笔，
 *  必须显式注入，否则标记/该 bar 明细会被误判为缺失。 */
const contractTrades = computed<TradeListItem[]>(() => {
  const rows = trades.value.filter((row) => row.contract === contract.value);
  const target = props.trade;
  if (target && target.contract === contract.value && !rows.some((row) => row.id === target.id)) {
    return [target, ...rows];
  }
  return rows;
});

const markers = computed<ChartMarker[]>(() => {
  if (symbol.value === "") return [];
  // 只取目标成交所在合约：避免换月后不同合约同品种混标。
  return buildTradeMarkers(bars.value, contractTrades.value, symbol.value, { aggregate: true });
});

const protectiveLines = computed<ProtectiveLine[]>(() =>
  protectiveRows.value
    .filter(
      (row) =>
        row.status === "ARMED" &&
        row.contract === contract.value &&
        Number(row.trigger_price) > 0,
    )
    .map((row) => ({
      id: row.id,
      contract: row.contract,
      kind: row.kind,
      trigger_price: Number(row.trigger_price),
      quantity: Number(row.quantity),
      direction: row.position_direction,
      oco_group: row.oco_group,
      // 抽屉内只读：不提供拖线编辑（R-12 口径：K 线拖线只在品种详情使用）。
      editable: false,
    })),
);

function _scope() {
  return {
    account_id: props.ownerId !== null ? null : props.accountId,
    owner_id: props.ownerId,
  };
}

/** 加载 bars + 成交 + 保护线；切周期只重拉 bars。 */
async function loadAll(): Promise<void> {
  const trade = props.trade;
  if (!props.show || trade === null || !symbol.value) return;
  const seq = ++_seq;
  _loadAllInFlight = true;
  loading.value = true;
  error.value = null;
  // 切换成交/失败时不得显示上一个目标的 bars/成交/保护线/该 bar 明细：
  // 先清空再加载，配合 loading 保持“加载中”而不是旧目标残影。
  bars.value = [];
  trades.value = [];
  protectiveRows.value = [];
  selectedBarTrades.value = [];
  selectedBarTs.value = null;
  highlightId.value = null;
  focusTs.value = null;
  outOfRangeHint.value = null;
  // 切成交时先清掉上一次的截断状态，避免新目标被旧列表误判为“未加载”。
  tradesTruncated.value = false;
  try {
    const scope = _scope();
    const [barsResp, tradeResp, protectiveResp] = await Promise.all([
      marketApi.bars(
        symbol.value,
        interval.value,
        KLINE_DRAWER_BARS,
        undefined,
        _barPageAround(trade) ?? undefined,
      ),
      tradesApi.list({ ...scope, contract: contract.value, limit: TRADE_LIMIT }),
      protectiveOrdersApi.list({ ...scope, status: "ARMED", limit: 500 }),
    ]);
    if (seq !== _seq) return;
    bars.value = barsResp.bars;
    trades.value = tradeResp.trades.filter((row) => row.contract === contract.value);
    tradesTruncated.value = (tradeResp.total ?? tradeResp.trades.length) >= TRADE_LIMIT;
    protectiveRows.value = protectiveResp.protective_orders;
    _locate(trade);
  } catch (e) {
    if (seq !== _seq) return;
    error.value = errorText(e);
    bars.value = [];
  } finally {
    if (seq === _seq) loading.value = false;
    _loadAllInFlight = false;
    // loadAll 期间用户点了周期：本次 bars 已按旧周期返回，补一次最新周期请求。
    if (_pendingIntervalLoad) {
      _pendingIntervalLoad = false;
      if (props.show) void loadBarsOnly();
    }
  }
}

async function loadBarsOnly(): Promise<void> {
  const trade = props.trade;
  if (!props.show || trade === null || !symbol.value) return;
  const seq = ++_seq;
  loading.value = true;
  error.value = null;
  try {
    const resp = await marketApi.bars(
      symbol.value,
      interval.value,
      KLINE_DRAWER_BARS,
      undefined,
      _barPageAround(trade) ?? undefined,
    );
    if (seq !== _seq) return;
    bars.value = resp.bars;
    _locate(trade);
  } catch (e) {
    if (seq !== _seq) return;
    error.value = errorText(e);
    bars.value = [];
  } finally {
    if (seq === _seq) loading.value = false;
  }
}

function _scrollToTrade(id: number): void {
  void nextTick(() => {
    const el = document.querySelector(`[data-testid="drawer-trade-row-${id}"]`);
    // jsdom 不实现 scrollIntoView；真实浏览器/测试环境都要安全跳过。
    if (el !== null && typeof el.scrollIntoView === "function") {
      el.scrollIntoView({ block: "nearest" });
    }
  });
}

function _locate(trade: TradeListItem): void {
  selectedBarTrades.value = [];
  selectedBarTs.value = null;
  highlightId.value = null;
  outOfRangeHint.value = null;
  focusTs.value = null;
  if (bars.value.length === 0) return;
  const aligned = alignTradeTsToBar(bars.value, trade.ts);
  if (aligned === null) {
    outOfRangeHint.value = "该成交早于当前数据范围，已定位到最早可用 K 线；标记不会画到范围外";
  }
  const target = locateTradeBar(bars.value, trade.ts);
  focusTs.value = target;

  // 定位目标 bar 后自动展开“该 K 线成交”列表，不只等用户点聚合标记。
  // 目标成交即使不在最近 500 笔内也会显式注入 contractTrades，确保 marker/明细可定位。
  if (aligned !== null) {
    selectedBarTs.value = aligned;
    selectedBarTrades.value = contractTrades.value.filter(
      (row) => alignTradeTsToBar(bars.value, row.ts) === aligned,
    );
    if (selectedBarTrades.value.some((row) => row.id === trade.id)) {
      highlightId.value = trade.id;
      _scrollToTrade(trade.id);
    }
  }
}

function openMarker(marker: ChartMarker): void {
  const ids = marker.trade_pks ?? (typeof marker.trade_pk === "number" ? [marker.trade_pk] : []);
  const legs = contractTrades.value.filter((row) => ids.includes(row.id));
  selectedBarTrades.value = legs;
  selectedBarTs.value = marker.ts;
  highlightId.value = props.trade?.id ?? null;
  if (highlightId.value !== null) _scrollToTrade(highlightId.value);
}

function openDetail(row: TradeListItem): void {
  detailTradeId.value = row.id;
  detailOpen.value = true;
}

function _action(row: TradeListItem): string {
  const close =
    row.offset === "CLOSE" || row.offset === "CLOSE_TODAY" || row.offset === "CLOSE_YESTERDAY";
  if (close) {
    if (row.direction === "SHORT") return "平多";
    if (row.direction === "LONG") return "平空";
    return "平仓";
  }
  if (row.direction === "LONG") return "买多";
  if (row.direction === "SHORT") return "卖空";
  return orderOffsetLabel(row.offset ?? "");
}

function close(): void {
  emit("update:show", false);
}

/** 打开/切成交：沿用当前共享周期，不重置；loadAll 已按 interval 拉 bars。 */
watch(
  () => [props.show, props.trade?.id, props.trade?.ts] as const,
  () => {
    if (!props.show) return;
    void loadAll();
  },
  { immediate: true },
);

/** 用户点周期按钮（写共享状态）或详情页同时联动：只重拉 bars。
 *  打开时 interval 未变化不会触发，因此不会与 loadAll 重复请求 bars。 */
watch(interval, () => {
  if (!props.show) return;
  if (_loadAllInFlight) {
    _pendingIntervalLoad = true;
    return;
  }
  void loadBarsOnly();
});
</script>

<template>
  <n-drawer
    :show="show"
    placement="right"
    :width="'min(1240px, 92vw)'"
    :mask-closable="true"
    :trap-focus="false"
    data-testid="kline-drawer"
    @update:show="(value: boolean) => emit('update:show', value)"
  >
    <n-drawer-content
      :title="`K 线定位 · ${contract || symbol || '成交'}`"
      closable
      @keydown.esc="close"
    >
      <div v-if="trade" class="drawer-head">
        <n-tag size="small" :bordered="false">{{ trade.contract ?? "未知合约" }}</n-tag>
        <span class="num text-secondary">成交 {{ brokerTradeTime(trade.ts) }}</span>
        <span class="num text-secondary">{{ _action(trade) }} @ {{ fmt(trade.price) }} · {{ fmt(trade.quantity, 0) }} 手</span>
        <div class="interval-bar">
          <button
            v-for="item in intervalOptions"
            :key="item.value"
            type="button"
            class="interval-btn"
            :class="{ active: interval === item.value }"
            :data-testid="`kline-drawer-interval-${item.value}`"
            @click="setKlineInterval(item.value)"
          >
            {{ item.label }}
          </button>
        </div>
        <div class="drawer-actions">
          <n-button size="tiny" tertiary :loading="loading" data-testid="kline-drawer-refresh" @click="loadBarsOnly">刷新</n-button>
          <n-button size="tiny" tertiary data-testid="kline-drawer-close" @click="close">关闭</n-button>
        </div>
      </div>

      <n-alert v-if="outOfRangeHint" type="warning" class="drawer-alert" data-testid="kline-drawer-range-hint">
        {{ outOfRangeHint }}
      </n-alert>
      <n-alert v-if="tradesTruncated" type="info" :bordered="false" class="drawer-alert" data-testid="kline-drawer-trade-limit">
        仅显示该合约最近 {{ TRADE_LIMIT }} 笔成交；更早成交未加载，不代表不存在。
      </n-alert>
      <n-alert v-if="error" type="error" class="drawer-alert" data-testid="kline-drawer-error">
        <div class="alert-row">
          <span>K 线加载失败：{{ error }}</span>
          <n-button size="tiny" tertiary type="primary" data-testid="kline-drawer-retry" @click="loadAll">重试</n-button>
        </div>
      </n-alert>

      <div class="drawer-body">
        <div class="chart-col">
          <n-spin :show="loading && bars.length === 0">
            <n-empty v-if="!loading && !error && bars.length === 0" description="暂无 K 线数据" data-testid="kline-drawer-empty" />
            <KLineChart
              v-else-if="bars.length > 0"
              :bars="bars"
              :symbol="symbol"
              :interval="interval"
              :focus-ts="focusTs"
              :markers="markers"
              :protective-lines="protectiveLines"
              :paused="detailOpen"
              @marker-click="openMarker"
            />
          </n-spin>
        </div>
        <aside class="trade-col">
          <div class="trade-col-head">
            <span>该 K 线成交</span>
            <span v-if="selectedBarTs" class="num text-tertiary">{{ brokerTradeTime(selectedBarTs) }}</span>
          </div>
          <p v-if="selectedBarTrades.length === 0" class="text-tertiary trade-col-empty" data-testid="kline-drawer-trade-empty">
            点击图中成交标记查看该 bar 的成交明细。
          </p>
          <button
            v-for="row in selectedBarTrades"
            :key="row.id"
            type="button"
            class="drawer-trade-row"
            :class="{ targeted: row.id === highlightId }"
            :data-testid="`drawer-trade-row-${row.id}`"
            @click="openDetail(row)"
          >
            <div class="row-main">
              <span class="num">{{ brokerTradeTime(row.ts) }}</span>
              <span :class="row.offset?.startsWith('CLOSE') ? 'text-flat' : ''">{{ _action(row) }}</span>
              <span class="num">{{ fmt(row.price) }} × {{ fmt(row.quantity, 0) }}</span>
            </div>
            <div class="row-sub text-tertiary">
              盈亏 {{ row.pnl === null || row.pnl === undefined ? "未知" : fmt(row.pnl) }}
              <span v-if="row.id === (trade?.id ?? -1)" class="target-tag">目标成交</span>
            </div>
          </button>
        </aside>
      </div>

    </n-drawer-content>
  </n-drawer>
  <!-- 放在抽屉 DOM 外：Modal 自己 teleport + focus trap；不要再嵌在 DrawerContent 里，
       避免抽屉 transform/焦点管理影响弹窗首帧与加载动画。 -->
  <TradeDetailModal v-model:show="detailOpen" :trade-id="detailTradeId" />
</template>

<style scoped>
.drawer-head {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  margin-bottom: 8px;
}
.interval-bar {
  display: flex;
  gap: 2px;
  flex-wrap: wrap;
}
.interval-btn {
  padding: 3px 8px;
  font-size: 12px;
  color: var(--text-secondary);
  background: transparent;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  cursor: pointer;
}
.interval-btn.active {
  color: var(--accent);
  border-color: var(--accent);
  background: var(--accent-soft);
}
.drawer-actions {
  margin-left: auto;
  display: flex;
  gap: 6px;
}
.drawer-alert { margin-bottom: 8px; }
.alert-row { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
/* 抽屉内 K 线必须沿明确高度链铺满：drawer-body 定高 → chart-col/NSpin
 * container/content 100% → KLineChart .kline-wrap 100% → stage flex:1。
 * 否则 stage 无确定高度，klinecharts canvas 会塌陷成 0。 */
.drawer-body {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 300px;
  grid-template-rows: minmax(0, 1fr);
  gap: 12px;
  height: min(70vh, 720px);
  min-height: 320px;
}
.chart-col {
  min-width: 0;
  height: 100%;
  min-height: 0;
  display: flex;
  flex-direction: column;
}
.chart-col :deep(.n-spin-container),
.chart-col :deep(.n-spin-content) {
  height: 100%;
  min-height: 0;
}
.chart-col :deep(.kline-wrap) {
  height: 100%;
  min-height: 0;
}
.chart-col :deep(.kline-chart-stage) {
  min-height: 0;
}
.trade-col {
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  padding: 10px;
  min-height: 200px;
}
.trade-col-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-size: 12px;
  color: var(--text-secondary);
  margin-bottom: 8px;
}
.trade-col-empty { font-size: 12px; line-height: 1.6; }
.drawer-trade-row {
  display: block;
  width: 100%;
  padding: 6px 8px;
  margin-bottom: 4px;
  font-family: inherit;
  font-size: 12px;
  text-align: left;
  color: inherit;
  background: transparent;
  border: 1px solid transparent;
  border-radius: var(--radius-md);
  cursor: pointer;
}
.drawer-trade-row:hover { background: var(--bg-hover); }
.drawer-trade-row.targeted {
  border-color: var(--accent);
  background: var(--accent-soft);
}
.row-main { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.row-sub { font-size: 11px; margin-top: 2px; }
.target-tag { margin-left: 6px; color: var(--accent); }
@media (max-width: 1100px) {
  .drawer-body { grid-template-columns: minmax(0, 1fr); }
}
</style>
