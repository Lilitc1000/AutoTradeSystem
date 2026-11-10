<script setup lang="ts">
/** 交易主页（P1）：资金六项 + 持仓表（行内平仓）+ 当前挂单（S-01）+ 成交动态。
 *  Wave 3：账号上下文强制、loading/empty/error 三态、来源/新鲜度统一展示。
 *  W12-A/S-01：当前挂单只消费后端 `orders?open=true`（前端不自行筛活动单）；
 *  撤单/改价改量均二次确认，失败文案走 errorText（504/502 有专门补偿提示）。 */
import { computed, h, onMounted, onUnmounted, ref } from "vue";
import { useRouter } from "vue-router";
import {
  NAlert,
  NButton,
  NCard,
  NDataTable,
  NEmpty,
  NInputNumber,
  NModal,
  NSpace,
  NSpin,
  NTag,
  useMessage,
} from "naive-ui";
import OpenOrdersCard from "../components/OpenOrdersCard.vue";
import OrderConfirmModal from "../components/OrderConfirmModal.vue";
import SourceBadge from "../components/SourceBadge.vue";
import TradeDetailModal from "../components/TradeDetailModal.vue";
import { errorText, parseError } from "../lib/errors";
import type { StreamError } from "../api/stream";
import { useAccountStore } from "../stores/account";
import { useMarketStore } from "../stores/market";
import { useTradeAccountsStore } from "../stores/tradeAccounts";
import { useTradingStore } from "../stores/trading";
import { placeManualOrder } from "../api/manual_order";
import { ordersApi } from "../api/orders";
import { buildAmendPayload, changeClass, fmt } from "../lib/order";
import { orderDirectionLabel, orderOffsetLabel, orderStatusLabel } from "../lib/status_text";
import type { Order, Position, Trade } from "../api/types";

const account = useAccountStore();
const market = useMarketStore();
const tradeAccounts = useTradeAccountsStore();
const trading = useTradingStore();
const router = useRouter();
const message = useMessage();

const summary = computed(() => account.summary);
const positions = computed(() => account.positions);
/** 行内平仓确认：提交中按钮 loading（F-02：必须与详情页走同一确认框）。 */
const closing = ref<string | null>(null);
const closePending = ref<(Position & { last: number | null }) | null>(null);
const closeSubmitting = ref(false);
const closeError = ref<string | null>(null);
const tradeDetailOpen = ref(false);
const tradeDetailId = ref<number | null>(null);

const hasAccount = computed(() => tradeAccounts.activeId !== null);
const tradeAccount = computed(() => tradeAccounts.active);
const accountsLoading = computed(() => !tradeAccounts.loaded && !tradeAccounts.error);
const noActiveAccount = computed(() => tradeAccounts.loaded && tradeAccounts.activeId === null);
const accountsError = computed(() => tradeAccounts.error);
/** 资金/持仓数据错误（账号列表错误由 account.refresh 转成同一字段）。 */
const accountError = computed(() => account.error);
const dataFailed = computed(() => account.status === "error");

/** 合并 account/trading 两条 SSE 的连接错误：401 优先（需重新登录），其次终止性错误。 */
const streamIssue = computed<StreamError | null>(() => {
  const issues = [account.streamError, trading.streamError].filter(
    (item): item is StreamError => item !== null,
  );
  if (issues.length === 0) return null;
  return (
    issues.find((item) => item.status === 401) ??
    issues.find((item) => !item.retryable) ??
    issues[0]
  );
});
const streamActionText = computed(() => (streamIssue.value?.status === 401 ? "重新登录" : "立即重试"));

function handleStreamAction() {
  if (streamIssue.value?.status === 401) {
    // 全局 401 自动登出后置；这里只引导用户重新登录，不擅自清会话。
    account.stopStream();
    trading.stopStream();
    void router.push("/login");
    return;
  }
  account.retryStream();
  trading.retryStream();
}
const hasPositionData = computed(
  () => account.status === "ready" || (account.status === "error" && account.positions.length > 0),
);

/** 无激活账号或数据缺失时统一用 --，不把 0/本地估算冒充真实金额。 */
function money(value: string | null | undefined): string {
  return hasAccount.value ? fmt(value) : "--";
}

function riskText(): string {
  if (!hasAccount.value || !summary.value) return "--";
  const ratio = summary.value.risk_ratio;
  if (ratio === undefined || ratio === null || ratio === "") return "--";
  return `${(Number(ratio) * 100).toFixed(1)}%`;
}

/** 成交动态（S-01/S-07）：只含成交，不混入挂单/撤单（挂单归当前挂单卡）。
 *  A 已接线的 `trade.fill` SSE 由 account store 消费并刷新 trades，这里只消费结果。
 *  行点击打开 C06b 详情，与 K 线买卖点共用同一个 TradeDetailModal。 */
const recentFeed = computed<Trade[]>(() => account.trades.slice(0, 8));
/** V13 三态：首屏加载中不显示“暂无成交”，避免空白卡误导。 */
const feedLoading = computed(
  () => (account.status === "loading" || account.status === "idle") && recentFeed.value.length === 0,
);

function openTradeDetail(trade: Trade) {
  if (!Number.isFinite(trade.id)) return;
  tradeDetailId.value = trade.id;
  tradeDetailOpen.value = true;
}

/** 成交行方向：开仓按报单方向显示买卖，平仓显示平多/平空（V17 中文）。 */
function feedAction(trade: Trade): string {
  const close = trade.offset === "CLOSE" || trade.offset === "CLOSE_TODAY" || trade.offset === "CLOSE_YESTERDAY";
  if (close) {
    if (trade.direction === "SHORT") return "平多";
    if (trade.direction === "LONG") return "平空";
    return "平仓";
  }
  if (trade.direction === "LONG") return "买多";
  if (trade.direction === "SHORT") return "卖空";
  return orderOffsetLabel(trade.offset ?? "");
}

/** 成交动作色：开仓买红卖绿，平仓灰（与 K 线买卖点同色系，V21）。 */
function feedActionClass(trade: Trade): string {
  const close = trade.offset === "CLOSE" || trade.offset === "CLOSE_TODAY" || trade.offset === "CLOSE_YESTERDAY";
  if (close) return "text-flat";
  if (trade.direction === "LONG") return "text-up";
  if (trade.direction === "SHORT") return "text-down";
  return "";
}

/** 品种元数据（乘数/保证金率）。 */
const meta = computed(() => {
  const map: Record<string, { multiplier: number; marginRate: number }> = {};
  for (const item of market.instruments) {
    map[item.symbol] = { multiplier: Number(item.multiplier) || 1, marginRate: Number(item.margin_rate) || 0.1 };
  }
  return map;
});

/** 持仓 enriched：现价/浮动盈亏/保证金（展示辅助，非账本权威）。 */
const enriched = computed(() =>
  positions.value.map((p) => {
    const m = meta.value[p.symbol];
    const quote = market.quotes[p.symbol];
    const last = quote ? Number(quote.last) : null;
    const avg = p.avg_price !== null ? Number(p.avg_price) : null;
    const qty = Number(p.quantity) || 0;
    const multiplier = m?.multiplier ?? 1;
    const marginRate = m?.marginRate ?? 0.1;
    const pnl = last !== null && avg !== null ? (last - avg) * qty * multiplier * (p.direction === "LONG" ? 1 : -1) : null;
    const margin = last !== null ? qty * last * multiplier * marginRate : null;
    return { ...p, last, pnl, margin };
  }),
);

/** 点击持仓行进入对应品种详情；行内平仓按钮不触发跳转。 */
function positionRowProps(row: (typeof enriched.value)[number]) {
  return {
    style: "cursor: pointer;",
    onClick: (event: MouseEvent) => {
      const target = event.target as HTMLElement | null;
      if (target?.closest("button")) return;
      void router.push(`/market/${encodeURIComponent(row.symbol)}`);
    },
  };
}

const positionColumns = [
  {
    title: "合约",
    key: "contract",
    render: (row: (typeof enriched.value)[number]) => h(
      "span",
      { class: "num" },
      row.contract,
    ),
  },
  {
    title: "方向",
    key: "direction",
    render: (row: (typeof enriched.value)[number]) =>
      h(NTag, { type: row.direction === "LONG" ? "error" : "success", size: "small", bordered: false }, () => (row.direction === "LONG" ? "多" : "空")),
  },
  { title: "手数", key: "quantity", render: (row: (typeof enriched.value)[number]) => h("span", { class: "num" }, fmt(row.quantity, 0)) },
  {
    title: "今/昨",
    key: "split",
    render: (row: (typeof enriched.value)[number]) =>
      h("span", { class: "num text-secondary" }, `${fmt(row.today_quantity, 0)} / ${fmt(row.yesterday_quantity, 0)}`),
  },
  { title: "均价", key: "avg_price", render: (row: (typeof enriched.value)[number]) => h("span", { class: "num" }, fmt(row.avg_price)) },
  { title: "最新价", key: "last", render: (row: (typeof enriched.value)[number]) => h("span", { class: "num" }, fmt(row.last)) },
  {
    title: "浮动盈亏",
    key: "pnl",
    render: (row: (typeof enriched.value)[number]) =>
      h("span", { class: `num ${row.pnl === null ? "" : row.pnl > 0 ? "text-up" : row.pnl < 0 ? "text-down" : ""}` }, fmt(row.pnl)),
  },
  { title: "保证金", key: "margin", render: (row: (typeof enriched.value)[number]) => h("span", { class: "num text-secondary" }, fmt(row.margin)) },
  {
    title: "操作",
    key: "actions",
    render: (row: (typeof enriched.value)[number]) =>
      h(
        NButton,
        {
          size: "tiny",
          tertiary: true,
          loading: closing.value === row.contract,
          onClick: () => void _closePosition(row),
        },
        () => "平仓",
      ),
  },
];

/** F-02：行内平仓必须先走与详情页相同的确认框（不再单击直接报单）。 */
function _closePosition(row: Position & { last: number | null }) {
  if (closing.value !== null || closeSubmitting.value) return;
  closePending.value = row;
  closeError.value = null;
}

const closeTitle = computed(() =>
  closePending.value === null
    ? "平仓确认"
    : closePending.value.direction === "LONG"
      ? "平多确认"
      : "平空确认",
);

const closeSummary = computed(() => {
  const row = closePending.value;
  if (row === null) return "";
  const action = row.direction === "LONG" ? "平多" : "平空";
  return `${row.contract} ${action} ${fmt(row.quantity, 0)} 手 @ 市价（按对手价成交）`;
});

function _cancelClose() {
  if (closeSubmitting.value) return;
  closePending.value = null;
  closeError.value = null;
}

async function _confirmClose() {
  const row = closePending.value;
  if (row === null || closeSubmitting.value) return;
  closeSubmitting.value = true;
  closing.value = row.contract;
  closeError.value = null;
  try {
    // 平多 → direction=SHORT（direction 是报单方向，不是持仓方向）；
    // 可平量/今昨仓由后端柜台快照裁决，失败文案由 errorText 给下一步。
    await placeManualOrder({
      contract: row.contract,
      direction: row.direction === "LONG" ? "SHORT" : "LONG",
      offset: "CLOSE",
      quantity: Math.trunc(Number(row.quantity)),
      price_type: "MARKET",
    });
    message.success(`已提交平仓：${row.contract}`);
    closePending.value = null;
    await account.refresh();
  } catch (e) {
    // 失败保留确认框与真实状态（V20），错误显示在弹窗内
    closeError.value = errorText(e);
  } finally {
    closeSubmitting.value = false;
    closing.value = null;
  }
}

function _symbols() {
  return [...new Set(positions.value.map((p) => p.symbol))];
}

/** 时间按项目惯例（MM-DD HH:mm）显示，与保护单/回测列表一致。 */
function fmtTime(value: string | null | undefined): string {
  if (!value) return "--";
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return value;
  const p = (n: number) => String(n).padStart(2, "0");
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

// ---- 当前挂单（S-01 / C03–C05）------------------------------------------

const openOrders = computed(() => account.openOrders);
const openOrdersError = computed(() => account.openOrdersError);
/** 撤单中的订单号：按钮 loading + 防重复提交。 */
const cancellingId = ref<string | null>(null);
/** 账号切换/卸载时递增，旧轮询立即失效（禁止向新账号轮询旧单）。 */
let _pollToken = 0;

type ConfirmState =
  | { kind: "cancel"; order: Order }
  | { kind: "amend"; order: Order };

const confirmState = ref<ConfirmState | null>(null);
const confirmBusy = computed(() => cancellingId.value !== null || amending.value);

const amendOpen = ref(false);
const amendTarget = ref<Order | null>(null);
const amendPrice = ref<number | null>(null);
const amendQuantity = ref<number | null>(null);
const amendError = ref<string | null>(null);
const amending = ref(false);
const amendFilled = computed(() => Number(amendTarget.value?.filled_quantity ?? 0));
/** 只发实际变化的字段；null = 未修改（前端先拦，避免 422 AMEND_NO_CHANGE）。 */
const amendPayload = computed(() =>
  amendTarget.value === null
    ? null
    : buildAmendPayload(amendTarget.value, amendPrice.value, amendQuantity.value),
);
const amendValid = computed(() => {
  if (amendTarget.value === null) return false;
  const price = amendPrice.value;
  if (price === null || !Number.isFinite(price) || price <= 0) return false;
  const qty = amendQuantity.value;
  if (qty === null || !Number.isInteger(qty) || qty <= amendFilled.value) return false;
  return amendPayload.value !== null;
});

const confirmContent = computed(() => {
  const state = confirmState.value;
  if (state === null) return "";
  const order = state.order;
  if (state.kind === "cancel") {
    return `撤销 ${order.contract} ${orderDirectionLabel(order.direction)}${orderOffsetLabel(order.offset)} ${fmt(order.quantity, 0)} 手（已成交 ${fmt(order.filled_quantity, 0)}）？撤单后不可恢复。`;
  }
  return `将撤销 ${order.contract} ${orderDirectionLabel(order.direction)}${orderOffsetLabel(order.offset)} 原单，并以 ${fmt(amendPrice.value)} 的限价、总量 ${fmt(amendQuantity.value, 0)} 手重新挂出（重下量 = 总量 − 已成交）。`;
});

function askCancel(order: Order) {
  if (cancellingId.value !== null || amending.value) return;
  confirmState.value = { kind: "cancel", order };
}

function askAmend() {
  const target = amendTarget.value;
  if (target === null || amending.value) return;
  if (!amendValid.value) {
    amendError.value =
      amendQuantity.value !== null && amendQuantity.value <= amendFilled.value
        ? `目标总量必须大于已成交量 ${fmt(amendFilled.value, 0)}`
        : "请修改价格或数量后再提交";
    return;
  }
  amendError.value = null;
  confirmState.value = { kind: "amend", order: target };
}

function onConfirmShow(value: boolean) {
  // 提交中禁止关闭：只有非 busy 时才允许清空（含 ESC/遮罩关闭）。
  if (!value && !confirmBusy.value) confirmState.value = null;
}

function confirmAction() {
  const state = confirmState.value;
  if (state === null) return;
  confirmState.value = null;
  if (state.kind === "cancel") void _submitCancel(state.order);
  else void _submitAmend(state.order);
}

async function _submitCancel(order: Order) {
  if (cancellingId.value !== null) return;
  cancellingId.value = order.order_id;
  const startedAccount = account.accountId;
  const token = ++_pollToken;
  try {
    await ordersApi.cancel(order.order_id, {
      ...(account.accountId !== null ? { account_id: account.accountId } : {}),
      reason: "user_cancel",
    });
    message.success(`撤单已提交：${order.contract}`);
    await account.refresh({ silent: true });
    // C04：202 只代表请求已投递，必须轮询到 CANCELLED；超时不重发。
    await _pollCancelled(order.order_id, startedAccount, token);
  } catch (e) {
    // S-12：撤单失败给中文文案 + 下一步；409（已撤/终态）同样走 errorText。
    message.error(errorText(e), { duration: 5000 });
    void account.refresh({ silent: true });
  } finally {
    if (token === _pollToken) cancellingId.value = null;
  }
}

async function _pollCancelled(orderId: string, startedAccount: number | null, token: number) {
  for (let i = 0; i < 10; i += 1) {
    await new Promise((resolve) => setTimeout(resolve, 1000));
    // 账号已切换或已有新操作：停止轮询，不把旧账号结果套到新上下文。
    if (token !== _pollToken || account.accountId !== startedAccount) return;
    await account.refresh({ silent: true });
    const row = account.orders.find((item) => item.order_id === orderId);
    if (!row) continue;
    if (row.status === "CANCELLED") {
      message.success(`已撤单：${row.contract}`);
      return;
    }
    if (row.status === "FILLED" || row.status === "REJECTED") {
      message.warning(`订单已转为「${orderStatusLabel(row.status)}」，撤单未生效`, {
        duration: 5000,
      });
      return;
    }
  }
  message.warning("撤单状态未确认，请刷新订单列表查看", { duration: 5000 });
}

function openAmend(order: Order) {
  if (cancellingId.value !== null || amending.value) return;
  amendTarget.value = order;
  amendPrice.value = order.limit_price === null ? null : Number(order.limit_price);
  amendQuantity.value = Math.trunc(Number(order.quantity));
  amendError.value = null;
  amendOpen.value = true;
}

function closeAmend() {
  if (amending.value) return;
  amendOpen.value = false;
  amendTarget.value = null;
  amendError.value = null;
}

async function refreshOrders() {
  if (amending.value) return;
  await account.refresh();
}

async function refreshFromAmendError() {
  await account.refresh({ silent: true });
  closeAmend();
}

/** C05 失败补偿：504 = 撤单未确认（旧单可能仍活动，不自动重下）；
 *  502 = 旧单已撤但重下失败（必须手动重下）。其余状态走 errorText。 */
function _amendErrorText(e: unknown): string {
  const info = parseError(e);
  if (info.status === 504) {
    return "原挂单状态未确认，请刷新后再操作（本次不会自动重下）。";
  }
  if (info.status === 502) {
    return "原单已撤、请手动重新下单。";
  }
  return errorText(e);
}

async function _submitAmend(order: Order) {
  if (amending.value) return;
  const payload = amendPayload.value;
  if (payload === null) {
    amendError.value = "请修改价格或数量后再提交";
    return;
  }
  amending.value = true;
  amendError.value = null;
  try {
    await ordersApi.amend(order.order_id, { ...payload, reason: "user_amend" });
    // 202 只代表撤单+重下请求已受理：新单是否进入柜台/挂单列表尚未确认，不得说“成功/重新挂出”。
    message.success("改单已投递，新单尚未确认，请刷新订单列表核对");
    amendOpen.value = false;
    amendTarget.value = null;
    void account.refresh({ silent: true });
  } catch (e) {
    const info = parseError(e);
    amendError.value = _amendErrorText(e);
    // 504/502 都意味着旧单状态已变化，立即静默刷新挂单列表（仍提示用户确认）。
    if (info.status === 504 || info.status === 502) {
      void account.refresh({ silent: true });
    }
  } finally {
    amending.value = false;
  }
}

function onAccountChanged() {
  // W3-02：切换账号立即作废旧轮询并关闭改单/确认弹窗（新上下文不继承旧单）。
  _pollToken += 1;
  cancellingId.value = null;
  amending.value = false;
  confirmState.value = null;
  closeAmend();
  // 行内平仓确认与成交详情都属于旧账号上下文，切换时关闭
  closePending.value = null;
  closeError.value = null;
  tradeDetailOpen.value = false;
  tradeDetailId.value = null;
  void refreshData();
}

async function refreshData() {
  await account.refresh();
  for (const symbol of _symbols()) void market.refreshQuote(symbol);
}

async function retry() {
  await tradeAccounts.load();
  await refreshData();
}

onMounted(async () => {
  await tradeAccounts.load();
  await Promise.all([account.refresh(), market.loadInstruments()]);
  account.startStream();
  // W12-A/B-012：策略信号按 owner 作用域订阅（store 内幂等，重复挂载不会重复订阅）。
  trading.startStream();
  for (const symbol of _symbols()) void market.refreshQuote(symbol);
  window.addEventListener("trade-account-changed", onAccountChanged);
});
onUnmounted(() => {
  // 页面卸载：旧撤单轮询作废，避免离开页面后继续打接口。
  _pollToken += 1;
  account.stopStream();
  trading.stopStream();
  window.removeEventListener("trade-account-changed", onAccountChanged);
});
</script>

<template>
  <div class="home">
    <!-- W3-01/W3-03：账号上下文三态 -->
    <n-alert v-if="accountsLoading" type="default" :bordered="false" class="account-guide" data-testid="accounts-loading">
      正在加载交易账号…
    </n-alert>
    <n-alert v-else-if="accountsError" type="error" closable class="account-guide" data-testid="accounts-error">
      <div class="guide-row">
        <span>交易账号加载失败：{{ errorText(accountsError) }}</span>
        <n-button size="tiny" type="primary" tertiary data-testid="accounts-retry" @click="retry">重试</n-button>
      </div>
    </n-alert>
    <n-alert v-else-if="noActiveAccount" type="warning" class="account-guide" data-testid="no-active-account">
      <div class="guide-row">
        <span>未激活交易账号——资金、持仓与下单均不可用（数据源为激活的 CTP 账号）。</span>
        <n-button size="tiny" type="primary" tertiary @click="$router.push('/accounts')">前往交易账号页</n-button>
      </div>
    </n-alert>
    <n-alert v-else-if="tradeAccount !== null" type="info" :bordered="false" class="account-guide" style="--n-padding: 6px 12px">
      当前交易账号：{{ tradeAccount.name }}
      <span v-if="tradeAccount.last_test_ok === false" class="text-down">（最近连接测试失败：{{ tradeAccount.last_test_msg ?? "未知原因" }}）</span>
    </n-alert>

    <!-- W3-03：数据请求错误必须可见 + 可重试；旧数据同时标注可能过期 -->
    <n-alert v-if="accountError && !accountsError" type="error" closable class="account-guide" data-testid="account-error">
      <div class="guide-row">
        <span>交易数据加载失败：{{ errorText(accountError) }}<template v-if="hasPositionData">（当前展示的可能是上次成功数据）</template></span>
        <n-button size="tiny" type="primary" tertiary data-testid="account-retry" @click="retry">重试</n-button>
      </div>
    </n-alert>

    <!-- S-12：SSE 错误必须页面可见并可手动重试；401 引导重新登录。 -->
    <n-alert
      v-if="streamIssue"
      :type="streamIssue.retryable && streamIssue.status !== 401 ? 'warning' : 'error'"
      class="account-guide"
      data-testid="stream-error"
    >
      <div class="guide-row">
        <span>
          实时动态：{{ streamIssue.message }}
          <span v-if="streamIssue.retryable" class="text-tertiary">（已保留定时刷新兜底）</span>
        </span>
        <n-button size="tiny" type="primary" tertiary data-testid="stream-retry" @click="handleStreamAction">
          {{ streamActionText }}
        </n-button>
      </div>
    </n-alert>

    <!-- W3-04：资金六项统一标注来源/快照时间 -->
    <div v-if="hasAccount && summary" class="data-source" data-testid="summary-source">
      <span class="source-caption">资金来源</span>
      <SourceBadge
        :source="summary.source"
        :checked-at="summary.broker_checked_at"
        broker-label="柜台资金快照"
        local-label="本地估算"
        :failed="dataFailed"
      />
      <span v-if="summary.daily_pnl_available === false" class="source-caption">日切快照不可用</span>
    </div>

    <!-- 资金六项：无激活账号/缺数据一律 -- -->
    <div class="metrics">
      <div class="metric">
        <div class="metric-label">总权益{{ summary?.estimated ? "（估算）" : "" }}</div>
        <div class="metric-value num" :class="{ 'text-tertiary': !hasAccount }">{{ money(summary?.equity) }}</div>
      </div>
      <div class="metric">
        <div class="metric-label">可用资金</div>
        <div class="metric-value num" :class="{ 'text-tertiary': !hasAccount }">{{ money(summary?.available) }}</div>
      </div>
      <div class="metric">
        <div class="metric-label">保证金占用</div>
        <div class="metric-value num" :class="{ 'text-tertiary': !hasAccount }">{{ money(summary?.margin_used) }}</div>
      </div>
      <div class="metric">
        <div class="metric-label">风险度</div>
        <div class="metric-value num" :class="hasAccount && summary && Number(summary.risk_ratio) > 0.5 ? 'text-up' : ''">
          {{ riskText() }}
        </div>
      </div>
      <div class="metric">
        <div class="metric-label">浮动盈亏</div>
        <div class="metric-value num" :class="hasAccount ? changeClass(summary?.unrealized ? Number(summary.unrealized) : null) : ''">
          {{ money(summary?.unrealized) }}
        </div>
      </div>
      <div class="metric">
        <div class="metric-label">当日已实现</div>
        <div class="metric-value num" :class="hasAccount ? changeClass(summary?.realized ? Number(summary.realized) : null) : ''">
          {{ money(summary?.realized) }}
        </div>
      </div>
    </div>

    <div class="home-grid">
      <div class="home-stack">
        <!-- 持仓 -->
        <n-card class="card" size="small">
          <template #header>
            <span>当前持仓</span>
            <SourceBadge
              v-if="hasAccount && hasPositionData"
              data-testid="position-source"
              :source="account.positionSource"
              :checked-at="account.brokerCheckedAt"
              broker-label="CTP 柜台快照"
              local-label="本地投影"
              :failed="dataFailed"
              style="margin-left: 8px"
            />
            <n-tag
              v-if="hasAccount && account.positionSource === 'BROKER' && !account.brokerOk"
              size="tiny"
              type="error"
              :bordered="false"
              style="margin-left: 6px"
            >
              对账不一致
            </n-tag>
          </template>
          <template #header-extra>
            <n-button size="tiny" tertiary :loading="account.loading" @click="retry">刷新</n-button>
          </template>
          <n-spin :show="account.loading">
            <n-empty v-if="!hasAccount" description="未激活交易账号" data-testid="positions-empty" />
            <n-empty
              v-else-if="dataFailed && enriched.length === 0"
              description="持仓数据加载失败，请重试"
              data-testid="positions-error-empty"
            />
            <n-empty
              v-else-if="account.status === 'ready' && enriched.length === 0"
              description="暂无持仓"
              data-testid="positions-empty"
            />
            <n-data-table
              v-else
              :columns="positionColumns"
              :data="enriched"
              :row-props="positionRowProps"
              :bordered="false"
              size="small"
              :style="{ minHeight: '120px' }"
            />
          </n-spin>
        </n-card>

        <!-- 当前挂单（S-01）：只含后端 open 过滤后的活动单 -->
        <OpenOrdersCard
          :orders="openOrders"
          :no-account="!hasAccount"
          :error="openOrdersError"
          :cancelling-id="cancellingId"
          :loading="account.loading || account.status === 'idle'"
          @cancel="askCancel"
          @amend="openAmend"
          @refresh="refreshOrders"
        />
      </div>

      <!-- 成交动态（S-01/S-07）：只含成交，不混入挂单/撤单；行点击打开成交详情 -->
      <n-card class="card" size="small" title="成交动态" data-testid="trade-feed">
        <n-space vertical :size="8">
          <button
            v-for="item in recentFeed"
            :key="item.id"
            type="button"
            class="feed-row"
            data-testid="trade-feed-row"
            :aria-label="`成交详情 ${item.contract ?? item.symbol ?? ''} ${feedAction(item)}`"
            @click="openTradeDetail(item)"
          >
            <n-tag size="small" :bordered="false" type="success">成交</n-tag>
            <span class="num">{{ item.contract ?? item.symbol ?? "未知合约" }}</span>
            <span class="feed-action" :class="feedActionClass(item)">{{ feedAction(item) }}</span>
            <span class="num text-secondary">{{ fmt(item.quantity, 0) }} 手 @ {{ fmt(item.price) }}</span>
            <span class="num text-tertiary feed-time">{{ fmtTime(item.ts) }}</span>
          </button>
          <span v-if="!hasAccount" class="text-tertiary" data-testid="trade-feed-empty">未激活交易账号</span>
          <span v-else-if="feedLoading" class="text-tertiary feed-state" data-testid="trade-feed-loading">
            <n-spin :size="14" />
            成交加载中…
          </span>
          <span v-else-if="dataFailed && recentFeed.length === 0" class="text-tertiary feed-state" data-testid="trade-feed-error">
            成交加载失败，请重试
            <n-button size="tiny" tertiary type="primary" data-testid="trade-feed-retry" @click="retry">重试</n-button>
          </span>
          <span v-else-if="recentFeed.length === 0" class="text-tertiary" data-testid="trade-feed-empty">暂无成交</span>
        </n-space>
      </n-card>
    </div>

    <!-- 撤单/改单二次确认：用 NModal（与改单弹窗同一套 z-index 管理，
         独立 NDialog 会被后打开的 n-modal 遮罩拦截点击）。 -->
    <n-modal
      :show="confirmState !== null"
      preset="dialog"
      type="warning"
      :title="confirmState?.kind === 'cancel' ? '确认撤单' : '确认改价/改量'"
      :content="confirmContent"
      :positive-text="confirmState?.kind === 'cancel' ? '确认撤单' : '确认改单'"
      negative-text="取消"
      :mask-closable="!confirmBusy"
      :close-on-esc="!confirmBusy"
      :closable="!confirmBusy"
      :positive-button-props="{
        loading: confirmBusy,
        type: confirmState?.kind === 'cancel' ? 'error' : 'primary',
      }"
      :negative-button-props="{ disabled: confirmBusy }"
      @update:show="onConfirmShow"
      @positive-click="confirmAction"
      @negative-click="confirmState = null"
      @close="confirmState = null"
    />

    <!-- 改价/改量：仅 manual + PENDING/SUBMITTED + LIMIT 单可打开（入口在挂单卡控制） -->
    <n-modal
      v-model:show="amendOpen"
      preset="card"
      title="改价/改量"
      :style="{ width: '480px' }"
      :mask-closable="!amending"
      :close-on-esc="!amending"
      :closable="!amending"
    >
      <n-space v-if="amendTarget" vertical :size="12">
        <div class="amend-summary">
          <span class="num">{{ amendTarget.contract }}</span>
          <span class="text-secondary">
            {{ orderDirectionLabel(amendTarget.direction) }}{{ orderOffsetLabel(amendTarget.offset) }}
          </span>
          <span class="num text-tertiary">
            原价 {{ fmt(amendTarget.limit_price) }} · 原量 {{ fmt(amendTarget.quantity, 0) }} 手 ·
            已成交 {{ fmt(amendTarget.filled_quantity, 0) }}
          </span>
        </div>
        <div class="amend-field">
          <span class="amend-label">限价</span>
          <n-input-number
            v-model:value="amendPrice"
            :min="0"
            :step="1"
            :show-button="false"
            :disabled="amending"
            data-testid="amend-price"
          />
        </div>
        <div class="amend-field">
          <span class="amend-label">目标总数量</span>
          <n-input-number
            v-model:value="amendQuantity"
            :min="amendFilled + 1"
            :precision="0"
            :step="1"
            :show-button="false"
            :disabled="amending"
            data-testid="amend-quantity"
          />
        </div>
        <div class="amend-hint text-tertiary">
          改单 = 撤销原单 + 用新参数重下剩余量；仅支持未成交的手工限价单，部分成交请先撤单。
        </div>
        <n-alert v-if="amendError" type="error" :bordered="false" data-testid="amend-error">
          <div class="amend-error-row">
            <span>{{ amendError }}</span>
            <n-button
              size="tiny"
              tertiary
              type="primary"
              :disabled="amending"
              data-testid="amend-refresh"
              @click="refreshFromAmendError"
            >
              刷新订单
            </n-button>
          </div>
        </n-alert>
        <div class="modal-actions">
          <n-button :disabled="amending" @click="closeAmend">取消</n-button>
          <n-button
            type="primary"
            :loading="amending"
            :disabled="!amendValid"
            data-testid="amend-submit"
            @click="askAmend"
          >
            提交改单
          </n-button>
        </div>
      </n-space>
    </n-modal>

    <!-- F-02：总览行内平仓与详情页共用同一确认框（teleport + 居中） -->
    <OrderConfirmModal
      :show="closePending !== null"
      :title="closeTitle"
      :summary="closeSummary"
      :submitting="closeSubmitting"
      :error="closeError"
      destructive
      positive-text="确认平仓"
      @confirm="_confirmClose"
      @cancel="_cancelClose"
      @dismiss-error="closeError = null"
    />

    <!-- S-07：成交动态点击打开详情（与 K 线买卖点同一组件） -->
    <TradeDetailModal v-model:show="tradeDetailOpen" :trade-id="tradeDetailId" />
  </div>
</template>

<style scoped>
.home {
  display: flex;
  flex-direction: column;
  gap: 14px;
}
.metrics {
  display: grid;
  grid-template-columns: repeat(6, 1fr);
  gap: 10px;
}
.metric {
  background: var(--bg-surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  padding: 12px 14px;
}
.metric-label {
  font-size: 12px;
  color: var(--text-secondary);
  margin-bottom: 6px;
}
.metric-value {
  font-size: 20px;
  font-weight: 600;
}
.home-grid {
  display: grid;
  grid-template-columns: 1fr 340px;
  gap: 12px;
  align-items: start;
}
.home-stack {
  display: flex;
  flex-direction: column;
  gap: 12px;
  min-width: 0;
}
.card {
  background: var(--bg-surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
}
.feed-row {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  padding: 4px 6px;
  font-size: 12px;
  font-family: inherit;
  text-align: left;
  color: inherit;
  background: transparent;
  border: 1px solid transparent;
  border-radius: var(--radius-md);
  cursor: pointer;
  transition: var(--transition);
}
.feed-row:hover {
  background: var(--bg-surface-2);
  border-color: var(--border);
}
.feed-row:focus-visible {
  outline: 1px solid var(--accent);
  outline-offset: 1px;
}
.feed-action {
  font-weight: 600;
}
.feed-state {
  display: inline-flex;
  align-items: center;
  gap: 8px;
}
.feed-time {
  margin-left: auto;
  font-size: 11px;
}
.amend-summary {
  display: flex;
  align-items: baseline;
  gap: 8px;
  flex-wrap: wrap;
  font-size: 13px;
}
.amend-field {
  display: flex;
  align-items: center;
  gap: 12px;
}
.amend-label {
  width: 72px;
  font-size: 12px;
  color: var(--text-secondary);
  flex: 0 0 auto;
}
.amend-field :deep(.n-input-number) {
  flex: 1;
}
.amend-hint {
  font-size: 12px;
}
.amend-error-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
.modal-actions {
  display: flex;
  justify-content: flex-end;
  gap: 10px;
}
.data-source {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  font-size: 11px;
  color: var(--text-tertiary);
}
.source-caption {
  color: var(--text-tertiary);
  font-size: 11px;
}
.account-guide .guide-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
@media (max-width: 1100px) {
  .metrics {
    grid-template-columns: repeat(3, 1fr);
  }
  .home-grid {
    grid-template-columns: 1fr;
  }
}
</style>
