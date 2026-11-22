<script setup lang="ts">
/** 保护单管理（W12-B / S-05 / S-06）：止损/止盈 + OCO 组改价。
 *
 *  S-06 规则（docs/features/protective-orders.md 与 `system-trading.md` 保护单条目）：
 *  - 移动止损入口/参数已删除；旧 trailing 数据只读展示、可撤不可编辑；
 *  - ARMED 行提供“更新止损价/止盈价”：二次确认后 PATCH（C08），成功读回新值，
 *    失败保留旧值并提示“未生效”（不得把失败伪装成成功）；
 *  - OCO 组（C09）：组内 ARMED 腿可在同一事务内更新止损/止盈价；
 *  - 策略生成的保护单（instance_id 非空）价格由策略维护，页面只读（可撤销）。
 *
 *  新建入口复用 ProtectiveOrderModal（S-05 同一表单，不重复造轮子）。
 */
import { computed, onMounted, onUnmounted, ref, watch } from "vue";
import {
  NAlert,
  NButton,
  NCard,
  NEmpty,
  NForm,
  NFormItem,
  NInputNumber,
  NModal,
  NSelect,
  NSpace,
  NSpin,
  NTag,
  useMessage,
} from "naive-ui";
import {
  protectiveOrdersApi,
  type ProtectiveKind,
  type ProtectiveOrderView,
  type ProtectiveStatus,
} from "../api/protective_orders";
import ProtectiveOrderModal from "../components/ProtectiveOrderModal.vue";
import OrderConfirmModal from "../components/OrderConfirmModal.vue";
import RollPlanTag from "../components/RollPlanTag.vue";
import { useTradeAccountsStore } from "../stores/tradeAccounts";
import { useAccountStore } from "../stores/account";
import { useOwnerScopeStore } from "../stores/ownerScope";
import { useActiveRollsStore } from "../stores/activeRolls";
import { useMarketStore } from "../stores/market";
import { errorText } from "../lib/errors";
import { fmt } from "../lib/order";
import { isActiveRollStatus, rollMarkKind, type RollMarkKind } from "../lib/roll_marks";
import {
  alignToTick,
  canEditProtectivePrice,
  fmtPrice,
  fmtQuantity,
  isProtectiveTriggered,
  protectiveAlertText,
  protectiveRiskInfo,
  protectiveRiskType,
  tickPrecision,
  triggerQuoteSourceLabel,
  triggerQuoteSourceType,
  validateTriggerPrice,
} from "../lib/protective";

const message = useMessage();
const accounts = useTradeAccountsStore();
const account = useAccountStore();
const ownerScope = useOwnerScopeStore();
const rolls = useActiveRollsStore();
const market = useMarketStore();
/** P2-01：查看他人 owner 时只读，禁止新建/改价/撤销（后端仍兜底）。 */
const viewingOther = computed(() => ownerScope.viewingOther);
const readOnly = computed(() => ownerScope.viewingOther);
const hasScope = computed(() => viewingOther.value || accounts.activeId !== null);

const rows = ref<ProtectiveOrderView[]>([]);
const loading = ref(false);
const error = ref<string | null>(null);
const filterStatus = ref<ProtectiveStatus | null>(null);
const filterKind = ref<ProtectiveKind | null>(null);
const showCreate = ref(false);
/** F-99：账号切换/连续刷新的请求序号；旧响应绝不写回新账号列表。 */
let _listSeq = 0;

const activeId = computed(() => accounts.activeId);
const noActiveAccount = computed(
  () => !viewingOther.value && accounts.loaded && accounts.activeId === null,
);

const statusOptions = [
  { label: "保护中", value: "ARMED" },
  { label: "已触发", value: "TRIGGERED" },
  { label: "执行中", value: "EXECUTING" },
  { label: "已平仓", value: "FILLED" },
  { label: "已撤销", value: "CANCELLED" },
  { label: "失败", value: "REJECTED" },
];
const kindOptions = [
  { label: "止损", value: "STOP_LOSS" },
  { label: "止盈", value: "TAKE_PROFIT" },
];

const filtered = computed(() =>
  rows.value.filter((row) => {
    if (filterStatus.value && row.status !== filterStatus.value) return false;
    if (filterKind.value && row.kind !== filterKind.value) return false;
    return true;
  }),
);

const stats = computed(() => ({
  armed: rows.value.filter((row) => row.status === "ARMED").length,
  triggered: rows.value.filter((row) => row.status === "TRIGGERED" || row.status === "EXECUTING").length,
  closed: rows.value.filter((row) => row.status === "FILLED").length,
  failed: rows.value.filter((row) => row.status === "REJECTED").length,
}));

function formatTime(value: string | null): string {
  if (!value) return "—";
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return value;
  const p = (n: number) => String(n).padStart(2, "0");
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

function statusLabel(status: ProtectiveStatus): string {
  return statusOptions.find((item) => item.value === status)?.label ?? status;
}

function statusType(status: ProtectiveStatus): "default" | "success" | "warning" | "error" | "info" {
  switch (status) {
    case "ARMED":
      return "info";
    case "TRIGGERED":
    case "EXECUTING":
      return "warning";
    case "FILLED":
      return "success";
    case "REJECTED":
      return "error";
    default:
      return "default";
  }
}

function kindLabel(kind: ProtectiveKind): string {
  return kind === "STOP_LOSS" ? "止损" : "止盈";
}

/** 最近一次风控判定（可选字段；缺失时整块不渲染，不伪造原因）。 */
function riskOf(row: ProtectiveOrderView) {
  return protectiveRiskInfo(row);
}

function directionLabel(direction: string): string {
  return direction === "LONG" ? "多" : "空";
}

/** 旧 trailing 数据只读展示（不可编辑；新数据一律 NONE）。 */
function trailingLabel(row: ProtectiveOrderView): string {
  if (row.trailing_mode === "NONE") return "—";
  if (row.trailing_mode === "PERCENT") return `旧数据 · ${fmtPrice(row.trail_distance)}%`;
  return `旧数据 · ${fmtPrice(row.trail_distance)} tick`;
}

function isLegacyTrailing(row: ProtectiveOrderView): boolean {
  return row.trailing_mode !== "NONE";
}

/** 价格编辑入口：仅 ARMED、非旧 trailing、且非策略生成（与 K 线拖线同源）。 */
function canEditPrice(row: ProtectiveOrderView): boolean {
  if (readOnly.value) return false;
  return canEditProtectivePrice(row);
}

function canCancel(row: ProtectiveOrderView): boolean {
  if (readOnly.value) return false;
  return row.status === "ARMED";
}

/** 换月联动（设计 §14.4）：
 *  - roll_plan_id 指向 COMPLETED → “已迁移至 X”；指向 active → “换月迁移中”；
 *  - 无 roll_plan_id 时用账号+旧合约匹配 active plan（兼容迁移前旧数据）；
 *  - 计划数据不可得/created_by=external 时不伪造迁移状态；external 只提示不可见。
 */
function rollMarkFor(row: ProtectiveOrderView): {
  kind: RollMarkKind;
  label: string;
  planId: string | null;
} | null {
  const direct = rolls.planById(row.roll_plan_id ?? null);
  if (direct) {
    if (direct.status === "COMPLETED") {
      return {
        kind: "MIGRATED",
        label: `已迁移至 ${direct.new_contract}`,
        planId: direct.plan_id,
      };
    }
    if (isActiveRollStatus(direct.status)) {
      return { kind: "ROLLING", label: "换月迁移中", planId: direct.plan_id };
    }
    return null;
  }
  const matched = rolls.planForOldContract(row.account_id, row.contract);
  if (matched) {
    return {
      kind: rollMarkKind(matched.status),
      label: "换月迁移中",
      planId: matched.plan_id,
    };
  }
  if (row.created_by === "external") {
    return { kind: "EXTERNAL", label: "外部保护单不可见", planId: null };
  }
  return null;
}

/** OCO 组只在组内第一行显示“更新 OCO 组”，避免重复入口。 */
function isOcoHead(row: ProtectiveOrderView): boolean {
  if (!row.oco_group) return false;
  const first = rows.value.find((item) => item.oco_group === row.oco_group);
  return first?.id === row.id;
}

/** OCO 组可编辑：组头可编辑，且组内全部腿同样可编辑（同源判定）。 */
function ocoEditable(row: ProtectiveOrderView): boolean {
  if (readOnly.value) return false;
  if (!row.oco_group || !canEditProtectivePrice(row)) return false;
  const legs = rows.value.filter((item) => item.oco_group === row.oco_group);
  return legs.every((item) => canEditProtectivePrice(item));
}

async function refresh() {
  // 与总览/结算一致：seq 作废旧请求；再校验 activeId 防止旧账号响应落到新账号。
  const seq = ++_listSeq;
  // 换月标记静默跟随刷新；失败不影响保护单列表（store 内不抛错）。
  void rolls.refresh();
  loading.value = true;
  error.value = null;
  if (!accounts.loaded) await accounts.load();
  if (seq !== _listSeq) return;
  if (accounts.error) {
    rows.value = [];
    error.value = `交易账号加载失败：${errorText(accounts.error)}`;
    loading.value = false;
    return;
  }
  const accountId = accounts.activeId;
  const ownerId = viewingOther.value ? ownerScope.ownerId : null;
  if (seq !== _listSeq) return;
  // W3-06：本人无激活账号不发列表请求；查看他人时按 owner 聚合（只读）。
  if (ownerId === null && accountId === null) {
    rows.value = [];
    loading.value = false;
    return;
  }
  try {
    // 并发展开持仓/品种元数据：更新触发价需要均价与 tick 做预校验（后端仍兜底）。
    const [list] = await Promise.all([
      protectiveOrdersApi.list(
        ownerId !== null ? { owner_id: ownerId } : { account_id: accountId as number },
      ),
      account.refresh(),
      market.instruments.length === 0 ? market.loadInstruments() : Promise.resolve(),
    ]);
    if (seq !== _listSeq || accounts.activeId !== accountId) return;
    rows.value = list.protective_orders;
  } catch (e) {
    if (seq !== _listSeq || accounts.activeId !== accountId) return;
    // W3-03：失败不静默保留旧数据，清空并展示错误 + 重试。
    rows.value = [];
    error.value = e instanceof Error ? e.message : String(e);
  } finally {
    if (seq === _listSeq && accounts.activeId === accountId) loading.value = false;
  }
}

function onAccountChanged() {
  // 先作废在途响应，再清空旧账号行并按新 activeId 拉取。
  _listSeq += 1;
  rows.value = [];
  showCreate.value = false;
  showUpdate.value = false;
  showOco.value = false;
  confirmOpen.value = false;
  pending.value = null;
  error.value = null;
  void refresh();
}

function openCreate() {
  error.value = null;
  if (readOnly.value) {
    error.value = "正在只读查看他人账号，不能新建保护单；请先返回我的账号";
    return;
  }
  if (activeId.value === null) {
    error.value = "未激活交易账号，无法创建保护单";
    return;
  }
  showCreate.value = true;
}

async function onCreated() {
  await refresh();
}

function tickSizeFor(symbol: string): number {
  const value = Number(market.instruments.find((item) => item.symbol === symbol)?.tick_size ?? 0);
  return Number.isFinite(value) && value > 0 ? value : 0;
}

/** 持仓均价（按合约+方向；缺失时后端 C08 兜底）。 */
function avgPriceFor(contract: string, direction: "LONG" | "SHORT"): number | null {
  const matches = account.positions.filter(
    (row) =>
      row.contract === contract &&
      row.direction === direction &&
      Number(row.quantity) > 0 &&
      row.avg_price !== null &&
      row.avg_price !== "",
  );
  if (matches.length === 0) return null;
  const avg = Number(matches[0].avg_price);
  return Number.isFinite(avg) ? avg : null;
}

function symbolOf(row: ProtectiveOrderView): string {
  return row.symbol || row.contract.replace(/[0-9]+$/, "");
}

/** 行内价格展示：按该行品种 tick_size 去尾零（tick 未加载时按数值有效小数位）。 */
function priceText(row: ProtectiveOrderView, value: string | number | null): string {
  return fmtPrice(value, tickSizeFor(symbolOf(row)));
}

function replaceRow(updated: ProtectiveOrderView) {
  rows.value = rows.value.map((row) => (row.id === updated.id ? updated : row));
}

// ---- S-06 单腿更新止损/止盈价 -------------------------------------------
const showUpdate = ref(false);
const updateRow = ref<ProtectiveOrderView | null>(null);
const updatePrice = ref<number | null>(null);
const updateFieldError = ref<string | null>(null);

const updateTickSize = computed(() => {
  const row = updateRow.value;
  return row ? tickSizeFor(symbolOf(row)) : 0;
});
const updatePrecision = computed(() => tickPrecision(updateTickSize.value || 1));
const updatePriceHint = computed(() => {
  const row = updateRow.value;
  if (!row) return "";
  const avg = avgPriceFor(row.contract, row.position_direction);
  if (avg === null) return "持仓均价不可用，提交后由后端校验触发价";
  const tick = updateTickSize.value;
  const bound =
    row.kind === "STOP_LOSS"
      ? row.position_direction === "LONG"
        ? `≤ ${fmtPrice(avg - tick, tick)}`
        : `≥ ${fmtPrice(avg + tick, tick)}`
      : row.position_direction === "LONG"
        ? `≥ ${fmtPrice(avg + tick, tick)}`
        : `≤ ${fmtPrice(avg - tick, tick)}`;
  return `持仓均价 ${fmt(avg)}；${row.position_direction === "LONG" ? "多头" : "空头"}${kindLabel(row.kind)}触发价需 ${bound}`;
});

function openUpdate(row: ProtectiveOrderView) {
  if (!canEditPrice(row)) return;
  updateRow.value = row;
  updatePrice.value = Number(row.trigger_price);
  updateFieldError.value = null;
  showUpdate.value = true;
}

function requestUpdate() {
  const row = updateRow.value;
  if (!row) return;
  updateFieldError.value = null;
  const tick = updateTickSize.value;
  if (tick <= 0) {
    updateFieldError.value = "合约元数据未加载，无法校验触发价；请刷新后重试";
    return;
  }
  const price = alignToTick(Number(updatePrice.value), tick);
  const problem = validateTriggerPrice({
    direction: row.position_direction,
    kind: row.kind,
    price,
    avgPrice: avgPriceFor(row.contract, row.position_direction),
    tickSize: tick,
  });
  if (problem) {
    updateFieldError.value = problem;
    return;
  }
  if (price === Number(row.trigger_price)) {
    updateFieldError.value = "新触发价与当前值相同";
    return;
  }
  pending.value = {
    kind: "single",
    row,
    price,
    summary: `${row.contract} ${directionLabel(row.position_direction)}头${kindLabel(row.kind)}价：${fmtPrice(row.trigger_price, tick)} → ${fmtPrice(price, tick)}（${fmtQuantity(row.quantity)} 手）`,
  };
  showUpdate.value = false;
  confirmError.value = null;
  confirmOpen.value = true;
}

// ---- C09 OCO 组改价 -----------------------------------------------------
const showOco = ref(false);
const ocoGroup = ref<string | null>(null);
const ocoLegs = ref<ProtectiveOrderView[]>([]);
const ocoStop = ref<number | null>(null);
const ocoTake = ref<number | null>(null);
const ocoError = ref<string | null>(null);

const ocoTickSize = computed(() => {
  const leg = ocoLegs.value[0];
  return leg ? tickSizeFor(symbolOf(leg)) : 0;
});
const ocoPrecision = computed(() => tickPrecision(ocoTickSize.value || 1));
const ocoStopLeg = computed(() => ocoLegs.value.find((row) => row.kind === "STOP_LOSS") ?? null);
const ocoTakeLeg = computed(() => ocoLegs.value.find((row) => row.kind === "TAKE_PROFIT") ?? null);

function openOco(row: ProtectiveOrderView) {
  if (readOnly.value) return;
  if (!row.oco_group || !canEditProtectivePrice(row)) return;
  const legs = rows.value.filter((item) => item.oco_group === row.oco_group);
  // 组内任一腿只读（策略维护/旧 trailing/非 ARMED）则整组不进入改价。
  if (!legs.every((item) => canEditProtectivePrice(item))) return;
  ocoGroup.value = row.oco_group;
  ocoLegs.value = legs;
  ocoStop.value = legs.find((item) => item.kind === "STOP_LOSS")
    ? Number(legs.find((item) => item.kind === "STOP_LOSS")?.trigger_price)
    : null;
  ocoTake.value = legs.find((item) => item.kind === "TAKE_PROFIT")
    ? Number(legs.find((item) => item.kind === "TAKE_PROFIT")?.trigger_price)
    : null;
  ocoError.value = null;
  showOco.value = true;
}

function requestOcoUpdate() {
  const group = ocoGroup.value;
  if (!group) return;
  ocoError.value = null;
  const tick = ocoTickSize.value;
  if (tick <= 0) {
    ocoError.value = "合约元数据未加载，无法校验触发价；请刷新后重试";
    return;
  }
  const changes: { stop?: number; take?: number } = {};
  const stopLeg = ocoStopLeg.value;
  const takeLeg = ocoTakeLeg.value;
  if (stopLeg) {
    const price = alignToTick(Number(ocoStop.value), tick);
    const problem = validateTriggerPrice({
      direction: stopLeg.position_direction,
      kind: "STOP_LOSS",
      price,
      avgPrice: avgPriceFor(stopLeg.contract, stopLeg.position_direction),
      tickSize: tick,
    });
    if (problem) {
      ocoError.value = `止损价：${problem}`;
      return;
    }
    if (price !== Number(stopLeg.trigger_price)) changes.stop = price;
  }
  if (takeLeg) {
    const price = alignToTick(Number(ocoTake.value), tick);
    const problem = validateTriggerPrice({
      direction: takeLeg.position_direction,
      kind: "TAKE_PROFIT",
      price,
      avgPrice: avgPriceFor(takeLeg.contract, takeLeg.position_direction),
      tickSize: tick,
    });
    if (problem) {
      ocoError.value = `止盈价：${problem}`;
      return;
    }
    if (price !== Number(takeLeg.trigger_price)) changes.take = price;
  }
  if (changes.stop === undefined && changes.take === undefined) {
    ocoError.value = "止损价/止盈价均未变化";
    return;
  }
  const parts: string[] = [];
  if (changes.stop !== undefined && stopLeg) {
    parts.push(`止损 ${fmtPrice(stopLeg.trigger_price, tick)} → ${fmtPrice(changes.stop, tick)}`);
  }
  if (changes.take !== undefined && takeLeg) {
    parts.push(`止盈 ${fmtPrice(takeLeg.trigger_price, tick)} → ${fmtPrice(changes.take, tick)}`);
  }
  pending.value = {
    kind: "oco",
    group,
    stop: changes.stop,
    take: changes.take,
    summary: `OCO 组 ${group}（${ocoLegs.value[0]?.contract ?? ""}）：${parts.join("；")}`,
  };
  showOco.value = false;
  confirmError.value = null;
  confirmOpen.value = true;
}

// ---- 二次确认 + PATCH ---------------------------------------------------
type PendingChange =
  | { kind: "single"; row: ProtectiveOrderView; price: number; summary: string }
  | { kind: "oco"; group: string; stop?: number; take?: number; summary: string }
  | { kind: "cancel"; row: ProtectiveOrderView; summary: string };

const pending = ref<PendingChange | null>(null);
const confirmOpen = ref(false);
const confirmError = ref<string | null>(null);
const submitting = ref(false);

const confirmSummary = computed(() => pending.value?.summary ?? "");
const confirmTitle = computed(() =>
  pending.value?.kind === "cancel" ? "确认撤销保护单" : "确认更新触发价",
);
const confirmPositiveText = computed(() =>
  pending.value?.kind === "cancel" ? "确认撤销" : "确认更新",
);
const confirmDestructive = computed(() => pending.value?.kind === "cancel");

async function confirmChange() {
  const change = pending.value;
  if (!change || submitting.value) return;
  submitting.value = true;
  confirmError.value = null;
  try {
    if (change.kind === "single") {
      // C08：成功立即读回新值（响应替换本地行，再 refresh 兜底）
      const updated = await protectiveOrdersApi.update(change.row.id, {
        trigger_price: String(change.price),
      });
      replaceRow(updated);
    } else if (change.kind === "oco") {
      // C09：同一事务更新组内全部 ARMED 腿；响应含 updated/legs
      const payload: { stop_loss_price?: string; take_profit_price?: string } = {};
      if (change.stop !== undefined) payload.stop_loss_price = String(change.stop);
      if (change.take !== undefined) payload.take_profit_price = String(change.take);
      const result = await protectiveOrdersApi.updateOco(change.group, payload);
      for (const row of result.updated) replaceRow(row);
    } else {
      await protectiveOrdersApi.cancel(change.row.id);
    }
    message.success(change.kind === "cancel" ? "已撤销保护单" : "触发价已更新");
    confirmOpen.value = false;
    pending.value = null;
    await refresh();
  } catch (e) {
    // 失败保留旧值：改价提示“未生效”，撤销提示“撤销未生效”；均重新读回真实数据。
    const prefix = change.kind === "cancel" ? "撤销未生效" : "未生效";
    confirmError.value = `${prefix}：${errorText(e)}`;
    await refresh();
  } finally {
    submitting.value = false;
  }
}

function requestCancel(row: ProtectiveOrderView) {
  if (!canCancel(row)) return;
  pending.value = {
    kind: "cancel",
    row,
    summary: `撤销保护单 ${row.contract} · ${directionLabel(row.position_direction)}头${kindLabel(row.kind)} · ${fmtQuantity(row.quantity)} 手`,
  };
  error.value = null;
  confirmError.value = null;
  confirmOpen.value = true;
}

function cancelChange() {
  confirmOpen.value = false;
  pending.value = null;
  confirmError.value = null;
}

watch(
  () => ownerScope.ownerId,
  () => onAccountChanged(),
);

onMounted(() => {
  rolls.ensure();
  void refresh();
  window.addEventListener("trade-account-changed", onAccountChanged);
});
onUnmounted(() => {
  window.removeEventListener("trade-account-changed", onAccountChanged);
});
</script>

<template>
  <n-spin :show="loading">
    <div class="protective-page">
      <div class="page-head">
        <div>
          <div class="page-title">保护单</div>
          <div class="page-sub">止损 / 止盈 · 只减仓 · OCO · 账户与策略实例隔离</div>
        </div>
        <n-space>
          <n-button size="small" @click="refresh">刷新</n-button>
          <n-button
            size="small"
            type="primary"
            data-testid="protective-create"
            :disabled="activeId === null || readOnly"
            :title="readOnly ? '只读查看他人账号，不能新建保护单' : activeId === null ? '未激活交易账号' : '为当前激活账号创建保护单'"
            @click="openCreate"
          >
            新建保护单
          </n-button>
        </n-space>
      </div>

      <n-alert
        v-if="readOnly"
        type="info"
        :bordered="false"
        class="page-alert"
        data-testid="protective-owner-readonly"
      >
        正在查看 {{ ownerScope.ownerName ?? "他人账号" }}（只读）：保护单按该用户全部账号汇总，不能新建、改价或撤销。
      </n-alert>

      <n-alert v-if="error" type="error" closable class="page-alert" data-testid="protective-error" @close="error = null">
        <div class="alert-row">
          <span>{{ errorText(error) }}</span>
          <n-button size="tiny" tertiary data-testid="protective-retry" @click="refresh">重试</n-button>
        </div>
      </n-alert>

      <div class="metrics">
        <div class="metric"><div class="metric-label">保护中</div><div class="metric-value num">{{ !hasScope ? "--" : stats.armed }}</div></div>
        <div class="metric"><div class="metric-label">执行中</div><div class="metric-value num warn">{{ !hasScope ? "--" : stats.triggered }}</div></div>
        <div class="metric"><div class="metric-label">已平仓</div><div class="metric-value num up">{{ !hasScope ? "--" : stats.closed }}</div></div>
        <div class="metric"><div class="metric-label">失败</div><div class="metric-value num down">{{ !hasScope ? "--" : stats.failed }}</div></div>
      </div>

      <n-card size="small" class="list-card">
        <div class="filters">
          <n-select v-model:value="filterStatus" :options="statusOptions" placeholder="全部状态" clearable style="width: 140px" />
          <n-select v-model:value="filterKind" :options="kindOptions" placeholder="全部类型" clearable style="width: 120px" />
          <span class="filter-note">共 {{ filtered.length }} 条</span>
        </div>

        <div v-if="noActiveAccount" class="empty-block" data-testid="no-active-account">
          <n-empty description="未激活交易账号，无法查看或创建保护单">
            <template #extra>
              <n-button size="small" type="primary" tertiary @click="$router.push('/accounts')">前往交易账号页</n-button>
            </template>
          </n-empty>
        </div>
        <div v-else-if="filtered.length === 0" class="empty-block">
          <n-empty description="暂无保护单" />
        </div>
        <div v-else class="table-wrap">
          <table class="po-table">
            <thead>
              <tr>
                <th>状态</th>
                <th>触发来源</th>
                <th>合约</th>
                <th>方向</th>
                <th>类型</th>
                <th>触发条件</th>
                <th>数量</th>
                <th>跟踪止损（旧数据）</th>
                <th>来源</th>
                <th>创建时间</th>
                <th class="actions">操作</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in filtered" :key="row.id" data-testid="protective-row">
                <td>
                  <n-tag size="small" :bordered="false" :type="statusType(row.status)">
                    {{ statusLabel(row.status) }}
                  </n-tag>
                  <div
                    v-if="protectiveAlertText(row.error)"
                    class="p0-hint"
                    :title="row.error ?? undefined"
                    data-testid="protective-alert-reason"
                  >
                    {{ protectiveAlertText(row.error) }}
                  </div>
                  <div
                    v-if="riskOf(row).label"
                    class="risk-hint"
                    :title="riskOf(row).detail ?? riskOf(row).rule ?? undefined"
                    data-testid="protective-risk-reason"
                  >
                    <n-tag
                      v-if="riskOf(row).severity"
                      size="tiny"
                      :bordered="false"
                      :type="protectiveRiskType(riskOf(row).severity)"
                    >
                      {{ riskOf(row).severity }}
                    </n-tag>
                    <span class="risk-label">{{ riskOf(row).label }}</span>
                    <span v-if="riskOf(row).detail" class="risk-detail">{{ riskOf(row).detail }}</span>
                  </div>
                </td>
                <td data-testid="protective-trigger-source">
                  <n-tag
                    v-if="isProtectiveTriggered(row.status) && row.trigger_quote_source"
                    size="tiny"
                    :bordered="false"
                    :type="triggerQuoteSourceType(row.trigger_quote_source)"
                  >
                    {{ triggerQuoteSourceLabel(row.trigger_quote_source, row.status) }}
                  </n-tag>
                  <n-tag
                    v-else-if="isProtectiveTriggered(row.status)"
                    size="tiny"
                    :bordered="false"
                    type="warning"
                    data-testid="protective-trigger-missing"
                  >
                    {{ triggerQuoteSourceLabel(row.trigger_quote_source, row.status) }}
                  </n-tag>
                  <span v-else class="dim">
                    {{ triggerQuoteSourceLabel(row.trigger_quote_source, row.status) }}
                  </span>
                  <div v-if="row.trigger_quote_ts" class="dim num">
                    {{ formatTime(row.trigger_quote_ts) }}
                  </div>
                </td>
                <td class="contract">
                  <div>{{ row.contract }}</div>
                  <div v-if="rollMarkFor(row)" class="roll-mark">
                    <RollPlanTag
                      :kind="rollMarkFor(row)!.kind"
                      :label="rollMarkFor(row)!.label"
                      :plan-id="rollMarkFor(row)!.planId"
                      test-id="protective-roll-mark"
                    />
                  </div>
                </td>
                <td><span :class="row.position_direction === 'LONG' ? 'up' : 'down'">{{ directionLabel(row.position_direction) }}</span></td>
                <td>
                  <n-tag size="small" :bordered="false" :type="row.kind === 'STOP_LOSS' ? 'warning' : 'success'">
                    {{ kindLabel(row.kind) }}
                  </n-tag>
                </td>
                <td class="num">
                  最新 {{ row.trigger_when === "LTE" ? "≤" : "≥" }}
                  <span data-testid="protective-trigger-price">{{ priceText(row, row.trigger_price) }}</span>
                  <span v-if="row.trail_reference" class="dim"> / 参考 {{ priceText(row, row.trail_reference) }}</span>
                </td>
                <td class="num" data-testid="protective-quantity">{{ fmtQuantity(row.quantity) }}</td>
                <td :class="{ dim: isLegacyTrailing(row) }">{{ trailingLabel(row) }}</td>
                <td class="dim">
                  {{ row.instance_id ? `策略 ${row.instance_id}` : "手动" }}
                  <div v-if="row.oco_group" class="dim">OCO 组</div>
                </td>
                <td class="dim">{{ formatTime(row.created_at) }}</td>
                <td class="actions">
                  <n-space :size="4" justify="end">
                    <n-button
                      v-if="canEditPrice(row)"
                      size="tiny"
                      data-testid="protective-update-price"
                      @click="openUpdate(row)"
                    >
                      更新{{ kindLabel(row.kind) }}价
                    </n-button>
                    <n-button
                      v-if="ocoEditable(row) && isOcoHead(row)"
                      size="tiny"
                      data-testid="protective-update-oco"
                      @click="openOco(row)"
                    >
                      更新 OCO 组
                    </n-button>
                    <n-tag
                      v-if="row.status === 'ARMED' && isLegacyTrailing(row)"
                      size="small"
                      :bordered="false"
                      data-testid="protective-legacy-readonly"
                    >
                      只读
                    </n-tag>
                    <n-tag
                      v-if="row.status === 'ARMED' && row.instance_id && !isLegacyTrailing(row)"
                      size="small"
                      :bordered="false"
                    >
                      策略维护
                    </n-tag>
                    <n-button v-if="canCancel(row)" size="tiny" type="error" tertiary data-testid="protective-cancel" @click="requestCancel(row)">撤销</n-button>
                    <span v-if="row.error" class="error-hint" :title="row.error">失败信息</span>
                  </n-space>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <div class="table-hint" data-testid="protective-source-hint">
          触发来源只展示已受理订单的触发快照；保护中（ARMED）固定「未触发」，
          已触发但来源缺失显示「来源未记录」。
          P0 原因：TD 不可用 / TQ 过期 / 无 CTP（由风控事件记录，页面只展示已落库原因）。
        </div>
      </n-card>

      <!-- S-05：新建保护单（与详情页同一表单组件；弹窗只做表单，不显示账号名） -->
      <ProtectiveOrderModal
        v-model:show="showCreate"
        :account-id="activeId"
        :positions="account.positions"
        :instruments="market.instruments"
        @created="onCreated"
      />

      <!-- S-06：更新单腿触发价 -->
      <n-modal
        v-model:show="showUpdate"
        preset="card"
        title="更新触发价"
        :style="{ width: '480px', maxWidth: '94vw' }"
      >
        <n-form label-placement="top" size="small">
          <n-form-item label="合约 / 类型">
            <span class="readonly-value num" data-testid="protective-update-target">
              {{ updateRow?.contract }} · {{ updateRow ? directionLabel(updateRow.position_direction) : "" }}头{{
                updateRow ? kindLabel(updateRow.kind) : ""
              }}
            </span>
          </n-form-item>
          <n-form-item label="当前触发价">
            <span class="readonly-value num" data-testid="protective-update-current">
              {{ updateRow ? fmtPrice(updateRow.trigger_price, updateTickSize) : "--" }}
            </span>
          </n-form-item>
          <n-form-item
            label="新触发价"
            required
            :feedback="updateFieldError ?? undefined"
            :validation-status="updateFieldError ? 'error' : undefined"
          >
            <n-input-number
              v-model:value="updatePrice"
              :min="0"
              :step="updateTickSize || 1"
              :precision="updatePrecision"
              style="width: 100%"
              data-testid="protective-update-input"
            />
          </n-form-item>
          <div class="form-hint">{{ updatePriceHint }}</div>
        </n-form>
        <template #footer>
          <n-space justify="end">
            <n-button @click="showUpdate = false">取消</n-button>
            <n-button type="primary" data-testid="protective-update-next" @click="requestUpdate">下一步</n-button>
          </n-space>
        </template>
      </n-modal>

      <!-- S-06 / C09：OCO 组改价 -->
      <n-modal
        v-model:show="showOco"
        preset="card"
        title="更新 OCO 组价格"
        :style="{ width: '480px', maxWidth: '94vw' }"
      >
        <n-form label-placement="top" size="small">
          <n-form-item label="OCO 组">
            <span class="readonly-value num">{{ ocoGroup }}</span>
          </n-form-item>
          <n-form-item v-if="ocoStopLeg" label="止损价" required>
            <n-input-number
              v-model:value="ocoStop"
              :min="0"
              :step="ocoTickSize || 1"
              :precision="ocoPrecision"
              style="width: 100%"
              data-testid="protective-oco-stop"
            />
            <div class="form-hint" data-testid="protective-oco-stop-current">当前 {{ fmtPrice(ocoStopLeg.trigger_price, ocoTickSize) }}</div>
          </n-form-item>
          <n-form-item v-if="ocoTakeLeg" label="止盈价" required>
            <n-input-number
              v-model:value="ocoTake"
              :min="0"
              :step="ocoTickSize || 1"
              :precision="ocoPrecision"
              style="width: 100%"
              data-testid="protective-oco-take"
            />
            <div class="form-hint" data-testid="protective-oco-take-current">当前 {{ fmtPrice(ocoTakeLeg.trigger_price, ocoTickSize) }}</div>
          </n-form-item>
          <n-alert v-if="ocoError" type="error" class="modal-alert" data-testid="protective-oco-error">{{ ocoError }}</n-alert>
        </n-form>
        <template #footer>
          <n-space justify="end">
            <n-button @click="showOco = false">取消</n-button>
            <n-button type="primary" data-testid="protective-oco-next" @click="requestOcoUpdate">下一步</n-button>
          </n-space>
        </template>
      </n-modal>

      <!-- 二次确认（V12：对象 + 动作 + 旧价→新价/撤销对象；失败保留旧值并提示未生效） -->
      <OrderConfirmModal
        v-model:show="confirmOpen"
        :title="confirmTitle"
        :summary="confirmSummary"
        :submitting="submitting"
        :error="confirmError"
        :positive-text="confirmPositiveText"
        :destructive="confirmDestructive"
        test-id="protective-confirm"
        @confirm="confirmChange"
        @cancel="cancelChange"
        @dismiss-error="confirmError = null"
      />
    </div>
  </n-spin>
</template>

<style scoped>
.protective-page { padding: 4px 0 24px; }
.page-head { display: flex; align-items: flex-end; justify-content: space-between; margin-bottom: 12px; }
.page-title { font-size: var(--page-title-size); font-weight: 600; }
.page-sub { margin-top: 4px; font-size: 12px; color: var(--text-tertiary); }
.page-alert { margin-bottom: var(--page-gap); }
.alert-row { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.readonly-value { font-size: 13px; color: var(--text-primary); }
.metrics { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 8px; margin-bottom: 12px; }
.metric { padding: 10px 12px; border: 1px solid var(--border); border-radius: 8px; background: var(--bg-surface); }
.metric-label { font-size: 11px; color: var(--text-tertiary); }
.metric-value { margin-top: 4px; font-size: 18px; font-weight: 600; }
.metric-value.warn { color: var(--warn); }
.metric-value.up { color: var(--up); }
.metric-value.down { color: var(--down); }
.list-card { min-height: 400px; }
.filters { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 12px; }
.filter-note { margin-left: auto; color: var(--text-tertiary); font-size: 12px; }
.table-wrap { overflow-x: auto; }
.po-table { width: 100%; border-collapse: collapse; font-size: 12px; min-width: 900px; }
.po-table th, .po-table td { padding: 10px 8px; border-bottom: 1px solid var(--border); text-align: left; vertical-align: middle; }
.po-table th { color: var(--text-secondary); font-weight: 500; font-size: 11px; white-space: nowrap; }
.po-table tbody tr:hover { background: var(--bg-hover); }
.po-table .actions { text-align: right; white-space: nowrap; }
.contract { font-weight: 600; }
.roll-mark { margin-top: 2px; font-weight: 400; }
.dim { color: var(--text-tertiary); font-size: 11px; margin-top: 2px; }
.up { color: var(--up); }
.down { color: var(--down); }
.error-hint { color: var(--error, #e5484d); font-size: 11px; cursor: help; }
.p0-hint { color: var(--warn); font-size: 11px; margin-top: 2px; }
.risk-hint {
  display: flex;
  align-items: center;
  gap: 4px;
  flex-wrap: wrap;
  margin-top: 2px;
  font-size: 11px;
  color: var(--warn);
}
.risk-label { font-weight: 500; }
.risk-detail {
  flex-basis: 100%;
  color: var(--text-tertiary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  max-width: 220px;
}
.table-hint { font-size: 11px; color: var(--text-tertiary); margin-top: 8px; }
.empty-block {
  display: flex;
  align-items: center;
  justify-content: center;
  /* U-15：列表空态最小高度取 360–400 档。 */
  min-height: 380px;
  padding: 24px 0;
}
.form-hint { margin-top: 4px; color: var(--text-tertiary); font-size: 11px; line-height: 1.6; }
.modal-alert { margin-top: var(--page-gap); }
@media (max-width: 1100px) {
  .metrics { grid-template-columns: repeat(3, minmax(0, 1fr)); }
}
@media (max-width: 760px) {
  .page-head { align-items: flex-start; gap: 8px; flex-direction: column; }
  .metrics { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
</style>
