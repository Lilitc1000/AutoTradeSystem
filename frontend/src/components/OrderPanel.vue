<script setup lang="ts">
/** 下单面板（P1）：对价/挂价/市价/最新价 + 数量器 + 买开/卖开/平仓三键。
 *  价型解析与 payload 构造在 lib/order.ts（纯函数，单测覆盖）。
 *  平仓方向由当前平仓合约持仓解析（单边自动定向、双边由用户选择、无仓禁用），
 *  方向确定后仍走后端自动拆分（先开先平）——UI 不暴露今夕概念；
 *  仅 BROKER 且 brokerOk、checked_at 新鲜时按对应方向可平量截断（F-01）。
 *
 *  F-10：平仓改为异步任务——确认后立即关闭弹窗、不 loading、不 await；
 *  失败只在 toast 提示品种 + 剩余手数，任务 ID/状态/重试次数不进入 UI。
 *  开仓保持原同步路径（不改契约）。
 *  F-03：平仓只能提交到当前品种的实际持仓合约——行情主力换月后 contract 与持仓
 *  合约可能不一致，禁止用行情 contract 覆盖；开仓仍按行情/当前合约。
 *  手动开仓/平仓都必须显式携带当前激活 account_id；无账号时禁用并提示，
 *  不再依赖后端“当前用户激活账号”的隐式推断。
 */
import { onBeforeUnmount, onMounted, computed, ref, watch } from "vue";
import { NAlert, NButton, NCard, NInputNumber, NSelect, NTag, useMessage } from "naive-ui";
import ErrorNotice from "./ErrorNotice.vue";
import OrderConfirmModal from "./OrderConfirmModal.vue";
import SourceBadge from "./SourceBadge.vue";
import QuoteSourceBadge from "./QuoteSourceBadge.vue";
import type { QuoteEnvironment, QuoteSnapshot } from "../api/market";
import type { Position } from "../api/types";
import { placeManualOrder } from "../api/manual_order";
import type { ManualOrderIn } from "../api/manual_order";
import { closeTaskApi, trackCloseTask, type CloseTaskTracker } from "../api/manual_close";
import { errorText } from "../lib/errors";
import { guardOnlyErrorText, tradeGuardErrorText } from "./tradeGuard/view";
import {
  MANUAL_ORDER_STATUS_ERROR_EVENT,
  MANUAL_ORDER_SUBMITTED_EVENT,
  type ManualOrderStatusErrorDetail,
  type ManualOrderSubmittedDetail,
} from "./orderStatusNotice";
import {
  CLOSE_SUBMITTED_TOAST_MS,
  CLOSE_TOAST_DURATION_MS,
  closeDebounceKey,
  closeErrorToast,
  closeFailureText,
  closeSubmittedText,
  newClientRequestId,
  withinCloseDebounce,
} from "../lib/manual_close";
import { isSnapshotStale } from "../lib/freshness";
import {
  ORDER_ACTION_LABELS,
  PRICE_TYPE_LABELS,
  buildOrderPayload,
  closeableOf,
  isBuyAction,
  resolveCloseSide,
  resolveOpponentPrice,
  topOfBook,
  validateOrder,
  type OrderAction,
  type PriceType,
} from "../lib/order";
import { changeClass, fmt, fmtPct } from "../lib/format";
import { liveOpenBlockedReason, quoteChangePct, quoteDisplayLast, quotePriceVisible } from "../lib/quote";

const props = withDefaults(
  defineProps<{
    contract: string;
    quote: QuoteSnapshot | null;
    /** 后端 positions（柜台快照优先，LOCAL 仅回退/诊断） */
    positions: Position[];
    /** 紧凑模式（详情页侧栏） */
    compact?: boolean;
    /** 当前激活交易账号 id（下单必须显式携带；null = 无账号，禁止下单）。 */
    accountId?: number | null;
    /** 可平量来源（BROKER/LOCAL 不得混淆） */
    positionSource?: "LOCAL" | "BROKER";
    /** 对账/柜台快照是否可用；false 时即使来源 BROKER 也不得用可平量拦截（交后端 409）。 */
    brokerOk?: boolean | null;
    brokerCheckedAt?: string | null;
    positionsLoading?: boolean;
    positionsError?: string | null;
    /** F-03：当前品种实际持仓合约（数量>0，按持仓量降序）。平仓只提交到这些合约；
     *  为空表示无持仓合约信息，回退到面板合约并由后端拒绝（不在前端猜）。 */
    closeContracts?: string[];
    /** 当前激活账号的 effective_environment；quote 未带 environment 时兜底展示。 */
    environment?: QuoteEnvironment | null;
  }>(),
  {
    compact: false,
    accountId: null,
    positionSource: "LOCAL",
    brokerOk: null,
    brokerCheckedAt: null,
    positionsLoading: false,
    positionsError: null,
    closeContracts: () => [],
    environment: null,
  },
);

const emit = defineEmits<{
  /** 平仓任务已受理：父页面据此触发静默补刷新（不携带任务信息）。 */
  "close-submitted": [];
}>();

const message = useMessage();

/** 交易上下文是否可用：必须有明确的 account_id，不做隐式推断。 */
const hasAccount = computed(() => typeof props.accountId === "number" && Number.isInteger(props.accountId) && props.accountId > 0);
/** 提交时必须带出的账号 id；无账号时为 null（所有提交入口都先复核）。 */
const submitAccountId = computed(() => (hasAccount.value ? (props.accountId as number) : null));

/** S-04：首次进入默认市价（`inventory.md` §六 S-04）；切换平多/平空不重置，沿用当前选择。 */
const priceType = ref<PriceType>("MARKET");
const quantity = ref(1);
const submitting = ref(false);
const errorMsg = ref<string | null>(null);
const resultMsg = ref<string | null>(null);
/** 最近一次开仓受理返回的 signal_id：用于匹配 gateway 异步拒单并撤回“已提交”提示。 */
const lastSubmittedSignalId = ref<string | null>(null);
/** F-10：client_request_id 在打开确认框时生成，提交时原样携带（双击/网络重试幂等）。
 *  F-109：payload 也在打开确认框时冻结——确认框摘要与最终提交必须同源，
 *  行情/数量在弹窗期间变化不得让摘要落后于实际 payload。 */
const pending = ref<{
  action: OrderAction;
  contract: string;
  summary: string;
  requestId: string | null;
  payload: Omit<ManualOrderIn, "account_id">;
} | null>(null);
/** 确认框内错误（V20：提交失败必须显示在弹窗内，不能只留在面板顶部）。 */
const confirmError = ref<string | null>(null);
/** 平仓确认主按钮用「确认平仓」，开仓仍是「确认提交」，避免动作含义不清。 */
const confirmPositiveText = computed(() => {
  const action = pending.value?.action;
  return action === "CLOSE_LONG" || action === "CLOSE_SHORT" ? "确认平仓" : "确认提交";
});
/** F-109：确认时复核失败要保留弹窗与错误。NDialog 的 positive-click 会紧接着
 *  触发一次 update:show(false)→cancel；用该标志吞掉这一次“自动取消”，
 *  让用户看到提示并重新确认（真正点“取消”时仍会关闭）。 */
let _keepConfirmOpen = false;

/** F-109：确认复核失败时保留弹窗；只吞掉 NDialog 紧接着的自动 cancel。 */
function _rejectConfirm(message: string) {
  confirmError.value = message;
  _keepConfirmOpen = true;
  setTimeout(() => {
    _keepConfirmOpen = false;
  }, 0);
}
/** F-10：平仓体验层去抖（<1s）与终态跟踪器（仅用于失败 toast，不渲染）。 */
const _lastCloseAt = new Map<string, number>();
const _closeTrackers = new Set<CloseTaskTracker>();
/** 上下文 epoch：组件卸载（SymbolView 切账号会重建面板）后在途 create 不得再挂 tracker/弹旧 toast。 */
let _closeEpoch = 0;

/** 手工报单异步拒单（由 OrderStatusNotifier 派发）：只接受与当前最近一次受理匹配的 signal_id。 */
function _onManualOrderStatusError(event: Event): void {
  const detail = (event as CustomEvent<ManualOrderStatusErrorDetail>).detail;
  if (!detail || typeof detail.signal_id !== "string") return;
  if (detail.signal_id !== lastSubmittedSignalId.value) return;
  const accountId = submitAccountId.value;
  if (accountId !== null && detail.account_id !== accountId) return;
  const messageText =
    typeof detail.message === "string" && detail.message.trim() !== "" ? detail.message.trim() : "报单已被网关拒绝，请到挂单/委托列表核对后重试";
  resultMsg.value = null;
  errorMsg.value = messageText;
}

onMounted(() => {
  window.addEventListener(MANUAL_ORDER_STATUS_ERROR_EVENT, _onManualOrderStatusError);
});

onBeforeUnmount(() => {
  window.removeEventListener(MANUAL_ORDER_STATUS_ERROR_EVENT, _onManualOrderStatusError);
  _closeEpoch += 1;
  for (const tracker of _closeTrackers) tracker.stop();
  _closeTrackers.clear();
});

const priceTypes: PriceType[] = ["OPPONENT", "LIMIT", "MARKET", "LAST"];

const topBook = computed(() => topOfBook(props.quote));
const lastPrice = computed(() => quoteDisplayLast(props.quote));
const priceVisible = computed(() => quotePriceVisible(props.quote));
const quoteChange = computed(() => quoteChangePct(props.quote));

/** LIVE 且行情不可执行时，前端阻断开仓/保护单/R-10 入口（后端仍 fail-closed）。
 *  平仓入口保留，但必须提示「需实时柜台校验」——平仓是否允许由后端/Q-4 裁决。 */
const openBlockedReason = computed(() => liveOpenBlockedReason(props.quote, props.environment));
/** 平仓提示：仅在实盘行情不可执行时出现（SIM 无此要求）。 */
const closeQuoteNote = computed<string | null>(() => {
  if (!openBlockedReason.value) return null;
  return "平仓仍可提交，但需实时柜台校验，后端可能以行情不可用拒绝";
});

const manualPrice = ref<number | null>(null);
const stopLossPrice = ref<number | null>(null);
const takeProfitPrice = ref<number | null>(null);
watch(
  () => [props.contract, lastPrice.value] as const,
  () => {
    manualPrice.value = lastPrice.value;
  },
  { immediate: true },
);

/** 数量只允许正整数（R-07）：输入框清空/小数/越界都在这里归一。 */
watch(quantity, (value) => {
  const next = Number.isInteger(value) ? Math.min(1000, Math.max(1, value)) : 1;
  if (next !== value) quantity.value = next;
});

/** F-03：平仓合约池只来自实际持仓；无持仓合约信息时回退到面板合约（后端拒绝兜底）。
 *  开仓永远用 props.contract，不受这里影响。 */
const closeContractPool = computed<string[]>(() => {
  const held = props.closeContracts ?? [];
  return held.length > 0 ? held : [props.contract];
});
const closeContract = ref<string>(closeContractPool.value[0] ?? props.contract);
const closeContractOptions = computed(() => closeContractPool.value.map((contract) => ({ label: contract, value: contract })));
/** 换月（行情主力 ≠ 持仓合约）或多合约持仓时才展示，常规场景不增加视觉噪音。 */
const showCloseContract = computed(() => closeContractPool.value.length > 1 || closeContract.value !== props.contract);
// 持仓刷新后：原选择仍有效就保留；持仓合约消失则切到当前池首项，绝不回落到行情主力。
watch(
  () => [props.closeContracts, props.contract] as const,
  () => {
    const pool = closeContractPool.value;
    if (pool.includes(closeContract.value)) return;
    closeContract.value = pool[0] ?? props.contract;
  },
);

/** F-03：平仓动作的目标合约；开仓仍按行情/当前合约。 */
function _contractFor(action: OrderAction): string {
  const isClose = action === "CLOSE_LONG" || action === "CLOSE_SHORT";
  return isClose ? closeContract.value : props.contract;
}

/** 三键平仓：方向由当前平仓合约的实际持仓解析——单边自动定向，双边让用户选，
 *  无仓不可平。切换平仓合约或持仓刷新后，旧选择若不再适用就清空，
 *  避免把 A 合约的方向带到 B 合约（方向与合约必须同源）。 */
const closeActionChoice = ref<"CLOSE_LONG" | "CLOSE_SHORT" | null>(null);
const closeResolution = computed(() => resolveCloseSide(props.positions, closeContract.value));
watch(closeContract, () => {
  closeActionChoice.value = null;
});
watch(
  () => closeResolution.value.side,
  (side) => {
    if (side !== null) closeActionChoice.value = null;
  },
);
const resolvedCloseAction = computed<OrderAction | null>(() => {
  const { side, reason } = closeResolution.value;
  if (side === "LONG") return "CLOSE_LONG";
  if (side === "SHORT") return "CLOSE_SHORT";
  return reason === "AMBIGUOUS" ? closeActionChoice.value : null;
});

/** 当前价型下按动作方向取价（平多卖出→买一，平空买入→卖一）。 */
function _orderPrice(action: OrderAction): number | null {
  switch (priceType.value) {
    case "OPPONENT":
      return resolveOpponentPrice(props.quote, isBuyAction(action));
    case "LIMIT":
      return manualPrice.value;
    case "LAST":
      return lastPrice.value;
    default:
      return null; // 市价
  }
}

/** 面板委托价展示（买开视角）。 */
const displayPrice = computed(() => _orderPrice("OPEN_LONG"));

/** 平仓方向的可平量边界；非柜台权威快照或开仓返回 null（不做前端限制）。
 *  brokerOk=false（对账不一致）或 checked_at 陈旧/缺失时同样返回 null：
 *  陈旧快照只用于展示，不据此禁用/截断平仓（交后端 409 兜底）。
 *  contract 显式传入：提交阶段按确认框固定的合约计算，不受确认期间持仓刷新影响。 */
function _closeableLimit(action: OrderAction, contract = closeContract.value): number | null {
  if (props.positionSource !== "BROKER" || props.positionsError) return null;
  if (props.brokerOk === false) return null;
  if (props.brokerCheckedAt && isSnapshotStale(props.brokerCheckedAt)) return null;
  const limits = closeableOf(props.positions, contract);
  if (action === "CLOSE_LONG") return limits.long;
  if (action === "CLOSE_SHORT") return limits.short;
  return null;
}

/** 平仓数量不得超过对应方向可平量；返回是否仍可提交。
 *  开仓/非 BROKER 不限额；可平量为 0 时按钮已禁用，这里兜底防 Enter/程序化调用。 */
function _applyCloseLimit(action: OrderAction, contract = closeContract.value): boolean {
  const limit = _closeableLimit(action, contract);
  if (limit === null) return true;
  if (limit <= 0) return false;
  if (quantity.value > limit) quantity.value = limit;
  return true;
}

/** 平仓按钮提示：面向用户说明报单方向与本次手数，不暴露 direction 等内部字段；
 *  不可用时说明原因。实盘行情不可执行时追加「需实时柜台校验」。 */
const closeTitle = computed<string>(() => {
  const action = resolvedCloseAction.value;
  let text: string;
  if (action === null) {
    text = closeResolution.value.reason === "AMBIGUOUS" ? "平仓不可用：多空双向持仓，请先选择平多/平空" : `${closeContract.value} 无可平持仓（或持仓方向未知）`;
  } else {
    const side = action === "CLOSE_LONG" ? "卖出" : "买入";
    text = `${ORDER_ACTION_LABELS[action]}（${side} ${quantity.value} 手）`;
  }
  return closeQuoteNote.value ? `${text}；${closeQuoteNote.value}` : text;
});

/** 无仓/双边未选时，除 title 外给可见灰字提示（按钮 disabled 不可聚焦也能看到）。 */
const closeHint = computed<string | null>(() => {
  if (resolvedCloseAction.value !== null) return null;
  return closeResolution.value.reason === "AMBIGUOUS" ? "请选择平仓方向" : "当前无可平持仓";
});

/** F-109：摘要必须由最终 payload 生成，而不是另读一份可变组件状态。
 *  市价只保留一个价格型描述，避免「市价（按对手价追单）（市价）」重复。 */
function _summary(action: OrderAction, payload: Omit<ManualOrderIn, "account_id">): string {
  const head = `${payload.contract} ${ORDER_ACTION_LABELS[action]} ${payload.quantity} 手`;
  if (payload.price_type === "MARKET") {
    return `${head} · 市价（按对手价追单）`;
  }
  const price = payload.limit_price !== null ? fmt(payload.limit_price) : "--";
  return `${head} @ ${price}（${PRICE_TYPE_LABELS[priceType.value]}）`;
}

/** 平仓按钮：方向未解析（无仓/双边未选）时直接返回；按钮 disabled 之外的兜底
 *  （程序化/回车路径不得提交无方向的平仓）。 */
function _submitClose() {
  const action = resolvedCloseAction.value;
  if (!action) return;
  _submit(action);
}

function _submit(action: OrderAction) {
  const isClose = action === "CLOSE_LONG" || action === "CLOSE_SHORT";
  const contract = _contractFor(action);
  if (!hasAccount.value) {
    const text = "未激活交易账号，无法下单；请先在交易账号页激活";
    if (isClose) message.error(text, { duration: CLOSE_TOAST_DURATION_MS });
    else errorMsg.value = text;
    return;
  }
  // 实盘行情不可执行时开仓入口 fail-closed（确认框回车路径同样在 _confirm 复核）。
  if (!isClose && openBlockedReason.value) {
    errorMsg.value = openBlockedReason.value;
    return;
  }
  if (submitting.value) return;
  if (!_applyCloseLimit(action)) {
    if (isClose) message.error(closeFailureText(contract, "0"), { duration: CLOSE_TOAST_DURATION_MS });
    return;
  }
  const validation = validateOrder({
    action,
    quantity: quantity.value,
    priceType: priceType.value,
    manualPrice: manualPrice.value,
    quote: props.quote,
  });
  if (validation) {
    if (isClose) message.error(validation, { duration: CLOSE_TOAST_DURATION_MS });
    else errorMsg.value = validation;
    return;
  }
  errorMsg.value = null;
  confirmError.value = null;
  // F-109：打开确认框即冻结 payload；摘要由同一 payload 生成，提交时不再读可变状态。
  const payload = buildOrderPayload({
    contract,
    action,
    priceType: priceType.value,
    quote: props.quote,
    manualPrice: manualPrice.value,
    quantity: quantity.value,
    stopLossPrice: stopLossPrice.value,
    takeProfitPrice: takeProfitPrice.value,
  });
  pending.value = {
    action,
    // F-03：打开确认框即固定目标合约（持仓刷新/行情换月不得改变用户正在确认的合约）。
    contract,
    summary: _summary(action, payload),
    // 确认框打开即固定幂等键：后续提交/重试复用，不每次提交新生成。
    requestId: isClose ? newClientRequestId() : null,
    payload,
  };
}

function _confirm() {
  const current = pending.value;
  if (!current || submitting.value) return;
  if (current.action === "CLOSE_LONG" || current.action === "CLOSE_SHORT") {
    if (!hasAccount.value) {
      // 账号在确认期间失效（切换/退出）→ 不关闭弹窗，提示留在弹窗内。
      _rejectConfirm("未激活交易账号，无法平仓；请先在「交易账号」页激活账号");
      return;
    }
    // F-109：确认期间可平量可能被持仓刷新降低。这里不静默改量、不静默关闭：
    // 可平量降到 0 或低于已确认数量时，弹窗保持打开并给出可见提示，由用户重新确认。
    const limit = _closeableLimit(current.action, current.contract);
    if (limit !== null) {
      if (limit <= 0) {
        _rejectConfirm(`${current.contract} 当前方向已无可平持仓，请刷新持仓后重试`);
        return;
      }
      if (current.payload.quantity > limit) {
        _rejectConfirm(`${current.contract} 可平持仓已降至 ${limit} 手，请关闭确认框后重新选择数量`);
        return;
      }
    }
    // F-10：复核通过后确认即关闭，不等 HTTP；失败只 toast。
    pending.value = null;
    confirmError.value = null;
    void _submitCloseAsync(current.action, current.requestId, current.contract, current.payload);
    return;
  }
  if (!hasAccount.value) {
    // 账号在确认期间失效（切换/退出）→ 不提交，错误留在弹窗内。
    _rejectConfirm("未激活交易账号，无法下单；请先在「交易账号」页激活账号");
    return;
  }
  // F-107：按钮 disabled 不阻止确认框回车直调，提交前必须复核行情门。
  // naive-ui dialog 的 positive-click 会触发一次关闭，因此这里把原因落到面板错误
  // （confirmError 会随弹窗一起消失，用户看不到）。
  if (openBlockedReason.value) {
    pending.value = null;
    confirmError.value = null;
    errorMsg.value = openBlockedReason.value;
    return;
  }
  submitting.value = true;
  errorMsg.value = null;
  confirmError.value = null;
  void _submitOpen(current.payload);
}

/** 开仓：保持原同步契约（await 结果；失败在弹窗内展示）。
 *  F-109：payload 已在打开确认框时冻结，确认后不再读行情/数量等可变状态。 */
async function _submitOpen(payload: Omit<ManualOrderIn, "account_id">) {
  const accountId = submitAccountId.value;
  if (accountId === null) {
    confirmError.value = "未激活交易账号，无法下单；请先在「交易账号」页激活账号";
    return;
  }
  try {
    const result = await placeManualOrder({
      ...payload,
      // 显式账号，后端不再按“当前用户激活账号”隐式推断。
      account_id: accountId,
    });
    const plans = (result.plans as { offset: string; quantity: string }[] | undefined) ?? [];
    const signalId = typeof result.signal_id === "string" && result.signal_id.trim() !== "" ? result.signal_id.trim() : null;
    lastSubmittedSignalId.value = signalId;
    resultMsg.value = plans.length > 1 ? `已拆单提交：${plans.map((p) => `${p.offset}×${p.quantity}`).join(" + ")}` : "已提交，执行结果见成交回流";
    // 成功才关闭；失败保留弹窗，错误显示在弹窗内（V20）
    pending.value = null;
    confirmError.value = null;
    // 受理成功仅代表已入队；通知 Notifier 短时监听该 signal_id 的异步拒单，拒单时撤回成功提示。
    if (signalId !== null) {
      window.dispatchEvent(
        new CustomEvent<ManualOrderSubmittedDetail>(MANUAL_ORDER_SUBMITTED_EVENT, {
          detail: { account_id: accountId, signal_id: signalId, contract: payload.contract },
        }),
      );
    }
  } catch (e) {
    // S-12：中文主文案 + 下一步；交易保护错误带模式/阈值恢复指引；API 原文只作调试，不展示。
    confirmError.value = tradeGuardErrorText(e);
  } finally {
    submitting.value = false;
  }
}

/** 平仓：fire-and-forget；失败/处理中只 toast（品种 + 剩余手数），不渲染任务信息。
 *  F-109：requestId/contract/payload 均由打开确认框时固定，提交时原样携带；
 *  确认后到发请求前的极小窗口若可平量再次变化，只提示、不静默改量/关闭。 */
async function _submitCloseAsync(action: OrderAction, requestId: string | null, contract: string, payload: Omit<ManualOrderIn, "account_id">) {
  const epoch = _closeEpoch;
  const accountId = submitAccountId.value;
  if (accountId === null) {
    message.error("未激活交易账号，无法平仓；请先在「交易账号」页激活账号", {
      duration: CLOSE_TOAST_DURATION_MS,
    });
    return;
  }
  const limit = _closeableLimit(action, contract);
  if (limit !== null) {
    if (limit <= 0) {
      message.error(`${contract} 当前方向已无可平持仓，请刷新持仓后重试`, {
        duration: CLOSE_TOAST_DURATION_MS,
      });
      return;
    }
    if (payload.quantity > limit) {
      message.error(`${contract} 可平持仓已降至 ${limit} 手，请重新选择数量`, {
        duration: CLOSE_TOAST_DURATION_MS,
      });
      return;
    }
  }
  const key = closeDebounceKey(payload.contract, payload.direction);
  const now = Date.now();
  if (withinCloseDebounce(_lastCloseAt.get(key), now)) return;
  _lastCloseAt.set(key, now);
  try {
    const accepted = await closeTaskApi.create({
      // 人工平仓同样显式携带当前激活账号。
      account_id: accountId,
      contract: payload.contract,
      direction: payload.direction,
      offset: "CLOSE",
      quantity: payload.quantity,
      price_type: payload.price_type,
      limit_price: payload.limit_price ?? null,
      // 兜底仅覆盖非正常路径（正常都由确认框携带）；不改变“打开时生成”的语义。
      client_request_id: requestId ?? newClientRequestId(),
    });
    // 卸载/切账号后返回的旧 create：不再启动轮询，也不刷新旧上下文。
    if (epoch !== _closeEpoch) return;
    // 202 受理：短暂确认即可（≤3s），不暗示已成交、不带任务信息（F-10）。
    message.success(closeSubmittedText(accepted.contract ?? contract), {
      duration: CLOSE_SUBMITTED_TOAST_MS,
    });
    const tracker = trackCloseTask(accepted, (contract, remaining) => {
      if (epoch !== _closeEpoch) return;
      message.error(closeFailureText(contract, remaining), { duration: CLOSE_TOAST_DURATION_MS });
    });
    _closeTrackers.add(tracker);
    emit("close-submitted");
  } catch (e) {
    // 旧上下文的失败不再打扰新账号。
    if (epoch !== _closeEpoch) return;
    // 交易保护阻断（如全部暂停/频率拦截）：显示可读原因与恢复指引，不套用通用“剩余 -- 手”文案。
    const guardText = guardOnlyErrorText(e);
    if (guardText !== null) {
      message.error(`${contract} 平仓失败：${guardText}`, { duration: CLOSE_TOAST_DURATION_MS });
      return;
    }
    const toast = closeErrorToast(e, contract);
    if (toast.type === "warning") {
      message.warning(toast.text, { duration: CLOSE_TOAST_DURATION_MS });
    } else {
      message.error(toast.text, { duration: CLOSE_TOAST_DURATION_MS });
    }
  }
}

/** 提交中禁止取消/关闭确认框，避免“请求未返回但提示已消失”。
 *  F-109：确认复核失败时 NDialog 会紧接一次自动 cancel，此时保留弹窗和错误。 */
function _cancelConfirm() {
  if (submitting.value) return;
  if (_keepConfirmOpen) {
    _keepConfirmOpen = false;
    return;
  }
  pending.value = null;
  confirmError.value = null;
}

/** 数量快捷：−10/−5/+5/+10，结果钳制在 1–1000 的整数（R-07）。 */
function _adjust(delta: number) {
  const base = Number.isFinite(quantity.value) ? Math.trunc(quantity.value) : 1;
  quantity.value = Math.min(1000, Math.max(1, base + delta));
}
</script>

<template>
  <n-card :title="compact ? undefined : '下单面板'" size="small" class="order-panel">
    <template v-if="!compact" #header-extra>
      <n-tag size="small" :bordered="false" type="info">人工优先 · 不经策略风控</n-tag>
    </template>

    <n-alert v-if="!hasAccount" type="warning" title="未激活交易账号，无法下单" style="margin-bottom: 10px" data-testid="order-no-account">
      <n-button size="tiny" tertiary @click="$router.push('/accounts')">前往交易账号页</n-button>
    </n-alert>
    <n-alert
      v-else-if="positionsError"
      type="error"
      :title="`持仓数据加载失败：${errorText(positionsError)}`"
      style="margin-bottom: 10px"
      data-testid="order-positions-error"
    />
    <!-- 实盘行情不可执行 → 开仓/保护单/R-10 前端入口阻断；平仓保留并提示柜台校验 -->
    <n-alert v-if="openBlockedReason" type="warning" :title="openBlockedReason" style="margin-bottom: 10px" data-testid="order-quote-blocked">
      <span v-if="closeQuoteNote" class="op-quote-note">{{ closeQuoteNote }}</span>
    </n-alert>
    <!-- 提交类错误：5s 自动消失；提交中禁关闭。 -->
    <ErrorNotice :message="errorMsg" :auto-dismiss-ms="5000" :busy="submitting" data-testid="order-error" @close="errorMsg = null" />
    <n-alert v-if="resultMsg" type="success" :title="resultMsg" style="margin-bottom: 10px" />

    <div class="op-contract">
      <span class="op-contract-code num">{{ contract }}</span>
      <QuoteSourceBadge :quote="quote" compact :empty-label="'暂无行情'" />
      <span class="op-contract-quote num" v-if="priceVisible">
        最新 <b :class="changeClass(quoteChange)">{{ fmt(lastPrice) }}</b>
        <span :class="changeClass(quoteChange)">{{ fmtPct(quoteChange) }}</span>
      </span>
      <span v-else class="text-tertiary">无实时行情</span>
    </div>

    <div class="op-label">价格类型</div>
    <div class="op-pricetypes">
      <button v-for="pt in priceTypes" :key="pt" class="op-pt" :class="{ active: priceType === pt }" @click="priceType = pt">
        {{ PRICE_TYPE_LABELS[pt] }}
      </button>
    </div>

    <div class="op-label">
      委托价
      <span class="op-askbid num" v-if="priceVisible && (topBook.bid !== null || topBook.ask !== null)">
        买一 {{ fmt(topBook.bid) }} / 卖一 {{ fmt(topBook.ask) }}
      </span>
    </div>
    <n-input-number v-if="priceType === 'LIMIT'" v-model:value="manualPrice" :min="0" :step="1" size="small" style="width: 100%" />
    <div v-else class="op-price-display num">
      {{ priceType === "MARKET" ? "市价（按对手价追单）" : displayPrice !== null ? fmt(displayPrice) : "--" }}
    </div>

    <div class="op-label">止损价（可选）</div>
    <n-input-number v-model:value="stopLossPrice" :min="0" :step="1" size="small" style="width: 100%" placeholder="不设置止损" />
    <div class="op-label">止盈价（可选）</div>
    <n-input-number v-model:value="takeProfitPrice" :min="0" :step="1" size="small" style="width: 100%" placeholder="不设置止盈" />

    <div class="op-label">
      数量（手）
      <!-- F-10：不展示可平数量，只保留来源标识（持仓仍以后端为准）。 -->
      <span v-if="hasAccount" class="op-position-source" data-testid="order-position-source">
        <SourceBadge :source="positionSource" :checked-at="brokerCheckedAt" broker-label="CTP 柜台" local-label="本地投影" :failed="!!positionsError" />
      </span>
    </div>
    <div class="op-qty">
      <n-button size="small" :disabled="quantity <= 1" data-testid="order-qty-minus10" @click="_adjust(-10)"> −10 </n-button>
      <n-button size="small" :disabled="quantity <= 1" data-testid="order-qty-minus5" @click="_adjust(-5)"> −5 </n-button>
      <!-- precision=0：输入框层面就拒绝小数；watch 再归一空值/越界（R-07） -->
      <n-input-number
        v-model:value="quantity"
        :min="1"
        :max="1000"
        :precision="0"
        :step="1"
        size="small"
        style="flex: 1 1 80px; min-width: 76px"
        data-testid="order-quantity"
      />
      <n-button size="small" :disabled="quantity >= 1000" data-testid="order-qty-plus5" @click="_adjust(5)"> +5 </n-button>
      <n-button size="small" :disabled="quantity >= 1000" data-testid="order-qty-plus10" @click="_adjust(10)"> +10 </n-button>
    </div>

    <div v-if="showCloseContract" class="op-label op-close-contract">
      <span>平仓合约</span>
      <!-- F-03：平仓只能落在实际持仓合约上；多合约时由用户明确选择。 -->
      <n-select
        v-if="closeContractOptions.length > 1"
        v-model:value="closeContract"
        :options="closeContractOptions"
        size="tiny"
        style="width: 132px"
        data-testid="order-close-contract"
      />
      <span v-else class="num" data-testid="order-close-contract">{{ closeContract }}</span>
    </div>

    <!-- 双边持仓：方向无法自动确定，必须显式选择；切换平仓合约会重置选择 -->
    <div v-if="closeResolution.reason === 'AMBIGUOUS'" class="op-close-dir" data-testid="order-close-direction">
      <span class="op-close-dir-label">平仓方向（多空双向）</span>
      <div class="op-close-dir-btns">
        <button
          class="op-pt"
          :class="{ active: closeActionChoice === 'CLOSE_LONG' }"
          :disabled="!hasAccount"
          data-testid="order-close-direction-long"
          @click="closeActionChoice = 'CLOSE_LONG'"
        >
          平多
        </button>
        <button
          class="op-pt"
          :class="{ active: closeActionChoice === 'CLOSE_SHORT' }"
          :disabled="!hasAccount"
          data-testid="order-close-direction-short"
          @click="closeActionChoice = 'CLOSE_SHORT'"
        >
          平空
        </button>
      </div>
    </div>

    <div class="op-actions">
      <button
        class="op-btn op-buy"
        :disabled="submitting || !hasAccount || !!openBlockedReason"
        :title="openBlockedReason ?? undefined"
        data-testid="order-open-long"
        @click="_submit('OPEN_LONG')"
      >
        买开
      </button>
      <button
        class="op-btn op-sell"
        :disabled="submitting || !hasAccount || !!openBlockedReason"
        :title="openBlockedReason ?? undefined"
        data-testid="order-open-short"
        @click="_submit('OPEN_SHORT')"
      >
        卖开
      </button>
      <!-- 开仓组与平仓组之间加分隔，降低误触；1px 列固定，760 宽度不溢出 -->
      <span class="op-actions-divider" aria-hidden="true" />
      <button
        class="op-btn op-close"
        :disabled="submitting || !hasAccount || resolvedCloseAction === null"
        :title="closeTitle"
        data-testid="order-close"
        @click="_submitClose"
      >
        平仓
      </button>
    </div>
    <!-- 平仓不可用时按钮 disabled 不可聚焦，必须在可见区域给出灰字原因 -->
    <p v-if="closeHint" class="op-close-hint" data-testid="order-close-hint">
      {{ closeHint }}
    </p>

    <OrderConfirmModal
      :show="pending !== null"
      :title="pending ? `${ORDER_ACTION_LABELS[pending.action]}确认` : '下单确认'"
      :summary="pending?.summary ?? ''"
      :submitting="submitting"
      :error="confirmError"
      :destructive="pending?.action === 'CLOSE_LONG' || pending?.action === 'CLOSE_SHORT'"
      :positive-text="confirmPositiveText"
      @confirm="_confirm"
      @cancel="_cancelConfirm"
      @dismiss-error="confirmError = null"
    />
  </n-card>
</template>

<style scoped>
.order-panel {
  background: var(--bg-surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
}
.op-contract {
  display: flex;
  align-items: baseline;
  gap: 10px;
  margin-bottom: 12px;
  flex-wrap: wrap;
}
.op-quote-note {
  font-size: 12px;
}
.op-contract-code {
  font-size: 15px;
  font-weight: 600;
}
.op-contract-quote {
  font-size: 12px;
  color: var(--text-secondary);
}
.op-label {
  display: flex;
  justify-content: space-between;
  font-size: 12px;
  color: var(--text-secondary);
  margin: 10px 0 4px;
}
.op-askbid,
.op-position-source {
  color: var(--text-tertiary);
}
.op-close-contract {
  align-items: center;
}
.op-close-contract .num {
  font-weight: 600;
  color: var(--text-primary);
}
.op-position-source {
  display: inline-flex;
  align-items: center;
  justify-content: flex-end;
  gap: 6px;
  flex-wrap: wrap;
}
.op-pricetypes {
  display: grid;
  grid-template-columns: repeat(4, 1fr);
  gap: 4px;
}
.op-pt {
  padding: 5px 0;
  font-size: 12px;
  background: var(--bg-surface-2);
  color: var(--text-secondary);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  cursor: pointer;
  transition: var(--transition);
}
.op-pt:hover {
  border-color: var(--accent);
}
.op-pt.active {
  background: var(--accent-soft);
  border-color: var(--accent);
  color: var(--accent);
}
.op-price-display {
  padding: 5px 11px;
  font-size: 13px;
  background: var(--bg-surface-2);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  color: var(--text-primary);
}
.op-qty {
  display: flex;
  align-items: center;
  gap: 4px;
  flex-wrap: wrap;
}
/* 侧栏宽度有限：四个快捷按钮压缩内边距，保证 1280 首屏不换行 */
.op-qty :deep(.n-button) {
  padding-left: 6px;
  padding-right: 6px;
}
.op-close-dir {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-top: 10px;
  font-size: 12px;
  color: var(--text-secondary);
}
.op-close-dir-btns {
  display: flex;
  gap: 4px;
}
.op-close-dir-btns .op-pt {
  padding: 4px 14px;
}
.op-close-dir-btns .op-pt:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}
.op-actions {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1fr) 1px minmax(0, 1fr);
  gap: 6px;
  margin-top: 14px;
}
.op-actions-divider {
  background: var(--border-strong);
  border-radius: 1px;
}
.op-close-hint {
  margin: 6px 0 0;
  font-size: 12px;
  line-height: 1.5;
  color: var(--text-tertiary);
}
.op-btn {
  padding: 9px 0;
  font-size: 14px;
  font-weight: 600;
  border: none;
  border-radius: var(--radius-md);
  cursor: pointer;
  color: #fff;
  transition: var(--transition);
}
.op-btn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}
.op-buy {
  background: var(--up);
}
.op-sell {
  background: var(--down);
}
.op-close {
  background: var(--bg-surface-2);
  color: var(--text-primary);
  border: 1px solid var(--border-strong);
}
</style>
