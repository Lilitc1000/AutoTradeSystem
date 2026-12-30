<script setup lang="ts">
/** 顶栏「交易保护」：紧凑状态入口 + 弹层 + 控制确认/设置弹窗。
 *
 *  约束：
 *  - 只在存在本人活跃交易账号、且未只读查看他人时显示；owner 只读查看他人时不得操作本人账号；
 *  - 每 4 秒静默轮询 status（不显示 spinner/不引发布局位移）；新出现的风险事件按事件 id 去重，
 *    用 toast + 顶栏常驻徽标提示，确认后清零徽标；同一事件不重复 toast；
 *  - 保护模式/控制/设置均以后端为准，前端只做展示与二次确认；失败保留弹窗并显示中文原因；
 *  - 全局控制在 UI 中仅对管理员开放（作用域勾选），普通用户只能操作本账号；
 *  - 全局交互组件，与 AccountSwitcher 同类直连 API；展示/表单拆到 tradeGuard/ 子组件。
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { NAlert, NButton, NPopover, NTag, useMessage } from "naive-ui";
import {
  tradeGuardApi,
  type TradeGuardControlPayload,
  type TradeGuardControlScope,
  type TradeGuardMode,
  type TradeGuardRiskEvent,
  type TradeGuardStatusView,
} from "../api/trade_guard";
import { fmt } from "../lib/format";
import { localReceiveTime } from "../lib/time_display";
import { useAuthStore } from "../stores/auth";
import { useOwnerScopeStore } from "../stores/ownerScope";
import { useTradeAccountsStore } from "../stores/tradeAccounts";
import TradeGuardControlModal from "./tradeGuard/TradeGuardControlModal.vue";
import TradeGuardSettingsModal from "./tradeGuard/TradeGuardSettingsModal.vue";
import {
  approvalLabel,
  approvalTagType,
  configSummaryLines,
  controlSuccessText,
  environmentLabel,
  riskEventMessage,
  riskEventSeverityTagType,
  riskEventSeverityText,
  riskEventTime,
  sessionDisplay,
  tradeGuardConfigOf,
  tradeGuardErrorText,
  tradeGuardModeLabel,
  tradeGuardModeTagType,
  tradeGuardModeTone,
  type TradeGuardSettingsSubmit,
} from "./tradeGuard/view";
import "./tradeGuard/bar.css";

const DEFAULT_POLL_INTERVAL_MS = 4000;
const VISIBLE_EVENT_LIMIT = 5;

const props = withDefaults(defineProps<{ pollIntervalMs?: number }>(), { pollIntervalMs: DEFAULT_POLL_INTERVAL_MS });

const auth = useAuthStore();
const tradeAccounts = useTradeAccountsStore();
const ownerScope = useOwnerScopeStore();
const message = useMessage();

const popoverOpen = ref(false);
const status = ref<TradeGuardStatusView | null>(null);
const loading = ref(false);
const refreshing = ref(false);
const error = ref<string | null>(null);
const updatedAt = ref<number | null>(null);

const controlOpen = ref(false);
const controlMode = ref<TradeGuardMode>("ACTIVE");
const controlError = ref<string | null>(null);
const controlSaving = ref(false);

const settingsOpen = ref(false);
const settingsError = ref<string | null>(null);
const settingsSaving = ref(false);

const unackedIds = ref<number[]>([]);
const acking = ref(false);
const ackError = ref<string | null>(null);
const _seenIds = new Set<number>();
let _baselineDone = false;
let _reqSeq = 0;
let _ackSeq = 0;
let _timer: ReturnType<typeof setInterval> | null = null;
let _disposed = false;

const activeId = computed(() => tradeAccounts.activeId);
const activeAccountName = computed(() => tradeAccounts.active?.name ?? "");
/** owner 只读查看他人时隐藏入口，避免误操作本人账号。 */
const visible = computed(() => activeId.value !== null && !ownerScope.viewingOther);
const isAdmin = computed(() => auth.user?.role === "admin");

const effectiveMode = computed<TradeGuardMode>(() => status.value?.modes.effective ?? "ACTIVE");
const globalMode = computed<TradeGuardMode>(() => status.value?.modes.global ?? "ACTIVE");
const accountMode = computed<TradeGuardMode>(() => status.value?.modes.account ?? "ACTIVE");

const triggerModeText = computed(() => {
  if (status.value) return tradeGuardModeLabel(status.value.modes.effective);
  if (error.value) return "状态未知";
  return "加载中";
});
const triggerTone = computed(() => (status.value ? tradeGuardModeTone(status.value.modes.effective) : "unknown"));
const triggerAria = computed(() => `交易保护，当前${triggerModeText.value}，${unackedIds.value.length} 条未读风险提示`);

const events = computed<TradeGuardRiskEvent[]>(() => {
  const list = status.value?.recent_risk_events;
  return Array.isArray(list) ? list : [];
});
const visibleEvents = computed(() => events.value.slice(0, VISIBLE_EVENT_LIMIT));
const unackedSet = computed(() => new Set(unackedIds.value));
const unackedCount = computed(() => unackedIds.value.length);
const unackedLabel = computed(() => (unackedCount.value > 99 ? "99+" : String(unackedCount.value)));

const config = computed(() => tradeGuardConfigOf(status.value));
const summaryLines = computed(() => configSummaryLines(config.value));
const approvalText = computed(() => approvalLabel(status.value?.approval, status.value?.environment));
const sessionInfo = computed(() => sessionDisplay(status.value?.session));
const duplicateWindow = computed(() => status.value?.counts?.duplicate_window ?? null);
const tradingDay = computed(() => status.value?.counts?.trading_day ?? null);
const todayOrders = computed(() => fmt(status.value?.counts?.today?.orders, 0));
const todayCancels = computed(() => fmt(status.value?.counts?.today?.cancels, 0));
const minuteOrders = computed(() => fmt(status.value?.counts?.last_minute?.orders, 0));
const minuteCancels = computed(() => fmt(status.value?.counts?.last_minute?.cancels, 0));
const updatedLabel = computed(() => (updatedAt.value === null ? "--" : localReceiveTime(new Date(updatedAt.value).toISOString(), { seconds: true }).slice(11)));

const globalModeHint = computed<string | null>(() => {
  if (!status.value) return null;
  if (status.value.modes.global === "ACTIVE") return null;
  if (isAdmin.value) return "全局保护模式正在生效；如需解除，请在操作时勾选「作用于全局（所有账号）」。";
  return "全局保护模式由管理员设置，当前账号同时受全局限制；如需恢复请联系管理员。";
});

function _resetState(): void {
  _reqSeq += 1;
  _ackSeq += 1;
  status.value = null;
  error.value = null;
  updatedAt.value = null;
  loading.value = false;
  refreshing.value = false;
  acking.value = false;
  ackError.value = null;
  popoverOpen.value = false;
  controlOpen.value = false;
  settingsOpen.value = false;
  controlError.value = null;
  settingsError.value = null;
  unackedIds.value = [];
  _seenIds.clear();
  _baselineDone = false;
}

/** 新事件：一处 toast（多个合并）+ 常驻徽标；历史事件首次加载只进徽标不 toast。 */
function _notifyEvents(fresh: TradeGuardRiskEvent[]): void {
  if (fresh.length === 0) return;
  const severe = fresh.some((event) => event.severity === "CRITICAL" || event.severity === "HIGH");
  const text =
    fresh.length === 1
      ? `交易保护提示：${riskEventMessage(fresh[0] as TradeGuardRiskEvent)}`
      : `交易保护新增 ${fresh.length} 条风险提示，请点击顶栏「交易保护」查看`;
  if (severe) message.error(text, { duration: 8000 });
  else message.warning(text, { duration: 8000 });
}

function _applyStatus(next: TradeGuardStatusView): void {
  status.value = next;
  const list = Array.isArray(next.recent_risk_events) ? next.recent_risk_events : [];
  const firstLoad = !_baselineDone;
  const previousUnacked = new Set(unackedIds.value);
  const fresh: TradeGuardRiskEvent[] = [];
  // 首屏已有事件只作为基线，不弹 toast；之后新出现的 id 才算新事件。
  for (const event of list) {
    if (typeof event.id !== "number") continue;
    if (firstLoad) {
      _seenIds.add(event.id);
    } else if (!_seenIds.has(event.id)) {
      _seenIds.add(event.id);
      fresh.push(event);
    }
  }
  _baselineDone = true;
  const freshIds = new Set(fresh.map((event) => event.id));
  const nextUnacked: number[] = [];
  for (const event of list) {
    if (typeof event.id !== "number") continue;
    const acknowledged = event.acknowledged;
    // 服务端 acknowledged 是唯一权威：true=已读，false=未读；同用户重载/切号后仍保持。
    if (acknowledged === true) continue;
    if (acknowledged === false) {
      nextUnacked.push(event.id);
      continue;
    }
    // 旧响应无 acknowledged 字段时的回退：首屏全部未读；之后保留原未读 + 新事件未读。
    if (firstLoad || previousUnacked.has(event.id) || freshIds.has(event.id)) nextUnacked.push(event.id);
  }
  unackedIds.value = nextUnacked;
  // 新事件仅在服务端未标记为已读时 toast（避免把已读/他处已确认的事件再弹一次）。
  if (!firstLoad) _notifyEvents(fresh.filter((event) => event.acknowledged !== true));
}

async function loadStatus(mode: "initial" | "manual" | "silent" | "sync" = "initial"): Promise<void> {
  if (!visible.value || _disposed) return;
  const accountId = activeId.value;
  if (accountId === null) return;
  if (mode === "silent" && (loading.value || refreshing.value)) return;
  // seq 递增会让任何旧的在途 status 响应失效；sync 强制刷新（ack 成功后校准 acknowledged）。
  const seq = ++_reqSeq;
  if (mode === "initial") loading.value = true;
  else if (mode === "manual") refreshing.value = true;
  try {
    const resp = await tradeGuardApi.status(accountId);
    if (_disposed || seq !== _reqSeq || activeId.value !== accountId || !visible.value) return;
    _applyStatus(resp);
    error.value = null;
    updatedAt.value = Date.now();
  } catch (e) {
    if (_disposed || seq !== _reqSeq || activeId.value !== accountId || !visible.value) return;
    error.value = tradeGuardErrorText(e);
  } finally {
    if (seq === _reqSeq) {
      loading.value = false;
      refreshing.value = false;
    }
  }
}

async function ackAll(): Promise<void> {
  if (acking.value) return;
  const accountId = activeId.value;
  if (accountId === null) return;
  const eventIds = [...unackedIds.value];
  if (eventIds.length === 0) return;
  const seq = ++_ackSeq;
  acking.value = true;
  ackError.value = null;
  try {
    await tradeGuardApi.ack(accountId, eventIds);
    if (_disposed || seq !== _ackSeq || activeId.value !== accountId) return;
    // 只移除本次 ack 的 eventIds：ack 期间新到达的未读保留；不无条件清空全部未读。
    const ackedIds = new Set(eventIds);
    unackedIds.value = unackedIds.value.filter((id) => !ackedIds.has(id));
    if (status.value !== null) {
      status.value = {
        ...status.value,
        recent_risk_events: (status.value.recent_risk_events ?? []).map((event) => (ackedIds.has(event.id) ? { ...event, acknowledged: true } : event)),
      };
    }
    // 强制刷新 status：作废旧的在途/轮询响应，并以服务端 acknowledged 校准真实未读（保留 ack 期间新事件）。
    await loadStatus("sync");
  } catch (e) {
    if (_disposed || seq !== _ackSeq || activeId.value !== accountId) return;
    ackError.value = tradeGuardErrorText(e);
  } finally {
    if (seq === _ackSeq) acking.value = false;
  }
}

function actionDisabled(mode: TradeGuardMode): boolean {
  const current = status.value;
  if (current === null) return true;
  const effective = current.modes.effective;
  if (mode === "ACTIVE") {
    if (effective === "ACTIVE") return true;
    if (!isAdmin.value && current.modes.global !== "ACTIVE") return true;
    return false;
  }
  if (effective === "HALT_ALL") return true;
  return mode === "SUSPEND_OPEN" && effective === "SUSPEND_OPEN";
}

function actionDisabledReason(mode: TradeGuardMode): string | undefined {
  const current = status.value;
  if (current === null) return "交易保护状态尚未加载";
  const effective = current.modes.effective;
  if (mode === "ACTIVE") {
    if (effective === "ACTIVE") return "当前已是正常交易状态";
    if (!isAdmin.value && current.modes.global !== "ACTIVE") return "全局保护模式由管理员设置，请联系管理员恢复";
    return undefined;
  }
  if (effective === "HALT_ALL") return "当前已全部暂停";
  if (mode === "SUSPEND_OPEN" && effective === "SUSPEND_OPEN") return "当前已暂停新开仓";
  return undefined;
}

function askControl(mode: TradeGuardMode): void {
  if (actionDisabled(mode)) return;
  controlMode.value = mode;
  controlError.value = null;
  popoverOpen.value = false;
  controlOpen.value = true;
}

function onControlShow(value: boolean): void {
  if (!value && controlSaving.value) return;
  controlOpen.value = value;
  if (!value) controlError.value = null;
}

async function submitControl(payload: { scope: TradeGuardControlScope; mode: TradeGuardMode; reason: string }): Promise<void> {
  if (controlSaving.value) return;
  const accountId = activeId.value;
  if (payload.scope === "account" && accountId === null) {
    controlError.value = "未激活交易账号，无法操作交易保护";
    return;
  }
  controlSaving.value = true;
  controlError.value = null;
  try {
    const request: TradeGuardControlPayload =
      payload.scope === "global"
        ? { scope: "global", mode: payload.mode, reason: payload.reason }
        : { scope: "account", account_id: accountId as number, mode: payload.mode, reason: payload.reason };
    await tradeGuardApi.control(request);
    if (_disposed) return;
    message.success(controlSuccessText(payload.mode, payload.scope));
    controlOpen.value = false;
    await loadStatus("silent");
  } catch (e) {
    if (_disposed) return;
    controlError.value = tradeGuardErrorText(e);
  } finally {
    controlSaving.value = false;
  }
}

function openSettings(): void {
  if (status.value === null) return;
  popoverOpen.value = false;
  settingsError.value = null;
  settingsOpen.value = true;
}

function onSettingsShow(value: boolean): void {
  if (!value && settingsSaving.value) return;
  settingsOpen.value = value;
  if (!value) settingsError.value = null;
}

async function submitSettings(payload: TradeGuardSettingsSubmit): Promise<void> {
  if (settingsSaving.value) return;
  const accountId = activeId.value;
  if (accountId === null) {
    settingsError.value = "未激活交易账号，无法保存交易保护设置";
    return;
  }
  settingsSaving.value = true;
  settingsError.value = null;
  let configSaved = false;
  try {
    await tradeGuardApi.updateConfig(accountId, payload.config);
    configSaved = true;
    const approval = payload.approval;
    if (approval !== null) {
      const current = status.value?.approval;
      const changed =
        current === undefined || approval.approved !== current.programmatic_approved || (approval.approved && approval.reference !== (current.reference ?? ""));
      if (changed) await tradeGuardApi.updateApproval(accountId, approval.approved, approval.reference);
    }
    if (_disposed || activeId.value !== accountId) return;
    message.success("交易保护设置已保存");
    settingsOpen.value = false;
    await loadStatus("silent");
  } catch (e) {
    if (_disposed || activeId.value !== accountId) return;
    const text = tradeGuardErrorText(e);
    settingsError.value = configSaved ? `阈值已保存，但程序化实盘确认保存失败：${text}` : text;
    void loadStatus("silent");
  } finally {
    settingsSaving.value = false;
  }
}

function _onGuardChanged(): void {
  void loadStatus("silent");
}

// 必须同时监听 activeId 与 owner 只读作用域：仅 watch visible 时，账号 A→B 期间 visible 仍为 true，
// 会短时显示“B 账号名 + A 账号状态”，并复用 A 的 seenIds/未读集合。切换时同步清空全部状态与已读集合。
watch(
  [activeId, () => ownerScope.viewingOther],
  ([accountId, viewingOther]) => {
    _resetState();
    if (accountId !== null && !viewingOther) void loadStatus("initial");
  },
  { immediate: true, flush: "sync" },
);

onMounted(() => {
  window.addEventListener("trade-guard-changed", _onGuardChanged);
  const interval = Number.isFinite(props.pollIntervalMs) && props.pollIntervalMs > 0 ? props.pollIntervalMs : DEFAULT_POLL_INTERVAL_MS;
  _timer = setInterval(() => {
    if (!visible.value || controlSaving.value || settingsSaving.value) return;
    void loadStatus("silent");
  }, interval);
});

onBeforeUnmount(() => {
  _disposed = true;
  _reqSeq += 1;
  if (_timer !== null) {
    clearInterval(_timer);
    _timer = null;
  }
  window.removeEventListener("trade-guard-changed", _onGuardChanged);
});
</script>

<template>
  <span v-if="visible" class="tg-root">
    <n-popover
      v-model:show="popoverOpen"
      trigger="click"
      placement="bottom-start"
      :width="380"
      :show-arrow="false"
      :delay="0"
      :content-style="{ padding: '0', maxWidth: 'calc(100vw - 24px)' }"
    >
      <template #trigger>
        <button
          type="button"
          class="tg-trigger"
          :class="`tg-trigger-${triggerTone}`"
          :aria-label="triggerAria"
          :aria-expanded="popoverOpen"
          data-testid="trade-guard-trigger"
        >
          <span class="tg-dot" aria-hidden="true" />
          <span class="tg-trigger-label">交易保护</span>
          <span class="tg-trigger-mode">{{ triggerModeText }}</span>
          <span v-if="unackedCount > 0" class="tg-badge" data-testid="trade-guard-badge" :title="`${unackedCount} 条未读风险提示`">{{ unackedLabel }}</span>
        </button>
      </template>

      <div class="tg-panel" data-testid="trade-guard-panel">
        <div class="tg-head">
          <div class="tg-head-title">交易保护</div>
          <div class="tg-head-right">
            <span v-if="status" class="tg-env">{{ environmentLabel(status.environment) }}</span>
            <n-button text size="tiny" :loading="refreshing" data-testid="trade-guard-refresh" @click="loadStatus('manual')">刷新</n-button>
          </div>
        </div>
        <div v-if="activeAccountName" class="tg-account">当前账号：{{ activeAccountName }}</div>

        <n-alert v-if="error" type="error" :bordered="false" :show-icon="false" class="tg-error" data-testid="trade-guard-error">
          <div class="tg-error-row">
            <span>{{ error }}<template v-if="status">（当前展示的可能是上次成功数据）</template></span>
            <n-button size="tiny" tertiary type="primary" data-testid="trade-guard-retry" @click="loadStatus('manual')">重试</n-button>
          </div>
        </n-alert>

        <div v-if="!status && loading" class="tg-loading" data-testid="trade-guard-loading">正在加载交易保护状态…</div>
        <div v-else-if="!status" class="tg-empty">暂无交易保护状态，请稍后重试。</div>

        <template v-else>
          <div class="tg-section tg-mode-section">
            <div class="tg-mode-line">
              <span class="tg-mode-caption">当前保护模式</span>
              <n-tag :type="tradeGuardModeTagType(status.modes.effective)" :bordered="false" size="small" data-testid="trade-guard-effective-mode">
                {{ tradeGuardModeLabel(status.modes.effective) }}
              </n-tag>
            </div>
            <div class="tg-mode-detail">
              <span>全局：{{ tradeGuardModeLabel(status.modes.global) }}</span>
              <span class="tg-sep" aria-hidden="true">·</span>
              <span>本账号：{{ tradeGuardModeLabel(status.modes.account) }}</span>
            </div>
            <div v-if="globalModeHint" class="tg-note tg-note-warning">{{ globalModeHint }}</div>
            <div class="tg-approval-row">
              <span class="tg-label">程序化实盘确认</span>
              <n-tag size="small" :bordered="false" :type="approvalTagType(status.approval)" data-testid="trade-guard-approval">{{ approvalText }}</n-tag>
            </div>
            <div v-if="sessionInfo" class="tg-approval-row">
              <span class="tg-label">对账 / 会话</span>
              <n-tag size="small" :bordered="false" :type="sessionInfo.tagType" :title="sessionInfo.detail ?? undefined" data-testid="trade-guard-session">
                {{ sessionInfo.text }}
              </n-tag>
            </div>
          </div>

          <div class="tg-section">
            <div class="tg-section-head">
              <span class="tg-section-title">报单与撤单</span>
              <span v-if="tradingDay" class="tg-section-meta num">交易日 {{ tradingDay }}</span>
            </div>
            <div class="tg-counts">
              <div class="tg-count">
                <div class="tg-count-label">今日报单</div>
                <div class="tg-count-value num" data-testid="trade-guard-count-today-orders">{{ todayOrders }}</div>
              </div>
              <div class="tg-count">
                <div class="tg-count-label">今日撤单</div>
                <div class="tg-count-value num" data-testid="trade-guard-count-today-cancels">{{ todayCancels }}</div>
              </div>
              <div class="tg-count">
                <div class="tg-count-label">近 1 分钟报单</div>
                <div class="tg-count-value num" data-testid="trade-guard-count-minute-orders">{{ minuteOrders }}</div>
              </div>
              <div class="tg-count">
                <div class="tg-count-label">近 1 分钟撤单</div>
                <div class="tg-count-value num" data-testid="trade-guard-count-minute-cancels">{{ minuteCancels }}</div>
              </div>
            </div>
            <div v-if="duplicateWindow" class="tg-note tg-dup-note" data-testid="trade-guard-duplicate-window">
              近 {{ fmt(duplicateWindow.window_seconds, 0) }} 秒：报单 {{ fmt(duplicateWindow.orders, 0) }} 笔，同一报单最多重复
              {{ fmt(duplicateWindow.max_signature_count, 0) }} 次（警告 {{ fmt(duplicateWindow.warn, 0) }} / 拦截 {{ fmt(duplicateWindow.block, 0) }}）。
            </div>
          </div>

          <div class="tg-section">
            <div class="tg-section-head">
              <span class="tg-section-title">当前阈值</span>
              <span class="tg-section-meta">可配置</span>
            </div>
            <ul class="tg-threshold-list" data-testid="trade-guard-thresholds">
              <li v-for="(line, index) in summaryLines" :key="index">{{ line }}</li>
            </ul>
            <div class="tg-note">警告会记录风险提示；拦截会拒绝报单；撤单不会被拦截。</div>
          </div>

          <div class="tg-section">
            <div class="tg-section-head">
              <span class="tg-section-title">
                近期风险提示<span v-if="unackedCount > 0" class="tg-unread">（{{ unackedCount }} 条未读）</span>
              </span>
              <n-button v-if="unackedCount > 0" text size="tiny" :loading="acking" :disabled="acking" data-testid="trade-guard-ack" @click="ackAll">
                全部标为已读
              </n-button>
            </div>
            <n-alert v-if="ackError" type="error" :bordered="false" :show-icon="false" class="tg-error tg-ack-error" data-testid="trade-guard-ack-error">
              {{ ackError }}
            </n-alert>
            <div v-if="events.length === 0" class="tg-empty-line" data-testid="trade-guard-risk-empty">暂无风险提示</div>
            <div v-else class="tg-event-list" data-testid="trade-guard-risk-events">
              <div v-for="event in visibleEvents" :key="event.id" class="tg-event" :class="{ 'tg-event-new': unackedSet.has(event.id) }">
                <div class="tg-event-head">
                  <n-tag size="tiny" :bordered="false" :type="riskEventSeverityTagType(event.severity)">{{ riskEventSeverityText(event.severity) }}</n-tag>
                  <span v-if="unackedSet.has(event.id)" class="tg-new-tag">新</span>
                  <span class="tg-event-time num text-tertiary">{{ riskEventTime(event.ts) }}</span>
                </div>
                <div class="tg-event-msg">{{ riskEventMessage(event) }}</div>
              </div>
              <div v-if="events.length > visibleEvents.length" class="tg-note">仅显示最近 {{ visibleEvents.length }} 条，共 {{ events.length }} 条。</div>
            </div>
          </div>

          <div class="tg-actions">
            <n-button
              size="small"
              secondary
              type="warning"
              :disabled="actionDisabled('SUSPEND_OPEN')"
              :title="actionDisabledReason('SUSPEND_OPEN')"
              data-testid="trade-guard-pause-open"
              @click="askControl('SUSPEND_OPEN')"
            >
              暂停新开仓
            </n-button>
            <n-button
              size="small"
              secondary
              type="error"
              :disabled="actionDisabled('HALT_ALL')"
              :title="actionDisabledReason('HALT_ALL')"
              data-testid="trade-guard-halt-all"
              @click="askControl('HALT_ALL')"
            >
              全部暂停
            </n-button>
            <n-button
              size="small"
              secondary
              type="primary"
              :disabled="actionDisabled('ACTIVE')"
              :title="actionDisabledReason('ACTIVE')"
              data-testid="trade-guard-resume"
              @click="askControl('ACTIVE')"
            >
              恢复
            </n-button>
          </div>

          <div class="tg-footer">
            <n-button size="small" tertiary data-testid="trade-guard-settings-open" :disabled="!status" @click="openSettings">设置</n-button>
            <span class="tg-updated text-tertiary num">更新于 {{ updatedLabel }}</span>
          </div>
        </template>
      </div>
    </n-popover>

    <TradeGuardControlModal
      :show="controlOpen"
      :mode="controlMode"
      :account-id="activeId ?? 0"
      :account-name="activeAccountName || '当前账号'"
      :is-admin="isAdmin"
      :effective-mode="effectiveMode"
      :global-mode="globalMode"
      :account-mode="accountMode"
      :saving="controlSaving"
      :error="controlError"
      @update:show="onControlShow"
      @submit="submitControl"
    />
    <TradeGuardSettingsModal
      :show="settingsOpen"
      :status="status"
      :account-name="activeAccountName || '当前账号'"
      :is-admin="isAdmin"
      :saving="settingsSaving"
      :error="settingsError"
      @update:show="onSettingsShow"
      @submit="submitSettings"
    />
  </span>
</template>
