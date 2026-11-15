<script setup lang="ts">
/** 策略库列表（S-08/R-22/R-24）：策略名、品种/周期摘要、运行状态、更新时间、启停、详情。
 *
 *  列表/详情分离：本页只负责列表 + 新建策略，详情在 `StrategyDetailView.vue`
 *  （`/strategies/:strategyId`）。
 *  - 运行状态来自 C10 `instance_summary`（本地实例聚合兜底）；
 *  - admin 默认只看自己的策略，可切换“全部/指定用户”（C10 scope/owner_id）；
 *  - 列表启停调用 C15 批量端点；无实例时禁用并提示；
 *  - R-24 新建双入口：常用策略（模板只读 + label 参数表单）/ 自定义策略
 *    （CodeMirror6 + 结构化 PARAM_SCHEMA 定义行），全路径无 JSON 文本域；
 *  - R-22 默认策略是后端 seed 的普通用户策略（`source_template_key`），列表标「默认」。
 */
import { computed, onMounted, onUnmounted, reactive, ref } from "vue";
import { useRouter } from "vue-router";
import {
  NAlert,
  NButton,
  NCard,
  NEmpty,
  NForm,
  NFormItem,
  NInput,
  NModal,
  NRadioButton,
  NRadioGroup,
  NSelect,
  NSpace,
  NSpin,
  NTag,
  useMessage,
} from "naive-ui";
import {
  strategiesApi,
  type StrategyBrief,
  type StrategyInstance,
  type StrategyListOptions,
  type StrategyTemplate,
} from "../api/strategies";
import { usersApi, type UserView } from "../api/users";
import { useAuthStore } from "../stores/auth";
import { useTradeAccountsStore } from "../stores/tradeAccounts";
import { errorText } from "../lib/errors";
import { strategyTypeLabel } from "../lib/status_text";
import {
  instancesOf,
  runStateLabel,
  runStateOf,
  strategySummaryText,
  type StrategyRunState,
} from "../lib/strategy_display";
import {
  buildParamFields,
  buildParamSchema,
  buildParamValues,
  missingParamLabels,
  validateParamValues,
  type ParamDefinitionDraft,
} from "../lib/paramsSchema";
import CodeEditor from "../components/CodeEditor.vue";
import ParamSchemaEditor from "../components/ParamSchemaEditor.vue";
import StrategyParamForm from "../components/StrategyParamForm.vue";

const router = useRouter();
const message = useMessage();
const auth = useAuthStore();
const tradeAccounts = useTradeAccountsStore();

const loading = ref(false);
const error = ref<string | null>(null);
const list = ref<StrategyBrief[]>([]);
const instances = ref<StrategyInstance[]>([]);
const busyStrategy = ref<string | null>(null);

const isAdmin = computed(() => auth.user?.role === "admin");
const hasActiveAccount = computed(() => tradeAccounts.activeId !== null);

/* ---------------- 数据加载 ---------------- */

const scope = ref<string>("mine");
const ownerId = ref<number | null>(null);
const adminUsers = ref<UserView[]>([]);

const listOptions = computed<StrategyListOptions | undefined>(() => {
  if (!isAdmin.value) return undefined;
  if (scope.value === "all") return { scope: "all" };
  if (scope.value === "owner" && ownerId.value !== null) {
    return { owner_id: ownerId.value };
  }
  // 默认 mine：不传 query，保持普通用户与既有调用同路径。
  return undefined;
});

const scopeOptions = [
  { label: "我的", value: "mine" },
  { label: "指定用户", value: "owner" },
  { label: "全部", value: "all" },
];

const ownerOptions = computed(() =>
  adminUsers.value.map((item) => ({ label: item.username, value: item.id })),
);

/** 与 BacktestView 对齐：用户名下拉，不手输数字 ID。 */
async function loadAdminUsers() {
  if (!isAdmin.value || adminUsers.value.length > 0) return;
  try {
    adminUsers.value = (await usersApi.list()).users;
  } catch {
    adminUsers.value = [];
  }
}

async function onScopeChange(next: string | number | null) {
  const value = String(next ?? "mine");
  if (!["mine", "all", "owner"].includes(value)) return;
  scope.value = value;
  if (value === "owner") {
    await loadAdminUsers();
    if (ownerId.value === null) ownerId.value = adminUsers.value[0]?.id ?? null;
  } else {
    ownerId.value = null;
  }
  await refresh();
}

async function onOwnerChange(next: number | string | null) {
  ownerId.value = typeof next === "number" ? next : next === null ? null : Number(next) || null;
  await refresh();
}

async function refresh() {
  loading.value = true;
  error.value = null;
  try {
    const [nextList, nextInstances] = await Promise.all([
      strategiesApi.list(listOptions.value),
      strategiesApi.instances(),
    ]);
    list.value = nextList.strategies;
    instances.value = nextInstances.instances;
  } catch (e) {
    error.value = errorText(e);
  } finally {
    loading.value = false;
  }
}

/* ---------------- 行展示 ---------------- */

function itemInstances(item: StrategyBrief): StrategyInstance[] {
  return instancesOf(instances.value, item.id);
}

function itemSummary(item: StrategyBrief) {
  return runStateOf(item.instance_summary, itemInstances(item));
}

function itemSummaryText(item: StrategyBrief): string {
  return strategySummaryText(item.universe, itemInstances(item));
}

function runTagType(state: StrategyRunState): "success" | "warning" | "default" {
  if (state === "running") return "success";
  if (state === "mixed") return "warning";
  return "default";
}

function fmtTime(value: string | null | undefined): string {
  if (!value) return "-";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(
    date.getMinutes(),
  )}:${pad(date.getSeconds())}`;
}

function openDetail(item: StrategyBrief) {
  void router.push(`/strategies/${encodeURIComponent(item.strategy_id)}`);
}

/* ---------------- 批量启停 ---------------- */

async function toggleStrategy(item: StrategyBrief, action: "start" | "stop") {
  if (busyStrategy.value) return;
  if (action === "start" && !hasActiveAccount.value && !isAdmin.value) {
    message.warning("请先创建并激活交易账号");
    return;
  }
  busyStrategy.value = item.strategy_id;
  error.value = null;
  try {
    const result =
      action === "start"
        ? await strategiesApi.startStrategy(item.strategy_id)
        : await strategiesApi.stopStrategy(item.strategy_id);
    const failed = result.failed ?? [];
    if (failed.length) {
      error.value = `部分实例操作失败：${failed
        .map((failure) => `${failure.instance_id}（${failure.message || failure.code}）`)
        .join("；")}`;
    } else {
      message.success(
        action === "start" ? "已提交启动该策略全部实例" : "已停止该策略全部实例",
      );
    }
    await refresh();
  } catch (e) {
    error.value = errorText(e);
  } finally {
    busyStrategy.value = null;
  }
}

/* ---------------- 新建策略（R-24 双入口） ---------------- */

type CreateMode = "template" | "custom";

/** 自定义策略示例：参数 schema 由下方「参数定义」提交，代码内不再写 JSON 字典。 */
const DEFAULT_CUSTOM_CODE = [
  "from futures_trading.strategy_sdk import Strategy, Context, Bar",
  "",
  "class MyStrategy(Strategy):",
  '    name = "my-strategy"',
  '    supported_intervals = ("15m",)',
  "",
  "    def on_bar(self, ctx: Context, bar: Bar) -> None:",
  "        pass",
].join("\n");

const createOpen = ref(false);
const createBusy = ref(false);
const createError = ref<string | null>(null);
const createMode = ref<CreateMode>("template");
const createForm = reactive({ name: "", universe: "rb" });

/** 常用策略：清单只来自后端 `/templates`，前端不内置模板。 */
const templates = ref<StrategyTemplate[]>([]);
const templatesLoading = ref(false);
const templatesError = ref<string | null>(null);
const templateKey = ref("");
const templateValues = ref<Record<string, unknown>>({});

/** 自定义策略：CodeMirror 代码 + 结构化参数定义行（禁止 JSON 文本域）。 */
const customCode = ref(DEFAULT_CUSTOM_CODE);
const customDefinitions = ref<ParamDefinitionDraft[]>([]);
const customValues = ref<Record<string, unknown>>({});

const templateOptions = computed(() =>
  templates.value.map((item) => ({ label: item.name || item.id, value: item.id })),
);
const selectedTemplate = computed(
  () => templates.value.find((item) => item.id === templateKey.value) ?? null,
);
const templateFields = computed(() =>
  buildParamFields(selectedTemplate.value?.params_schema ?? {}),
);
const templateMissingLabels = computed(() =>
  missingParamLabels(selectedTemplate.value?.params_schema ?? {}),
);
const customSchema = computed(() => buildParamSchema(customDefinitions.value));
const customFields = computed(() =>
  customSchema.value.error ? [] : buildParamFields(customSchema.value.schema),
);

function onTemplateChange(value: string | number | null) {
  templateKey.value = value === null ? "" : String(value);
  // 切换模板后参数表单回到新模板默认值，不能携带上一模板的键。
  const template = templates.value.find((item) => item.id === templateKey.value) ?? null;
  templateValues.value = { ...(template?.default_params ?? {}) };
}

function onTemplateValueChange(key: string, value: unknown) {
  templateValues.value = { ...templateValues.value, [key]: value };
}

function onCustomValueChange(key: string, value: unknown) {
  customValues.value = { ...customValues.value, [key]: value };
}

async function loadTemplates(force = false) {
  if (templatesLoading.value) return;
  if (!force && templates.value.length > 0) return;
  templatesLoading.value = true;
  templatesError.value = null;
  try {
    templates.value = await strategiesApi.templates();
    if (!templateKey.value && templates.value.length > 0) {
      onTemplateChange(templates.value[0].id);
    }
  } catch (e) {
    templatesError.value = errorText(e, "常用策略模板加载失败");
  } finally {
    templatesLoading.value = false;
  }
}

async function openCreate() {
  createMode.value = "template";
  createForm.name = "";
  createForm.universe = "rb";
  templateKey.value = "";
  templateValues.value = {};
  customCode.value = DEFAULT_CUSTOM_CODE;
  customDefinitions.value = [];
  customValues.value = {};
  createError.value = null;
  createOpen.value = true;
  await loadTemplates();
}

function _universeList(): string[] {
  return createForm.universe
    .split(/[,，\s]+/)
    .map((item) => item.trim())
    .filter(Boolean);
}

async function submitCreate() {
  if (createBusy.value) return;
  createError.value = null;
  try {
    const name = createForm.name.trim();
    if (!name) throw new Error("请填写策略名称");
    const universe = _universeList();
    if (universe.length === 0) throw new Error("请填写至少一个品种");

    let created;
    if (createMode.value === "template") {
      const template = selectedTemplate.value;
      if (!template) throw new Error("请选择常用策略模板");
      if (templateMissingLabels.value.length > 0) {
        throw new Error("该模板有参数缺少显示名称，暂时无法创建，请联系管理员");
      }
      const params = buildParamValues(
        templateFields.value,
        template.default_params,
        templateValues.value,
      );
      const paramError = validateParamValues(templateFields.value, params);
      if (paramError) throw new Error(paramError);
      createBusy.value = true;
      created = await strategiesApi.createFromTemplate({
        template_key: template.id,
        name,
        universe,
        params,
      });
    } else {
      if (!customCode.value.trim()) throw new Error("策略代码不能为空");
      if (customSchema.value.error) throw new Error(customSchema.value.error);
      const params = buildParamValues(customFields.value, {}, customValues.value);
      const paramError = validateParamValues(customFields.value, params);
      if (paramError) throw new Error(paramError);
      createBusy.value = true;
      created = await strategiesApi.create({
        name,
        code: customCode.value,
        params_schema: customSchema.value.schema,
        universe,
        params,
      });
    }
    createOpen.value = false;
    message.success("策略已创建，版本 1 已冻结");
    await router.push(`/strategies/${encodeURIComponent(created.strategy_id)}`);
  } catch (e) {
    createError.value = errorText(e);
  } finally {
    createBusy.value = false;
  }
}

/* ---------------- 生命周期 ---------------- */

onMounted(async () => {
  window.addEventListener("trade-account-changed", onAccountChanged);
  if (!tradeAccounts.loaded) await tradeAccounts.load();
  await refresh();
});

onUnmounted(() => {
  window.removeEventListener("trade-account-changed", onAccountChanged);
});

function onAccountChanged() {
  void refresh();
  void tradeAccounts.load();
}
</script>

<template>
  <div class="strategies">
    <div class="page-head">
      <div>
        <div class="page-title">策略库</div>
        <div class="page-sub">策略列表 · 启停、查看详情、管理版本与保证金风控</div>
      </div>
      <n-space>
        <n-button size="small" :loading="loading" @click="refresh">刷新</n-button>
        <n-button size="small" type="primary" @click="openCreate">新建策略</n-button>
      </n-space>
    </div>

    <n-alert v-if="error" type="error" closable class="page-alert" @close="error = null">
      <div class="alert-row">
        <span>{{ error }}</span>
        <n-button size="tiny" tertiary data-testid="strategies-error-retry" @click="refresh">重试</n-button>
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

    <n-card class="list-card">
      <div v-if="isAdmin" class="filters">
        <span class="filter-label">范围</span>
        <n-select
          :value="scope"
          :options="scopeOptions"
          size="small"
          class="scope-select"
          data-testid="strategies-scope"
          @update:value="onScopeChange"
        />
        <template v-if="scope === 'owner'">
          <n-select
            :value="ownerId"
            :options="ownerOptions"
            size="small"
            class="owner-select"
            placeholder="选择用户"
            data-testid="strategies-owner"
            @update:value="onOwnerChange"
          />
          <span v-if="ownerOptions.length === 0" class="filter-hint">暂无可选用户</span>
        </template>
      </div>

      <n-spin :show="loading">
        <n-empty v-if="list.length === 0 && !loading" description="还没有策略" class="empty-block" />
        <div class="strategy-table">
          <div class="strategy-head-row">
            <span>策略</span>
            <span>品种 / 周期</span>
            <span>运行状态</span>
            <span>更新时间</span>
            <span class="actions-head">操作</span>
          </div>
          <div
            v-for="item in list"
            :key="item.strategy_id"
            class="strategy-row strategy-item"
            data-testid="strategy-item"
            @click="openDetail(item)"
          >
            <div class="strategy-name-cell">
              <div class="strategy-name-line">
                <span class="strategy-name">{{ item.name || item.strategy_id }}</span>
                <n-tag
                  v-if="item.source_template_key"
                  size="tiny"
                  :bordered="false"
                  type="info"
                  data-testid="strategy-default-tag"
                >
                  默认
                </n-tag>
              </div>
              <div class="strategy-id num">{{ item.strategy_id }} · {{ strategyTypeLabel(item.type) }}</div>
            </div>
            <div class="strategy-summary num">{{ itemSummaryText(item) }}</div>
            <div class="strategy-state">
              <n-tag :bordered="false" :type="runTagType(itemSummary(item).status)">
                {{ runStateLabel(itemSummary(item).status) }}
              </n-tag>
              <span class="state-count num">{{ itemSummary(item).running }}/{{ itemSummary(item).total }}</span>
            </div>
            <div class="strategy-updated num">{{ fmtTime(item.updated_at ?? item.created_at) }}</div>
            <div class="strategy-actions" @click.stop>
              <template v-if="itemSummary(item).total === 0">
                <n-button size="tiny" disabled title="该策略没有实例">无实例</n-button>
              </template>
              <template v-else>
                <n-button
                  v-if="itemSummary(item).status !== 'running'"
                  size="tiny"
                  type="primary"
                  :loading="busyStrategy === item.strategy_id"
                  @click="toggleStrategy(item, 'start')"
                >
                  启动
                </n-button>
                <n-button
                  v-if="itemSummary(item).status !== 'stopped'"
                  size="tiny"
                  type="error"
                  tertiary
                  :loading="busyStrategy === item.strategy_id"
                  @click="toggleStrategy(item, 'stop')"
                >
                  停止
                </n-button>
              </template>
              <n-button size="tiny" @click="openDetail(item)">详情</n-button>
            </div>
          </div>
        </div>
      </n-spin>
    </n-card>

    <!-- U-15 例外：内容型弹窗 720–820 档；自定义代码区需要横向空间，取 820。 -->
    <n-modal
      v-model:show="createOpen"
      preset="card"
      title="新建策略"
      :style="{ width: '820px', maxWidth: 'var(--modal-viewport-cap)' }"
      :mask-closable="!createBusy"
      :close-on-esc="!createBusy"
      :closable="!createBusy"
    >
      <n-form label-placement="top" size="small">
        <n-form-item label="创建方式">
          <n-radio-group v-model:value="createMode" size="small" data-testid="strategy-create-mode">
            <n-radio-button value="template">常用策略</n-radio-button>
            <n-radio-button value="custom">自定义策略</n-radio-button>
          </n-radio-group>
        </n-form-item>
        <div class="mode-hint">
          常用策略只需选择模板并填写参数；自定义策略使用代码编辑器与参数定义，全程无需手写 JSON。
        </div>
        <n-form-item label="策略名称">
          <n-input v-model:value="createForm.name" placeholder="例如：15m 趋势 + 60m 过滤" />
        </n-form-item>
        <n-form-item label="品种（逗号分隔）">
          <n-input v-model:value="createForm.universe" placeholder="rb, hc" />
        </n-form-item>

        <template v-if="createMode === 'template'">
          <n-form-item label="常用策略" required>
            <n-select
              :value="templateKey || null"
              :options="templateOptions"
              :loading="templatesLoading"
              placeholder="选择常用策略模板"
              data-testid="strategy-template-select"
              @update:value="onTemplateChange"
            />
          </n-form-item>
          <n-alert v-if="templatesError" type="error" :bordered="false" class="create-error">
            <div class="alert-row">
              <span>{{ templatesError }}</span>
              <n-button size="tiny" tertiary @click="loadTemplates(true)">重试</n-button>
            </div>
          </n-alert>
          <n-alert
            v-else-if="!templatesLoading && templates.length === 0"
            type="warning"
            :bordered="false"
            class="create-error"
            data-testid="strategy-templates-empty"
          >
            暂无可用常用策略模板，请改用自定义策略或联系管理员。
          </n-alert>
          <template v-else-if="selectedTemplate">
            <div class="template-desc">{{ selectedTemplate.description }}</div>
            <n-alert
              v-if="templateMissingLabels.length > 0"
              type="warning"
              :bordered="false"
              class="create-error"
              data-testid="strategy-template-label-error"
            >
              该模板有参数缺少显示名称，暂时无法创建，请联系管理员。
            </n-alert>
            <div class="section-label param-title">策略参数</div>
            <strategy-param-form
              v-if="templateFields.length"
              :fields="templateFields"
              :values="templateValues"
              @change="onTemplateValueChange"
            />
            <div v-else class="param-empty">该模板无需填写参数。</div>
          </template>
        </template>

        <template v-else>
          <n-form-item label="策略代码" required>
            <code-editor v-model="customCode" height="300px" />
          </n-form-item>
          <n-form-item label="参数定义">
            <div class="field-block">
              <param-schema-editor v-model="customDefinitions" />
              <div class="field-hint">
                变量名供策略代码引用；创建后参数表单只显示「显示名称」，不显示变量名。
              </div>
            </div>
          </n-form-item>
          <n-alert
            v-if="customDefinitions.length > 0 && customSchema.error"
            type="warning"
            :bordered="false"
            class="create-error"
            data-testid="strategy-schema-error"
          >
            {{ customSchema.error }}
          </n-alert>
          <div class="section-label param-title">参数默认值</div>
          <strategy-param-form
            v-if="customFields.length"
            :fields="customFields"
            :values="customValues"
            @change="onCustomValueChange"
          />
          <div v-else class="param-empty">尚未添加参数；无参策略可直接创建。</div>
        </template>
      </n-form>
      <n-alert v-if="createError" type="error" :bordered="false" class="create-error" data-testid="strategy-create-error">
        {{ createError }}
      </n-alert>
      <template #footer>
        <n-space justify="end">
          <n-button size="small" :disabled="createBusy" @click="createOpen = false">取消</n-button>
          <n-button
            size="small"
            type="primary"
            :loading="createBusy"
            :disabled="
              createMode === 'template' &&
              (!selectedTemplate || templatesLoading || templateMissingLabels.length > 0)
            "
            data-testid="strategy-create-submit"
            @click="submitCreate"
          >
            创建
          </n-button>
        </n-space>
      </template>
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
  font-size: var(--page-title-size);
  font-weight: 600;
}
.page-sub {
  margin-top: 4px;
  font-size: 12px;
  color: var(--text-tertiary);
}
.page-alert {
  margin-bottom: var(--page-gap);
}
.alert-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
.list-card {
  min-height: 420px;
}
.filters {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: var(--page-gap);
}
.filter-label {
  font-size: 12px;
  color: var(--text-tertiary);
}
.scope-select {
  width: 130px;
}
.owner-select {
  width: 150px;
}
.filter-hint {
  font-size: 11px;
  color: var(--text-tertiary);
}
.strategy-table {
  display: flex;
  flex-direction: column;
}
.strategy-head-row,
.strategy-row {
  display: grid;
  grid-template-columns: minmax(180px, 1.4fr) minmax(140px, 1fr) 120px 130px minmax(180px, auto);
  align-items: center;
  gap: 12px;
}
.strategy-head-row {
  padding: 6px 10px;
  font-size: 11px;
  color: var(--text-tertiary);
  border-bottom: 1px solid var(--border);
}
.strategy-row {
  padding: 10px;
  border-bottom: 1px solid var(--border);
  border-radius: 8px;
  cursor: pointer;
}
.strategy-row:hover {
  background: var(--bg-hover);
}
.strategy-name-line {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}
.strategy-name {
  font-size: 13px;
  font-weight: 600;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.strategy-id {
  margin-top: 2px;
  font-size: 11px;
  color: var(--text-tertiary);
}
.strategy-summary {
  font-size: 12px;
  color: var(--text-secondary);
}
.strategy-state {
  display: flex;
  align-items: center;
  gap: 6px;
}
.state-count {
  font-size: 11px;
  color: var(--text-tertiary);
}
.strategy-updated {
  font-size: 12px;
  color: var(--text-tertiary);
}
.strategy-actions {
  display: flex;
  gap: 6px;
  justify-content: flex-end;
  flex-wrap: wrap;
}
.actions-head {
  text-align: right;
}
.empty-block {
  display: flex;
  align-items: center;
  justify-content: center;
  /* U-15：列表空态最小高度取 360–400 档，低于 360 会显得塌陷。 */
  min-height: 380px;
  padding: 24px 0;
}
.mode-hint {
  margin: -4px 0 12px;
  font-size: 12px;
  color: var(--text-tertiary);
}
.template-desc {
  margin-bottom: 8px;
  padding: 8px 10px;
  border: 1px solid var(--border);
  border-radius: 6px;
  font-size: 12px;
  color: var(--text-secondary);
  line-height: 1.6;
}
.section-label {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-secondary);
}
.param-title {
  margin: 4px 0 8px;
}
.param-empty {
  margin-bottom: 8px;
  font-size: 12px;
  color: var(--text-tertiary);
}
.field-block {
  width: 100%;
}
.field-hint {
  margin-top: 4px;
  font-size: 12px;
  color: var(--text-tertiary);
}
.create-error {
  margin-top: 8px;
}
.num {
  font-variant-numeric: tabular-nums;
}
@media (max-width: 760px) {
  .page-head { align-items: flex-start; flex-direction: column; gap: 8px; }
}
@media (max-width: 900px) {
  .strategy-head-row {
    display: none;
  }
  .strategy-row {
    grid-template-columns: 1fr;
    gap: 6px;
  }
  .strategy-actions {
    justify-content: flex-start;
  }
}
</style>
