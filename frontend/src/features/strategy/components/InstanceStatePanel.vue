<script setup lang="ts">
/** 实例运行监控：账号 + 品种 + 规则为行，每行独立阶段/原因/持仓。
 *
 *  - 数据源：`GET /api/strategies/{id}/instances/{iid}/state` 与 `/instances/{iid}/events`
 *    （事件按 seq 升序返回，页面时间线最新在上）；
 *  - 未声明：后端 `declared[rule.field]===false` 或字段 null → 灰虚线「未声明」，
 *    不伪造 0/空串；数值 0、布尔 false 正常展示；
 *  - 5s 轮询静默：不置按钮 loading、不闪 spinner、不位移；轮询失败保留上次数据并标注；
 *  - 时间线按 last_event_seq 取尾部窗口（最多 20000 条），显示最新 200 条；
 *  - 停止实例必须确认，不自动平仓；未声明阶段的品种禁用时间线并说明；
 *  - 不接实盘 tick：本组件只读状态/事件，不本地推断成交或等待根数。
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { NAlert, NButton, NDrawer, NDrawerContent, NEmpty, NSelect, NSpace, NSpin, NTag } from "naive-ui";
import type { TradeAccountView } from "../../../api/accounts";
import {
  strategiesApi,
  type InstanceStateResponse,
  type InstanceUniverseResponse,
  type RestingOrderView,
  type StrategyInstance,
  type StrategyStateEvent,
} from "../../../api/strategies";
import RollingUniverseMembers from "../../../components/RollingUniverseMembers.vue";
import type { RollingUniversePolicy } from "../../../lib/rollingUniverse";
import { errorText } from "../../../lib/errors";
import {
  buildMonitorRows,
  eventTypeOptions,
  barSourceAlertText,
  barSourceLabel,
  barSourceTagType,
  barBlockedReasonText,
  machineStateLabel,
  monitorStats,
  phaseTagText,
  phaseTagType,
  shortTime,
  sortEventsNewest,
  type MonitorRow,
} from "../../../lib/instance_monitor";
import { strategyInstanceStatusLabel } from "../../../lib/status_text";
import { isActiveInstanceStatus } from "../../../lib/strategy_display";
import StateEventTimeline from "../../../components/StateEventTimeline.vue";

const props = defineProps<{
  strategyId: string;
  instances: StrategyInstance[];
  accounts: TradeAccountView[];
  /** 执行时点文案（来自 PLAN 快照；未声明时不伪造）。 */
  executionText?: string;
  /** 自动跟踪实例名单状态（由监控页加载）；普通实例不传。 */
  universes?: Record<string, InstanceUniverseResponse>;
  universeLoading?: Record<string, boolean>;
  universeErrors?: Record<string, string | null>;
  universePolicy?: RollingUniversePolicy | null;
}>();

const emit = defineEmits<{
  start: [instance: StrategyInstance];
  stop: [instance: StrategyInstance];
  logs: [instance: StrategyInstance];
  "refresh-universe": [instanceId: string];
}>();

const selectedInstanceId = ref<string>("");
const state = ref<InstanceStateResponse | null>(null);
const loading = ref(false);
/** 手动刷新按钮的 loading；5s 轮询走 silent，绝不触发它。 */
const manualLoading = ref(false);
const loadError = ref<string | null>(null);
const restingOrders = ref<RestingOrderView[]>([]);
const restingError = ref<string | null>(null);
let _stateSeq = 0;
let _restingSeq = 0;
let _pollTimer: number | null = null;

const instanceOptions = computed(() =>
  props.instances.map((item) => ({
    label: `${item.instance_id} · ${strategyInstanceStatusLabel(item.status)} · ${item.account_id ? accountName(item.account_id) : "未绑定账号"}`,
    value: item.instance_id,
  })),
);

const selectedInstance = computed(() => props.instances.find((item) => item.instance_id === selectedInstanceId.value) ?? null);
const selectedIsAuto = computed(() => selectedInstance.value?.universe_mode === "auto_turnover");
const selectedUniverse = computed(() => props.universes?.[selectedInstanceId.value] ?? null);
const selectedUniverseLoading = computed(() => props.universeLoading?.[selectedInstanceId.value] ?? false);
const selectedUniverseError = computed(() => props.universeErrors?.[selectedInstanceId.value] ?? null);

function accountName(accountId: number | null): string {
  if (accountId === null) return "未绑定账号";
  const account = props.accounts.find((item) => item.id === accountId);
  return account?.name ?? `账号 #${accountId}`;
}

const rows = computed(() => buildMonitorRows(state.value, selectedInstance.value));
const stats = computed(() => monitorStats(rows.value, selectedInstance.value !== null && isActiveInstanceStatus(selectedInstance.value.status)));

/* ---------------- 筛选 ---------------- */
const symbolFilter = ref<string>("");
const statusFilter = ref<string>("all");
const phaseFilter = ref<string>("all");
const accountFilter = ref<string>("all");

const symbolOptions = computed(() => [
  { label: "全部品种", value: "" },
  ...[...new Set(rows.value.map((row) => row.symbol))].sort().map((symbol) => ({
    label: symbol,
    value: symbol,
  })),
]);
const phaseOptions = computed(() => [
  { label: "全部阶段", value: "all" },
  ...[...new Set(rows.value.map((row) => phaseTagText(row)))].sort().map((phase) => ({
    label: phase,
    value: phase,
  })),
]);
const accountOptions = computed(() => {
  const ids = [...new Set(rows.value.map((row) => row.accountId))];
  return [{ label: "全部账号", value: "all" }, ...ids.map((id) => ({ label: accountName(id), value: String(id ?? "null") }))];
});

const filteredRows = computed(() =>
  rows.value.filter((row) => {
    if (symbolFilter.value && row.symbol !== symbolFilter.value) return false;
    if (accountFilter.value !== "all" && String(row.accountId ?? "null") !== accountFilter.value) {
      return false;
    }
    if (statusFilter.value === "abnormal" && !(row.dataGap || row.errorState !== "NORMAL")) {
      return false;
    }
    if (statusFilter.value === "normal" && (row.dataGap || row.errorState !== "NORMAL")) {
      return false;
    }
    if (statusFilter.value === "gap" && !row.dataGap) return false;
    if (phaseFilter.value !== "all" && phaseTagText(row) !== phaseFilter.value) return false;
    return true;
  }),
);

/* ---------------- 状态加载 ---------------- */
function _selectDefaultInstance() {
  if (selectedInstanceId.value && props.instances.some((i) => i.instance_id === selectedInstanceId.value)) {
    return;
  }
  const current = props.instances.find((item) => isActiveInstanceStatus(item.status));
  selectedInstanceId.value = (current ?? props.instances[0])?.instance_id ?? "";
}

async function loadState(options: { silent?: boolean } = {}) {
  const instance = selectedInstance.value;
  if (!instance) {
    state.value = null;
    restingOrders.value = [];
    restingError.value = null;
    _restingSeq += 1;
    return;
  }
  const seq = ++_stateSeq;
  if (!options.silent) {
    loading.value = true;
    manualLoading.value = true;
  }
  try {
    const next = await strategiesApi.instanceState(props.strategyId, instance.instance_id);
    if (seq !== _stateSeq) return;
    state.value = next;
    loadError.value = null;
    void loadRestingOrders(instance.instance_id);
  } catch (e) {
    if (seq !== _stateSeq) return;
    // 轮询失败且已有数据时保留上次成功数据，显式标注。
    loadError.value = state.value !== null ? `${errorText(e, "实例状态刷新失败")}（当前显示可能是上次成功数据）` : errorText(e, "实例状态加载失败");
  } finally {
    if (seq === _stateSeq) loading.value = false;
    if (!options.silent) manualLoading.value = false;
  }
}

async function loadRestingOrders(instanceId: string) {
  const seq = ++_restingSeq;
  try {
    const next = await strategiesApi.instanceRestingOrders(instanceId);
    if (seq !== _restingSeq) return;
    // API 未返回 items 时保持空数组，避免异步渲染读取 undefined.length。
    restingOrders.value = Array.isArray(next?.items) ? next.items : [];
    restingError.value = null;
  } catch (e) {
    if (seq !== _restingSeq) return;
    restingError.value = errorText(e, "限价挂单加载失败");
  }
}

function restingStatusLabel(status: string): string {
  if (status === "PENDING") return "待提交";
  if (status === "EXECUTING") return "挂单中";
  if (status === "UNKNOWN") return "状态未知";
  return status;
}

function _startPoll() {
  _stopPoll();
  _pollTimer = window.setInterval(() => {
    if (document.hidden) return;
    void loadState({ silent: true });
  }, 5000);
}

function _stopPoll() {
  if (_pollTimer !== null) {
    window.clearInterval(_pollTimer);
    _pollTimer = null;
  }
}

watch(selectedInstanceId, () => {
  state.value = null;
  loadError.value = null;
  restingOrders.value = [];
  restingError.value = null;
  _restingSeq += 1;
  void loadState();
});

watch(
  () => props.instances.map((item) => `${item.instance_id}:${item.status}`).join("|"),
  () => {
    _selectDefaultInstance();
  },
);

onMounted(() => {
  _selectDefaultInstance();
  void loadState();
  _startPoll();
});

onBeforeUnmount(() => {
  _stopPoll();
  _stateSeq += 1;
  _restingSeq += 1;
  _eventsSeq += 1;
});

/* ---------------- 时间线抽屉 ---------------- */
const timelineOpen = ref(false);
const timelineRow = ref<MonitorRow | null>(null);
const events = ref<StrategyStateEvent[]>([]);
const eventsLoading = ref(false);
const eventsError = ref<string | null>(null);
const eventsTruncated = ref(false);
const eventsMatched = ref(0);
const eventTypeFilter = ref<string>("");
const eventTypeOptionsList = eventTypeOptions();
let _eventsSeq = 0;
let _eventsController: AbortController | null = null;

// 后端 `GET /instances/{id}/events` 只支持 symbol/type/limit/since_seq，没有 rule_id 过滤，
// 且只能从 since_seq 向后（更晚）分页。若从 0 拉前 N 条再本地按 rule_id 过滤，多规则
// 品种会漏掉该规则最新事件。这里先按 `last_event_seq` 定位尾部窗口，向前扩展直到
// 命中足够事件（上限 20000），展示窗口内最新 200 条；更早窗口不加载时显式提示。
const EVENT_PAGE_LIMIT = 1000;
const EVENT_WINDOW = 2000;
const EVENT_FETCH_CAP = 20000;
const EVENT_DISPLAY_LIMIT = 200;

function openTimeline(row: MonitorRow) {
  timelineRow.value = row;
  timelineOpen.value = true;
  eventTypeFilter.value = "";
  events.value = [];
  eventsError.value = null;
  eventsTruncated.value = false;
  eventsMatched.value = 0;
  void loadEvents();
}

function closeTimeline() {
  _eventsSeq += 1;
  _eventsController?.abort();
  _eventsController = null;
  timelineRow.value = null;
  events.value = [];
  eventsError.value = null;
  eventsTruncated.value = false;
  eventsMatched.value = 0;
}

function _matchesRule(event: StrategyStateEvent, ruleId: string): boolean {
  if (!ruleId || ruleId === "—") return true;
  return !event.rule_id || event.rule_id === ruleId;
}

/**
 * 取 (fromSeq, toSeq] 区间内的事件（升序）；toSeq=null 表示一直拉到流结束。
 * 返回的 `ended` 表示是否需要向前扩展（未到 fromSeq=0 且未命中足够规则事件）。
 */
async function _fetchEventRange(
  instanceId: string,
  symbol: string,
  type: string,
  fromSeq: number,
  toSeq: number | null,
  signal: AbortSignal,
): Promise<{ items: StrategyStateEvent[]; reachedEnd: boolean }> {
  const found = new Map<number, StrategyStateEvent>();
  let sinceSeq = fromSeq;
  let reachedEnd = false;
  while (found.size < EVENT_FETCH_CAP) {
    const page = await strategiesApi.instanceEvents(instanceId, {
      symbol,
      type: type || undefined,
      limit: EVENT_PAGE_LIMIT,
      sinceSeq,
      signal,
    });
    for (const item of page.items) found.set(item.seq, item);
    if (!page.has_more) {
      reachedEnd = true;
      break;
    }
    if (page.next_seq <= sinceSeq) {
      // 防御：next_seq 不前进时停止，避免死循环；UI 会标注窗口可能不完整。
      break;
    }
    if (toSeq !== null && page.next_seq >= toSeq) {
      // 已到本次请求的上界（尾部窗口不需要再向更晚拉）。
      break;
    }
    sinceSeq = page.next_seq;
  }
  return {
    items: [...found.values()].sort((a, b) => a.seq - b.seq),
    reachedEnd,
  };
}

async function _loadEventWindow(
  instanceId: string,
  symbol: string,
  type: string,
  ruleId: string,
  latestSeq: number,
  signal: AbortSignal,
): Promise<{ items: StrategyStateEvent[]; hasEarlier: boolean }> {
  const merged = new Map<number, StrategyStateEvent>();
  const toSeq = latestSeq > 0 ? latestSeq : null;
  let fromSeq = toSeq === null ? 0 : Math.max(0, toSeq - EVENT_WINDOW);
  const ingest = (items: StrategyStateEvent[]) => {
    for (const item of items) merged.set(item.seq, item);
  };

  const first = await _fetchEventRange(instanceId, symbol, type, fromSeq, toSeq, signal);
  ingest(first.items);

  // 该规则事件在尾部窗口内不足 200 条时，按窗口向前扩展（受 20000 条上限约束）。
  while (true) {
    const matched = [...merged.values()].filter((item) => _matchesRule(item, ruleId));
    if (matched.length >= EVENT_DISPLAY_LIMIT) break;
    if (fromSeq === 0) break;
    const previousFrom = fromSeq;
    let nextFrom = Math.max(0, fromSeq - EVENT_WINDOW);
    if (toSeq !== null) nextFrom = Math.max(nextFrom, toSeq - EVENT_FETCH_CAP);
    if (nextFrom === fromSeq) break;
    if (toSeq !== null && toSeq - nextFrom > EVENT_FETCH_CAP) break;
    fromSeq = nextFrom;
    const older = await _fetchEventRange(instanceId, symbol, type, fromSeq, previousFrom, signal);
    ingest(older.items);
    if (older.reachedEnd) break;
  }

  const items = [...merged.values()].filter((item) => _matchesRule(item, ruleId)).sort((a, b) => a.seq - b.seq);
  // fromSeq>0：窗口之前仍有更早事件未加载；toSeq=null 且未到流末尾：后段也未被加载完。
  const hasEarlier = fromSeq > 0 || (toSeq === null && !first.reachedEnd);
  return { items, hasEarlier };
}

async function loadEvents() {
  const instance = selectedInstance.value;
  const row = timelineRow.value;
  if (!instance || !row) return;
  _eventsController?.abort();
  const controller = new AbortController();
  _eventsController = controller;
  const seq = ++_eventsSeq;
  eventsLoading.value = true;
  eventsError.value = null;
  eventsTruncated.value = false;
  try {
    const window = await _loadEventWindow(
      instance.instance_id,
      row.symbol,
      eventTypeFilter.value,
      row.ruleId,
      state.value?.last_event_seq ?? 0,
      controller.signal,
    );
    if (seq !== _eventsSeq) return;
    eventsMatched.value = window.items.length;
    events.value = sortEventsNewest(window.items.slice(-EVENT_DISPLAY_LIMIT));
    eventsTruncated.value = window.hasEarlier;
  } catch (e) {
    if (seq !== _eventsSeq) return;
    if ((e as { name?: string }).name === "AbortError") return;
    events.value = [];
    eventsMatched.value = 0;
    eventsError.value = errorText(e, "时间线加载失败");
  } finally {
    if (seq === _eventsSeq) eventsLoading.value = false;
  }
}

const eventsDisplayCount = computed(() => Math.min(eventsMatched.value, EVENT_DISPLAY_LIMIT));

const timelineDisabledReason = computed(() => {
  const row = timelineRow.value;
  if (!row) return null;
  if (!row.phaseDeclared && !row.machineStateDeclared) {
    return "该规则未声明阶段/状态机，时间线不可用（不伪造阶段）。";
  }
  return null;
});
</script>

<template>
  <div class="instance-panel">
    <div class="panel-head">
      <div class="head-left">
        <span class="section-label">运行实例</span>
        <n-select
          v-if="instances.length"
          :value="selectedInstanceId"
          :options="instanceOptions"
          size="small"
          class="instance-select"
          data-testid="monitor-instance"
          @update:value="(value: string) => (selectedInstanceId = value)"
        />
        <span v-else class="section-hint">该策略没有实例</span>
      </div>
      <n-space v-if="selectedInstance" :size="6" align="center">
        <n-tag size="small" :bordered="false">{{ strategyInstanceStatusLabel(selectedInstance.status) }}</n-tag>
        <n-button size="tiny" :loading="manualLoading" @click="loadState()">刷新状态</n-button>
        <n-button size="tiny" @click="emit('logs', selectedInstance)">日志</n-button>
        <n-button
          v-if="isActiveInstanceStatus(selectedInstance.status)"
          size="tiny"
          type="error"
          tertiary
          data-testid="monitor-stop"
          @click="emit('stop', selectedInstance)"
        >
          停止实例
        </n-button>
        <n-button v-else size="tiny" type="primary" @click="emit('start', selectedInstance)"> 启动实例 </n-button>
      </n-space>
    </div>

    <n-alert v-if="loadError" type="error" :bordered="false" class="page-alert" data-testid="monitor-error">
      <div class="alert-row">
        <span>{{ loadError }}</span>
        <n-button size="tiny" tertiary @click="loadState()">重试</n-button>
      </div>
    </n-alert>

    <n-spin :show="loading">
      <n-empty v-if="!selectedInstance" description="还没有运行实例" class="empty-block">
        <template #extra>
          <span class="section-hint">请先在右栏「新建实例」创建，再启动并绑定交易账号。</span>
        </template>
      </n-empty>

      <template v-else>
        <div class="stats-row" data-testid="monitor-stats">
          <span class="stat"
            >品种 <b class="num">{{ stats.symbolCount }}</b></span
          >
          <span class="stat"
            >运行中 <b class="num">{{ stats.activeSymbols }}/{{ stats.symbolCount }}</b></span
          >
          <span class="stat" :class="{ 'stat-error': stats.abnormalSymbols > 0 }">
            异常 <b class="num">{{ stats.abnormalSymbols }}</b>
          </span>
          <span class="stat"
            >更新于 <b class="num">{{ shortTime(stats.updatedAt) }}</b></span
          >
        </div>
        <div class="execution-line">执行时点：{{ executionText || "未声明" }}</div>

        <rolling-universe-members
          v-if="selectedIsAuto"
          :universe="selectedUniverse"
          :loading="selectedUniverseLoading"
          :error="selectedUniverseError"
          :fallback-policy="props.universePolicy ?? null"
          @refresh="emit('refresh-universe', selectedInstance.instance_id)"
        />

        <div class="resting-section" data-testid="monitor-resting-orders">
          <div class="resting-head">
            <span class="section-label">活动限价挂单</span>
            <span class="section-hint">resting LIMIT · 仅活动/挂单中（终态见时间线）</span>
            <n-button size="tiny" tertiary @click="loadRestingOrders(selectedInstance.instance_id)">刷新挂单</n-button>
          </div>
          <n-alert v-if="restingError" type="error" :bordered="false" class="page-alert">
            <div class="alert-row">
              <span>{{ restingError }}</span>
              <n-button size="tiny" tertiary @click="loadRestingOrders(selectedInstance.instance_id)">重试</n-button>
            </div>
          </n-alert>
          <div v-if="!restingOrders.length" class="resting-empty">暂无活动 resting 限价挂单</div>
          <div v-else class="resting-list">
            <div
              v-for="order in restingOrders"
              :key="order.intent_id"
              class="resting-card"
              :data-testid="`resting-row-${order.client_order_id ?? order.intent_id}`"
            >
              <span class="resting-main">
                <b>{{ order.symbol }}</b> · {{ order.contract }} · {{ order.direction === "LONG" ? "多" : "空" }} · {{ order.rule_id }}
              </span>
              <span
                >限价 <b class="num">{{ order.limit_price ?? "—" }}</b></span
              >
              <span
                >TTL <b class="num">{{ order.ttl_remaining ?? "—" }}/{{ order.ttl_bars ?? "—" }}</b></span
              >
              <n-tag size="tiny" :bordered="false" :type="order.status === 'UNKNOWN' ? 'warning' : 'info'">
                {{ restingStatusLabel(order.status) }}
              </n-tag>
              <span>挂单 {{ order.client_order_id ?? "—" }}</span>
              <span v-if="order.order_ids">订单 {{ order.order_ids }}</span>
              <span v-if="order.cancel_requested_at" class="resting-cancel">撤单请求中 · {{ shortTime(order.cancel_requested_at) }}</span>
            </div>
          </div>
        </div>

        <div class="filters">
          <n-select
            :value="accountFilter"
            :options="accountOptions"
            size="tiny"
            class="filter-select"
            @update:value="(value: string) => (accountFilter = value)"
          />
          <n-select
            :value="symbolFilter"
            :options="symbolOptions"
            size="tiny"
            class="filter-select"
            @update:value="(value: string) => (symbolFilter = value)"
          />
          <n-select
            :value="statusFilter"
            :options="[
              { label: '全部状态', value: 'all' },
              { label: '正常', value: 'normal' },
              { label: '异常', value: 'abnormal' },
              { label: '数据缺口', value: 'gap' },
            ]"
            size="tiny"
            class="filter-select"
            @update:value="(value: string) => (statusFilter = value)"
          />
          <n-select :value="phaseFilter" :options="phaseOptions" size="tiny" class="filter-select" @update:value="(value: string) => (phaseFilter = value)" />
        </div>

        <n-empty v-if="filteredRows.length === 0" description="没有符合筛选条件的品种/规则" class="empty-block" />

        <div v-else class="monitor-table">
          <div class="monitor-row table-head">
            <span>账号</span>
            <span>品种</span>
            <span>规则</span>
            <span>状态</span>
            <span>当前阶段</span>
            <span>状态机</span>
            <span>原因</span>
            <span>本次 / 最近 K 线</span>
            <span>持仓</span>
            <span>最后更新</span>
            <span class="actions-head">操作</span>
          </div>
          <div v-for="row in filteredRows" :key="row.key" class="monitor-row" :data-testid="`monitor-row-${row.symbol}-${row.ruleId}`">
            <span class="account-cell">{{ accountName(row.accountId) }}</span>
            <span class="num symbol-cell">{{ row.symbol }}</span>
            <span class="num rule-cell">{{ row.ruleId }}</span>
            <span>
              <n-tag size="tiny" :bordered="false" :type="row.dataGap ? 'error' : row.errorState !== 'NORMAL' ? 'warning' : 'success'">
                {{ row.dataGap ? "数据缺口" : row.errorState !== "NORMAL" ? "异常" : "正常" }}
              </n-tag>
            </span>
            <span>
              <n-tag v-if="row.phaseDeclared" size="tiny" :bordered="false" :type="phaseTagType(row)" class="phase-tag">
                {{ phaseTagText(row) }}
              </n-tag>
              <span v-else class="undeclared phase-tag" title="自定义代码未声明阶段">未声明</span>
            </span>
            <span class="muted">
              <template v-if="row.machineStateDeclared">{{ machineStateLabel(row.machineState) }}</template>
              <span v-else class="undeclared">未声明</span>
            </span>
            <span class="reason-cell">
              <template v-if="row.reasonDeclared">{{ row.reason?.trim() || "—" }}</template>
              <span v-else class="undeclared">未声明</span>
            </span>
            <span class="bar-source-cell">
              <n-tag
                v-if="row.barSourceDeclared"
                size="tiny"
                :bordered="false"
                :type="barSourceTagType(row.barSource)"
                :title="row.lastBarText !== '—' ? `本次评估来源；最近 K 线 ${row.lastBarText}` : undefined"
                :data-testid="`monitor-bar-source-${row.symbol}-${row.ruleId}`"
              >
                {{ barSourceLabel(row.barSource) }}
              </n-tag>
              <span v-else class="undeclared" title="未返回 K 线来源，不伪造来源">未声明</span>
              <span class="bar-ts num" :data-testid="`monitor-last-bar-${row.symbol}-${row.ruleId}`">
                最近 K 线 {{ row.lastBarTs ? shortTime(row.lastBarTs) : row.lastBarText }}
                <template v-if="row.lastBarSource">
                  · 来源
                  <n-tag
                    size="tiny"
                    :bordered="false"
                    :type="barSourceTagType(row.lastBarSource)"
                    :data-testid="`monitor-last-bar-source-${row.symbol}-${row.ruleId}`"
                  >
                    {{ barSourceLabel(row.lastBarSource) }}
                  </n-tag>
                </template>
              </span>
              <span
                v-if="barBlockedReasonText(row.barBlockedReason)"
                class="bar-gap-hint"
                :title="row.barBlockedReason ?? undefined"
                :data-testid="`monitor-bar-blocked-${row.symbol}-${row.ruleId}`"
              >
                {{ barBlockedReasonText(row.barBlockedReason) }}
              </span>
              <span
                v-if="barSourceAlertText(row.reason)"
                class="bar-gap-hint"
                :title="barSourceAlertText(row.reason) ?? undefined"
                :data-testid="`monitor-bar-paused-${row.symbol}-${row.ruleId}`"
              >
                K 线来源暂停
              </span>
            </span>
            <span class="position-cell" :class="{ 'is-empty': !row.hasPosition }">{{ row.positionText }}</span>
            <span class="num muted">{{ shortTime(row.updatedAt) }}</span>
            <span class="row-actions">
              <n-button
                size="tiny"
                tertiary
                :disabled="!row.phaseDeclared && !row.machineStateDeclared"
                :title="!row.phaseDeclared && !row.machineStateDeclared ? '未声明阶段/状态机，时间线不可用' : undefined"
                :data-testid="`monitor-timeline-${row.symbol}-${row.ruleId}`"
                @click="openTimeline(row)"
              >
                时间线
              </n-button>
            </span>
          </div>
        </div>
        <div class="table-hint">行粒度 = 账号 + 品种 + 规则；每行阶段/原因/持仓独立。未声明阶段不伪造，也不展示时间线。</div>
      </template>
    </n-spin>

    <n-drawer v-model:show="timelineOpen" :width="560" placement="right" @after-leave="closeTimeline">
      <n-drawer-content :title="`状态时间线 · ${timelineRow?.symbol ?? ''} · ${timelineRow?.ruleId ?? ''}`" closable>
        <div class="timeline-head">
          <n-select
            :value="eventTypeFilter"
            :options="[{ label: '全部事件', value: '' }, ...eventTypeOptionsList]"
            size="small"
            class="event-filter"
            data-testid="monitor-event-filter"
            @update:value="
              (value: string) => {
                eventTypeFilter = value;
                void loadEvents();
              }
            "
          />
          <span class="section-hint"> 实时：最新在上；信号时间 = 触发周期 K 线收盘，执行时间 = 下一根执行周期开盘，成交时间 = 柜台/事件回报。 </span>
          <span v-if="eventsMatched > 0" class="section-hint num">
            <template v-if="eventsTruncated"> 已加载最近窗口中该规则事件 {{ eventsMatched }} 条，显示最近 {{ eventsDisplayCount }} 条 </template>
            {{ !eventsTruncated ? "该规则事件 " + eventsMatched + " 条，显示最近 " + eventsDisplayCount + " 条" : "" }}
          </span>
        </div>

        <n-alert v-if="eventsTruncated" type="warning" :bordered="false" class="page-alert" data-testid="monitor-events-truncated">
          时间线从最新事件向前加载（窗口 {{ EVENT_WINDOW }} 条，最多 {{ EVENT_FETCH_CAP }} 条）。 更早事件未加载，当前显示已加载窗口内最新
          {{ EVENT_DISPLAY_LIMIT }} 条。
        </n-alert>

        <n-alert v-if="timelineDisabledReason" type="info" :bordered="false" class="page-alert">
          {{ timelineDisabledReason }}
        </n-alert>
        <n-alert v-if="eventsError" type="error" :bordered="false" class="page-alert">
          <div class="alert-row">
            <span>{{ eventsError }}</span>
            <n-button size="tiny" tertiary @click="loadEvents">重试</n-button>
          </div>
        </n-alert>

        <n-spin :show="eventsLoading">
          <n-empty v-if="events.length === 0 && !eventsLoading" description="暂无状态事件" />
          <StateEventTimeline v-else :events="events" />
        </n-spin>
      </n-drawer-content>
    </n-drawer>
  </div>
</template>

<style scoped>
.instance-panel {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.resting-section {
  border: 1px solid #e5e7eb;
  border-radius: 6px;
  padding: 8px 10px;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.resting-head {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.resting-empty {
  color: #888;
  font-size: 12px;
}
.resting-list {
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.resting-card {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
  padding: 4px 0;
  border-top: 1px dashed #eee;
  font-size: 12px;
}
.resting-card:first-child {
  border-top: 0;
}
.resting-main {
  font-weight: 600;
}
.resting-cancel {
  color: #d97706;
}
.panel-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}
.head-left {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}
.section-label {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-secondary);
}
.section-hint {
  font-size: 11px;
  color: var(--text-tertiary);
  line-height: 1.5;
}
.instance-select {
  width: 360px;
  max-width: 100%;
}
.page-alert {
  margin-bottom: 4px;
}
.alert-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
.empty-block {
  min-height: 220px;
}
.stats-row {
  display: flex;
  align-items: center;
  gap: 16px;
  flex-wrap: wrap;
  padding: 8px 10px;
  border: 1px solid var(--border);
  border-radius: 6px;
  background: var(--bg-surface-2);
  font-size: 12px;
  color: var(--text-secondary);
}
.stat b {
  color: var(--text-primary);
  font-weight: 600;
}
.stat-error b {
  color: var(--error, #e5484d);
}
.execution-line {
  font-size: 12px;
  color: var(--text-secondary);
}
.filters {
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
}
.filter-select {
  width: 150px;
}
.monitor-table {
  overflow-x: auto;
  border: 1px solid var(--border);
  border-radius: 8px;
}
.monitor-row {
  display: grid;
  grid-template-columns:
    120px 70px 120px 80px 96px 96px minmax(140px, 1fr) minmax(150px, 1.1fr)
    minmax(120px, 0.8fr) 120px 84px;
  gap: 8px;
  align-items: center;
  padding: 8px 10px;
  border-bottom: 1px solid var(--border);
  min-width: 1160px;
  font-size: 12px;
}
.monitor-row:last-child {
  border-bottom: none;
}
.table-head {
  font-size: 11px;
  color: var(--text-tertiary);
  background: var(--bg-surface-2);
}
.symbol-cell,
.rule-cell {
  color: var(--text-primary);
  font-weight: 500;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.account-cell {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--text-secondary);
}
.phase-tag {
  display: inline-block;
  min-width: 96px;
  text-align: center;
}
.undeclared {
  display: inline-block;
  padding: 1px 6px;
  border: 1px dashed var(--border-strong);
  border-radius: 4px;
  font-size: 11px;
  color: var(--text-tertiary);
  background: transparent;
}
.reason-cell {
  color: var(--text-secondary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.bar-source-cell {
  display: flex;
  align-items: center;
  gap: 4px;
  flex-wrap: wrap;
}
.bar-gap-hint {
  color: var(--warn);
  font-size: 11px;
}
.bar-ts {
  flex-basis: 100%;
  color: var(--text-tertiary);
  font-size: 11px;
  line-height: 1.6;
  white-space: normal;
}
.bar-ts :deep(.n-tag) {
  vertical-align: middle;
}
.position-cell {
  color: var(--text-primary);
}
.position-cell.is-empty {
  color: var(--text-tertiary);
}
.muted {
  color: var(--text-tertiary);
}
.row-actions {
  display: flex;
  justify-content: flex-end;
}
.actions-head {
  text-align: right;
}
.table-hint {
  font-size: 11px;
  color: var(--text-tertiary);
}
.timeline-head {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin-bottom: 10px;
}
.event-filter {
  width: 180px;
}
.num {
  font-variant-numeric: tabular-nums;
}
@media (max-width: 760px) {
  .instance-select {
    width: 100%;
  }
  .filter-select {
    width: calc(50% - 3px);
  }
}
</style>
