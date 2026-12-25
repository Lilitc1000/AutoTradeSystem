<script setup lang="ts">
/** 策略详情（S-08）：左侧历史版本、中间代码/参数编辑、右侧检查/保存/启停 + R-10 风控。
 *
 *  契约：`GET /api/strategies/{id}`（C11）、版本切换/删除（C12/C13）、
 *  批量启停（C15）、删除策略（C14）；R-10 配置随版本 `params.risk` 保存。
 *  - 列表/详情分离：本页只负责单个策略，列表页在 `StrategiesView.vue`。
 *  - 运行中（任一实例 STARTING/RECOVERING/RUNNING）禁止编辑/切换/删除版本；
 *    `risk_editable=false` 时风控只读并提示“停止实例后可修改”。
 *  - 保存/校验失败只在表单内展示中文文案，不显示 API 原文。
 */
import { computed, onMounted, onUnmounted, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import { NAlert, NButton, NCard, NEmpty, NSpace, NSpin, NTag, useMessage } from "naive-ui";
import { type StrategyInstance, type StrategyVersion } from "../../api/strategies";
import RiskLimitForm from "./components/RiskLimitForm.vue";
import VersionListCard from "./components/VersionListCard.vue";
import StrategyEditorCard from "./components/StrategyEditorCard.vue";
import StrategyRulesTab from "./components/StrategyRulesTab.vue";
import StrategyParamsTab from "./components/StrategyParamsTab.vue";
import StrategyCodeTab from "./components/StrategyCodeTab.vue";
import StrategyMonitorTab from "./components/StrategyMonitorTab.vue";
import StrategyBacktestTab from "./components/StrategyBacktestTab.vue";
import StrategyActionsCard from "./components/StrategyActionsCard.vue";
import StrategyRunCheckCard from "./components/StrategyRunCheckCard.vue";
import StrategyInstanceModal from "./components/StrategyInstanceModal.vue";
import StrategyLogsModal from "./components/StrategyLogsModal.vue";
import StrategyCodePreviewModal from "./components/StrategyCodePreviewModal.vue";
import StrategyConfirmModal from "./components/StrategyConfirmModal.vue";
import "./strategy_detail.css";
import { planSourceText } from "../../lib/strategy_ir";
import { autoStrategySummaryText, buildInstanceUniverseView } from "../../lib/instanceUniverse";
import { isAutoPlan } from "../../lib/rollingUniverse";
import { fmtTime, kindLabel as kindLabelOf, ownerText as ownerTextOf, runTagType } from "./lib/detail_display";
import type { StrategyBusyState } from "./lib/detail_form";
import { runStateLabel } from "../../lib/strategy_display";
import { useAuthStore } from "../../stores/auth";
import { useTradeAccountsStore } from "../../stores/tradeAccounts";
import { useActiveRollsStore } from "../../stores/activeRolls";
import type { RollPlanView } from "../../api/rolls";
import { useStrategyDetailData } from "./composables/useStrategyDetailData";
import { useStrategyDryRun } from "./composables/useStrategyDryRun";
import { useStrategyEditor } from "./composables/useStrategyEditor";
import { useStrategyInstances } from "./composables/useStrategyInstances";
import { useStrategyUniverseMonitor } from "./composables/useStrategyUniverseMonitor";
import { useStrategyVersionActions } from "./composables/useStrategyVersionActions";
import { useStrategyBacktestRuns } from "./composables/useStrategyBacktestRuns";

const route = useRoute();
const router = useRouter();
const message = useMessage();
const auth = useAuthStore();
const tradeAccounts = useTradeAccountsStore();
const rolls = useActiveRollsStore();

const strategyId = computed(() => String(route.params.strategyId ?? ""));
const busy = ref<StrategyBusyState>("");
const actionError = ref<string | null>(null);
const hasActiveAccount = computed(() => tradeAccounts.activeId !== null);
const isAdmin = computed(() => auth.user?.role === "admin");

// composable 之间经回调接线；先用占位声明打破 setup 期的环依赖（回调在 setup 之后才执行）。
let editorApi: ReturnType<typeof useStrategyEditor>;
let dryRunApi: ReturnType<typeof useStrategyDryRun>;
let instancesApi: ReturnType<typeof useStrategyInstances>;

const {
  loading,
  error,
  detail,
  selectedVersion,
  versions,
  currentVersion,
  selected,
  strategyInstances,
  summary,
  running,
  riskEditable,
  kind,
  legacy,
  canModifyVersion,
  summaryText,
  load,
  refreshInstances,
  refreshDetailOnly,
  applyDetail,
  selectVersion,
  resetState,
} = useStrategyDetailData({
  strategyId,
  actionError,
  onDetailApplied: () => editorApi.loadEditor(),
  onInvalidateDryRun: () => dryRunApi.invalidateDryRun(),
});

const {
  universes: instanceUniverses,
  loading: instanceUniverseLoading,
  errors: instanceUniverseErrors,
  refreshInstance: refreshInstanceUniverse,
  reset: resetUniverseMonitor,
} = useStrategyUniverseMonitor(strategyInstances);

dryRunApi = useStrategyDryRun({
  busy,
  legacy,
  getPayload: () => editorApi.getPayload(),
});
const {
  dryRunReport,
  dryRunErrorText,
  dryRunHint,
  dryRunVerdictText,
  dryRunVerdictType,
  dryRunSampleText,
  runDryCheck,
  cancelDryRunCheck,
  invalidateDryRun,
  clearDryRunResult,
} = dryRunApi;

editorApi = useStrategyEditor({
  detail,
  selected,
  currentVersion,
  riskEditable,
  canModifyVersion,
  legacy,
  busy,
  message,
  dryRun: dryRunApi,
  applyDetail,
});
const { editor, riskForm, formError, riskError, editorTab, paramFields, paramFormValues, paramVisibleErrors, setFieldValue, onRiskUpdate, saveVersion } =
  editorApi;

const versionActions = useStrategyVersionActions({
  detail,
  running,
  busy,
  message,
  applyDetail,
  load,
  refreshInstances,
  refreshDetailOnly,
  startInstance: (inst) => instancesApi.startInstance(inst),
  isInstanceBusy: () => instancesApi.busyInstance.value !== null,
  navigateToStrategies: () => router.push("/strategies"),
});
const {
  confirmState,
  confirmBusy,
  confirmError,
  confirmOpen,
  confirmTitle,
  confirmConsequence,
  requestSwitchVersion,
  requestDeleteVersion,
  requestDeleteStrategy,
  requestStopInstance,
  requestStopAll,
  closeConfirm,
  runConfirm,
} = versionActions;

instancesApi = useStrategyInstances({
  detail,
  versions,
  selected,
  currentVersion,
  strategyInstances,
  legacy,
  busy,
  actionError,
  editorTab,
  hasActiveAccount,
  isAdmin,
  message,
  refreshInstances,
  refreshDetailOnly,
  requestStopInstance,
  dryRun: dryRunApi,
  instanceUniverses,
});
const {
  busyInstance,
  instanceOpen,
  instanceForm,
  instanceSubscriptions,
  instanceError,
  instanceBusy,
  instanceAutoMode,
  instanceAutoPolicy,
  instanceCycleText,
  instanceCurrentMembersText,
  versionOptions,
  instanceSymbolOptions,
  instanceIntervalOptions,
  addSubscription,
  removeSubscription,
  updateSubscription,
  onInstanceVersionChange,
  openInstance,
  onInstanceModalClosed,
  submitInstance,
  startStrategyAll,
  startInstance,
  requestToggleInstance,
  openLogs,
  logsOpen,
  logsInstance,
  logs,
  logsLoading,
  logsError,
  cancelLogs,
  retryLogs,
  onLogsModalClosed,
} = instancesApi;

const backtestApi = useStrategyBacktestRuns({
  detail,
  navigateToBacktest: (runId) => {
    void router.push({ name: "backtest-detail", params: { runId } });
  },
});
const { backtestRuns, backtestLoading, backtestError, loadBacktestRuns, onEditorTab, openBacktest } = backtestApi;

function onEditorTabChange(value: string | number) {
  if (typeof value === "string") editorTab.value = value as typeof editorTab.value;
  onEditorTab(value);
}

/* ---------------- 规则/契约展示 ---------------- */

const kindLabel = computed(() => kindLabelOf(kind.value));
const planSource = computed(() => planSourceText(detail.value?.plan_source));
/** 策略头部摘要：自动跟踪显示评估时点或当前生效数，不拼接全部生效/订阅品种。 */
const isAutoStrategy = computed(() => detail.value?.universe_mode === "auto_turnover" || isAutoPlan(detail.value?.plan));
const headerSummaryText = computed(() => {
  if (!isAutoStrategy.value) return summaryText.value;
  return autoStrategySummaryText(
    strategyInstances.value.map((inst) => {
      const raw = instanceUniverses.value[inst.instance_id];
      return raw ? buildInstanceUniverseView(raw, null) : null;
    }),
    strategyInstances.value.length > 0,
  );
});
const ruleChain = computed(() => {
  const chain = detail.value?.rule_chain ?? [];
  if (chain.length) return chain;
  return (detail.value?.rules ?? []).map((rule) => rule.chain).filter((item): item is string => Boolean(item));
});
const ruleCards = computed(() => detail.value?.rules ?? []);

const executionText = computed(() => {
  const execution = detail.value?.plan?.timeframes?.execution;
  if (!execution) return "";
  return `${execution} 下一根开盘执行 · 不设等待根数`;
});

/**
 * 换月联动（设计 §14.4）：实例绑定账号 + 订阅品种命中 active plan 才显示；
 * 实例绑定 retained 账号也按该账号匹配（计划按 account_id 精确索引，不跨账号）。
 */
function instanceRollPlan(inst: StrategyInstance): RollPlanView | null {
  const symbols = inst.subscriptions.map((item) => item.symbol);
  return rolls.planForInstance(inst.account_id, symbols);
}

/** 归属展示：不显示数字 ID；本人显示“我的策略”，admin 看他人显示 username。 */
const ownerText = computed(() => ownerTextOf(detail.value, { selfId: auth.user?.id ?? null, isAdmin: isAdmin.value }));

const ownerConfirmText = computed(() => ownerText.value || "未知归属");

function onAccountChanged() {
  void refreshInstances();
  void tradeAccounts.load();
}

/* ---------------- 历史版本代码预览（F-25，只读，不改变版本切换语义） ---------------- */

const codePreviewVersion = ref<StrategyVersion | null>(null);
const codePreviewOpen = computed({
  get: () => codePreviewVersion.value !== null,
  set: (value: boolean) => {
    if (!value) codePreviewVersion.value = null;
  },
});

function openCodePreview(version: StrategyVersion) {
  codePreviewVersion.value = version;
}

onMounted(async () => {
  rolls.ensure();
  window.addEventListener("trade-account-changed", onAccountChanged);
  if (!tradeAccounts.loaded) await tradeAccounts.load();
  await load();
  if (editorTab.value === "backtest") void loadBacktestRuns();
});

onUnmounted(() => {
  window.removeEventListener("trade-account-changed", onAccountChanged);
  cancelLogs();
  invalidateDryRun();
});

watch(strategyId, () => {
  // 切换策略立即作废旧请求并清空旧详情，避免 A 的详情在 B 页面继续显示。
  resetState();
  resetUniverseMonitor();
  invalidateDryRun();
  codePreviewVersion.value = null;
  formError.value = null;
  actionError.value = null;
  clearDryRunResult();
  void load();
});
</script>

<template>
  <div class="strategy-detail">
    <div class="page-head">
      <div class="head-left">
        <n-button size="small" quaternary data-testid="back-to-strategies" @click="router.push('/strategies')"> ← 策略库 </n-button>
        <div>
          <div class="page-title">{{ detail?.name ?? strategyId }}</div>
          <div class="page-sub num">
            <n-tag size="tiny" :bordered="false" :type="legacy ? 'default' : 'info'" data-testid="strategy-kind">
              {{ kindLabel }}
            </n-tag>
            {{ detail?.strategy_id ?? strategyId }} · {{ headerSummaryText }}
            <template v-if="ownerText"> · 归属：{{ ownerText }}</template>
            <template v-if="detail?.updated_at"> · 更新于 {{ fmtTime(detail.updated_at) }} </template>
            <template v-if="detail?.plan_source"> · {{ planSource }}</template>
          </div>
        </div>
      </div>
      <n-space align="center" :size="8">
        <n-tag :bordered="false" :type="runTagType(summary.status)" data-testid="strategy-run-state">
          {{ runStateLabel(summary.status) }} · {{ summary.running }}/{{ summary.total }}
        </n-tag>
        <n-button size="small" :loading="loading" @click="load">刷新</n-button>
      </n-space>
    </div>

    <n-alert v-if="error" type="error" closable class="page-alert" @close="error = null">
      <div class="alert-row">
        <span>{{ error }}</span>
        <n-button size="tiny" tertiary data-testid="detail-error-retry" @click="load">重试</n-button>
      </div>
    </n-alert>
    <n-alert v-if="legacy" type="warning" :bordered="false" class="page-alert" data-testid="strategy-legacy-banner">
      历史策略，需迁移后运行：只读展示历史报告；不能创建实例、启动或重跑回测。
    </n-alert>

    <n-spin :show="loading">
      <div v-if="!detail && !loading" class="empty-block">
        <n-empty description="策略不存在或无权访问" />
      </div>

      <div v-else-if="detail" class="detail-layout">
        <version-list-card
          :versions="versions"
          :current-version="currentVersion"
          :selected-version="selectedVersion"
          :running="running"
          :busy="busy"
          @select="selectVersion"
          @preview="openCodePreview"
          @switch-version="requestSwitchVersion"
          @delete-version="requestDeleteVersion"
        />

        <strategy-editor-card
          :selected="selected"
          :current-version="currentVersion"
          :legacy="legacy"
          :running="running"
          :kind="kind"
          :can-modify-version="canModifyVersion"
          :form-error="formError"
          :editor-tab="editorTab"
          @update:editor-tab="onEditorTabChange"
          @clear-form-error="formError = null"
        >
          <template #rules>
            <strategy-rules-tab
              :detail="detail"
              :kind="kind"
              :rule-cards="ruleCards"
              :rule-chain="ruleChain"
              :plan-source="planSource"
              :selected-version="selected"
            />
          </template>
          <template #params>
            <strategy-params-tab
              :param-fields="paramFields"
              :param-form-values="paramFormValues"
              :param-visible-errors="paramVisibleErrors"
              :can-modify-version="canModifyVersion"
              :kind="kind"
              @change="setFieldValue"
              @open-code="editorTab = 'code'"
            />
          </template>
          <template #code>
            <strategy-code-tab :code="editor.code" :can-modify-version="canModifyVersion" :param-fields="paramFields" @update:code="editor.code = $event" />
          </template>
          <template #monitor>
            <strategy-monitor-tab
              :detail="detail"
              :strategy-instances="strategyInstances"
              :accounts="tradeAccounts.accounts"
              :execution-text="executionText"
              :busy-instance="busyInstance"
              :busy="busy"
              :legacy="legacy"
              :universes="instanceUniverses"
              :universe-loading="instanceUniverseLoading"
              :universe-errors="instanceUniverseErrors"
              :roll-plan-of="instanceRollPlan"
              @toggle="requestToggleInstance"
              @refresh-universe="refreshInstanceUniverse"
              @start="startInstance"
              @stop="requestStopInstance"
              @logs="openLogs"
            />
          </template>
          <template #backtest>
            <strategy-backtest-tab :runs="backtestRuns" :loading="backtestLoading" :error="backtestError" @refresh="loadBacktestRuns" @open="openBacktest" />
          </template>
        </strategy-editor-card>

        <div class="side-column">
          <strategy-actions-card
            :current-version="currentVersion"
            :summary="summary"
            :busy="busy"
            :legacy="legacy"
            :can-modify-version="canModifyVersion"
            :has-instances="strategyInstances.length > 0"
            :action-error="actionError"
            @check="runDryCheck"
            @cancel-check="cancelDryRunCheck"
            @save="saveVersion"
            @start-all="startStrategyAll"
            @stop-all="requestStopAll"
            @open-instance="openInstance"
            @delete-strategy="requestDeleteStrategy"
            @clear-error="actionError = null"
          />

          <strategy-run-check-card
            :busy="busy"
            :report="dryRunReport"
            :error-text="dryRunErrorText"
            :hint="dryRunHint"
            :verdict-text="dryRunVerdictText"
            :verdict-type="dryRunVerdictType"
            :sample-text="dryRunSampleText"
          />

          <n-card class="risk-card">
            <RiskLimitForm
              :form="riskForm"
              :editable="riskEditable && canModifyVersion"
              :source="selected?.version === currentVersion ? (detail.risk_source ?? null) : null"
              :error="riskError"
              @update:form="onRiskUpdate"
            />
          </n-card>
        </div>
      </div>
    </n-spin>

    <strategy-instance-modal
      :show="instanceOpen"
      :busy="instanceBusy"
      :version="instanceForm.version"
      :capital="instanceForm.capital"
      :auto="instanceAutoMode"
      :auto-policy="instanceAutoPolicy"
      :cycle-text="instanceCycleText"
      :current-members-text="instanceCurrentMembersText"
      :version-options="versionOptions"
      :subscriptions="instanceSubscriptions"
      :symbol-options="instanceSymbolOptions"
      :interval-options="instanceIntervalOptions"
      :error="instanceError"
      :page-busy="busy"
      @update:show="instanceOpen = $event"
      @update:version="onInstanceVersionChange"
      @update:capital="instanceForm.capital = $event"
      @update-subscription="updateSubscription"
      @add="addSubscription"
      @remove="removeSubscription"
      @submit="submitInstance"
      @closed="onInstanceModalClosed"
    />

    <strategy-logs-modal
      :show="logsOpen"
      :instance-id="logsInstance?.instance_id ?? ''"
      :logs="logs"
      :loading="logsLoading"
      :error="logsError"
      @update:show="logsOpen = $event"
      @cancel="cancelLogs"
      @retry="retryLogs"
      @closed="onLogsModalClosed"
    />

    <strategy-code-preview-modal :show="codePreviewOpen" :version="codePreviewVersion" @update:show="codePreviewOpen = $event" />

    <strategy-confirm-modal
      :show="confirmOpen"
      :title="confirmTitle"
      :consequence="confirmConsequence"
      :busy="confirmBusy"
      :error="confirmError"
      :version="confirmState?.version ?? null"
      :instance-id="confirmState?.instanceId ?? null"
      :strategy-name="detail?.name ?? '-'"
      :owner-text="ownerConfirmText"
      :confirm-text="confirmState?.confirmText ?? '确认'"
      @update:show="confirmOpen = $event"
      @close="closeConfirm"
      @accept="runConfirm"
    />
  </div>
</template>
<style scoped>
.strategy-detail {
  padding: 4px 0 24px;
}
.page-head {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 12px;
}
.head-left {
  display: flex;
  align-items: flex-start;
  gap: 8px;
}
.page-title {
  font-size: var(--page-title-size);
  font-weight: 600;
}
.page-sub {
  margin-top: 4px;
  font-size: 12px;
  color: var(--text-tertiary);
}
.detail-layout {
  display: grid;
  grid-template-columns: var(--col-strategy-nav) minmax(0, 1fr) var(--col-rail);
  gap: var(--page-gap);
  align-items: start;
}
.risk-card {
  min-width: 0;
}
.side-column {
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.empty-block {
  padding: 60px 0;
}
@media (max-width: 1100px) {
  .detail-layout {
    grid-template-columns: 200px minmax(0, 1fr);
  }
  .side-column {
    grid-column: 1 / -1;
    display: grid;
    grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
  }
}
@media (max-width: 760px) {
  .page-head {
    align-items: flex-start;
    flex-direction: column;
    gap: 8px;
  }
}
@media (max-width: 900px) {
  .detail-layout {
    grid-template-columns: 1fr;
  }
  .side-column {
    grid-template-columns: 1fr;
  }
}
</style>
