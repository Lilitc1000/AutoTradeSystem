<script setup lang="ts">
/** 策略库（M4-C1）：代码/版本、实例启停、运行日志。
 *
 *  B-016：实例不再由用户选择 SIM/LIVE —— 启动时绑定 owner 当前激活交易账号，
 *  由账号环境决定仿真/实盘。无激活账号允许创建 STOPPED，仅启动被拒；
 *  实例展示“绑定账号 + 环境”或“未绑定”，历史 mode 一律忽略。
 */
import { computed, onMounted, onUnmounted, reactive, ref } from "vue";
import {
  NAlert,
  NButton,
  NCard,
  NEmpty,
  NForm,
  NFormItem,
  NInput,
  NModal,
  NSelect,
  NSpace,
  NSpin,
  NTabPane,
  NTabs,
  NTag,
  useMessage,
} from "naive-ui";
import {
  strategiesApi,
  type StrategyBrief,
  type StrategyDetail,
  type StrategyInstance,
  type StrategyLogItem,
} from "../api/strategies";
import { useAuthStore } from "../stores/auth";
import { useTradeAccountsStore } from "../stores/tradeAccounts";
import { boundAccountDisplay } from "../lib/strategyBinding";
import { humanizePendingText } from "../lib/status_text";
import { errorText } from "../lib/errors";

const message = useMessage();
const auth = useAuthStore();
const tradeAccounts = useTradeAccountsStore();
const loading = ref(false);
const error = ref<string | null>(null);
const list = ref<StrategyBrief[]>([]);
const detail = ref<StrategyDetail | null>(null);
const instances = ref<StrategyInstance[]>([]);
const selectedId = ref<string | null>(null);
const tab = ref<"code" | "instances">("code");

const currentInstances = computed(() =>
  detail.value
    ? instances.value.filter((item) => item.strategy_pk === detail.value?.id)
    : [],
);

const DEFAULT_CODE = [
  "from futures_trading.strategy_sdk import Strategy, Context, Bar",
  "",
  "class MyStrategy(Strategy):",
  '    name = "my-strategy"',
  '    supported_intervals = ("15m",)',
  '    params_schema = {"fast": {"type": "int", "default": 10}}',
  "",
  "    def on_bar(self, ctx: Context, bar: Bar) -> None:",
  '        if ctx.position("rb") is None:',
  '            ctx.buy("rb", reason="demo")',
].join("\n");

/* ---------------- 列表/详情 ---------------- */

async function refreshList() {
  loading.value = true;
  error.value = null;
  try {
    list.value = (await strategiesApi.list()).strategies;
    if (!selectedId.value && list.value.length) {
      await selectStrategy(list.value[0].strategy_id);
    } else if (selectedId.value && !list.value.some((item) => item.strategy_id === selectedId.value)) {
      selectedId.value = null;
      detail.value = null;
    }
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e);
  } finally {
    loading.value = false;
  }
}

async function refreshInstances() {
  try {
    instances.value = (await strategiesApi.instances()).instances;
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e);
  }
}

async function selectStrategy(strategyId: string) {
  selectedId.value = strategyId;
  error.value = null;
  try {
    detail.value = await strategiesApi.get(strategyId);
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e);
  }
}

/* ---------------- 新建策略 ---------------- */

const createOpen = ref(false);
const createForm = reactive({
  name: "",
  universe: "rb",
  schema: "{}",
  params: "{}",
  code: DEFAULT_CODE,
});

function openCreate() {
  createForm.name = "";
  createForm.universe = "rb";
  createForm.schema = "{}";
  createForm.params = "{}";
  createForm.code = DEFAULT_CODE;
  error.value = null;
  createOpen.value = true;
}

function parseJson(text: string, label: string): Record<string, unknown> {
  if (!text.trim()) return {};
  try {
    const value = JSON.parse(text) as unknown;
    if (!value || typeof value !== "object" || Array.isArray(value)) {
      throw new Error(`${label}必须是 JSON 对象`);
    }
    return value as Record<string, unknown>;
  } catch (e) {
    throw new Error(`${label}解析失败：${e instanceof Error ? e.message : String(e)}`);
  }
}

async function submitCreate() {
  error.value = null;
  try {
    if (!createForm.name.trim()) throw new Error("请填写策略名称");
    if (!createForm.code.trim()) throw new Error("策略代码不能为空");
    const universe = createForm.universe
      .split(/[,，\s]+/)
      .map((item) => item.trim())
      .filter(Boolean);
    const created = await strategiesApi.create({
      name: createForm.name.trim(),
      code: createForm.code,
      params_schema: parseJson(createForm.schema, "参数 schema"),
      universe,
      params: parseJson(createForm.params, "参数"),
    });
    createOpen.value = false;
    message.success("策略已创建，版本 1 已冻结");
    await refreshList();
    await selectStrategy(created.strategy_id);
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e);
  }
}

/* ---------------- 新版本 ---------------- */

const versionOpen = ref(false);
const versionForm = reactive({
  schema: "{}",
  params: "{}",
  changelog: "",
  code: "",
});

function openVersion() {
  if (!detail.value) return;
  const latest = detail.value.versions[detail.value.versions.length - 1];
  versionForm.code = detail.value.code || latest?.code || DEFAULT_CODE;
  versionForm.schema = JSON.stringify(detail.value.params_schema ?? latest?.params_schema ?? {}, null, 2);
  versionForm.params = JSON.stringify(latest?.params ?? {}, null, 2);
  versionForm.changelog = "";
  error.value = null;
  versionOpen.value = true;
}

async function submitVersion() {
  if (!detail.value) return;
  error.value = null;
  try {
    await strategiesApi.addVersion(detail.value.strategy_id, {
      code: versionForm.code,
      params_schema: parseJson(versionForm.schema, "参数 schema"),
      params: parseJson(versionForm.params, "参数"),
      changelog: versionForm.changelog,
    });
    versionOpen.value = false;
    message.success("新版本已保存");
    await selectStrategy(detail.value.strategy_id);
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e);
  }
}

/* ---------------- 实例 ---------------- */

const instanceOpen = ref(false);
const instanceForm = reactive({
  version: 1,
  subscriptions: "rb@15m",
  capital: "1000000",
});

const versionOptions = computed(() =>
  (detail.value?.versions ?? []).map((item) => ({
    label: `v${item.version}${item.changelog ? ` · ${item.changelog}` : ""}`,
    value: item.version,
  })),
);

function openInstance() {
  if (!detail.value) return;
  const latest = detail.value.versions[detail.value.versions.length - 1];
  instanceForm.version = latest?.version ?? 1;
  instanceForm.subscriptions = "rb@15m";
  instanceForm.capital = "1000000";
  error.value = null;
  instanceOpen.value = true;
}

function parseSubscriptions(text: string): { symbol: string; interval: string }[] {
  const items = text
    .split(/[,，\s]+/)
    .map((item) => item.trim())
    .filter(Boolean)
    .map((item) => {
      const [symbol, interval] = item.split("@");
      if (!symbol || !interval) throw new Error(`订阅格式应为 symbol@interval：${item}`);
      return { symbol, interval };
    });
  if (!items.length) throw new Error("至少填写一个订阅");
  return items;
}

async function submitInstance() {
  if (!detail.value) return;
  error.value = null;
  try {
    const capital = Number(instanceForm.capital);
    if (!Number.isFinite(capital) || capital <= 0) throw new Error("资金切片必须为正数");
    await strategiesApi.createInstance(detail.value.strategy_id, {
      version: instanceForm.version,
      subscriptions: parseSubscriptions(instanceForm.subscriptions),
      capital_slice: String(capital),
    });
    instanceOpen.value = false;
    tab.value = "instances";
    message.success("实例已创建（STOPPED）；启动后绑定当前激活交易账号");
    await refreshInstances();
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e);
  }
}

const ACTIVE_STATUSES = ["RUNNING", "STARTING", "RECOVERING"];

function isActiveStatus(status: string): boolean {
  return ACTIVE_STATUSES.includes(status);
}

const busyInstance = ref<string | null>(null);

/** 普通用户无激活账号时，启动必然被后端拒绝；先给可读提示，避免无谓请求。
 *  管理员可代启动他人实例（绑定实例 owner 的 active），不能按自己的账号提前拦截。 */
const hasActiveAccount = computed(() => tradeAccounts.activeId !== null);
const isAdmin = computed(() => auth.user?.role === "admin");

async function toggleInstance(inst: StrategyInstance) {
  if (busyInstance.value) return;
  if (!isActiveStatus(inst.status) && !hasActiveAccount.value && !isAdmin.value) {
    message.warning("请先创建并激活交易账号");
    return;
  }
  busyInstance.value = inst.instance_id;
  error.value = null;
  try {
    if (isActiveStatus(inst.status)) {
      await strategiesApi.stop(inst.instance_id);
      message.success("实例已停止");
    } else {
      await strategiesApi.start(inst.instance_id);
      message.success("实例已提交启动，绑定当前激活交易账号");
    }
    await refreshInstances();
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e);
  } finally {
    busyInstance.value = null;
  }
}

/* ---------------- 日志 ---------------- */

const logsOpen = ref(false);
const logsInstance = ref<StrategyInstance | null>(null);
const logs = ref<StrategyLogItem[]>([]);
const logsLoading = ref(false);

async function openLogs(inst: StrategyInstance) {
  logsInstance.value = inst;
  logsOpen.value = true;
  logsLoading.value = true;
  logs.value = [];
  try {
    logs.value = (await strategiesApi.logs(inst.instance_id)).logs;
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e);
  } finally {
    logsLoading.value = false;
  }
}

/* ---------------- 展示辅助 ---------------- */

function fmtTime(value: string | null | undefined): string {
  if (!value) return "-";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
}

function statusType(status: string): "default" | "success" | "warning" | "error" | "info" {
  if (status === "RUNNING") return "success";
  if (status === "STARTING" || status === "RECOVERING") return "warning";
  if (status === "FAILED" || status === "ERROR") return "error";
  if (status === "STOPPED") return "default";
  return "info";
}

function subscriptionsText(inst: StrategyInstance): string {
  return (inst.subscriptions ?? []).map((item) => `${item.symbol}@${item.interval}`).join(" / ");
}

/** 绑定账号展示：账号名 + 环境快照；账号不可见时按 id 兜底，未绑定单独提示。 */
function binding(inst: StrategyInstance) {
  return boundAccountDisplay(inst, tradeAccounts.accounts);
}

/** 顶栏/账号页切换 active 后实例可能已被停止，刷新列表与账号映射。 */
function onAccountChanged() {
  void refreshInstances();
  void tradeAccounts.load();
}

onMounted(async () => {
  window.addEventListener("trade-account-changed", onAccountChanged);
  if (!tradeAccounts.loaded) await tradeAccounts.load();
  await Promise.all([refreshList(), refreshInstances()]);
});

onUnmounted(() => {
  window.removeEventListener("trade-account-changed", onAccountChanged);
});
</script>

<template>
  <div class="strategies">
    <div class="page-head">
      <div>
        <div class="page-title">策略库</div>
        <div class="page-sub">代码/版本/订阅/实例；运行日志可回溯恢复事件</div>
      </div>
      <n-space>
        <n-button size="small" @click="refreshList">刷新</n-button>
        <n-button size="small" type="primary" @click="openCreate">新建策略</n-button>
      </n-space>
    </div>

    <n-alert v-if="error" type="error" closable class="page-alert" @close="error = null">
      <div class="alert-row">
        <span>{{ errorText(error) }}</span>
        <n-button size="tiny" tertiary data-testid="strategies-error-retry" @click="refreshList">重试</n-button>
      </div>
    </n-alert>
    <n-alert type="info" :bordered="false" class="page-alert">
      策略执行在每实例 bwrap 沙箱内运行（无 DB/Redis/CTP 凭证、无网络）；启动时自动绑定当前激活交易账号，由账号环境决定仿真/实盘，绑定实盘账号还需管理员开通实盘权限。
    </n-alert>
    <n-alert
      v-if="tradeAccounts.loaded && !hasActiveAccount"
      type="warning"
      :bordered="false"
      class="page-alert"
      data-testid="strategies-no-active-account"
    >
      当前没有激活的交易账号：可以先创建实例，但启动前请先创建并激活交易账号。
    </n-alert>

    <div class="layout">
      <n-card class="list-card" title="策略">
        <n-spin :show="loading">
          <div v-if="list.length === 0 && !loading" class="empty-block">
            <n-empty description="还没有策略" />
          </div>
          <div
            v-for="item in list"
            :key="item.strategy_id"
            class="strategy-item"
            :class="{ active: item.strategy_id === selectedId }"
            @click="selectStrategy(item.strategy_id)"
          >
            <div class="strategy-item-head">
              <span class="strategy-name">{{ item.name || item.strategy_id }}</span>
              <n-tag size="small" :bordered="false" :type="statusType(item.status)">{{ item.status }}</n-tag>
            </div>
            <div class="strategy-meta num">{{ item.strategy_id }} · {{ (item.universe || []).join(", ") || "未绑定品种" }}</div>
          </div>
        </n-spin>
      </n-card>

      <n-card class="detail-card">
        <div v-if="!detail" class="empty-block">
          <n-empty description="选择左侧策略查看详情" />
        </div>
        <template v-else>
          <div class="detail-head">
            <div>
              <div class="detail-title">{{ detail.name }}</div>
              <div class="strategy-meta num">{{ detail.strategy_id }} · {{ detail.type }}</div>
            </div>
            <n-space>
              <n-button size="small" @click="openVersion">保存新版本</n-button>
              <n-button size="small" type="primary" @click="openInstance">新建实例</n-button>
            </n-space>
          </div>

          <n-tabs v-model:value="tab" type="line">
            <n-tab-pane name="code" tab="代码 / 版本">
              <div class="code-head">
                <span class="section-label">当前代码</span>
                <n-tag size="small" :bordered="false">{{ detail.versions.length }} 个版本</n-tag>
              </div>
              <pre class="code-block">{{ detail.code }}</pre>
              <div class="version-list">
                <div v-for="version in [...detail.versions].reverse()" :key="version.version" class="version-row">
                  <div class="version-main">
                    <span class="version-tag">v{{ version.version }}</span>
                    <span class="version-log">{{ version.changelog || "无说明" }}</span>
                  </div>
                  <span class="version-meta num">{{ version.code_hash?.slice(0, 12) ?? "-" }} · {{ fmtTime(version.created_at) }}</span>
                </div>
              </div>
            </n-tab-pane>

            <n-tab-pane name="instances" tab="运行实例">
              <div v-if="currentInstances.length === 0" class="empty-block">
                <n-empty description="还没有运行实例" />
              </div>
              <div v-for="inst in currentInstances" :key="inst.instance_id" class="instance-row">
                <div class="instance-main">
                  <div class="instance-title">
                    <span class="num">{{ inst.instance_id }}</span>
                    <n-tag size="small" :bordered="false" :type="statusType(inst.status)">{{ inst.status }}</n-tag>
                    <n-tag
                      v-if="binding(inst).environment"
                      size="small"
                      :bordered="false"
                      :type="binding(inst).tagType"
                      data-testid="instance-env-tag"
                    >
                      {{ binding(inst).environmentLabel }}
                    </n-tag>
                    <span
                      class="instance-binding"
                      :class="{ 'instance-binding-empty': !binding(inst).bound }"
                      data-testid="instance-binding"
                    >
                      {{ binding(inst).bound ? `绑定 ${binding(inst).label}` : "未绑定账号" }}
                    </span>
                  </div>
                  <div class="instance-meta">
                    <span>v{{ inst.param_version }}</span>
                    <span>{{ subscriptionsText(inst) }}</span>
                    <span class="num">资金 {{ inst.capital_slice }}</span>
                    <span>最近 bar {{ fmtTime(inst.last_bar_ts) }}</span>
                  </div>
                  <div v-if="inst.last_error" class="instance-error">{{ humanizePendingText(inst.last_error) }}</div>
                </div>
                <n-space>
                  <n-button size="tiny" @click="openLogs(inst)">日志</n-button>
                  <n-button
                    size="tiny"
                    :type="isActiveStatus(inst.status) ? 'error' : 'primary'"
                    :loading="busyInstance === inst.instance_id"
                    @click="toggleInstance(inst)"
                  >
                    {{ isActiveStatus(inst.status) ? "停止" : "启动" }}
                  </n-button>
                </n-space>
              </div>
            </n-tab-pane>
          </n-tabs>
        </template>
      </n-card>
    </div>

    <n-modal v-model:show="createOpen" preset="card" title="新建策略" class="modal-card">
      <n-form label-placement="top" size="small">
        <n-form-item label="策略名称">
          <n-input v-model:value="createForm.name" placeholder="例如：15m 趋势 + 60m 过滤" />
        </n-form-item>
        <n-form-item label="品种（逗号分隔）">
          <n-input v-model:value="createForm.universe" placeholder="rb, hc" />
        </n-form-item>
        <n-form-item label="参数 schema（JSON）">
          <n-input v-model:value="createForm.schema" type="textarea" :autosize="{ minRows: 2, maxRows: 6 }" />
        </n-form-item>
        <n-form-item label="默认参数（JSON）">
          <n-input v-model:value="createForm.params" type="textarea" :autosize="{ minRows: 2, maxRows: 6 }" />
        </n-form-item>
        <n-form-item label="策略代码">
          <n-input v-model:value="createForm.code" type="textarea" :autosize="{ minRows: 14, maxRows: 26 }" class="code-input" />
        </n-form-item>
      </n-form>
      <template #footer>
        <n-space justify="end">
          <n-button size="small" @click="createOpen = false">取消</n-button>
          <n-button size="small" type="primary" @click="submitCreate">创建</n-button>
        </n-space>
      </template>
    </n-modal>

    <n-modal v-model:show="versionOpen" preset="card" title="保存新版本" class="modal-card">
      <n-form label-placement="top" size="small">
        <n-form-item label="策略代码">
          <n-input v-model:value="versionForm.code" type="textarea" :autosize="{ minRows: 16, maxRows: 30 }" class="code-input" />
        </n-form-item>
        <n-form-item label="参数 schema（JSON）">
          <n-input v-model:value="versionForm.schema" type="textarea" :autosize="{ minRows: 2, maxRows: 6 }" />
        </n-form-item>
        <n-form-item label="参数（JSON）">
          <n-input v-model:value="versionForm.params" type="textarea" :autosize="{ minRows: 2, maxRows: 6 }" />
        </n-form-item>
        <n-form-item label="变更说明">
          <n-input v-model:value="versionForm.changelog" placeholder="例如：增加 60m 过滤" />
        </n-form-item>
      </n-form>
      <template #footer>
        <n-space justify="end">
          <n-button size="small" @click="versionOpen = false">取消</n-button>
          <n-button size="small" type="primary" @click="submitVersion">保存版本</n-button>
        </n-space>
      </template>
    </n-modal>

    <n-modal v-model:show="instanceOpen" preset="card" title="新建运行实例" class="modal-card">
      <n-form label-placement="top" size="small">
        <n-form-item label="策略版本">
          <n-select v-model:value="instanceForm.version" :options="versionOptions" />
        </n-form-item>
        <n-form-item label="订阅（symbol@interval，逗号分隔）">
          <n-input v-model:value="instanceForm.subscriptions" placeholder="rb@15m, rb@60m" />
        </n-form-item>
        <n-form-item label="资金切片">
          <n-input v-model:value="instanceForm.capital" placeholder="1000000" />
        </n-form-item>
        <n-alert type="info" :bordered="false" data-testid="instance-binding-hint">
          创建后为 STOPPED，不校验交易账号；启动时自动绑定当前激活交易账号，由账号环境决定仿真/实盘。
        </n-alert>
      </n-form>
      <template #footer>
        <n-space justify="end">
          <n-button size="small" @click="instanceOpen = false">取消</n-button>
          <n-button size="small" type="primary" @click="submitInstance">创建实例</n-button>
        </n-space>
      </template>
    </n-modal>

    <n-modal v-model:show="logsOpen" preset="card" :title="`运行日志 · ${logsInstance?.instance_id ?? ''}`" class="modal-card logs-card">
      <n-spin :show="logsLoading">
        <div v-if="logs.length === 0 && !logsLoading" class="empty-block">
          <n-empty description="暂无日志" />
        </div>
        <div v-for="(log, index) in logs" :key="`${log.ts}-${index}`" class="log-row">
          <span class="log-time num">{{ fmtTime(log.ts) }}</span>
          <n-tag size="small" :bordered="false" :type="log.level === 'ERROR' ? 'error' : log.level === 'WARNING' ? 'warning' : 'info'">
            {{ log.level }}
          </n-tag>
          <span class="log-message">{{ humanizePendingText(log.message) }}</span>
        </div>
      </n-spin>
    </n-modal>
  </div>
</template>

<style scoped>
.strategies {
  padding: 4px 0 24px;
}
.page-head {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  margin-bottom: 12px;
}
.page-title {
  font-size: 18px;
  font-weight: 600;
}
.page-sub {
  margin-top: 4px;
  font-size: 12px;
  color: var(--text-tertiary);
}
.page-alert {
  margin-bottom: 10px;
}
.alert-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
.layout {
  display: grid;
  grid-template-columns: 280px minmax(0, 1fr);
  gap: 12px;
}
.list-card,
.detail-card {
  min-height: 520px;
}
.strategy-item {
  padding: 10px;
  border-radius: 8px;
  cursor: pointer;
  border: 1px solid transparent;
  margin-bottom: 4px;
}
.strategy-item:hover {
  background: var(--bg-hover);
}
.strategy-item.active {
  background: var(--accent-soft);
  border-color: var(--accent);
}
.strategy-item-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.strategy-name {
  font-size: 13px;
  font-weight: 600;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.strategy-meta {
  margin-top: 4px;
  font-size: 11px;
  color: var(--text-tertiary);
}
.detail-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  margin-bottom: 8px;
}
.detail-title {
  font-size: 16px;
  font-weight: 600;
}
.section-label {
  font-size: 12px;
  color: var(--text-secondary);
}
.code-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin: 6px 0 8px;
}
.code-block {
  max-height: 340px;
  overflow: auto;
  margin: 0;
  padding: 12px;
  border-radius: 8px;
  background: #0e131a;
  color: #c8d3e0;
  font-size: 12px;
  line-height: 1.55;
  font-family: "SFMono-Regular", Consolas, "Liberation Mono", monospace;
}
.version-list {
  margin-top: 12px;
  border-top: 1px solid var(--border);
}
.version-row {
  display: flex;
  justify-content: space-between;
  gap: 12px;
  padding: 8px 0;
  border-bottom: 1px solid var(--border);
}
.version-main {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}
.version-tag {
  font-family: monospace;
  font-size: 12px;
  color: var(--accent);
}
.version-log {
  font-size: 12px;
  color: var(--text-secondary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.version-meta {
  flex-shrink: 0;
  font-size: 11px;
  color: var(--text-tertiary);
}
.instance-row {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
  padding: 10px 0;
  border-bottom: 1px solid var(--border);
}
.instance-main {
  min-width: 0;
}
.instance-title {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 13px;
  flex-wrap: wrap;
}
.instance-meta {
  display: flex;
  gap: 12px;
  flex-wrap: wrap;
  margin-top: 4px;
  font-size: 11px;
  color: var(--text-tertiary);
}
.instance-binding {
  font-size: 12px;
  color: var(--text-secondary);
}
.instance-binding-empty {
  color: var(--text-tertiary);
}
.instance-error {
  margin-top: 4px;
  font-size: 11px;
  color: #e05c5c;
}
.empty-block {
  padding: 40px 0;
}
.modal-card {
  width: 720px;
  max-width: 94vw;
}
.logs-card {
  width: 820px;
}
.code-input :deep(textarea) {
  font-family: "SFMono-Regular", Consolas, "Liberation Mono", monospace;
  font-size: 12px;
  line-height: 1.5;
}
.log-row {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  padding: 7px 0;
  border-bottom: 1px solid var(--border);
  font-size: 12px;
}
.log-time {
  flex-shrink: 0;
  color: var(--text-tertiary);
  font-size: 11px;
}
.log-message {
  color: var(--text-secondary);
  white-space: pre-wrap;
  word-break: break-word;
}
.num {
  font-variant-numeric: tabular-nums;
}
@media (max-width: 900px) {
  .layout {
    grid-template-columns: 1fr;
  }
}
</style>
