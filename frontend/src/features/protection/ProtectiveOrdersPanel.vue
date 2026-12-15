<script setup lang="ts">
/** 保护单管理 Panel（R-26）：从旧 /protective-orders 页抽成可复用面板。
 *
 *  能力保持：统计条（保护中/执行中/已平仓/失败）、状态/类型筛选、新建、
 *  单腿改价、撤销、OCO 组改价、触发来源、换月迁移标记、策略单只读。
 *  新增分页（后端 page/limit/total）；筛选变化回第 1 页。
 *
 *  统计口径：统计条按当前账号/owner 作用域 + 类型筛选全量请求（limit 上限 500，
 *  超出时明确提示“统计基于最近 500 条”），不使用当前页行数冒充全量。
 *  类型筛选由后端 `kind` 服务端过滤，列表/total/统计/分页同一集合，不再本地过滤当前页。
 */
import { computed, onMounted, ref, watch } from "vue";
import { NAlert, NButton, NEmpty, NForm, NFormItem, NInputNumber, NModal, NPagination, NSelect, NSpace, NSpin, NTag, useMessage } from "naive-ui";
import { protectiveOrdersApi, type ProtectiveKind, type ProtectiveOrderView, type ProtectiveStatus } from "../../api/protective_orders";
import ProtectiveOrderModal from "../../components/ProtectiveOrderModal.vue";
import OrderConfirmModal from "../../components/OrderConfirmModal.vue";
import RollPlanTag from "../../components/RollPlanTag.vue";
import ProtectiveOrderDetailModal from "./ProtectiveOrderDetailModal.vue";
import { useAccountStore } from "../../stores/account";
import { useActiveRollsStore } from "../../stores/activeRolls";
import { useMarketStore } from "../../stores/market";
import { useOwnerScopeStore } from "../../stores/ownerScope";
import { errorText } from "../../lib/errors";
import { fmt, groupedInputText, parseGroupedInput } from "../../lib/format";
import { isActiveRollStatus, rollMarkKind, type RollMarkKind } from "../../lib/roll_marks";
import { severityLabel } from "../../lib/status_text";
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
} from "../../lib/protective";
import { usePagedList, PAGE_SIZE_OPTIONS } from "../../shared/composables/usePagedList";

const props = defineProps<{
  accountId: number | null;
  ownerId: number | null;
  readOnly: boolean;
  active: boolean;
  refreshToken: number;
}>();

const message = useMessage();
const account = useAccountStore();
const rolls = useActiveRollsStore();
const market = useMarketStore();
const ownerScope = useOwnerScopeStore();

const list = usePagedList<ProtectiveOrderView>();
const filterStatus = ref<ProtectiveStatus | null>(null);
const filterKind = ref<ProtectiveKind | null>(null);
const showCreate = ref(false);
const showDetail = ref(false);
const detailRow = ref<ProtectiveOrderView | null>(null);

const hasScope = computed(() => props.accountId !== null || props.ownerId !== null);
const noActiveAccount = computed(() => !props.readOnly && props.accountId === null && props.ownerId === null);
const scopeKey = computed(() => (props.ownerId !== null ? `owner:${props.ownerId}` : props.accountId !== null ? `account:${props.accountId}` : "none"));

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

// ---- 统计（作用域全量，最多 500 条）-----------------------------------
const statsRows = ref<ProtectiveOrderView[]>([]);
const statsTotal = ref(0);
const statsTruncated = ref(false);
let _statsSeq = 0;

/** 统计与列表使用同一个服务端 kind 筛选，避免筛选后统计仍显示全量。 */
const stats = computed(() => ({
  armed: statsRows.value.filter((row) => row.status === "ARMED").length,
  triggered: statsRows.value.filter((row) => row.status === "TRIGGERED" || row.status === "EXECUTING").length,
  closed: statsRows.value.filter((row) => row.status === "FILLED").length,
  failed: statsRows.value.filter((row) => row.status === "REJECTED").length,
}));

async function loadStats(): Promise<void> {
  if (!hasScope.value) {
    _statsSeq += 1;
    statsRows.value = [];
    statsTotal.value = 0;
    statsTruncated.value = false;
    return;
  }
  const seq = ++_statsSeq;
  const scope = scopeKey.value;
  try {
    const resp = await protectiveOrdersApi.list({
      account_id: props.ownerId !== null ? null : props.accountId,
      owner_id: props.ownerId,
      kind: filterKind.value ?? undefined,
      page: 1,
      limit: 500,
    });
    if (seq !== _statsSeq || scope !== scopeKey.value) return;
    statsRows.value = resp.protective_orders;
    statsTotal.value = resp.total ?? resp.protective_orders.length;
    statsTruncated.value = statsTotal.value > resp.protective_orders.length;
  } catch {
    // 统计是辅助数据：失败保留旧统计，不覆盖列表错误。
  }
}

async function loader(page: number, limit: number) {
  if (!hasScope.value) return { rows: [], total: 0 };
  const resp = await protectiveOrdersApi.list({
    account_id: props.ownerId !== null ? null : props.accountId,
    owner_id: props.ownerId,
    status: filterStatus.value ?? undefined,
    kind: filterKind.value ?? undefined,
    page,
    limit,
  });
  return { rows: resp.protective_orders, total: resp.total ?? resp.protective_orders.length };
}

function bind(): void {
  list.bind(loader, scopeKey.value);
}

/** 辅助数据（换月计划/合约元数据）只在 Tab 激活时加载，未激活不产生请求。 */
function ensureAux(): void {
  if (!props.active) return;
  rolls.ensure();
  if (market.instruments.length === 0) void market.loadInstruments();
}

function ensureLoaded(): void {
  if (!props.active) return;
  ensureAux();
  bind();
  if (!hasScope.value) {
    list.reset();
    statsRows.value = [];
    return;
  }
  if (!list.loaded.value) void list.load();
  if (statsRows.value.length === 0) void loadStats();
}

async function refreshAll(): Promise<void> {
  await Promise.all([list.load(), loadStats()]);
}

watch(
  () => props.active,
  (active) => {
    if (active) ensureLoaded();
  },
);

watch(
  () => props.refreshToken,
  () => {
    if (!props.active || !hasScope.value || !list.loaded.value) return;
    void list.load({ silent: true });
    void loadStats();
  },
);

function applyFilters(): void {
  void list.reload();
  void loadStats();
}

onMounted(() => {
  // 工作台用 v-show 常驻五个 Tab：保护单默认非激活，不能因挂载就请求换月/合约/列表。
  ensureAux();
});

function _closeAllDialogs(): void {
  showCreate.value = false;
  showDetail.value = false;
  detailRow.value = null;
  showUpdate.value = false;
  showOco.value = false;
  confirmOpen.value = false;
  pending.value = null;
  error.value = null;
  // 账号/owner 切换：在途的 OCO 组查询不得在切 scope 后打开弹窗。
  _ocoSeq += 1;
  ocoLoading.value = false;
}

/** 行详情只读：不受 readOnly/策略维护/旧 trailing 限制，也不提供写操作。 */
function openDetail(row: ProtectiveOrderView): void {
  detailRow.value = row;
  showDetail.value = true;
}

// ---- 展示辅助 -----------------------------------------------------------
const error = ref<string | null>(null);

/** 完整日期时间 `YYYY-MM-DD HH:mm:ss`（文案规范：日期带年份、时间带秒）。 */
function formatTime(value: string | null): string {
  if (!value) return "—";
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return value;
  const p = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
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

function riskOf(row: ProtectiveOrderView) {
  return protectiveRiskInfo(row);
}

function directionLabel(direction: string): string {
  return direction === "LONG" ? "多" : "空";
}

/** 移动止损已下线：新保护单一律「—」；历史行展示旧距离并标明「已下线」，不与正常值同形。 */
function trailingLabel(row: ProtectiveOrderView): string {
  if (row.trailing_mode === "NONE") return "—";
  const distance = fmtPrice(row.trail_distance);
  if (distance === "--") return "已下线 · 距离未知";
  if (row.trailing_mode === "PERCENT") return `已下线 · ${distance}%`;
  return `已下线 · ${distance} tick`;
}

function isLegacyTrailing(row: ProtectiveOrderView): boolean {
  return row.trailing_mode !== "NONE";
}

function canEditPrice(row: ProtectiveOrderView): boolean {
  if (props.readOnly) return false;
  return canEditProtectivePrice(row);
}

function canCancel(row: ProtectiveOrderView): boolean {
  if (props.readOnly) return false;
  return row.status === "ARMED";
}

function rollMarkFor(row: ProtectiveOrderView): {
  kind: RollMarkKind;
  label: string;
  planId: string | null;
} | null {
  const direct = rolls.planById(row.roll_plan_id ?? null);
  if (direct) {
    if (direct.status === "COMPLETED") {
      return { kind: "MIGRATED", label: `已迁移至 ${direct.new_contract}`, planId: direct.plan_id };
    }
    if (isActiveRollStatus(direct.status)) {
      return { kind: "ROLLING", label: "换月迁移中", planId: direct.plan_id };
    }
    return null;
  }
  const matched = rolls.planForOldContract(row.account_id, row.contract);
  if (matched) {
    return { kind: rollMarkKind(matched.status), label: "换月迁移中", planId: matched.plan_id };
  }
  if (row.created_by === "external") {
    return { kind: "EXTERNAL", label: "外部保护单不可见", planId: null };
  }
  return null;
}

function ocoLegsInPage(group: string): ProtectiveOrderView[] {
  return list.rows.value.filter((item) => item.oco_group === group);
}

/** 同页同组只显示一次入口（跨页时当前页唯一一条腿自然就是 head）。 */
function isOcoHead(row: ProtectiveOrderView): boolean {
  if (!row.oco_group) return false;
  const first = ocoLegsInPage(row.oco_group)[0];
  return first?.id === row.id;
}

/** 入口可见性：当前行本身可编辑 + 有组 + 是当前页 head。
 *  组是否完整/可整组改价由点击后的只读组查询判定，不用当前页数据推断（F-117）。 */
function ocoEntryVisible(row: ProtectiveOrderView): boolean {
  if (props.readOnly) return false;
  return !!row.oco_group && canEditProtectivePrice(row);
}

/** 组读取失败/不完整时 fail-closed：返回明确原因，调用方不打开表单、不发 PATCH。 */
function ocoRejectReason(rows: ProtectiveOrderView[], total: number | undefined): string | null {
  if (total !== undefined && total > rows.length) {
    return "读取结果未覆盖完整 OCO 组（超出单次查询上限）";
  }
  if (rows.length !== 2) {
    return `OCO 组应有 2 条保护腿，实际读取到 ${rows.length} 条`;
  }
  const stopLegs = rows.filter((row) => row.kind === "STOP_LOSS");
  const takeLegs = rows.filter((row) => row.kind === "TAKE_PROFIT");
  if (stopLegs.length !== 1 || takeLegs.length !== 1) {
    return "OCO 组缺少止损或止盈腿（需各 1 条）";
  }
  const nonArmed = rows.find((row) => row.status !== "ARMED");
  if (nonArmed) {
    return "OCO 组存在未处于保护中的保护腿";
  }
  const strategyLeg = rows.find((row) => row.instance_id);
  if (strategyLeg) {
    return "OCO 组含策略维护的保护腿，不能整组改价";
  }
  const legacyLeg = rows.find((row) => row.trailing_mode !== "NONE");
  if (legacyLeg) {
    return "OCO 组含旧 trailing 保护腿，不能整组改价";
  }
  if (!rows.every((row) => canEditProtectivePrice(row))) {
    return "OCO 组存在不可编辑的保护腿";
  }
  return null;
}

function openCreate(): void {
  error.value = null;
  if (props.readOnly) {
    error.value = "正在只读查看他人账号，不能新建保护单；请先返回我的账号";
    return;
  }
  if (props.accountId === null) {
    error.value = "未激活交易账号，无法创建保护单";
    return;
  }
  showCreate.value = true;
}

async function onCreated(): Promise<void> {
  await refreshAll();
}

function tickSizeFor(symbol: string): number {
  const value = Number(market.instruments.find((item) => item.symbol === symbol)?.tick_size ?? 0);
  return Number.isFinite(value) && value > 0 ? value : 0;
}

function avgPriceFor(contract: string, direction: "LONG" | "SHORT"): number | null {
  const matches = account.positions.filter(
    (row) => row.contract === contract && row.direction === direction && Number(row.quantity) > 0 && row.avg_price !== null && row.avg_price !== "",
  );
  if (matches.length === 0) return null;
  const avg = Number(matches[0].avg_price);
  return Number.isFinite(avg) ? avg : null;
}

function symbolOf(row: ProtectiveOrderView): string {
  return row.symbol || row.contract.replace(/[0-9]+$/, "");
}

function priceText(row: ProtectiveOrderView, value: string | number | null): string {
  return fmtPrice(value, tickSizeFor(symbolOf(row)));
}

function replaceRow(updated: ProtectiveOrderView): void {
  list.rows.value = list.rows.value.map((row) => (row.id === updated.id ? updated : row));
}

// ---- 单腿改价 -----------------------------------------------------------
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

function openUpdate(row: ProtectiveOrderView): void {
  if (!canEditPrice(row)) return;
  updateRow.value = row;
  updatePrice.value = Number(row.trigger_price);
  updateFieldError.value = null;
  showUpdate.value = true;
}

function requestUpdate(): void {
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

// ---- OCO 组改价 ---------------------------------------------------------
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
/** 组改价对象信息（P2）：合约/方向/数量，避免只显示组 id 时无法确认改的是哪组腿。 */
const ocoTargetLabel = computed(() => {
  const leg = ocoLegs.value[0];
  if (!leg) return "--";
  return `${leg.contract} · ${leg.position_direction === "LONG" ? "多头" : "空头"} · ${fmtQuantity(leg.quantity)} 手`;
});
const ocoLoading = ref(false);
let _ocoSeq = 0;

/** F-117：点击后按 `oco_group` 只读读取完整组，校验通过才打开表单。
 *  不使用当前页旧数据凑两腿（跨页组也能操作，半组/异常组一律不打开、零 PATCH）。 */
async function openOco(row: ProtectiveOrderView): Promise<void> {
  if (!ocoEntryVisible(row) || !row.oco_group) return;
  const group = row.oco_group;
  const seq = ++_ocoSeq;
  ocoLoading.value = true;
  try {
    const resp = await protectiveOrdersApi.list({
      account_id: props.ownerId !== null ? null : props.accountId,
      owner_id: props.ownerId,
      oco_group: group,
      limit: 500,
    });
    if (seq !== _ocoSeq) return;
    const legs = resp.protective_orders;
    const reason = ocoRejectReason(legs, resp.total);
    if (reason) {
      message.error(`无法更新 OCO 组：${reason}；请刷新后核对`);
      return;
    }
    const stopLeg = legs.find((item) => item.kind === "STOP_LOSS")!;
    const takeLeg = legs.find((item) => item.kind === "TAKE_PROFIT")!;
    ocoGroup.value = group;
    ocoLegs.value = [stopLeg, takeLeg];
    ocoStop.value = Number(stopLeg.trigger_price);
    ocoTake.value = Number(takeLeg.trigger_price);
    ocoError.value = null;
    showOco.value = true;
  } catch (e) {
    if (seq !== _ocoSeq) return;
    message.error(`OCO 组读取失败：${errorText(e)}；请刷新后重试`);
  } finally {
    if (seq === _ocoSeq) ocoLoading.value = false;
  }
}

function requestOcoUpdate(): void {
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
const confirmTitle = computed(() => (pending.value?.kind === "cancel" ? "确认撤销保护单" : "确认更新触发价"));
const confirmPositiveText = computed(() => (pending.value?.kind === "cancel" ? "确认撤销" : "确认更新"));
const confirmDestructive = computed(() => pending.value?.kind === "cancel");

async function confirmChange(): Promise<void> {
  const change = pending.value;
  if (!change || submitting.value) return;
  submitting.value = true;
  confirmError.value = null;
  try {
    if (change.kind === "single") {
      const updated = await protectiveOrdersApi.update(change.row.id, {
        trigger_price: String(change.price),
      });
      replaceRow(updated);
    } else if (change.kind === "oco") {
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
    await refreshAll();
  } catch (e) {
    const prefix = change.kind === "cancel" ? "撤销未生效" : "未生效";
    confirmError.value = `${prefix}：${errorText(e)}`;
    await refreshAll();
  } finally {
    submitting.value = false;
  }
}

function requestCancel(row: ProtectiveOrderView): void {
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

function cancelChange(): void {
  confirmOpen.value = false;
  pending.value = null;
  confirmError.value = null;
}

watch(
  scopeKey,
  () => {
    // 账号/owner 切换：筛选清空、分页由 bind 回到第 1 页；同 scope 内保留页码。
    filterStatus.value = null;
    filterKind.value = null;
    _statsSeq += 1;
    statsRows.value = [];
    statsTotal.value = 0;
    statsTruncated.value = false;
    _closeAllDialogs();
    bind();
    ensureLoaded();
  },
  { immediate: true },
);
</script>

<template>
  <div class="tab-body protective-panel" data-testid="protective-tab">
    <div class="tab-toolbar">
      <div class="filters">
        <n-select
          v-model:value="filterStatus"
          size="small"
          clearable
          :options="statusOptions"
          placeholder="全部状态"
          style="width: 140px"
          data-testid="protective-filter-status"
          @update:value="applyFilters"
        />
        <n-select
          v-model:value="filterKind"
          size="small"
          clearable
          :options="kindOptions"
          placeholder="全部类型"
          style="width: 120px"
          data-testid="protective-filter-kind"
          @update:value="applyFilters"
        />
        <n-button size="small" tertiary :loading="list.loading.value" data-testid="protective-refresh" @click="refreshAll">刷新</n-button>
        <n-button
          size="small"
          type="primary"
          data-testid="protective-create"
          :disabled="props.accountId === null || props.readOnly"
          :title="props.readOnly ? '只读查看他人账号，不能新建保护单' : props.accountId === null ? '未激活交易账号' : '为当前激活账号创建保护单'"
          @click="openCreate"
        >
          新建保护单
        </n-button>
      </div>
      <span class="total-hint num" data-testid="protective-total"> 共 {{ list.total.value }} 条 </span>
    </div>

    <n-alert v-if="props.readOnly" type="info" :bordered="false" class="tab-alert" data-testid="protective-owner-readonly">
      正在查看
      {{ ownerScope.ownerName ?? "他人账号" }}（只读）：保护单按该用户全部账号汇总，不能新建、改价或撤销。
    </n-alert>
    <n-alert v-if="error" type="error" closable class="tab-alert" data-testid="protective-error" @close="error = null">
      <div class="alert-row">
        <span>{{ errorText(error) }}</span>
        <n-button size="tiny" tertiary data-testid="protective-retry" @click="refreshAll">重试</n-button>
      </div>
    </n-alert>
    <n-alert v-if="list.error.value" type="error" closable class="tab-alert" data-testid="protective-list-error">
      <div class="alert-row">
        <span>
          保护单加载失败：{{ errorText(list.error.value) }}
          <template v-if="list.hasData.value">（当前展示的可能是上次成功数据）</template>
        </span>
        <n-button size="tiny" tertiary type="primary" data-testid="protective-list-retry" @click="refreshAll">重试</n-button>
      </div>
    </n-alert>
    <n-alert v-if="list.notice.value" type="warning" closable class="tab-alert" @close="list.notice.value = null">
      {{ list.notice.value }}
    </n-alert>

    <div class="metrics">
      <div class="metric">
        <div class="metric-label">保护中</div>
        <div class="metric-value num" :class="{ zero: stats.armed === 0 }">
          {{ !hasScope ? "--" : stats.armed }}
        </div>
      </div>
      <div class="metric">
        <div class="metric-label">执行中</div>
        <div class="metric-value num" :class="stats.triggered > 0 ? 'warn' : 'zero'">
          {{ !hasScope ? "--" : stats.triggered }}
        </div>
      </div>
      <div class="metric">
        <div class="metric-label">已平仓</div>
        <div class="metric-value num" :class="stats.closed > 0 ? 'closed' : 'zero'">
          {{ !hasScope ? "--" : stats.closed }}
        </div>
      </div>
      <div class="metric">
        <div class="metric-label">失败</div>
        <div class="metric-value num" :class="stats.failed > 0 ? 'failed' : 'zero'">
          {{ !hasScope ? "--" : stats.failed }}
        </div>
      </div>
    </div>
    <div v-if="statsTruncated" class="stats-hint text-tertiary" data-testid="protective-stats-hint">
      统计基于最近 {{ statsRows.length }} 条（最多 500 条，共 {{ statsTotal }} 条）
    </div>

    <n-spin :show="list.loading.value && !list.hasData.value" class="tab-table-wrap">
      <div v-if="noActiveAccount" class="empty-block" data-testid="protective-no-active-account">
        <n-empty description="未激活交易账号，无法查看或创建保护单">
          <template #extra>
            <n-button size="small" type="primary" tertiary @click="$router.push('/accounts')">前往交易账号页</n-button>
          </template>
        </n-empty>
      </div>
      <div v-else-if="list.error.value && !list.hasData.value" class="empty-block">
        <n-empty description="保护单加载失败，请重试" data-testid="protective-error-empty" />
      </div>
      <div v-else-if="list.loaded.value && list.rows.value.length === 0" class="empty-block">
        <n-empty :description="filterKind ? '没有匹配类型的保护单' : '暂无保护单'" data-testid="protective-empty" />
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
              <th>移动止损</th>
              <th>来源</th>
              <th>创建时间</th>
              <th class="actions">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in list.rows.value" :key="row.id" data-testid="protective-row">
              <td>
                <n-tag size="small" :bordered="false" :type="statusType(row.status)">
                  {{ statusLabel(row.status) }}
                </n-tag>
                <div v-if="protectiveAlertText(row.error)" class="p0-hint" :title="row.error ?? undefined" data-testid="protective-alert-reason">
                  {{ protectiveAlertText(row.error) }}
                </div>
                <div
                  v-if="riskOf(row).label"
                  class="risk-hint"
                  :title="riskOf(row).detail ?? riskOf(row).rule ?? undefined"
                  data-testid="protective-risk-reason"
                >
                  <n-tag v-if="riskOf(row).severity" size="tiny" :bordered="false" :type="protectiveRiskType(riskOf(row).severity)">
                    {{ severityLabel(riskOf(row).severity) }}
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
                <n-tag v-else-if="isProtectiveTriggered(row.status)" size="tiny" :bordered="false" type="warning" data-testid="protective-trigger-missing">
                  {{ triggerQuoteSourceLabel(row.trigger_quote_source, row.status) }}
                </n-tag>
                <span v-else class="dim">{{ triggerQuoteSourceLabel(row.trigger_quote_source, row.status) }}</span>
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
              <td>
                <span :class="row.position_direction === 'LONG' ? 'up' : 'down'">{{ directionLabel(row.position_direction) }}</span>
              </td>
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
                  <n-button v-if="canEditPrice(row)" size="tiny" data-testid="protective-update-price" @click="openUpdate(row)">
                    更新{{ kindLabel(row.kind) }}价
                  </n-button>
                  <n-button
                    v-if="ocoEntryVisible(row) && isOcoHead(row)"
                    size="tiny"
                    :loading="ocoLoading"
                    data-testid="protective-update-oco"
                    @click="openOco(row)"
                  >
                    更新 OCO 组
                  </n-button>
                  <n-tag v-if="row.status === 'ARMED' && isLegacyTrailing(row)" size="small" :bordered="false" data-testid="protective-legacy-readonly">
                    只读
                  </n-tag>
                  <n-tag v-if="row.status === 'ARMED' && row.instance_id && !isLegacyTrailing(row)" size="small" :bordered="false"> 策略维护 </n-tag>
                  <n-button v-if="canCancel(row)" size="tiny" type="error" tertiary data-testid="protective-cancel" @click="requestCancel(row)">撤销</n-button>
                  <span v-if="row.error" class="error-hint" :title="row.error">失败信息</span>
                  <n-button size="tiny" quaternary data-testid="protective-detail" title="查看保护单详情" @click="openDetail(row)"> 详情 </n-button>
                </n-space>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <div class="table-hint" data-testid="protective-source-hint" title="严重原因由风控事件记录，页面只展示已记录原因。">
        触发来源只展示已受理订单的触发快照；保护中固定「未触发」，已触发但来源缺失显示「来源未记录」。 严重原因：交易通道不可用 / 行情已过期 / 无柜台连接。
      </div>

      <div v-if="hasScope && list.total.value > 0" class="tab-pager">
        <n-pagination
          :page="list.page.value"
          :page-size="list.limit.value"
          :page-sizes="PAGE_SIZE_OPTIONS"
          :item-count="list.total.value"
          show-size-picker
          size="small"
          data-testid="protective-pagination"
          @update:page="(value: number) => list.setPage(value)"
          @update:page-size="(value: number) => list.setLimit(value)"
        />
      </div>
    </n-spin>

    <ProtectiveOrderModal
      v-model:show="showCreate"
      :account-id="props.accountId"
      :positions="account.positions"
      :instruments="market.instruments"
      @created="onCreated"
    />

    <ProtectiveOrderDetailModal v-model:show="showDetail" :order="detailRow" :tick-size="detailRow ? tickSizeFor(symbolOf(detailRow)) : null" />

    <n-modal v-model:show="showUpdate" preset="card" title="更新触发价" :style="{ width: '480px', maxWidth: '94vw' }">
      <n-form label-placement="top" size="small">
        <n-form-item label="合约 / 类型">
          <span class="readonly-value num" data-testid="protective-update-target">
            {{ updateRow?.contract }} · {{ updateRow ? directionLabel(updateRow.position_direction) : "" }}头{{ updateRow ? kindLabel(updateRow.kind) : "" }}
          </span>
        </n-form-item>
        <n-form-item label="当前触发价">
          <span class="readonly-value num" data-testid="protective-update-current">
            {{ updateRow ? fmtPrice(updateRow.trigger_price, updateTickSize) : "--" }}
          </span>
        </n-form-item>
        <n-form-item label="新触发价" required :feedback="updateFieldError ?? undefined" :validation-status="updateFieldError ? 'error' : undefined">
          <n-input-number
            v-model:value="updatePrice"
            :min="0"
            :step="updateTickSize || 1"
            :precision="updatePrecision"
            :format="(value: number | null) => groupedInputText(value, updatePrecision)"
            :parse="parseGroupedInput"
            style="width: 100%"
            data-testid="protective-update-input"
          />
        </n-form-item>
        <div class="form-hint" data-testid="protective-update-tick-hint">
          {{
            updateTickSize > 0
              ? `价格按最小变动价位 ${fmtPrice(updateTickSize)} 对齐，未对齐会自动取整。`
              : "价格按合约最小变动价位（tick）对齐，未对齐会自动取整。"
          }}
        </div>
        <div class="form-hint">{{ updatePriceHint }}</div>
      </n-form>
      <template #footer>
        <n-space justify="end">
          <n-button @click="showUpdate = false">取消</n-button>
          <n-button type="primary" data-testid="protective-update-next" @click="requestUpdate">下一步</n-button>
        </n-space>
      </template>
    </n-modal>

    <n-modal v-model:show="showOco" preset="card" title="更新 OCO 组价格" :style="{ width: '480px', maxWidth: '94vw' }">
      <n-form label-placement="top" size="small">
        <n-form-item label="对象">
          <span class="readonly-value num" data-testid="protective-oco-target">{{ ocoTargetLabel }}</span>
        </n-form-item>
        <n-form-item label="OCO 组">
          <span class="readonly-value num">{{ ocoGroup }}</span>
        </n-form-item>
        <n-form-item v-if="ocoStopLeg" label="止损价" required>
          <div class="oco-field">
            <n-input-number
              v-model:value="ocoStop"
              :min="0"
              :step="ocoTickSize || 1"
              :precision="ocoPrecision"
              :format="(value: number | null) => groupedInputText(value, ocoPrecision)"
              :parse="parseGroupedInput"
              style="width: 100%"
              data-testid="protective-oco-stop"
            />
            <div class="form-hint oco-current" data-testid="protective-oco-stop-current">当前 {{ fmtPrice(ocoStopLeg.trigger_price, ocoTickSize) }}</div>
          </div>
        </n-form-item>
        <n-form-item v-if="ocoTakeLeg" label="止盈价" required>
          <div class="oco-field">
            <n-input-number
              v-model:value="ocoTake"
              :min="0"
              :step="ocoTickSize || 1"
              :precision="ocoPrecision"
              :format="(value: number | null) => groupedInputText(value, ocoPrecision)"
              :parse="parseGroupedInput"
              style="width: 100%"
              data-testid="protective-oco-take"
            />
            <div class="form-hint oco-current" data-testid="protective-oco-take-current">当前 {{ fmtPrice(ocoTakeLeg.trigger_price, ocoTickSize) }}</div>
          </div>
        </n-form-item>
        <div class="form-hint" data-testid="protective-oco-tick-hint">
          {{ ocoTickSize > 0 ? `价格按最小变动价位 ${fmtPrice(ocoTickSize)} 对齐` : "价格按合约最小变动价位（tick）对齐" }}；未对齐会被柜台拒绝。
        </div>
        <n-alert v-if="ocoError" type="error" class="modal-alert" data-testid="protective-oco-error">{{ ocoError }}</n-alert>
      </n-form>
      <template #footer>
        <n-space justify="end">
          <n-button @click="showOco = false">取消</n-button>
          <n-button type="primary" data-testid="protective-oco-next" @click="requestOcoUpdate">下一步</n-button>
        </n-space>
      </template>
    </n-modal>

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
</template>

<style scoped>
.protective-panel {
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.metrics {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 8px;
}
.metric {
  padding: 10px 12px;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: var(--bg-surface);
}
.metric-label {
  font-size: 11px;
  color: var(--text-tertiary);
}
.metric-value {
  margin-top: 4px;
  font-size: 18px;
  font-weight: 600;
}
.metric-value.warn {
  color: var(--warn);
}
/* 统计口径不使用涨跌色：已平仓中性灰、失败警示红；0 值统一中性灰。 */
.metric-value.closed {
  color: var(--text-secondary);
}
.metric-value.failed {
  color: var(--error, #e5484d);
}
.metric-value.zero {
  color: var(--text-tertiary);
}
.stats-hint {
  font-size: 11px;
}
.readonly-value {
  font-size: 13px;
  color: var(--text-primary);
}
.table-wrap {
  overflow-x: auto;
}
.po-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 12px;
  min-width: 900px;
}
.po-table th,
.po-table td {
  padding: 10px 8px;
  border-bottom: 1px solid var(--border);
  text-align: left;
  vertical-align: middle;
}
.po-table th {
  color: var(--text-secondary);
  font-weight: 500;
  font-size: 11px;
  white-space: nowrap;
}
.po-table tbody tr:hover {
  background: var(--bg-hover);
}
.po-table .actions {
  text-align: right;
  white-space: nowrap;
}
.contract {
  font-weight: 600;
}
.roll-mark {
  margin-top: 2px;
  font-weight: 400;
}
.dim {
  color: var(--text-tertiary);
  font-size: 11px;
  margin-top: 2px;
}
.up {
  color: var(--up);
}
.down {
  color: var(--down);
}
.error-hint {
  color: var(--error, #e5484d);
  font-size: 11px;
  cursor: help;
}
.p0-hint {
  color: var(--warn);
  font-size: 11px;
  margin-top: 2px;
}
.risk-hint {
  display: flex;
  align-items: center;
  gap: 4px;
  flex-wrap: wrap;
  margin-top: 2px;
  font-size: 11px;
  color: var(--warn);
}
.risk-label {
  font-weight: 500;
}
.risk-detail {
  flex-basis: 100%;
  color: var(--text-tertiary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  max-width: 220px;
}
.table-hint {
  font-size: 11px;
  color: var(--text-tertiary);
  margin-top: 8px;
}
.empty-block {
  display: flex;
  align-items: center;
  justify-content: center;
  min-height: 360px;
  padding: 24px 0;
}
.form-hint {
  margin-top: 4px;
  color: var(--text-tertiary);
  font-size: 11px;
  line-height: 1.6;
}
/* n-form-item 的内容区是 flex；把输入框和“当前 xxx”包成独立纵向块，
 * 避免当前值被步进器挤到右侧裁切。 */
.oco-field {
  display: flex;
  flex-direction: column;
  gap: 4px;
  width: 100%;
  min-width: 0;
}
.oco-current {
  margin-top: 0;
  width: 100%;
  white-space: nowrap;
}
.modal-alert {
  margin-top: var(--page-gap);
}
@media (max-width: 1100px) {
  .metrics {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }
}
@media (max-width: 760px) {
  .metrics {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
</style>
