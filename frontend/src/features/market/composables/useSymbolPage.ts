/** SymbolView 的行情编排：路由品种、周期、头部指标、bar 加载与 KeepAlive 生命周期。
 *
 *  职责：把详情页的行情上下文与生命周期集中到一处；交易图层（成交/换月标记、
 *  保护单线、CTP 手动查看短租）委托 `useSymbolTradingLayers`。
 *
 *  生命周期纪律：
 *  - `_disposed`：真卸载（KeepAlive 淘汰/整页卸载），最终 stop + releaseSymbol；
 *  - `_active`：详情页当前是否在路由中可见（activated/deactivated）。
 *  KeepAlive 下离开详情只是 deactivate：保留 bars/K 线 DOM 与 canvas，但必须停
 *  `watchSymbol`（含 store 内 10s 兜底轮询）、MANUAL_VIEW 续租和图表 rAF/几何换算。
 */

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
import { useAccountStore } from "../../../stores/account";
import { useMarketStore } from "../../../stores/market";
import { useOwnerScopeStore } from "../../../stores/ownerScope";
import { useTradeAccountsStore } from "../../../stores/tradeAccounts";
import { marketApi, type BarRow } from "../../../api/market";
import { intervalLabel, normalizeIntervals } from "../../../lib/intervals";
import { KLINE_WINDOW_HISTORY_PAGE } from "../../../lib/kline_window";
import { useKlineInterval } from "../../../shared/composables/useKlineInterval";
import { errorText } from "../../../lib/errors";
import { changeClass, fmt, fmtPct } from "../../../lib/format";
import { heldContractsOf, normalizeContract } from "../../../lib/order";
import { buildIntraday } from "../../../lib/intraday";
import {
  liveOpenBlockedReason,
  num,
  quoteBase,
  quoteChangePct,
  quoteDisplayLast,
  quotePriceVisible,
} from "../../../lib/quote";
import { useSymbolTradingLayers } from "./useSymbolTradingLayers";

export function useSymbolPage() {
  const route = useRoute();
  const market = useMarketStore();
  const account = useAccountStore();
  const tradeAccounts = useTradeAccountsStore();
  const ownerScope = useOwnerScopeStore();

  /** 查看他人 owner 时交易页只读，禁止下单/保护单写；数据仍可查看。 */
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
  const bars = computed<BarRow[]>(() => market.bars[`${symbol.value}@${interval.value}`] ?? []);
  /** 末根 bar（可能来自 REST 历史或 SSE canonical）：来源徽标只读这一根。
   *  partial 不单独占用第二个徽标，由 BarSourceBadge 在同一徽标的 note/tooltip 内说明。 */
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

  /** 分时数据：历史 1m bars 填充到订阅前 + 实时 tick 接续。
   *  ⚠️ 不能只画订阅后的 tick——夜盘 21:00 到页面打开前左侧会整段空白。
   *  交易日/夜盘归属规则在 lib/intraday.ts，与后端 today_closes 同源。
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

  /** 行情展示口径：价格/涨跌幅/基准全部来自当前快照，不跨源、不回退历史。 */
  const quotePrice = computed(() => quoteDisplayLast(quote.value));
  const quotePct = computed(() => quoteChangePct(quote.value));
  /** 头部统一门禁：行情不可展示（LIVE unavailable/无来源）时所有字段一律 `--`，
   *  禁止「价格 -- 但今开/成交量仍是旧值」的混排；缺失时不得用历史 bars 冒充今日。 */
  const quoteVisible = computed(() => quotePriceVisible(quote.value));
  const quoteOpen = computed(() => (quoteVisible.value ? num(quote.value?.open) : null));
  const quoteHigh = computed(() => (quoteVisible.value ? num(quote.value?.high) : null));
  const quoteLow = computed(() => (quoteVisible.value ? num(quote.value?.low) : null));
  /** 涨跌基准 = 同源昨结算；不可展示/缺失均显示 `--`（不跨源、不回退昨收/日线）。 */
  const quoteBaseValue = computed(() => (quoteVisible.value ? quoteBase(quote.value) : null));
  const quoteVolume = computed(() => (quoteVisible.value ? num(quote.value?.volume) : null));
  const quoteOpenInterest = computed(() =>
    quoteVisible.value ? num(quote.value?.open_interest) : null,
  );

  /** LIVE 行情不可执行 → 保护单/开仓入口阻断（OrderPanel 内部同一判定）。
   *  环境优先取行情响应（后端按 active 账号判定），缺失时用账号 effective_environment 兜底。 */
  const environment = computed(() => tradeAccounts.active?.effective_environment ?? null);
  const openBlockedReason = computed(() => liveOpenBlockedReason(quote.value, environment.value));

  /** 该品种持仓（下单面板可平量用）：后端 positions 已柜台快照优先。 */
  const positions = computed(() => account.positions);

  /** 当前品种实际持仓合约（数量>0，按持仓量降序）：平仓只打这些合约。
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

  const tickSize = computed(() => {
    const value = Number(instrument.value?.tick_size ?? 0);
    return Number.isFinite(value) && value > 0 ? value : 0;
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

  const noActiveAccount = computed(
    () => !readOnly.value && tradeAccounts.loaded && tradeAccounts.activeId === null,
  );
  const accountError = computed(() => account.error);
  /** 用户关闭持仓错误提示后保持关闭；再次失败（error 重新写入）时自动恢复显示。 */
  const accountErrorDismissed = ref(false);
  watch(accountError, (value) => {
    if (value) accountErrorDismissed.value = false;
  });

  // ---- KeepAlive / 页面可见性生命周期 -------------------------------------
  /** 生命周期标记：见文件头。 */
  let _disposed = false;
  let _active = false;
  /** 图表暂停原因：KeepAlive 停用 / 页面隐藏；任一为 true 即暂停几何换算。 */
  let _pausedByLifecycle = false;
  let _pausedByVisibility = false;

  function _isLive(): boolean {
    return _active && !_disposed;
  }

  const layers = useSymbolTradingLayers({
    readOnly,
    symbol,
    bars,
    positions,
    activeContract,
    tickSize,
    openBlockedReason,
  });

  async function retryAccount() {
    await tradeAccounts.load();
    await account.refresh();
    await layers.loadProtectiveOrders();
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
    void layers.loadRollEvents();
    await layers.loadProtectiveOrders();
    await layers.loadTradeMarkers();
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

  /** 详情页 K 线向前分页：按当前品种/周期向 store 拉一页更早历史。
   *  切品种/周期/离开页面后旧响应返回空页（store 内部也会按 key 序号丢弃）；
   *  图表据此 prepend，不直接改窗口（窗口索引由 KLineChart 统一维护）。 */
  async function loadOlderBars(
    beforeTs: string,
  ): Promise<{ bars: BarRow[]; hasMore: boolean }> {
    const target = symbol.value;
    const current = interval.value;
    const result = await market.loadOlderBars(
      target,
      current,
      beforeTs,
      KLINE_WINDOW_HISTORY_PAGE,
    );
    if (!_isLive() || symbol.value !== target || interval.value !== current) {
      return { bars: [], hasMore: false };
    }
    if (result === null) return { bars: [], hasMore: false };
    return { bars: result.bars, hasMore: result.has_more === true };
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
    layers.startManualView();
    // 停用期间行情可能过期：补一次快照；bars 仍在时不重载（保留 DOM/窗口）。
    void market.refreshQuote(symbol.value);
    if (instrument.value === null) void market.loadInstruments();
    // 停用期间账号可能已切换：拉取前先清掉旧账号标记，bars 就绪后再按当前账号重取。
    layers._resetTradeMarkers();
    void _ensureBars().then(() => {
      if (!_isLive()) return;
      void layers.loadTradeMarkers();
      void layers.loadRollEvents();
    });
    void layers.loadProtectiveOrders();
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
    layers.stopManualView();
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
    await layers.loadTradeMarkers();
  });
  watch(symbol, (next, prev) => {
    // 旧品种的 bars 不再使用：立即释放，避免多品种 × 多周期常驻内存。
    if (prev && prev !== next) market.releaseSymbol(prev);
    // 换月事件属于品种级数据：切换瞬间清空旧品种标记，新响应由 _load 触发。
    layers._resetRollEvents();
    layers.tradeDetailOpen.value = false;
    layers.tradeDetailId.value = null;
    // 非活动（从列表进入新品种，activated 尚未触发）：不建订阅，等 _activate 统一恢复。
    if (!_isLive()) return;
    market.watchSymbol(next, realtimeIntervals());
    // 旧品种立即停止续租（TTL 到期后后端退订），新品种按当前账号重新登记。
    layers.startManualView();
    void _load();
  });

  // 切换账号 → 成交标记重取。刻意不监听 bars：实时 forming 每秒更新末根，
  // 若跟着重取 500 条成交会变成每秒一次 API 风暴；换周期/品种由 _load 显式重取。
  watch(
    () => tradeAccounts.activeId,
    () => {
      // 即使 deactivated 也要清空：旧账号标记不得留存到返回详情时。
      layers._resetTradeMarkers();
      if (!_isLive()) return;
      void layers.loadTradeMarkers();
    },
  );
  // 切换账号 → 保护单列表必须跟随；关闭弹窗并丢弃旧账号待确认价格/错误。
  // 行情 store 已同步清空旧账号的 quotes/tickSeries，这里立即拉新账号当前品种，
  // 避免等 10s 兜底轮询；旧账号在途响应由 store epoch 丢弃。
  watch(
    () => tradeAccounts.activeId,
    () => {
      if (!_isLive()) return;
      layers._resetProtectiveOnAccountChange();
      void layers.loadProtectiveOrders();
      void market.refreshQuote(symbol.value);
      // MANUAL_VIEW 是账号级短租：切账号必须先停旧账号续租，再用新账号登记。
      layers.startManualView();
    },
  );

  function onAccountChanged() {
    layers.tradeDetailOpen.value = false;
    layers.tradeDetailId.value = null;
    layers._resetProtectiveOnAccountChange();
    // 账号切换必须先同步清掉旧账号成交标记（含作废在途请求），再决定是否重取。
    layers._resetTradeMarkers();
    // deactivated 时只重置本地状态，不建订阅/请求；返回详情由 _activate 补。
    if (!_isLive()) return;
    void account.refresh();
    void layers.loadProtectiveOrders();
    void layers.loadTradeMarkers();
    // owner 切到他人时 readOnly=true，start 内部会直接停止续租。
    layers.startManualView();
  }

  watch(
    () => ownerScope.ownerId,
    () => onAccountChanged(),
  );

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
    layers.startManualView();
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
    layers.stopManualView();
    // 真卸载才释放该品种 K 线缓存；deactivated 保留 bars/K 线 DOM 供返回复用。
    market.releaseSymbol(symbol.value);
  });

  return {
    route,
    market,
    account,
    tradeAccounts,
    ownerScope,
    readOnly,
    symbol,
    interval,
    periods,
    setKlineInterval,
    chartMode,
    barsHint,
    chartPaused,
    loadOlderBars,
    quote,
    instrument,
    bars,
    lastBar,
    barEventNotice,
    barEventOpen,
    shortEventTs,
    intraday,
    quotePrice,
    quotePct,
    quoteOpen,
    quoteHigh,
    quoteLow,
    quoteBaseValue,
    quoteVolume,
    quoteOpenInterest,
    environment,
    openBlockedReason,
    positions,
    closeContracts,
    activeContract,
    positionLines,
    noActiveAccount,
    accountError,
    accountErrorDismissed,
    retryAccount,
    ...layers,
    // 展示工具由页面统一暴露，壳无需再 import。
    changeClass,
    fmt,
    fmtPct,
    intervalLabel,
    errorText,
  };
}
