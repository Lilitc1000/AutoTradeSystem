<script setup lang="ts">
/** 品种详情页（P1）：行情头部 + 分时/K线（周期/主副指标）+ 五档 + 下单面板。 */
import {
  computed,
  onActivated,
  onDeactivated,
  onMounted,
  onUnmounted,
  ref,
  watch,
} from "vue";
import { useRoute } from "vue-router";
import { NAlert, NButton, NTag, useMessage } from "naive-ui";
import { useAccountStore } from "../../stores/account";
import { useMarketStore } from "../../stores/market";
import { useOwnerScopeStore } from "../../stores/ownerScope";
import { useTradeAccountsStore } from "../../stores/tradeAccounts";
import KLineChart from "../../components/KLineChart.vue";
import TimeShareChart from "../../components/TimeShareChart.vue";
import OrderBook from "../../components/OrderBook.vue";
import OrderPanel from "../../components/OrderPanel.vue";
import QuoteSourceBadge from "../../components/QuoteSourceBadge.vue";
import BarSourceBadge from "../../components/BarSourceBadge.vue";
import TradeDetailModal from "../../components/TradeDetailModal.vue";
import ProtectiveOrderModal from "../../components/ProtectiveOrderModal.vue";
import OrderConfirmModal from "../../components/OrderConfirmModal.vue";
import { tradesApi, type TradeListItem } from "../../api/trades";
import { protectiveOrdersApi, type ProtectiveOrderView } from "../../api/protective_orders";
import { marketApi, type RollEvent, type RollEventStatus } from "../../api/market";
import { intervalLabel, normalizeIntervals } from "../../lib/intervals";
import { useKlineInterval } from "../../shared/composables/useKlineInterval";
import { errorText } from "../../lib/errors";
import {
  MANUAL_VIEW_RENEW_MS,
  manualViewBadge,
  parseManualViewResult,
  type ManualViewState,
} from "../../lib/manual_view";
import { changeClass, fmt, fmtPct } from "../../lib/format";
import { heldContractsOf, normalizeContract } from "../../lib/order";
import { buildIntraday } from "../../lib/intraday";
import {
  liveOpenBlockedReason,
  num,
  quoteBase,
  quoteChangePct,
  quoteDisplayLast,
  quotePriceVisible,
} from "../../lib/quote";
import { buildRollMarkers, buildTradeMarkers, type ChartMarker } from "../../lib/trade_markers";
import { KLINE_WINDOW_MAX } from "../../lib/kline_window";
import {
  alignToTick,
  canEditProtectivePrice,
  fmtPrice,
  positionSummaryFor,
  validateTriggerPrice,
  type ProtectiveDragPayload,
  type ProtectiveLine,
} from "../../lib/protective";

const route = useRoute();
const message = useMessage();
const market = useMarketStore();
const account = useAccountStore();
const tradeAccounts = useTradeAccountsStore();
const ownerScope = useOwnerScopeStore();

/** KeepAlive include 按组件 name 匹配（路由 name 是 "symbol"，不能用路由名）。 */
defineOptions({ name: "SymbolView" });
/** P2-01：查看他人 owner 时交易页只读，禁止下单/保护单写；数据仍可查看。 */
const readOnly = computed(() => ownerScope.viewingOther);

/** 路由里的详情品种：只有仍处于 symbol 路由且带 param 时才算有效。
 *  KeepAlive 下离开详情（/market）时 `route.params.symbol` 为空，若直接回退默认品种会
 *  误触发 watchSymbol("rb")/releaseSymbol/手动续租——必须保留最后有效品种。 */
function _routeSymbol(): string | null {
  const value = route.params.symbol;
  return route.name === "symbol" && typeof value === "string" && value.length > 0
    ? value
    : null;
}
const _lastSymbol = ref(_routeSymbol() ?? "rb");
const symbol = computed(() => _routeSymbol() ?? _lastSymbol.value);
// 真切换品种（仍在 symbol 路由）时刷新最后有效值；离开详情不改变它。
watch(symbol, (next) => {
  if (next.length > 0) _lastSymbol.value = next;
});
/** 周期列表以后端 `/api/market/intervals` 为准；共享可用集合初始为内置默认（含 30m/4h），
 *  接口失败不阻断行情，抽屉与详情页始终使用同一集合。 */
const {
  interval,
  availableIntervals: periods,
  setInterval: setKlineInterval,
  setAvailableIntervals,
} = useKlineInterval();

async function loadPeriods() {
  try {
    const resp = await marketApi.intervals();
    const list = normalizeIntervals(resp.intervals);
    // 空/结构异常：保留内置默认，避免周期按钮整块消失。
    if (list.length === 0) return;
    setAvailableIntervals(list);
    // 共享周期可能来自抽屉或上次会话；后端不认这个值时显式回退 day（列表有 day），
    // 否则取首个可用周期。不要把脏值/末项当默认。
    if (!list.some((item) => item.key === interval.value)) {
      const fallback = list.find((item) => item.key === "day") ?? list[0];
      setKlineInterval(fallback.key);
    }
  } catch {
    // 周期选项是辅助数据：失败时静默沿用默认，不覆盖 barsHint/行情错误提示。
  }
}

/** 当前周期下看不到的 bars 缓存由 market store 按品种释放（见 onUnmounted/切品种）。 */
const chartMode = ref<"timeshare" | "kline">("kline");
const barsHint = ref<string | null>(null);
/** 图表几何换算暂停（KeepAlive 停用 / 页面隐藏）：KLineChart 据此取消 rAF 并停算坐标，
 *  恢复时补一次，避免隐藏期间 ResizeObserver 反复触发 convertToPixel。 */
const chartPaused = ref(false);

/** 详情页实时帧只处理「当前图表周期 + 分时依赖的 1m/5m」：其他周期切回时由 REST 加载，
 *  避免 8 个周期同时增量更新（夜盘每个周期都在推 md.bar）拖慢主线程。 */
function realtimeIntervals(): string[] {
  return [...new Set([interval.value, "1m", "5m"])];
}

const quote = computed(() => market.quotes[symbol.value] ?? null);
const instrument = computed(() => market.instruments.find((i) => i.symbol === symbol.value) ?? null);
const bars = computed(() => market.bars[`${symbol.value}@${interval.value}`] ?? []);
/** 末根 bar（可能来自 REST 历史或 SSE canonical）：来源徽标只读这一根。
 *  CTP-E：partial 不单独占用第二个徽标，由 BarSourceBadge 在同一徽标的
 *  note/tooltip 内说明（按周期给出「N 分钟数据不完整」），工具栏只保留一个来源徽标。 */
const lastBar = computed(() => bars.value[bars.value.length - 1] ?? null);
/** canonical 冲突/落盘跳过事件（本品种）：非阻塞提示，可关闭；切换品种重置。 */
const barEventNotice = computed(() => market.barEvents[symbol.value] ?? null);
const barEventOpen = ref(true);
watch(symbol, () => {
  barEventOpen.value = true;
});

/** 事件时间只做展示截断；非法值原样回显（不伪造时间）。 */
function shortEventTs(value: string): string {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(
    date.getMinutes(),
  )}:${pad(date.getSeconds())}`;
}

/** 分时数据：历史 1m bars 填充到订阅前 + 实时 tick 接续（F-72）。
 * ⚠️ 不能只画订阅后的 tick——夜盘 21:00 到页面打开前左侧会整段空白。
 * 交易日/夜盘归属规则在 lib/intraday.ts，与后端 today_closes 同源。
 */
const intraday = computed(() =>
  buildIntraday({
    symbol: symbol.value,
    bars1m: market.bars[`${symbol.value}@1m`] ?? [],
    bars5m: market.bars[`${symbol.value}@5m`] ?? [],
    ticks: market.tickSeries[symbol.value] ?? [],
    // 目标交易日以后端为准（盘前/休市会回退上一交易日），与列表 sparkline 同窗口。
    dayStart: instrument.value?.day_start ?? null,
  }),
);

/** 行情展示口径（F80-C2）：价格/涨跌幅/基准全部来自当前快照，不跨源、不回退历史。 */
const quotePrice = computed(() => quoteDisplayLast(quote.value));
const quotePct = computed(() => quoteChangePct(quote.value));
/** 头部统一门禁：行情不可展示（LIVE unavailable/无来源）时所有字段一律 `--`，
 *  禁止「价格 -- 但今开/成交量仍是旧值」的混排；缺失时不得用历史 bars 冒充今日。 */
const quoteVisible = computed(() => quotePriceVisible(quote.value));
const quoteOpen = computed(() => (quoteVisible.value ? num(quote.value?.open) : null));
const quoteHigh = computed(() => (quoteVisible.value ? num(quote.value?.high) : null));
const quoteLow = computed(() => (quoteVisible.value ? num(quote.value?.low) : null));
/** 涨跌基准 = 同源昨结算；不可展示/缺失均显示 `--`（INV-80-7，不回退昨收/日线）。 */
const quoteBaseValue = computed(() => (quoteVisible.value ? quoteBase(quote.value) : null));
const quoteVolume = computed(() => (quoteVisible.value ? num(quote.value?.volume) : null));
const quoteOpenInterest = computed(() =>
  quoteVisible.value ? num(quote.value?.open_interest) : null,
);

/** F80-C2：LIVE 行情不可执行 → 保护单/开仓入口阻断（OrderPanel 内部同一判定）。
 *  环境优先取行情响应（后端按 active 账号判定），缺失时用账号 effective_environment 兜底。 */
const environment = computed(() => tradeAccounts.active?.effective_environment ?? null);
const openBlockedReason = computed(() => liveOpenBlockedReason(quote.value, environment.value));

/** 该品种持仓（下单面板可平量用）：后端 positions 已柜台快照优先。 */
const positions = computed(() => account.positions);

// ---- S-07 成交标记 / 详情 ----------------------------------------------
/** 当前账号最近成交（limit 500）：按品种过滤后对齐到当前周期 bar。
 *  不带 start/end：后端把无时区时间当 UTC 解释，与 bars 的本地 naive 时间会错位。 */
const tradeRows = ref<TradeListItem[]>([]);
const tradeMarkerError = ref<string | null>(null);
const tradeDetailOpen = ref(false);
const tradeDetailId = ref<number | null>(null);
let _tradeSeq = 0;

/** 成交标记只需覆盖图表最大窗口（KLINE_WINDOW_MAX）；把全历史 bars 传进来会让
 *  每秒实时更新都做 20k × 成交数的对齐扫描，拖慢详情页。 */
const markerBars = computed(() => {
  const rows = bars.value;
  return rows.length > KLINE_WINDOW_MAX ? rows.slice(rows.length - KLINE_WINDOW_MAX) : rows;
});

// ---- B-5 换月事件标记 ---------------------------------------------------
/** 当前品种的换月事件（只读展示）。失败/无数据不阻断行情；切品种立即清空。 */
const rollEvents = ref<RollEvent[]>([]);
const rollEventError = ref<string | null>(null);
/** 契约里的 available/status 必须消费：区分“文件缺失/损坏”和“该品种无事件”，
 *  但不阻断行情主链路。OK 时保持静默。 */
const rollEventAvailable = ref<boolean | null>(null);
const rollEventStatus = ref<RollEventStatus | string | null>(null);
let _rollSeq = 0;

function _resetRollEvents() {
  _rollSeq += 1;
  rollEvents.value = [];
  rollEventError.value = null;
  rollEventAvailable.value = null;
  rollEventStatus.value = null;
}

/** 换月事件属于品种级数据，与 K 线周期无关；切周期只需重算 markers（computed），
 *  不要重复请求。迟到响应也不得覆盖新品种。 */
async function loadRollEvents() {
  const target = symbol.value;
  const seq = ++_rollSeq;
  try {
    const resp = await marketApi.rollEvents(target);
    if (seq !== _rollSeq || symbol.value !== target) return;
    rollEvents.value = resp.events ?? [];
    rollEventAvailable.value = resp.available;
    rollEventStatus.value = resp.status;
    rollEventError.value = null;
  } catch (e) {
    if (seq !== _rollSeq || symbol.value !== target) return;
    // 换月标记是辅助信息：提示失败并提供重试，不写入 barsHint/阻断行情。
    rollEvents.value = [];
    rollEventAvailable.value = null;
    rollEventStatus.value = null;
    rollEventError.value = errorText(e);
  }
}

/** status/available → 轻量提示；无事件也给一句，避免契约字段只定义不用。 */
const rollEventNotice = computed<{ text: string; warning: boolean } | null>(() => {
  const status = rollEventStatus.value;
  if (status === "ROLL_DATA_INVALID") {
    return { text: "换月事件文件损坏，暂时无法显示换月标记", warning: true };
  }
  if (status === "NO_ROLL_DATA") {
    return { text: "未找到换月事件数据，暂时无法显示换月标记", warning: true };
  }
  // 未知 status 但明确不可用：给通用不可用提示，避免静默吞掉。
  if (rollEventAvailable.value === false) {
    return { text: "换月事件暂不可用", warning: true };
  }
  if (status === "NO_EVENT_DATA") {
    return { text: "该品种暂无换月事件", warning: false };
  }
  return null;
});

/** 成交标记 + 换月标记合并；换月标记无 trade_pk，KLineChart 不会给它建点击热区。 */
const markers = computed<ChartMarker[]>(() => {
  const tradeMarkers = buildTradeMarkers(markerBars.value, tradeRows.value, symbol.value);
  const rollMarkers = buildRollMarkers(markerBars.value, rollEvents.value);
  if (rollMarkers.length === 0) return tradeMarkers;
  if (tradeMarkers.length === 0) return rollMarkers;
  return [...tradeMarkers, ...rollMarkers].sort(
    (a, b) => (Date.parse(a.ts) || 0) - (Date.parse(b.ts) || 0),
  );
});

/** 账号切换/重新激活：拉取前同步清空旧账号成交标记（含作废在途请求）。
 *  不能等新响应返回再覆盖——旧账号标记会在切换瞬间仍画在图上。 */
function _resetTradeMarkers() {
  _tradeSeq += 1;
  tradeRows.value = [];
  tradeMarkerError.value = null;
}

async function loadTradeMarkers() {
  const accountId = tradeAccounts.activeId;
  const rows = bars.value;
  if (readOnly.value || accountId === null || rows.length === 0) {
    _resetTradeMarkers();
    return;
  }
  const seq = ++_tradeSeq;
  try {
    const resp = await tradesApi.list({ account_id: accountId, limit: 500 });
    if (seq !== _tradeSeq) return;
    tradeRows.value = resp.trades.filter((trade) => trade.symbol === symbol.value);
    tradeMarkerError.value = null;
  } catch (e) {
    if (seq !== _tradeSeq) return;
    tradeRows.value = [];
    tradeMarkerError.value = errorText(e);
  }
}

function openTradeDetail(marker: ChartMarker) {
  if (typeof marker.trade_pk !== "number") return;
  tradeDetailId.value = marker.trade_pk;
  tradeDetailOpen.value = true;
}

// ---- S-05 保护单：工具栏入口 + K 线止损/止盈线拖线 ------------------------
const protectiveRows = ref<ProtectiveOrderView[]>([]);
const protectiveError = ref<string | null>(null);
const protectiveModalOpen = ref(false);
/** 拖线取消/越界/失败后递增：让 KLineChart 按真实价格重绘（回弹）。 */
const protectiveRevision = ref(0);
const dragConfirmOpen = ref(false);
const dragSubmitting = ref(false);
const dragError = ref<string | null>(null);
const dragPending = ref<{ row: ProtectiveOrderView; price: number } | null>(null);
let _protectiveSeq = 0;

async function loadProtectiveOrders() {
  const accountId = tradeAccounts.activeId;
  if (readOnly.value || accountId === null) {
    _protectiveSeq += 1;
    protectiveRows.value = [];
    protectiveError.value = null;
    return;
  }
  const seq = ++_protectiveSeq;
  try {
    // 保护线只关心仍在保护中的单：显式 status=ARMED，避免历史已结束单占用
    // limit=500 名额把仍在保护中的单挤出（持仓较多时保护线会凭空消失）。
    const resp = await protectiveOrdersApi.list({ account_id: accountId, status: "ARMED", limit: 500 });
    if (seq !== _protectiveSeq) return;
    protectiveRows.value = resp.protective_orders;
    protectiveError.value = null;
  } catch (e) {
    if (seq !== _protectiveSeq) return;
    protectiveRows.value = [];
    protectiveError.value = errorText(e);
  }
}

/** 当前合约、保护中且非旧 trailing 的保护单 → K 线止盈/止损线。
 *  editable 与保护单列表 canEditPrice 共用 canEditProtectivePrice：
 *  策略维护单（instance_id 非空）在图上同样只读，禁止拖动/二次确认/PATCH。 */
const protectiveLines = computed<ProtectiveLine[]>(() =>
  protectiveRows.value
    .filter(
      (row) =>
        row.status === "ARMED" &&
        row.contract === activeContract.value &&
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
      editable: canEditProtectivePrice(row),
    })),
);
const protectiveCount = computed(() => protectiveLines.value.length);
const tickSize = computed(() => {
  const value = Number(instrument.value?.tick_size ?? 0);
  return Number.isFinite(value) && value > 0 ? value : 0;
});

const dragSummary = computed(() => {
  const pending = dragPending.value;
  if (!pending) return "";
  const { row, price } = pending;
  const label = row.kind === "STOP_LOSS" ? "止损价" : "止盈价";
  const direction = row.position_direction === "LONG" ? "多头" : "空头";
  return `${row.contract} ${direction}${label}：${fmtPrice(row.trigger_price, tickSize.value)} → ${fmtPrice(price, tickSize.value)}（${fmt(row.quantity, 0)} 手）`;
});

function openProtectiveModal() {
  if (readOnly.value) {
    message.warning("正在只读查看他人账号，不能创建保护单；请先返回我的账号");
    return;
  }
  if (tradeAccounts.activeId === null) {
    message.warning("未激活交易账号，无法创建保护单");
    return;
  }
  // F80：按钮已禁用；这里兜底拦截程序化调用（实盘行情不可执行时保护单延后）。
  if (openBlockedReason.value) {
    message.warning(openBlockedReason.value);
    return;
  }
  protectiveModalOpen.value = true;
}

function onProtectiveCreated() {
  void loadProtectiveOrders();
}

/** 拖线松手：只读保护单直接回弹；tick 对齐 → 相对均价边界校验 → 二次确认（V23）。 */
function onProtectiveDrag(payload: ProtectiveDragPayload) {
  const row = protectiveRows.value.find((item) => item.id === payload.id);
  if (!row) return;
  // fail-closed：策略维护/旧 trailing/非 ARMED 一律不进入确认与 PATCH。
  // 图上的 lock 是 UX 层，父组件这一步才是请求前的最终闸门。
  if (!canEditProtectivePrice(row)) {
    protectiveRevision.value += 1;
    return;
  }
  if (!(tickSize.value > 0)) {
    message.error("合约元数据未加载，无法校验触发价");
    protectiveRevision.value += 1;
    return;
  }
  const price = alignToTick(payload.price, tickSize.value);
  const position = positionSummaryFor(positions.value, row.contract);
  const problem = validateTriggerPrice({
    direction: row.position_direction,
    kind: row.kind,
    price,
    avgPrice: position?.avg_price ?? null,
    tickSize: tickSize.value,
  });
  if (problem) {
    // 越界禁止确认：直接回弹到真实价格并说明原因
    message.error(problem);
    protectiveRevision.value += 1;
    return;
  }
  dragPending.value = { row, price };
  dragError.value = null;
  dragConfirmOpen.value = true;
}

async function confirmProtectiveDrag() {
  const pending = dragPending.value;
  if (!pending || dragSubmitting.value) return;
  // 二次确认期间列表可能刷新（例如策略接管该单）：提交前再判定一次。
  if (!canEditProtectivePrice(pending.row)) {
    dragConfirmOpen.value = false;
    dragPending.value = null;
    protectiveRevision.value += 1;
    return;
  }
  // 账号切换后旧账号的 PATCH 响应不得写回新账号列表/弹窗。
  const accountId = tradeAccounts.activeId;
  dragSubmitting.value = true;
  dragError.value = null;
  try {
    // C08：成功立即读回新值（用响应替换本地行，再刷新兜底）
    const updated = await protectiveOrdersApi.update(pending.row.id, {
      trigger_price: String(pending.price),
    });
    if (tradeAccounts.activeId !== accountId) return;
    protectiveRows.value = protectiveRows.value.map((row) =>
      row.id === updated.id ? updated : row,
    );
    message.success(`${pending.row.kind === "STOP_LOSS" ? "止损价" : "止盈价"}已更新`);
    dragConfirmOpen.value = false;
    dragPending.value = null;
    await loadProtectiveOrders();
  } catch (e) {
    if (tradeAccounts.activeId !== accountId) return;
    // 失败保留旧值：PATCH 未生效，重绘回 props 中的真实价格
    dragError.value = `未生效：${errorText(e)}`;
    protectiveRevision.value += 1;
  } finally {
    dragSubmitting.value = false;
  }
}

function cancelProtectiveDrag() {
  dragConfirmOpen.value = false;
  dragPending.value = null;
  protectiveRevision.value += 1;
}

/** 账号切换：关闭保护单弹窗/拖线确认框，清空待确认价格与旧账号错误。 */
function _resetProtectiveOnAccountChange() {
  protectiveModalOpen.value = false;
  dragConfirmOpen.value = false;
  dragPending.value = null;
  dragError.value = null;
  protectiveRows.value = [];
  protectiveError.value = null;
}

const noActiveAccount = computed(
  () => !readOnly.value && tradeAccounts.loaded && tradeAccounts.activeId === null,
);
const accountError = computed(() => account.error);
/** 用户关闭持仓错误提示后保持关闭；再次失败（error 重新写入）时自动恢复显示。 */
const accountErrorDismissed = ref(false);
watch(accountError, (value) => {
  if (value) accountErrorDismissed.value = false;
});

async function retryAccount() {
  await tradeAccounts.load();
  await account.refresh();
  await loadProtectiveOrders();
}

/** 当前品种实际持仓合约（数量>0，按持仓量降序）：平仓只打这些合约（F-03）。
 *  行情主力在换月时可能已切到新合约，不能拿来覆盖持仓合约。 */
const closeContracts = computed(() => heldContractsOf(positions.value, symbol.value));

/** 当前真实合约：优先行情快照 contract，其次品种当前持仓，最后回退 2701。 */
const activeContract = computed(() => {
  const quoted = normalizeContract(quote.value?.contract);
  if (quoted) return quoted;
  const held = positions.value.find((p) => p.symbol === symbol.value && Number(p.quantity) > 0);
  if (held) return normalizeContract(held.contract) ?? held.contract;
  return `${instrument.value?.symbol ?? symbol.value}2701`;
});

/** 持仓成本线数据：当前品种的持仓 → K 线图绘制（开仓均价 + 手数 + 方向）。 */
const positionLines = computed(() =>
  positions.value
    .filter((p) => p.symbol === symbol.value && Number(p.quantity) > 0)
    .map((p) => ({
      contract: p.contract,
      avg_price: Number(p.avg_price ?? 0),
      volume: Number(p.quantity),
      direction: p.direction === "LONG" ? ("long" as const) : ("short" as const),
    })),
);

// ---- F80-C1 CTP 手动查看（MANUAL_VIEW）短租 -----------------------------
/** 打开/切品种后按 active 账号登记 CTP 行情订阅，停留期间每 30s 续租；
 *  离开/切品种/切账号即停止续租，后端 TTL 60s 后自然退订。
 *
 *  纪律：订阅只是行情增强能力——请求失败只影响状态徽标，绝不写入
 *  barsHint/account.error 或阻断报价/K 线（TQ-only 页面不能因 CTP 失败变白屏）；
 *  owner 只读/无 active 账号不注册；状态文案不得宣称“实时”。 */
const manualViewState = ref<ManualViewState>("idle");
const manualViewReason = ref<string | null>(null);
const manualViewDisplay = computed(() =>
  manualViewBadge(manualViewState.value, manualViewReason.value),
);
let _manualViewTimer: number | null = null;
let _manualViewSeq = 0;

/** 停止续租并清空状态；在途响应由序号作废。 */
function stopManualView() {
  _manualViewSeq += 1;
  if (_manualViewTimer !== null) {
    window.clearInterval(_manualViewTimer);
    _manualViewTimer = null;
  }
  manualViewState.value = "idle";
  manualViewReason.value = null;
}

async function _sendManualView() {
  const accountId = tradeAccounts.activeId;
  const targetSymbol = symbol.value;
  if (readOnly.value || accountId === null) return;
  const seq = ++_manualViewSeq;
  try {
    const raw = await marketApi.manualView({ account_id: accountId, symbol: targetSymbol });
    // 切品种/切账号/离开页面后迟到的响应不得改写新上下文状态。
    if (seq !== _manualViewSeq) return;
    if (tradeAccounts.activeId !== accountId || symbol.value !== targetSymbol) return;
    const parsed = parseManualViewResult(raw);
    manualViewState.value = parsed.state;
    manualViewReason.value = parsed.reason;
  } catch (e) {
    if (seq !== _manualViewSeq) return;
    // 只更新订阅状态，不触碰行情错误；下一轮续租会继续尝试。
    manualViewState.value = "error";
    manualViewReason.value = errorText(e);
  }
}

/** 注册并启动续租；调用前会先停掉旧品种/旧账号的定时器。 */
function startManualView() {
  stopManualView();
  if (readOnly.value || tradeAccounts.activeId === null) return;
  manualViewState.value = "pending";
  void _sendManualView();
  _manualViewTimer = window.setInterval(() => void _sendManualView(), MANUAL_VIEW_RENEW_MS);
}

/** 只有当前请求（非被丢弃的旧响应）才允许改写空态提示。 */
function applyBarsHint(result: Awaited<ReturnType<typeof market.loadBars>>) {
  if (result === null) return;
  barsHint.value = result.bars.length === 0 ? (result.hint ?? "暂无数据") : null;
}

async function _load() {
  const target = symbol.value;
  await tradeAccounts.load();
  if (!_isLive() || symbol.value !== target) return;
  await Promise.all([market.refreshQuote(target), account.refresh()]);
  if (!_isLive() || symbol.value !== target) return;
  if (instrument.value === null) await market.loadInstruments();
  if (!_isLive() || symbol.value !== target) return;
  const result = await market.loadBars(target, interval.value);
  // 1m 一并加载：分时图无实时 tick 时的回退数据源（量副图需逐分钟粒度，
  // 只有 5m 时量柱会 5 分钟一根）
  if (!_isLive() || symbol.value !== target) return;
  if (interval.value !== "1m") await market.loadBars(target, "1m");
  applyBarsHint(result);
  void loadRollEvents();
  await loadProtectiveOrders();
  await loadTradeMarkers();
}

// ---- KeepAlive / 页面可见性生命周期 -------------------------------------
/** 生命周期标记：
 *  - `_disposed`：真卸载（KeepAlive 淘汰/整页卸载），最终 stop + releaseSymbol；
 *  - `_active`：详情页当前是否在路由中可见（activated/deactivated）。
 *  KeepAlive 下离开详情只是 deactivate：保留 bars/K 线 DOM 与 canvas，但必须停
 *  `watchSymbol`（含 store 内 10s 兜底轮询）、MANUAL_VIEW 续租和图表 rAF/几何换算。
 *  deactivated 期间任何 watch 回调都不得建订阅/续租，统一等 `_activate` 恢复。 */
let _disposed = false;
let _active = false;
/** 图表暂停原因：KeepAlive 停用 / 页面隐藏；任一为 true 即暂停几何换算。 */
let _pausedByLifecycle = false;
let _pausedByVisibility = false;

function _isLive(): boolean {
  return _active && !_disposed;
}

function _syncChartPaused() {
  chartPaused.value = _pausedByLifecycle || _pausedByVisibility;
}

/** 以当前 document 可见性重置暂停标志：deactivated 期间错过 visible 事件时，
 *  重新激活仍能正确恢复（否则后台导航后返回详情图表永久停在 paused）。 */
function _syncVisibilityPaused() {
  _pausedByVisibility = typeof document !== "undefined" && document.hidden === true;
}

/** 按需补 bars：deactivated 期间 store 可能因换品种/账号清理/LRU 释放了当前 key。
 *  bars 仍在（常驻缓存）时直接跳过，避免返回详情时白重载、丢掉 K 线窗口。 */
async function _ensureBars() {
  const target = symbol.value;
  const current = interval.value;
  if ((market.bars[`${target}@${current}`] ?? []).length === 0) {
    const result = await market.loadBars(target, current);
    if (!_isLive() || symbol.value !== target || interval.value !== current) return;
    applyBarsHint(result);
  }
  if (current !== "1m" && (market.bars[`${target}@1m`] ?? []).length === 0) {
    await market.loadBars(target, "1m");
  }
}

/** 激活（首次挂载后 / 从列表返回）：恢复实时订阅、MANUAL_VIEW 续租与缺失数据。 */
function _activate() {
  if (_disposed || _active) return;
  _active = true;
  _pausedByLifecycle = false;
  _syncVisibilityPaused();
  _syncChartPaused();
  // watchSymbol 内部同时重建 10s 兜底轮询；切周期白名单按当前周期恢复。
  market.watchSymbol(symbol.value, realtimeIntervals());
  market.setWatchIntervals(realtimeIntervals());
  // MANUAL_VIEW 是账号级短租：离开时已停续租，返回后重新登记。
  startManualView();
  // 停用期间行情可能过期：补一次快照；bars 仍在时不重载（保留 DOM/窗口）。
  void market.refreshQuote(symbol.value);
  if (instrument.value === null) void market.loadInstruments();
  // 停用期间账号可能已切换：拉取前先清掉旧账号标记，bars 就绪后再按当前账号重取。
  _resetTradeMarkers();
  void _ensureBars().then(() => {
    if (!_isLive()) return;
    void loadTradeMarkers();
    void loadRollEvents();
  });
  void loadProtectiveOrders();
}

/** 停用（deactivated）：先强制 flush 已入队 final/末根再停订阅，避免 final 被清队列丢弃。 */
function _deactivate() {
  if (!_active) return;
  _active = false;
  _pausedByLifecycle = true;
  _syncChartPaused();
  // stopWatch 会清空实时队列：force flush 忽略 8ms/200 帧预算，一次性应用全部
  // final + 末根（forming 已在上游合并），保证连续多根 final 一根都不丢。
  market.flushRealtime(true);
  market.stopWatch();
  // 离开详情立即停 MANUAL_VIEW 续租；后端 TTL 60s 后自动退订。
  stopManualView();
}

/** 页面隐藏：暂停图表几何换算/rAF（store 的实时 flush 仍有 100ms 兜底，final 不丢）；
 *  恢复可见时解除暂停并补一次报价（KLineChart 在 paused=false 时补算一次坐标）。 */
function _onVisibilityChange() {
  if (!_isLive()) return;
  if (document.hidden) {
    if (_pausedByVisibility) return;
    _pausedByVisibility = true;
    _syncChartPaused();
    return;
  }
  if (!_pausedByVisibility) return;
  _pausedByVisibility = false;
  _syncChartPaused();
  void market.refreshQuote(symbol.value);
}

watch(interval, async () => {
  // deactivated 期间切周期由 _activate 的 setWatchIntervals 收口，不在此建订阅。
  if (!_isLive()) return;
  // 切周期只调整实时帧白名单，不重建 SSE（其他周期帧直接丢弃，切回时 REST 加载）。
  market.setWatchIntervals(realtimeIntervals());
  const target = symbol.value;
  const current = interval.value;
  const result = await market.loadBars(target, current);
  if (!_isLive() || symbol.value !== target || interval.value !== current) return;
  applyBarsHint(result);
  // 换月事件与周期无关：切周期只让 markers computed 按新 bars 重新对齐，不重复请求。
  await loadTradeMarkers();
});
watch(symbol, (next, prev) => {
  // 旧品种的 bars 不再使用：立即释放，避免多品种 × 多周期常驻内存。
  if (prev && prev !== next) market.releaseSymbol(prev);
  // 换月事件属于品种级数据：切换瞬间清空旧品种标记，新响应由 _load 触发。
  _resetRollEvents();
  tradeDetailOpen.value = false;
  tradeDetailId.value = null;
  // 非活动（从列表进入新品种，activated 尚未触发）：不建订阅，等 _activate 统一恢复。
  if (!_isLive()) return;
  market.watchSymbol(next, realtimeIntervals());
  // 旧品种立即停止续租（TTL 到期后后端退订），新品种按当前账号重新登记。
  startManualView();
  void _load();
});

// 切换账号 → 成交标记重取。刻意不监听 bars：实时 forming 每秒更新末根，
// 若跟着重取 500 条成交会变成每秒一次 API 风暴；换周期/品种由 _load 显式重取。
watch(
  () => tradeAccounts.activeId,
  () => {
    // 即使 deactivated 也要清空：旧账号标记不得留存到返回详情时。
    _resetTradeMarkers();
    if (!_isLive()) return;
    void loadTradeMarkers();
  },
);
// 切换账号 → 保护单列表必须跟随；关闭弹窗并丢弃旧账号待确认价格/错误（U4）。
// 行情 store 已同步清空旧账号的 quotes/tickSeries，这里立即拉新账号当前品种，
// 避免等 10s 兜底轮询；旧账号在途响应由 store epoch 丢弃。
watch(
  () => tradeAccounts.activeId,
  () => {
    if (!_isLive()) return;
    _resetProtectiveOnAccountChange();
    void loadProtectiveOrders();
    void market.refreshQuote(symbol.value);
    // MANUAL_VIEW 是账号级短租：切账号必须先停旧账号续租，再用新账号登记。
    startManualView();
  },
);

watch(
  () => ownerScope.ownerId,
  () => onAccountChanged(),
);

function onAccountChanged() {
  tradeDetailOpen.value = false;
  tradeDetailId.value = null;
  _resetProtectiveOnAccountChange();
  // 账号切换必须先同步清掉旧账号成交标记（含作废在途请求），再决定是否重取。
  _resetTradeMarkers();
  // deactivated 时只重置本地状态，不建订阅/请求；返回详情由 _activate 补。
  if (!_isLive()) return;
  void account.refresh();
  void loadProtectiveOrders();
  void loadTradeMarkers();
  // owner 切到他人时 readOnly=true，start 内部会直接停止续租。
  startManualView();
}

onMounted(() => {
  _disposed = false;
  window.addEventListener("trade-account-changed", onAccountChanged);
  document.addEventListener("visibilitychange", _onVisibilityChange);
  void loadPeriods();
  // 首次挂载即视为活动；随后的 onActivated 因 _active=true 幂等跳过，不重复建 SSE。
  _active = true;
  _pausedByLifecycle = false;
  _syncVisibilityPaused();
  _syncChartPaused();
  market.watchSymbol(symbol.value, realtimeIntervals());
  startManualView();
  void _load();
});
onActivated(_activate);
onDeactivated(_deactivate);
onUnmounted(() => {
  _disposed = true;
  _active = false;
  document.removeEventListener("visibilitychange", _onVisibilityChange);
  window.removeEventListener("trade-account-changed", onAccountChanged);
  // 真卸载前同样强制 flush：stopWatch 会清空队列，必须先把 final/末根写进 bars。
  market.flushRealtime(true);
  market.stopWatch();
  // 离开详情页立即停止 MANUAL_VIEW 续租；后端 TTL 60s 后自动退订。
  stopManualView();
  // 真卸载才释放该品种 K 线缓存；deactivated 保留 bars/K 线 DOM 供返回复用。
  market.releaseSymbol(symbol.value);
});
</script>

<template>
  <div class="symbol-page">
    <!-- 行情头部 -->
    <div class="quote-header">
      <div class="qh-left">
        <span class="qh-name">{{ instrument?.name ?? symbol }}</span>
        <n-tag size="small" :bordered="false" type="info">{{ instrument?.exchange ?? "--" }}</n-tag>
        <span class="qh-symbol num text-tertiary">{{ symbol }}</span>
        <QuoteSourceBadge :quote="quote" />
        <!-- F80-C1：CTP 手动查看订阅状态；只说明订阅登记/权限，不代表实时行情 -->
        <n-tag
          v-if="manualViewDisplay"
          size="tiny"
          :bordered="false"
          :type="manualViewDisplay.type"
          :title="manualViewDisplay.note ?? undefined"
          data-testid="manual-view-status"
        >
          {{ manualViewDisplay.label }}
        </n-tag>
      </div>
      <div class="qh-price num" :class="changeClass(quotePct)" data-testid="quote-price">
        {{ fmt(quotePrice) }}
        <span class="qh-pct" data-testid="quote-change-pct">{{ fmtPct(quotePct) }}</span>
      </div>
      <div class="qh-stats num text-secondary">
        <span data-testid="quote-open">今开 {{ fmt(quoteOpen) }}</span>
        <span data-testid="quote-high">最高 {{ fmt(quoteHigh) }}</span>
        <span data-testid="quote-low">最低 {{ fmt(quoteLow) }}</span>
        <span data-testid="quote-base">昨结算 {{ fmt(quoteBaseValue) }}</span>
        <span data-testid="quote-volume">成交量 {{ fmt(quoteVolume, 0) }}</span>
        <span data-testid="quote-open-interest">持仓 {{ fmt(quoteOpenInterest, 0) }}</span>
      </div>
    </div>

    <!-- W3-01/W3-03：账号上下文与数据错误 -->
    <n-alert v-if="noActiveAccount" type="warning" data-testid="no-active-account">
      <div class="guide-row">
        <span>未激活交易账号——可查看行情，但无法下单/平仓。</span>
        <n-button size="tiny" type="primary" tertiary @click="$router.push('/accounts')">前往交易账号页</n-button>
      </div>
    </n-alert>
    <n-alert
      v-else-if="accountError && !accountErrorDismissed"
      type="error"
      closable
      data-testid="account-error"
      @close="accountErrorDismissed = true"
    >
      <div class="guide-row">
        <span>持仓数据加载失败：{{ errorText(accountError) }}</span>
        <n-button size="tiny" type="primary" tertiary data-testid="account-retry" @click="retryAccount">重试</n-button>
      </div>
    </n-alert>

    <div class="symbol-grid">
      <!-- 图表区 -->
      <div class="chart-card">
        <div class="chart-toolbar">
          <div class="mode-switch">
            <button :class="{ active: chartMode === 'timeshare' }" @click="chartMode = 'timeshare'">分时</button>
            <button :class="{ active: chartMode === 'kline' }" @click="chartMode = 'kline'">K线</button>
          </div>
          <div v-if="chartMode === 'kline'" class="period-chips">
            <button
              v-for="p in periods"
              :key="p.key"
              :class="{ active: interval === p.key }"
              :data-testid="`symbol-interval-${p.key}`"
              @click="setKlineInterval(p.key)"
            >
              {{ intervalLabel(p) }}
            </button>
          </div>
          <div class="toolbar-actions">
            <BarSourceBadge
              v-if="chartMode === 'kline'"
              :row="lastBar"
              :environment="environment"
              :interval="interval"
            />
            <span v-if="protectiveCount > 0" class="toolbar-note num">保护中 {{ protectiveCount }}</span>
            <n-button
              size="tiny"
              data-testid="protective-entry"
              :disabled="readOnly || tradeAccounts.activeId === null || !!openBlockedReason"
              :title="
                readOnly
                  ? '只读查看他人账号，不能创建保护单'
                  : tradeAccounts.activeId === null
                    ? '未激活交易账号'
                    : (openBlockedReason ?? '为当前持仓创建止损/止盈保护单')
              "
              @click="openProtectiveModal"
            >
              保护单
            </n-button>
          </div>
        </div>

        <!-- CTP-E：canonical 冲突/落盘跳过只做详情页非阻塞提示，不新增轮询 -->
        <n-alert
          v-if="chartMode === 'kline' && barEventNotice && barEventOpen"
          type="warning"
          :bordered="false"
          closable
          class="chart-event-hint"
          data-testid="bar-event-hint"
          @close="barEventOpen = false"
        >
          {{ barEventNotice.text }}
          <span class="text-tertiary">
            （{{ barEventNotice.symbol }}
            <template v-if="barEventNotice.interval"> · {{ barEventNotice.interval }}</template>
            <template v-if="barEventNotice.ts"> · {{ shortEventTs(barEventNotice.ts) }}</template>）
          </span>
        </n-alert>

        <TimeShareChart
          v-if="chartMode === 'timeshare'"
          :points="intraday.points"
          :day-start="intraday.dayStart"
          :prev-close="quoteBaseValue"
          :symbol="symbol"
          :bars-points="intraday.barsPoints"
          :tick-points="intraday.tickPoints"
        />
        <template v-else>
          <div v-if="tradeMarkerError" class="chart-mark-error" data-testid="chart-marker-error">
            <span>成交标记加载失败：{{ tradeMarkerError }}</span>
            <n-button size="tiny" tertiary type="primary" data-testid="chart-marker-retry" @click="loadTradeMarkers">
              重试
            </n-button>
          </div>
          <div v-if="rollEventError" class="chart-mark-error" data-testid="roll-events-error">
            <span>换月标记加载失败：{{ rollEventError }}</span>
            <n-button size="tiny" tertiary type="primary" data-testid="roll-events-retry" @click="loadRollEvents">
              重试
            </n-button>
          </div>
          <!-- 换月事件是辅助信息：文件缺失/损坏/无事件只做轻量提示，不阻断行情。 -->
          <div
            v-if="!rollEventError && rollEventNotice"
            class="chart-mark-note"
            :class="{ 'chart-mark-note-warn': rollEventNotice.warning }"
            data-testid="roll-events-note"
          >
            {{ rollEventNotice.text }}
          </div>
          <div v-if="protectiveError" class="chart-mark-error" data-testid="protective-lines-error">
            <span>保护单加载失败：{{ protectiveError }}</span>
            <n-button size="tiny" tertiary type="primary" data-testid="protective-lines-retry" @click="loadProtectiveOrders">
              重试
            </n-button>
          </div>
          <KLineChart
            v-if="bars.length > 0"
            :bars="bars"
            :symbol="symbol"
            :interval="interval"
            :positions="positionLines"
            :markers="markers"
            :protective-lines="protectiveLines"
            :protective-revision="protectiveRevision"
            :paused="chartPaused"
            @marker-click="openTradeDetail"
            @protective-drag="onProtectiveDrag"
          />
          <div v-else class="chart-empty text-tertiary">
            {{ barsHint ?? "加载中…" }}
          </div>
        </template>
      </div>

      <!-- 右侧：五档 + 下单 -->
      <div class="side-rail">
        <div class="rail-card">
          <div class="rail-title">五档盘口</div>
          <OrderBook :quote="quote" />
        </div>
        <n-alert
          v-if="readOnly"
          type="info"
          :bordered="false"
          data-testid="symbol-owner-readonly"
          style="margin-bottom: 10px"
        >
          正在查看 {{ ownerScope.ownerName ?? "他人账号" }}（只读）：交易操作已禁用，请先返回我的账号。
        </n-alert>
        <OrderPanel
          v-else
          :key="tradeAccounts.activeId ?? 'none'"
          :contract="activeContract"
          :quote="quote"
          :positions="positions"
          :close-contracts="closeContracts"
          :account-id="tradeAccounts.activeId"
          :position-source="account.positionSource"
          :broker-ok="account.brokerOk"
          :broker-checked-at="account.brokerCheckedAt"
          :positions-loading="account.loading"
          :positions-error="account.error"
          :environment="environment"
          compact
          @close-submitted="account.refreshAfterClose"
        />
      </div>
    </div>

    <!-- S-07：K 线买卖点与总览成交动态共用同一成交详情 -->
    <TradeDetailModal v-model:show="tradeDetailOpen" :trade-id="tradeDetailId" />

    <!-- S-05：保护单弹窗只做表单（K 线拖线在本页完成）；不显示账号名 -->
    <ProtectiveOrderModal
      v-model:show="protectiveModalOpen"
      :account-id="tradeAccounts.activeId"
      :positions="positions"
      :instruments="market.instruments"
      :default-symbol="symbol"
      :default-contract="activeContract"
      @created="onProtectiveCreated"
    />
    <!-- S-05：拖线松手二次确认（对象 + 动作 + 旧价→新价） -->
    <OrderConfirmModal
      v-model:show="dragConfirmOpen"
      title="确认更新触发价"
      :summary="dragSummary"
      :submitting="dragSubmitting"
      :error="dragError"
      positive-text="确认更新"
      test-id="protective-drag-confirm"
      @confirm="confirmProtectiveDrag"
      @cancel="cancelProtectiveDrag"
      @dismiss-error="dragError = null"
    />
  </div>
</template>

<style scoped>
.symbol-page {
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.guide-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
.quote-header {
  display: flex;
  align-items: baseline;
  gap: 16px;
  flex-wrap: wrap;
  background: var(--bg-surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  padding: 12px 16px;
}
.qh-left {
  display: flex;
  align-items: center;
  gap: 8px;
}
.qh-name {
  font-size: 16px;
  font-weight: 600;
}
.qh-symbol {
  font-size: 12px;
}
.qh-price {
  font-size: 26px;
  font-weight: 700;
}
.qh-pct {
  font-size: 14px;
  margin-left: 6px;
}
.qh-stats {
  display: flex;
  gap: 16px;
  font-size: 12px;
  flex-wrap: wrap;
}
.symbol-grid {
  display: grid;
  grid-template-columns: minmax(0, 1fr) var(--col-rail);
  gap: var(--page-gap);
  /* 拉伸到行高（= 较高的 side-rail）：图表卡与右侧买卖卡底部对齐；
     卡内图表再用 flex:1 填满剩余高度（见 KLineChart/TimeShareChart）。 */
  align-items: stretch;
}
.chart-card {
  display: flex;
  flex-direction: column;
  background: var(--bg-surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  padding: 12px;
  min-height: 540px;
}
.chart-toolbar {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
  row-gap: 8px;
  margin-bottom: 10px;
}
.mode-switch,
.period-chips {
  display: flex;
  gap: 4px;
  flex-wrap: wrap;
}
.toolbar-actions {
  margin-left: auto;
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 8px;
  flex-wrap: wrap;
  min-width: 0;
}
.toolbar-note {
  font-size: 11px;
  color: var(--text-tertiary);
}
.mode-switch button,
.period-chips button {
  padding: 3px 10px;
  font-size: 12px;
  background: var(--bg-surface-2);
  color: var(--text-secondary);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  cursor: pointer;
  transition: var(--transition);
}
.mode-switch button.active,
.period-chips button.active {
  background: var(--accent-soft);
  border-color: var(--accent);
  color: var(--accent);
}
.chart-empty {
  display: flex;
  align-items: center;
  justify-content: center;
  height: 460px;
  font-size: 13px;
}
.chart-event-hint {
  margin-bottom: 8px;
  font-size: 12px;
}
.chart-mark-error {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 8px;
  padding: 6px 10px;
  font-size: 12px;
  color: var(--text-down);
  background: var(--bg-surface-2);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
}
.chart-mark-note {
  margin-bottom: 8px;
  font-size: 12px;
  color: var(--text-tertiary);
}
.chart-mark-note-warn {
  color: var(--warn);
}
.side-rail {
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.rail-card {
  background: var(--bg-surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  padding: 12px;
}
.rail-title {
  font-size: 13px;
  font-weight: 600;
  margin-bottom: 8px;
}
@media (max-width: 1100px) {
  .symbol-grid {
    grid-template-columns: minmax(0, 1fr);
  }
}
/* CTP-E 工具栏窄屏：来源徽标 note 在 ≤900 收起（信息保留在 tag tooltip），
   ≤760 时工具栏动作整行换行，来源徽标/保护中计数/保护单按钮互不挤压。 */
@media (max-width: 900px) {
  .chart-toolbar {
    align-items: flex-start;
  }
  .toolbar-actions {
    margin-left: 0;
    width: 100%;
    justify-content: flex-start;
  }
  .toolbar-actions :deep(.bs-note) {
    display: none;
  }
}
@media (max-width: 760px) {
  .chart-toolbar {
    gap: 8px;
  }
  .toolbar-actions > * {
    flex: 0 0 auto;
  }
  .toolbar-note {
    white-space: nowrap;
  }
}
</style>
