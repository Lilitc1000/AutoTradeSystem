<script lang="ts">
/** 行情列表缓存（模块作用域，跨组件挂载复用）。
 *
 * 背景：App 对 MarketView 启用 KeepAlive，正常的「列表↔详情」往返不会重建实例；
 * 但 KeepAlive 淘汰/整页卸载后重新进入仍会新建实例。缓存放在模块级：
 *  - tickSeries 由 store 保留（离开列表 60s 内不清）；
 *  - 卡片模型 / sparkline 引用缓存由本模块持有，重新挂载直接命中，
 *    未变化卡片的 SVG path 不会重算；
 *  - 卸载后 60s 内仍无人回到列表则释放，避免缓存常驻内存。
 */
import {
  clearMarketListCaches,
  createMarketListCaches,
  MARKET_LIST_CACHE_IDLE_MS,
} from "../../lib/market_list_cache";

/** sparkline 独立刷新周期：价格文本随 250ms 批量窗口更新，走势降频到 1s，
 *  避免 86 条 SVG path 每秒重算多次。静市（全 closed/unavailable）降为 5s，
 *  常量与判定见 `lib/market_cadence.ts`。 */

const _listCaches = createMarketListCaches();
let _listCacheIdleTimer: number | null = null;

function _cancelListCacheIdleCleanup(): void {
  if (_listCacheIdleTimer !== null) {
    window.clearTimeout(_listCacheIdleTimer);
    _listCacheIdleTimer = null;
  }
}

function _scheduleListCacheIdleCleanup(): void {
  _cancelListCacheIdleCleanup();
  _listCacheIdleTimer = window.setTimeout(() => {
    _listCacheIdleTimer = null;
    clearMarketListCaches(_listCaches);
  }, MARKET_LIST_CACHE_IDLE_MS);
}
</script>

<script setup lang="ts">
/** 行情中心列表（P1）：全部主力合约 + 搜索 + 走势预览，点击进详情页。 */
import {
  computed,
  nextTick,
  onActivated,
  onDeactivated,
  onMounted,
  onUnmounted,
  ref,
  shallowRef,
  watch,
} from "vue";
import { useRouter } from "vue-router";
import { NAlert, NButton, NInput, NSkeleton, NTag } from "naive-ui";
import { useMarketStore } from "../../stores/market";
import { useTradeAccountsStore } from "../../stores/tradeAccounts";
import Sparkline from "../../components/Sparkline.vue";
import QuoteSourceBadge from "../../components/QuoteSourceBadge.vue";
import { changeClass, fmt, fmtPct } from "../../lib/format";
import type { ListSparkline } from "../../lib/list_sparkline";
import {
  buildMarketCards,
  buildSparkMap,
  pruneMarketListCaches,
  type MarketCardModel,
} from "../../lib/market_list_cache";
import { CATEGORY_ORDER, categoryOf, type Category } from "../../lib/product_categories";
import { prefetchSymbolViewWhenIdle } from "../../lib/route_prefetch";
import {
  isQuietMarket,
  LIST_POLL_MS,
  LIST_POLL_QUIET_MS,
  LIST_SPARK_MS,
  LIST_SPARK_QUIET_MS,
  TRADING_DAY_CHECK_MS,
} from "../../lib/market_cadence";
import { tradingDaySignature } from "../../lib/trading_sessions";

const market = useMarketStore();
const tradeAccounts = useTradeAccountsStore();
const router = useRouter();
const keyword = ref("");

/** KeepAlive include 按组件 name 匹配（路由 name 是 "market"，不能用路由名）。 */
defineOptions({ name: "MarketView" });

let _quotePoll: number | null = null;
let _dayCheckTimer: number | null = null;

/** 列表页实时订阅：只订阅单频道 `md.quotes.batch`（后端汇总全品种），SSE 连接数恒为 1。
 *  store 按 250ms 合并批量帧并跳过内容未变化的品种；5s 批量 REST 轮询仍保留作断线兜底。 */
function subscribeQuotes() {
  // deactivated 期间不得建订阅（账号切换等 watch 可能晚到）。
  if (!_isLive()) return;
  market.watchQuotes(market.instruments.map((item) => item.symbol));
}

/** 批量刷新行情快照（兜底）：一次请求覆盖全部品种（读 Redis 快照，开销极小）。 */
function pollQuotes() {
  if (!_isLive()) return;
  const syms = market.instruments.map((i) => i.symbol);
  if (syms.length > 0) void market.loadQuotes(syms);
}

/** 首次加载/重试：拉快照并建批量行情订阅。 */
function refreshList() {
  pollQuotes();
  subscribeQuotes();
}

/** 交易日巡检：长驻页面（KeepAlive/后台标签页）跨日后，`instruments` 快照里的
 *  `today_closes/today_ts` 仍是上一交易日，sparkline 会一直是旧日走势。
 *  每 60s 用 `tradingDaySignature`（品种 + 各自交易日）比对，变化才重拉品种与走势；
 *  不重建 SSE（批量订阅还活着），也不重建卡片节点。
 *
 *  ❌ 不要用自然日零点判断：夜盘 21:00 才切下一交易日（20:00–20:59 仍属当天）。
 *  ❌ 不要每周期调 `loadInstruments`：只有签名变化才请求，失败静默等下次巡检。 */
let _daySignature: string | null = null;
let _dayRefreshPending = false;

function _syncTradingDaySignature() {
  _daySignature = market.instruments.length > 0
    ? tradingDaySignature(market.instruments.map((item) => item.symbol))
    : null;
}

/** 重拉品种（`today_*` 随新交易日更新）。失败不更新签名，下个 60s 巡检自动重试。 */
function _refreshForNewTradingDay() {
  if (_dayRefreshPending) return;
  _dayRefreshPending = true;
  void market.loadInstruments().then(() => {
    _dayRefreshPending = false;
    if (!_isLive()) return;
    // loadInstruments 只记录 error 不抛：失败保留旧签名，下个巡检再试。
    if (market.error) return;
    _syncTradingDaySignature();
    refreshSparks();
    pollQuotes();
  });
}

function _checkTradingDay() {
  if (!_isLive() || _hiddenPaused || market.instruments.length === 0) return;
  const next = tradingDaySignature(market.instruments.map((item) => item.symbol));
  if (_daySignature === null) {
    // 首屏/首次进入：只记录基线，不额外请求（数据刚拉过）。
    _daySignature = next;
    return;
  }
  if (next === _daySignature) return;
  _refreshForNewTradingDay();
}

/** 账号切换：store 已关闭并按新账号重建批量订阅（_resetForAccountChange），
 *  页面只补一次快照，避免重复建连。旧账号在途响应由 store epoch 丢弃。
 *  deactivated 期间切换账号不发请求，等返回列表由 _activate 补一次。 */
watch(() => tradeAccounts.activeId, () => {
  if (!_isLive()) return;
  pollQuotes();
});

/** 列表 sparkline 数据：历史 today_closes + 实时 tickSeries 合并（纯函数 + 按品种缓存）。
 *  ⚠️ 不得再直接读 item.today_closes——那是 5m 静态快照，盘中不会随 tick 更新。
 *
 *  这里刻意用 shallowRef + 手动刷新，而不是 computed 读 tickSeries：
 *  tickSeries 每个 tick 都会原地更新（同分钟替换点），computed 会被 86 条路径重算
 *  拖住。走势按 1s 统一起伏一次即可，价格文本仍随 store 的 250ms 批量窗口即时更新。 */
const sparkData = shallowRef<Record<string, ListSparkline>>({});
let _sparkTimer: number | null = null;
/** 当前活动的列表实例（模块级缓存只允许一个实例刷新，避免多实例/测试互相覆盖）。 */
const _viewToken = {};
let _activeView: object | null = null;

function refreshSparks() {
  if (_activeView !== _viewToken) return;
  sparkData.value = buildSparkMap(market.instruments, market.rawTickSeries(), _listCaches);
}

/** 品种列表加载/刷新后立即重建走势（首屏不等 1s）；tick 只由定时器驱动。
 *  同时在此调度详情模块预取：首屏卡片刻画完再空闲加载 SymbolView。 */
watch(() => market.instruments, () => {
  refreshSparks();
  // 品种刷新（含跨日重拉）后同步交易日基线；刷新失败不触发 watch，签名保留供下次巡检重试。
  if (market.instruments.length > 0) _syncTradingDaySignature();
  _scheduleDetailPrefetch();
});

/** 品种展示模型（价格/涨幅/颜色/走势）按输入引用缓存：
 *  高频 tick 时只重建「快照或走势变化」的那一个品种，未变化卡片复用原对象引用，
 *  模板 `v-memo` 直接跳过整张卡片。 */
const cards = computed<MarketCardModel[]>(() => {
  const list = buildMarketCards(market.instruments, market.quotes, sparkData.value, _listCaches);
  // 品种列表刷新后清掉已下线品种，避免缓存随重试无限增长。
  if (_listCaches.cards.size !== list.length) {
    pruneMarketListCaches(_listCaches, market.instruments.map((item) => item.symbol));
  }
  return list;
});

/** 首次加载（还没有任何品种）才允许骨架占位；已有品种时刷新绝不再遮挡/禁用列表。 */
const firstLoading = computed(() => market.loading && market.instruments.length === 0);

const filtered = computed(() => {
  const kw = keyword.value.trim().toLowerCase();
  if (!kw) return cards.value;
  return cards.value.filter(
    (m) =>
      m.item.symbol.toLowerCase().includes(kw) || m.item.name.includes(keyword.value.trim()),
  );
});

interface MarketGroup {
  name: Category;
  items: MarketCardModel[];
}

/** 分组缓存签名：卡片模型引用逐项未变就复用上次分组，避免每 tick 重建全部组。 */
let _groupsCache: MarketGroup[] | null = null;
let _groupsSignature: MarketCardModel[] | null = null;

function _sameCards(a: readonly MarketCardModel[], b: readonly MarketCardModel[]): boolean {
  if (a.length !== b.length) return false;
  for (let i = 0; i < a.length; i += 1) if (a[i] !== b[i]) return false;
  return true;
}

/** 按板块分组（组序固定，组内保持原有排序；空组不显示）。 */
const groups = computed<MarketGroup[]>(() => {
  const visible = filtered.value;
  if (
    _groupsCache !== null &&
    _groupsSignature !== null &&
    _sameCards(_groupsSignature, visible)
  ) {
    return _groupsCache;
  }
  const map = new Map<Category, MarketCardModel[]>();
  for (const model of visible) {
    const c = categoryOf(model.item.symbol);
    if (!map.has(c)) map.set(c, []);
    map.get(c)!.push(model);
  }
  const out = CATEGORY_ORDER.filter((c) => map.has(c)).map((c) => ({
    name: c,
    items: map.get(c)!,
  }));
  _groupsCache = out;
  _groupsSignature = visible;
  return out;
});

/** U-10：结果计数随搜索联动（无搜索时展示全量）。 */
const countText = computed(() => {
  const total = market.instruments.length;
  if (!keyword.value.trim()) return `共 ${total} 个品种`;
  return `匹配 ${filtered.value.length} / 共 ${total} 个品种`;
});

/** 视口内卡片集合 + 搜索命中：作为 store 分批刷新时的优先集。
 *  只影响应用顺序（价格最终全部落地），不改变数据正确性。
 *  IntersectionObserver 不可用（jsdom/旧浏览器）时不设优先级，按入队顺序刷新。 */
const pageRef = ref<HTMLElement | null>(null);
const _visibleSymbols = new Set<string>();
/** KeepAlive 下 DOM 常驻：deactivate 时 disconnect 后需清空已观察集合，重新激活才能再次 observe。 */
let _observedCards = new WeakSet<Element>();
let _cardObserver: IntersectionObserver | null = null;
let _priorityRaf: number | null = null;

function _flushQuotePriority() {
  const priority = new Set(_visibleSymbols);
  // 只有搜索时才算「命中优先」：无搜索时全体品种等价，交给入队顺序即可，
  // 否则优先集等于全集，分批顺序反而失去意义。
  if (keyword.value.trim()) {
    for (const model of filtered.value) priority.add(model.item.symbol);
  }
  market.setListQuotePriority([...priority]);
}

function _scheduleQuotePriority() {
  if (!_isLive()) return;
  if (_priorityRaf !== null) return;
  if (typeof requestAnimationFrame !== "function") {
    _flushQuotePriority();
    return;
  }
  // 滚动时 IO 可能一次回调多条：合并到一帧，避免反复写 store 优先级。
  _priorityRaf = requestAnimationFrame(() => {
    _priorityRaf = null;
    _flushQuotePriority();
  });
}

/** 观察卡片可见性：滚动只更新集合，不触发组件重渲染。 */
function _observeCards() {
  if (!_isLive()) return;
  if (typeof IntersectionObserver !== "function" || pageRef.value === null) return;
  if (_cardObserver === null) {
    _cardObserver = new IntersectionObserver(
      (entries) => {
        let changed = false;
        for (const entry of entries) {
          const symbol = (entry.target as HTMLElement).dataset.symbol;
          if (!symbol) continue;
          if (entry.isIntersecting === _visibleSymbols.has(symbol)) continue;
          if (entry.isIntersecting) _visibleSymbols.add(symbol);
          else _visibleSymbols.delete(symbol);
          changed = true;
        }
        if (changed) _scheduleQuotePriority();
      },
      // 提前一屏预取：滚动时优先集先于卡片进入视口生效。
      { rootMargin: "160px 0px" },
    );
  }
  for (const el of pageRef.value.querySelectorAll<HTMLElement>('[data-testid="market-card"]')) {
    if (_observedCards.has(el)) continue;
    _observedCards.add(el);
    _cardObserver.observe(el);
  }
}

/** 分组/搜索变化后卡片 DOM 会增删：等 patch 完成再观察新卡片（同一元素只 observe 一次）。 */
watch(
  groups,
  () => {
    _scheduleQuotePriority();
    void nextTick(_observeCards);
  },
  { flush: "post" },
);

function _open(symbol: string) {
  void router.push(`/market/${symbol}`);
}

/** 列表首屏稳定后空闲预取 SymbolView（只调度一次；不改变路由、不阻塞首屏）。
 *  等已有品种才调度：首次进入等 instruments 到达，返回列表时直接命中；空列表不加载无用模块。 */
let _prefetchScheduled = false;
let _cancelPrefetch: (() => void) | null = null;

function _scheduleDetailPrefetch() {
  if (!_isLive()) return;
  if (_prefetchScheduled || market.instruments.length === 0) return;
  _prefetchScheduled = true;
  _cancelPrefetch = prefetchSymbolViewWhenIdle(() => import("./SymbolView.vue"));
}

/** 卡片 pointerenter：用户大概率马上点进详情，共享同一个空闲调度；
 *  已在加载/已调度时 lib 内 no-op，不会重复 import。 */
function _prefetchDetailOnHover() {
  _scheduleDetailPrefetch();
}

/** 品种列表加载失败：区分「无品种」与「搜索无结果」，并提供重试。 */
const emptyNoInstruments = computed(
  () => !market.loading && !market.error && market.instruments.length === 0,
);
const emptyNoMatch = computed(
  () => !market.loading && market.instruments.length > 0 && filtered.value.length === 0,
);

/** 生命周期标记：
 *  - `_disposed`：真卸载（KeepAlive 淘汰或整页卸载），之后不得再建任何订阅；
 *  - `_active`：当前是否在路由中可见（activated/deactivated）。
 *  KeepAlive 下离开列表只是 deactivate——DOM/模块缓存保留，但 SSE、REST 兜底轮询、sparkline、
 *  视口观察与预取都必须停；`loadInstruments()` 等异步回调用 `_isLive()` 判断，
 *  避免离页后重建 `watchQuotes`（否则 SSE 连接在离开列表后复活）。 */
let _disposed = false;
let _active = false;
/** 页面隐藏（visibilitychange）时暂停 REST 轮询/sparkline 刷新，恢复后补一次。 */
let _hiddenPaused = false;

function _isLive(): boolean {
  return _active && !_disposed;
}

/** 静市：全部订阅品种的快照均为 closed/unavailable。出现 display_only 等任一可展示
 *  质量即恢复常规节奏。quotes 每 250ms 批量写入一次，computed 只做 86 次字段读取。 */
const marketQuiet = computed(() =>
  isQuietMarket(
    market.quotes,
    market.instruments.map((item) => item.symbol),
  ),
);

function _startTimers() {
  // 静市降频：spark 1s→5s、REST 兜底 5s→30s；SSE 仍实时接收，不发多余请求/不重算 SVG。
  const quiet = marketQuiet.value;
  if (_quotePoll === null) {
    _quotePoll = window.setInterval(
      pollQuotes,
      quiet ? LIST_POLL_QUIET_MS : LIST_POLL_MS,
    );
  }
  if (_sparkTimer === null) {
    _sparkTimer = window.setInterval(
      refreshSparks,
      quiet ? LIST_SPARK_QUIET_MS : LIST_SPARK_MS,
    );
  }
  // 交易日巡检与静市降频无关：跨日必须按 60s 检测，不受 closed 影响。
  if (_dayCheckTimer === null) {
    _dayCheckTimer = window.setInterval(_checkTradingDay, TRADING_DAY_CHECK_MS);
  }
}

/** 静市状态切换后重建定时器（间隔不同）；隐藏期间不动，恢复可见时按最新状态启动。 */
watch(marketQuiet, () => {
  if (!_isLive() || _hiddenPaused) return;
  _stopTimers();
  _startTimers();
});

function _stopTimers() {
  if (_quotePoll !== null) {
    window.clearInterval(_quotePoll);
    _quotePoll = null;
  }
  if (_sparkTimer !== null) {
    window.clearInterval(_sparkTimer);
    _sparkTimer = null;
  }
  if (_dayCheckTimer !== null) {
    window.clearInterval(_dayCheckTimer);
    _dayCheckTimer = null;
  }
}

/** 停视口观察与优先集刷新（卡片 DOM 保留；重新激活时重建观察器并重置观察集合）。 */
function _stopObservers() {
  if (_priorityRaf !== null && typeof cancelAnimationFrame === "function") {
    cancelAnimationFrame(_priorityRaf);
  }
  _priorityRaf = null;
  _cardObserver?.disconnect();
  _cardObserver = null;
  _observedCards = new WeakSet();
  _visibleSymbols.clear();
}

/** 激活（首次挂载后 / 从详情返回）：恢复订阅、轮询与走势节拍，并补一次快照。 */
function _activate() {
  if (_disposed || _active) return;
  _active = true;
  // 在后台标签页被激活时定时器保持暂停，等 visible 事件再恢复。
  _hiddenPaused = typeof document !== "undefined" && document.hidden === true;
  _activeView = _viewToken;
  // 返回列表：取消空闲清理，直接复用 tickSeries / 卡片模型 / sparkline 缓存。
  _cancelListCacheIdleCleanup();
  // 首屏/返回列表立即用缓存/已有序列画出走势，不等 1s 节拍。
  refreshSparks();
  if (market.instruments.length === 0) {
    // 品种加载完立即拉快照 + 建批量行情订阅，别让首屏空等 5s。
    // 异步 guard：await 期间离开列表时不得重建 watchQuotes（onDeactivated 已 stop）。
    void market.loadInstruments().then(() => {
      if (!_isLive()) return;
      refreshList();
    });
  } else {
    refreshList();
  }
  if (!_hiddenPaused) _startTimers();
  // 离页期间可能已跨日：返回列表先巡检一次（变化则重拉品种/sparks）；首次进入只记录基线。
  _checkTradingDay();
  _scheduleQuotePriority();
  void nextTick(_observeCards);
  // 返回列表时品种已在 store：可立即调度空闲预取（首次进入由 instruments watch 调度）。
  _scheduleDetailPrefetch();
}

/** 停用（deactivated）：停 SSE/定时器/观察器，保留 DOM、卡片模型与 sparkline 缓存。 */
function _deactivate() {
  if (!_active) return;
  _active = false;
  _hiddenPaused = false;
  if (_activeView === _viewToken) _activeView = null;
  // 取消尚未触发的预取调度；已开始的 import 不中断（chunk 缓存仍可复用）。
  // 同时复位调度标记：lib 的取消函数已复位内部 idle 标记，重新进入列表时可再次调度
  // （成功/失败用尽时 lib 会短路，不会重复 import）。
  _cancelPrefetch?.();
  _cancelPrefetch = null;
  _prefetchScheduled = false;
  // 切页关掉批量行情 SSE（否则持续占用 Redis pubsub/内存），但**保留** tickSeries：
  // 60s 内返回列表可直接复用，避免重建 86 条 sparkline；超时由 store 空闲清理。
  market.stopQuoteWatch();
  // 优先级只服务本页：离页后清空，避免残留集合影响其他入口的刷新顺序。
  market.setListQuotePriority([]);
  _stopObservers();
  _stopTimers();
}

async function retryInstruments() {
  await market.loadInstruments();
  // 重试同样可能跨过离页：await 期间离开列表则不重建订阅（下次激活会补）。
  if (!_isLive()) return;
  if (!market.error) refreshList();
}

/** 页面隐藏时暂停 sparkline 与 REST 轮询（SSE 继续接收，store 合并窗口保证数据不丢）；
 *  恢复可见时重启定时器并补一次快照/走势，避免隐藏期间价格停在旧值。 */
function _onVisibilityChange() {
  if (!_isLive()) return;
  if (document.hidden) {
    if (_hiddenPaused) return;
    _hiddenPaused = true;
    _stopTimers();
    if (_priorityRaf !== null && typeof cancelAnimationFrame === "function") {
      cancelAnimationFrame(_priorityRaf);
    }
    _priorityRaf = null;
    return;
  }
  if (!_hiddenPaused) return;
  _hiddenPaused = false;
  _startTimers();
  refreshSparks();
  pollQuotes();
  // 隐藏期间可能已跨日：恢复可见立即巡检一次（失败静默，下个 60s 再试）。
  _checkTradingDay();
  _scheduleQuotePriority();
}

onMounted(() => {
  _disposed = false;
  document.addEventListener("visibilitychange", _onVisibilityChange);
  _activate();
});
// KeepAlive 首次挂载后 activated 也会触发：_activate 幂等（_active 已为 true 时跳过），
// 不会重复建 SSE。之后从详情返回列表走这里恢复订阅/定时器。
onActivated(_activate);
onDeactivated(_deactivate);
onUnmounted(() => {
  _disposed = true;
  _deactivate();
  document.removeEventListener("visibilitychange", _onVisibilityChange);
  _scheduleListCacheIdleCleanup();
});
</script>

<template>
  <div ref="pageRef" class="market-page">
    <div class="market-toolbar">
      <n-input v-model:value="keyword" placeholder="搜索品种代码或名称，如 rb / 螺纹钢" clearable style="max-width: 360px" />
      <span class="text-tertiary" style="font-size: 12px" data-testid="market-count">
        {{ countText }} · 走势预览为当日分时；价格/涨幅取行情快照，已收盘显示最近行情，无行情显示 --
      </span>
    </div>

    <n-alert v-if="market.error" type="error" data-testid="market-error">
      <div class="market-error-row">
        <span>品种列表加载失败：{{ market.error }}</span>
        <n-button size="tiny" type="primary" tertiary data-testid="market-retry" @click="retryInstruments">
          重试
        </n-button>
      </div>
    </n-alert>

    <!-- 仅首次无数据用骨架；已有品种时任何刷新都不得遮罩列表（点击阻塞回归） -->
    <div
      v-if="firstLoading"
      class="market-grid"
      data-testid="market-loading"
      aria-busy="true"
    >
      <div
        v-for="n in 8"
        :key="n"
        class="market-skeleton-card"
        aria-hidden="true"
      >
        <n-skeleton height="16px" width="45%" />
        <n-skeleton height="11px" width="30%" style="margin-top: 6px" />
        <n-skeleton height="22px" width="55%" style="margin-top: 10px" />
        <n-skeleton height="32px" width="100%" style="margin-top: 10px" />
      </div>
    </div>
    <template v-else>
      <div v-for="g in groups" :key="g.name" class="market-group">
        <div class="market-group-head">
          <span class="mg-title">{{ g.name }}</span>
          <span class="text-tertiary" style="font-size: 12px">{{ g.items.length }} 个品种</span>
        </div>
        <div class="market-grid">
          <!-- v-memo：模型未变化的卡片整棵子树跳过 patch，高频 tick 只更新变化品种 -->
          <div
            v-for="model in g.items"
            :key="model.item.symbol"
            v-memo="[model]"
            class="market-card"
            data-testid="market-card"
            :data-symbol="model.item.symbol"
            @pointerenter="_prefetchDetailOnHover"
            @click="_open(model.item.symbol)"
          >
            <div class="mc-head">
              <span class="mc-name">{{ model.item.name }}</span>
              <n-tag size="small" :bordered="false" type="info">{{ model.item.exchange }}</n-tag>
            </div>
            <div class="mc-symbol num text-tertiary">{{ model.item.symbol }}</div>
            <div class="mc-price num" :class="changeClass(model.pct)">
              {{ fmt(model.last) }}
              <span class="mc-pct">{{ fmtPct(model.pct) }}</span>
            </div>
            <div class="mc-source">
              <QuoteSourceBadge :quote="model.quote" compact />
            </div>
            <div class="mc-spark">
              <Sparkline
                :values="model.spark?.values ?? []"
                :ts="model.spark?.ts"
                :symbol="model.item.symbol"
                :day-start="model.spark?.dayStart ?? null"
                :up="model.up"
              />
            </div>
          </div>
        </div>
      </div>
      <div
        v-if="emptyNoInstruments"
        class="market-empty text-tertiary"
        data-testid="market-empty"
      >
        <div class="market-empty-title">暂无可交易品种</div>
        <div class="market-empty-hint">请确认行情服务已启动，或稍后重新加载</div>
        <n-button size="small" data-testid="market-empty-retry" @click="retryInstruments">
          重新加载
        </n-button>
      </div>
      <div v-else-if="emptyNoMatch" class="market-empty text-tertiary" data-testid="market-no-match">
        <div class="market-empty-title">未找到匹配品种</div>
        <div class="market-empty-hint">试试品种代码（如 rb）或中文名称（如 螺纹钢）</div>
        <n-button size="small" data-testid="market-clear-search" @click="keyword = ''">
          清除搜索
        </n-button>
      </div>
    </template>
  </div>
</template>

<style scoped>
.market-page {
  display: flex;
  flex-direction: column;
  gap: var(--page-gap);
}
.market-toolbar {
  display: flex;
  align-items: center;
  gap: var(--page-gap);
}
.market-error-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
.market-group {
  margin-bottom: 16px;
}
.market-group-head {
  display: flex;
  align-items: baseline;
  gap: 8px;
  margin: 0 0 8px 2px;
}
.mg-title {
  font-size: 14px;
  font-weight: 600;
  color: var(--text-primary);
}
.market-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(var(--card-grid-min), 1fr));
  gap: 12px;
}
.market-card,
.market-skeleton-card {
  background: var(--bg-surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  padding: 12px 14px;
}
.market-card {
  cursor: pointer;
  /* 列表卡片悬停反馈要「跟随指针」：全局 --transition 是 0.18s，86 张卡片逐张 180ms
   * 过渡会让 hover 高亮显得迟滞；这里只压卡片自身的 hover 时长，不改全局变量。 */
  transition: 80ms ease;
  /* 显式声明可交互：父级/全局若有 pointer-events:none（如加载遮罩残留）不得波及卡片 */
  pointer-events: auto;
  /* 86 张卡片只渲染视口附近：跳过屏外卡片的布局/绘制，滚动与高频 tick 不再触发
   * 全量 layout。整数高度按卡片实际内容约 160px 估，`auto` 让浏览器记住真实尺寸，
   * 未支持 auto 关键字的浏览器回退到固定估值（不会塌成 0 引起滚动条跳动）。 */
  content-visibility: auto;
  contain-intrinsic-size: 160px;
  contain-intrinsic-size: auto 160px;
}
/* hover 必须独立成块、放在 `.market-card` 之后：任何后置的通用卡片规则不得覆盖它 */
.market-card:hover {
  border-color: var(--accent);
  transform: translateY(-1px);
}
.market-card:focus-visible {
  outline: 2px solid var(--accent);
  outline-offset: 2px;
}
/* 骨架卡只表示首次加载，不可交互；真实卡片任何时候都不设 pointer-events:none */
.market-skeleton-card {
  cursor: default;
  pointer-events: none;
}
.mc-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
}
.mc-name {
  font-size: 14px;
  font-weight: 600;
}
.mc-symbol {
  font-size: 11px;
  margin: 2px 0 6px;
}
.mc-price {
  font-size: 18px;
  font-weight: 600;
}
.mc-pct {
  font-size: 12px;
  margin-left: 6px;
}
.mc-source {
  margin-top: 2px;
}
.mc-spark {
  margin-top: 8px;
}
.market-empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: var(--metric-gap);
  min-height: max(360px, calc(100vh - var(--topbar-h) - 140px));
  padding: 32px 16px;
  text-align: center;
  font-size: 13px;
  border: 1px dashed var(--border);
  border-radius: var(--radius-lg);
  background: var(--bg-surface);
}
.market-empty-title {
  font-size: 15px;
  font-weight: 600;
  color: var(--text-secondary);
}
.market-empty-hint {
  font-size: 12px;
  color: var(--text-tertiary);
}
</style>
