/** SymbolView 的交易图层：成交/换月标记、保护单线拖拽、CTP 手动查看短租。
 *
 *  职责：把详情页中与「行情图表叠加/交易增强」相关的状态与请求收敛到一处，
 *  页面组合式函数只负责行情头部、周期与生命周期编排。
 *
 *  关键约束：
 *  - 成交/换月标记只是辅助信息：失败时提示并允许重试，不写入 barsHint/阻断行情；
 *  - 保护单线只对 ARMED、当前真实合约、非旧 trailing 且可编辑的单生效；
 *    策略维护单在图上只读，禁止拖动/二次确认/PATCH；
 *  - 手动查看（MANUAL_VIEW）是账号级短租：失败只影响状态徽标，绝不阻断报价/K 线。
 */

import { computed, ref, type ComputedRef } from "vue";
import { useMessage } from "naive-ui";
import { tradesApi, type TradeListItem } from "../../../api/trades";
import {
  protectiveOrdersApi,
  type ProtectiveOrderView,
} from "../../../api/protective_orders";
import { marketApi, type BarRow, type RollEvent, type RollEventStatus } from "../../../api/market";
import type { Position } from "../../../api/types";
import { errorText } from "../../../lib/errors";
import { fmt } from "../../../lib/format";
import { KLINE_WINDOW_MAX } from "../../../lib/kline_window";
import {
  MANUAL_VIEW_RENEW_MS,
  manualViewBadge,
  parseManualViewResult,
  type ManualViewState,
} from "../../../lib/manual_view";
import {
  alignToTick,
  canEditProtectivePrice,
  fmtPrice,
  positionSummaryFor,
  validateTriggerPrice,
  type ProtectiveDragPayload,
  type ProtectiveLine,
} from "../../../lib/protective";
import { buildRollMarkers, buildTradeMarkers, type ChartMarker } from "../../../lib/trade_markers";
import { useTradeAccountsStore } from "../../../stores/tradeAccounts";

export interface SymbolTradingLayersOptions {
  readOnly: ComputedRef<boolean>;
  symbol: ComputedRef<string>;
  bars: ComputedRef<BarRow[]>;
  positions: ComputedRef<Position[]>;
  activeContract: ComputedRef<string>;
  /** 合约最小变动价位；元数据缺失时为 0（拖线校验会拒绝）。 */
  tickSize: ComputedRef<number>;
  openBlockedReason: ComputedRef<string | null>;
}

export function useSymbolTradingLayers(options: SymbolTradingLayersOptions) {
  const message = useMessage();
  const tradeAccounts = useTradeAccountsStore();
  const { readOnly, symbol, bars, positions, activeContract, tickSize, openBlockedReason } =
    options;

  // ---- 成交标记 / 详情 ----------------------------------------------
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

  // ---- 换月事件标记 ---------------------------------------------------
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

  // ---- 保护单：工具栏入口 + K 线止损/止盈线拖线 ------------------------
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
    // 按钮已禁用；这里兜底拦截程序化调用（实盘行情不可执行时保护单延后）。
    if (openBlockedReason.value) {
      message.warning(openBlockedReason.value);
      return;
    }
    protectiveModalOpen.value = true;
  }

  function onProtectiveCreated() {
    void loadProtectiveOrders();
  }

  /** 拖线松手：只读保护单直接回弹；tick 对齐 → 相对均价边界校验 → 二次确认。 */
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
      // 成功立即读回新值（用响应替换本地行，再刷新兜底）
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

  // ---- CTP 手动查看（MANUAL_VIEW）短租 -----------------------------
  /** 打开/切品种后按 active 账号登记 CTP 行情订阅，停留期间每 30s 续租；
   *  离开/切品种/切账号即停止续租，后端 TTL 60s 后自然退订。
   *
   *  纪律：订阅只是行情增强能力——请求失败只影响状态徽标，绝不写入
   *  barsHint/account.error 或阻断报价/K 线；owner 只读/无 active 账号不注册；
   *  状态文案不得宣称“实时”。 */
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

  return {
    markers,
    tradeMarkerError,
    tradeDetailOpen,
    tradeDetailId,
    loadTradeMarkers,
    _resetTradeMarkers,
    openTradeDetail,
    rollEventError,
    rollEventNotice,
    loadRollEvents,
    _resetRollEvents,
    protectiveRows,
    protectiveError,
    protectiveModalOpen,
    protectiveRevision,
    dragConfirmOpen,
    dragSubmitting,
    dragError,
    dragPending,
    protectiveLines,
    protectiveCount,
    dragSummary,
    loadProtectiveOrders,
    openProtectiveModal,
    onProtectiveCreated,
    onProtectiveDrag,
    confirmProtectiveDrag,
    cancelProtectiveDrag,
    _resetProtectiveOnAccountChange,
    manualViewDisplay,
    startManualView,
    stopManualView,
  };
}
