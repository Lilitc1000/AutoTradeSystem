<script setup lang="ts">
/** 账号管理：CRUD + 连接测试 + 激活（M3-e1）。
 *
 *  B-014：账号环境三态（LIVE/SIM/UNKNOWN）由用户显式选择，系统不按前置/BrokerID 推断。
 *  - 新建默认 UNKNOWN（按实盘 fail-closed），只有选 SIM/LIVE 才提交 environment；
 *  - 卡片展示声明环境 + 只读 effective_environment + environment_warning（仅提示，不阻断）。
 */
import { computed, onMounted, reactive, ref, watch } from "vue";
import { NAlert, NButton, NCard, NForm, NFormItem, NInput, NSelect, NSpace, NSpin, NTag, useMessage } from "naive-ui";
import { accountsApi, type AccountPayload, type TradeAccountView } from "../api/accounts";
import {
  type AccountEnvironment,
  brokerHintWarning,
  effectiveEnvironment,
  effectiveEnvironmentLabel,
  environmentLabel,
  environmentTagType,
  environmentWarningText,
  normalizeEnvironment,
  unknownEnvironmentHint,
} from "../lib/accountEnvironment";
import { useTradeAccountsStore } from "../stores/tradeAccounts";

/** 表单字段 → 中文名（422 校验错误翻译用） */
const FIELD_LABELS: Record<string, string> = {
  name: "账号名称",
  broker_id: "BrokerID",
  environment: "账号环境",
  user_id: "资金账号",
  password: "交易密码",
  auth_code: "认证码",
  app_id: "AppID",
  md_front: "行情前置",
  trade_front: "交易前置",
};

/** FastAPI 422 detail → 一句话人话（如「账号名称」至少 1 个字符）。 */
function friendlyError(e: unknown): string {
  const m = e instanceof Error ? e.message : String(e);
  const m422 = m.match(/422: (.+)$/s);
  if (!m422) return m;
  try {
    const detail = JSON.parse(m422[1]).detail as Array<{ loc: string[]; msg: string; type: string }>;
    return detail
      .map((d) => {
        const field = String(d.loc[d.loc.length - 1]);
        const label = FIELD_LABELS[field] ?? field;
        const msg = d.msg
          .replace("String should have at least 1 character", "不能为空")
          .replace("String should have at most", "长度不能超过")
          .replace("Field required", "必填");
        return `${label}${msg.includes("不能为空") || msg.includes("必填") ? msg : `：${msg}`}`;
      })
      .join("；");
  } catch {
    return m;
  }
}

const accounts = ref<TradeAccountView[]>([]);
const loading = ref(false);
const error = ref<string | null>(null);
const testing = ref<number | null>(null); // 正在测试的账号 id
const showForm = ref(false);
const editingId = ref<number | null>(null);
/** 编辑前的声明环境：决定是否允许改回“未设置”（后端 patch 的 null 表示不修改）。 */
const editingEnvironment = ref<AccountEnvironment>("UNKNOWN");
const store = useTradeAccountsStore();
const message = useMessage();

/** SimNow 仿真前置仅交易时段可用；7x24 前置可随时测试。 */
function isSimulationFront(front: string): boolean {
  return front.includes(":30001") || front.includes(":30011");
}

function formatTestAt(value: string | null): string {
  if (!value) return "";
  const d = new Date(value);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

/** 卡片实际执行的校验口径：后端字段优先，缺失时按 environment 本地兜底。 */
function effectiveLabel(row: TradeAccountView): string {
  return effectiveEnvironmentLabel(row.effective_environment ?? effectiveEnvironment(row.environment));
}

/** 未设置时额外标注 fail-closed，避免用户把“未设置”当作仿真。 */
function effectiveText(row: TradeAccountView): string {
  const suffix = normalizeEnvironment(row.environment) === "UNKNOWN" ? "（fail-closed）" : "";
  return `实际按${effectiveLabel(row)}校验${suffix}`;
}

// 顶栏切换器改的是共享 store；账号页用本地 ref 渲染，需跟随同步，
// 否则顶栏切换后“使用中”标签要刷新页面才更新。
watch(
  () => store.accounts,
  (value) => {
    accounts.value = value;
  },
  { deep: true },
);

type AccountForm = Omit<AccountPayload, "environment"> & { environment: AccountEnvironment };

const form = reactive<AccountForm>({
  name: "",
  broker_id: "9999",
  environment: "UNKNOWN",
  user_id: "",
  password: "",
  auth_code: "0000000000000000",
  app_id: "simnow_client_test",
  md_front: "tcp://182.254.243.31:30011",
  trade_front: "tcp://182.254.243.31:30001",
});

/** 编辑 SIM/LIVE 账号时不提供“未设置”：后端 patch 传 null 表示不修改，无法回退环境。 */
const environmentOptions = computed(() => {
  const options: Array<{ label: string; value: AccountEnvironment }> = [
    { label: "仿真（SimNow/TTS 等）", value: "SIM" },
    { label: "实盘（真实资金）", value: "LIVE" },
  ];
  if (editingId.value === null || editingEnvironment.value === "UNKNOWN") {
    options.unshift({ label: "未设置（按实盘校验）", value: "UNKNOWN" });
  }
  return options;
});

const formUnknownHint = computed(() => unknownEnvironmentHint(form.environment));
const formBrokerWarning = computed(() => brokerHintWarning(form.environment, form.broker_id));

function onEnvironmentChange(value: string | number | null): void {
  form.environment = normalizeEnvironment(value);
}

async function refresh() {
  loading.value = true;
  error.value = null;
  try {
    accounts.value = (await accountsApi.list()).accounts;
    store.accounts = accounts.value; // 顶栏共享同一份
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e);
  } finally {
    loading.value = false;
  }
}

function openCreate() {
  editingId.value = null;
  editingEnvironment.value = "UNKNOWN";
  error.value = null;
  Object.assign(form, {
    name: "", broker_id: "9999", environment: "UNKNOWN", user_id: "", password: "",
    auth_code: "0000000000000000", app_id: "simnow_client_test",
    md_front: "tcp://182.254.243.31:30011", trade_front: "tcp://182.254.243.31:30001",
  });
  showForm.value = true;
}

function openEdit(row: TradeAccountView) {
  editingId.value = row.id;
  editingEnvironment.value = normalizeEnvironment(row.environment);
  error.value = null;
  // 只回填表单字段：不把 id/只读判定值混进 payload。
  Object.assign(form, {
    name: row.name,
    broker_id: row.broker_id,
    environment: editingEnvironment.value,
    user_id: row.user_id,
    password: "",
    auth_code: "",
    app_id: row.app_id,
    md_front: row.md_front,
    trade_front: row.trade_front,
  });
  showForm.value = true;
}

function closeForm() {
  showForm.value = false;
  error.value = null;
}

async function save() {
  error.value = null;
  // 编辑时密码/认证码留空 = 不修改；新建时密码必填
  const required = editingId.value === null
    ? (["name", "user_id", "password"] as const)
    : (["name", "user_id"] as const);
  const missing = required.filter((k) => !form[k].trim());
  if (missing.length) {
    error.value = `请填写：${missing.map((k) => FIELD_LABELS[k]).join("、")}`;
    return;
  }
  try {
    // “未设置”等价于不提交 environment，由后端落 UNKNOWN（按实盘 fail-closed）。
    const environment = form.environment === "UNKNOWN" ? null : form.environment;
    if (editingId.value !== null) {
      const patch: Partial<AccountPayload> = {
        name: form.name,
        broker_id: form.broker_id,
        user_id: form.user_id,
        password: form.password,
        auth_code: form.auth_code,
        app_id: form.app_id,
        md_front: form.md_front,
        trade_front: form.trade_front,
      };
      if (environment) patch.environment = environment;
      // 空值不提交：否则后端会把已保存的 AuthCode 覆盖成空串
      if (!patch.password) delete patch.password;
      if (!patch.auth_code) delete patch.auth_code;
      await accountsApi.update(editingId.value, patch);
    } else {
      const payload: AccountPayload = {
        name: form.name,
        broker_id: form.broker_id,
        user_id: form.user_id,
        password: form.password,
        auth_code: form.auth_code,
        app_id: form.app_id,
        md_front: form.md_front,
        trade_front: form.trade_front,
        ...(environment ? { environment } : {}),
      };
      await accountsApi.create(payload);
    }
    showForm.value = false;
    await refresh();
    await store.load(); // 顶栏切换器同步（免刷新）
  } catch (e) {
    error.value = friendlyError(e);
  }
}

async function activate(row: TradeAccountView) {
  error.value = null;
  try {
    await accountsApi.activate(row.id);
    await refresh();
    await store.load();
  } catch (e) {
    error.value = friendlyError(e);
  }
}

async function remove(row: TradeAccountView) {
  error.value = null;
  try {
    await accountsApi.remove(row.id);
    await refresh();
    await store.load(); // 删除后顶栏下拉立即消失
  } catch (e) {
    error.value = friendlyError(e);
  }
}

async function test(row: TradeAccountView) {
  error.value = null;
  testing.value = row.id;
  try {
    const result = await accountsApi.test(row.id);
    await refresh();
    await store.load();
    // 测试结果是瞬时动作反馈（toast）；卡片只留“上次测试 + 时间”供回看。
    if (result.ok) message.success(result.msg);
    else message.error(result.msg);
  } catch (e) {
    error.value = friendlyError(e);
  } finally {
    testing.value = null;
  }
}

onMounted(refresh);
</script>

<template>
  <n-spin :show="loading">
    <n-alert
      v-if="error"
      type="error"
      :title="error"
      closable
      data-testid="accounts-error"
      style="margin-bottom: 12px"
      @close="error = null"
    />

    <n-card title="交易账号" style="margin-bottom: 16px">
      <template #header-extra>
        <n-button type="primary" size="small" data-testid="account-create" @click="openCreate">
          添加账号
        </n-button>
      </template>
      <n-space vertical>
        <n-card
          v-for="row in accounts"
          :key="row.id"
          size="small"
          :bordered="true"
          data-testid="account-card"
          :data-account-id="row.id"
          :data-account-name="row.name"
        >
          <n-space justify="space-between" align="center">
            <n-space vertical size="small">
              <n-space align="center">
                <n-tag :type="row.is_active ? 'success' : 'default'" size="small">
                  {{ row.is_active ? "使用中" : "未激活" }}
                </n-tag>
                <n-tag
                  size="small"
                  :type="environmentTagType(row.environment)"
                  data-testid="account-env-tag"
                >
                  {{ environmentLabel(row.environment) }}
                </n-tag>
                <b>{{ row.name }}</b>
                <span class="dim">{{ row.broker_id }} / {{ row.user_id }}</span>
              </n-space>
              <span class="dim" data-testid="account-env-effective">{{ effectiveText(row) }}</span>
              <n-alert
                v-if="unknownEnvironmentHint(row.environment)"
                type="warning"
                :bordered="false"
                :show-icon="false"
                class="env-warning"
                data-testid="account-env-unknown-warning"
              >
                {{ unknownEnvironmentHint(row.environment) }}
              </n-alert>
              <n-alert
                v-if="environmentWarningText(row.environment_warning)"
                type="warning"
                :bordered="false"
                :show-icon="false"
                class="env-warning"
                data-testid="account-env-warning"
              >
                {{ environmentWarningText(row.environment_warning) }}
              </n-alert>
              <span class="dim">
                {{ row.trade_front }}
                <span v-if="isSimulationFront(row.trade_front)"> · 仿真前置（仅交易时段，不代表账号环境）</span>
              </span>
              <n-space align="center" v-if="row.last_test_ok !== null">
                <n-tag :type="row.last_test_ok ? 'success' : 'error'" size="small">
                  {{ row.last_test_ok ? "上次测试通过" : "上次测试失败" }}
                </n-tag>
                <span class="dim">
                  {{ row.last_test_msg || "—" }}
                  <span v-if="row.last_test_at"> · {{ formatTestAt(row.last_test_at) }}</span>
                </span>
              </n-space>
            </n-space>
            <n-space>
              <n-button
                size="small"
                data-testid="account-test"
                :loading="testing === row.id"
                @click="test(row)"
              >
                连接测试
              </n-button>
              <n-button
                v-if="!row.is_active"
                size="small"
                type="primary"
                ghost
                data-testid="account-activate"
                @click="activate(row)"
              >
                设为使用
              </n-button>
              <n-button size="small" data-testid="account-edit" @click="openEdit(row)">编辑</n-button>
              <n-button
                size="small"
                type="error"
                ghost
                data-testid="account-delete"
                @click="remove(row)"
              >
                删除
              </n-button>
            </n-space>
          </n-space>
        </n-card>
        <n-empty v-if="accounts.length === 0" description="暂无账号——添加 SimNow 账号开始" />
      </n-space>
    </n-card>

    <n-card v-if="showForm" :title="editingId !== null ? '编辑账号' : '添加账号'">
      <n-form label-placement="left" label-width="110">
        <n-form-item label="名称">
          <n-input
            v-model:value="form.name"
            placeholder="如：SimNow 主账号"
            data-testid="account-name"
          />
        </n-form-item>
        <n-form-item label="BrokerID">
          <n-input v-model:value="form.broker_id" placeholder="9999" data-testid="account-broker-id" />
        </n-form-item>
        <n-form-item label="账号环境">
          <n-select
            :value="form.environment"
            :options="environmentOptions"
            data-testid="account-environment"
            @update:value="onEnvironmentChange"
          />
          <span class="form-hint dim">
            环境由账号所有者显式选择，系统不按前置地址或 BrokerID 自动判断；未设置按实盘 fail-closed 校验。选择仿真前请确认该账号确为仿真柜台（常见 SimNow/TTS）。
          </span>
          <n-alert
            v-if="formUnknownHint"
            type="warning"
            :bordered="false"
            :show-icon="false"
            class="env-form-alert"
            data-testid="account-env-form-unknown"
          >
            {{ formUnknownHint }}
          </n-alert>
          <n-alert
            v-if="formBrokerWarning"
            type="warning"
            :bordered="false"
            class="env-form-alert"
            data-testid="account-env-form-warning"
          >
            {{ formBrokerWarning }}（可继续保存，系统仍按仿真校验）
          </n-alert>
        </n-form-item>
        <n-form-item label="投资者账号">
          <n-input
            v-model:value="form.user_id"
            placeholder="SimNow user_id"
            data-testid="account-user-id"
          />
        </n-form-item>
        <n-form-item label="交易密码">
          <n-input
            v-model:value="form.password"
            type="password"
            show-password-on="click"
            :placeholder="editingId !== null ? '留空则不修改' : '交易密码'"
            data-testid="account-password"
          />
        </n-form-item>
        <n-form-item label="AuthCode">
          <n-input
            v-model:value="form.auth_code"
            :placeholder="editingId !== null ? '留空则不修改' : 'SimNow 填 0000000000000000'"
            data-testid="account-auth-code"
          />
        </n-form-item>
        <n-form-item label="AppID">
          <n-input v-model:value="form.app_id" data-testid="account-app-id" />
        </n-form-item>
        <n-form-item label="行情前置">
          <n-input v-model:value="form.md_front" placeholder="tcp://..." data-testid="account-md-front" />
        </n-form-item>
        <n-form-item label="交易前置">
          <n-input
            v-model:value="form.trade_front"
            placeholder="tcp://..."
            data-testid="account-trade-front"
          />
          <span class="form-hint dim">
            SimNow 仿真 30011/30001 仅交易时段可用；随时测试请用 7x24（40011/40001）
          </span>
        </n-form-item>
        <n-form-item>
          <n-space>
            <n-button type="primary" data-testid="account-save" @click="save">
              保存（密码加密存储）
            </n-button>
            <n-button data-testid="account-cancel" @click="closeForm">取消</n-button>
          </n-space>
        </n-form-item>
      </n-form>
    </n-card>
  </n-spin>
</template>

<style scoped>
.dim {
  color: #888;
  font-size: 12px;
}
.form-hint {
  display: block;
  width: 100%;
  margin-top: 4px;
}
.env-warning {
  font-size: 12px;
}
.env-form-alert {
  width: 100%;
  margin-top: 6px;
}
</style>
