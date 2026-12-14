<script setup lang="ts">
/** 账号新建/编辑表单卡片。
 *
 *  职责：表单状态、编辑回填、前端必填复核与提交事件；API 调用留在页面。
 *  - 环境仅创建时可选，编辑只读；纠正走管理员专用弹窗；
 *  - R-25 认证开关：新建默认开启；关闭时清空 SimNow 预填，编辑时 AppID 可清空、
 *    AuthCode 留空=不修改；
 *  - 密码/认证码留空=不修改；环境“未设置”等价于不提交 environment。
 */
import { computed, reactive, ref, watch } from "vue";
import {
  NAlert,
  NButton,
  NCard,
  NForm,
  NFormItem,
  NInput,
  NSelect,
  NSpace,
  NSwitch,
  NTag,
} from "naive-ui";
import {
  type AccountPayload,
  type AccountUpdatePayload,
  type TradeAccountView,
} from "../../../api/accounts";
import {
  authRequiredFormHint,
  normalizeAuthRequired,
} from "../../../lib/accountAuth";
import {
  type AccountEnvironment,
  brokerHintDetail,
  brokerHintWarning,
  environmentLabel,
  environmentTagType,
  normalizeEnvironment,
  unknownEnvironmentHint,
} from "../../../lib/accountEnvironment";
import {
  CTP_SESSION_PROFILE_HINT,
  CTP_SESSION_PROFILE_OPTIONS,
  DEFAULT_CTP_SESSION_PROFILE,
  ctpSessionProfileDescription,
  normalizeCtpSessionProfile,
  type CtpSessionProfile,
} from "../../../lib/ctpSessionProfile";
import { FIELD_LABELS } from "../lib/accountError";

type AccountForm = Omit<AccountPayload, "environment" | "ctp_session_profile"> & {
  environment: AccountEnvironment;
  ctp_session_profile: CtpSessionProfile;
  /** R-25：开关始终显式提交（编辑同值无副作用；省略=后端按旧值）。 */
  auth_required: boolean;
};

const props = defineProps<{
  /** 编辑中的账号；null = 新建。 */
  editing: TradeAccountView | null;
  /** 每次打开自增：强制按当前 editing 重置表单。 */
  openKey: number;
}>();

const emit = defineEmits<{
  save: [payload: AccountPayload | AccountUpdatePayload, editingId: number | null];
  cancel: [];
  error: [message: string];
}>();

const editingId = computed(() => props.editing?.id ?? null);
const editingHasAuthCode = ref(false);
const form = reactive<AccountForm>(blankForm());

function blankForm(): AccountForm {
  return {
    name: "",
    broker_id: "9999",
    environment: "UNKNOWN",
    ctp_session_profile: DEFAULT_CTP_SESSION_PROFILE,
    user_id: "",
    password: "",
    auth_required: true,
    auth_code: "0000000000000000",
    app_id: "simnow_client_test",
    md_front: "tcp://182.254.243.31:30011",
    trade_front: "tcp://182.254.243.31:30001",
  };
}

function reset(): void {
  editingHasAuthCode.value = false;
  const row = props.editing;
  if (!row) {
    Object.assign(form, blankForm());
    return;
  }
  const environment = normalizeEnvironment(row.environment);
  // 旧响应无 auth_required 时按 true 兜底（与后端一致）。
  const authRequired = normalizeAuthRequired(row.auth_required);
  editingHasAuthCode.value = row.has_auth_code;
  // 只回填表单字段：不把 id/只读判定值混进 payload。
  Object.assign(form, {
    name: row.name,
    broker_id: row.broker_id,
    environment,
    ctp_session_profile: normalizeCtpSessionProfile(row.ctp_session_profile),
    user_id: row.user_id,
    password: "",
    auth_required: authRequired,
    auth_code: "",
    app_id: row.app_id,
    md_front: row.md_front,
    trade_front: row.trade_front,
  });
}

watch(
  () => props.openKey,
  () => reset(),
  { immediate: true },
);

/** 环境仅创建时可选；编辑表单只读（纠正走 admin-only 接口）。 */
const environmentOptions: Array<{ label: string; value: AccountEnvironment }> = [
  { label: "未设置（按实盘校验）", value: "UNKNOWN" },
  { label: "仿真（SimNow/TTS 等）", value: "SIM" },
  { label: "实盘（真实资金）", value: "LIVE" },
];

/** CTP 服务窗口创建/编辑均可选；同时影响行情与交易网关连接时段，不改变交易环境/权限。 */
const ctpSessionProfileOptions = CTP_SESSION_PROFILE_OPTIONS.map((option) => ({ ...option }));

const formUnknownHint = computed(() => unknownEnvironmentHint(form.environment));
const formBrokerWarning = computed(() => brokerHintWarning(form.environment, form.broker_id));

/** AuthCode 是否必填：新建且开启认证，或编辑时开启认证但库内尚无认证码。 */
const authCodeRequired = computed(
  () => form.auth_required && (editingId.value === null || !editingHasAuthCode.value),
);

function onEnvironmentChange(value: string | number | null): void {
  form.environment = normalizeEnvironment(value);
}

function onCtpSessionProfileChange(value: string | number | null): void {
  form.ctp_session_profile = normalizeCtpSessionProfile(value);
}

/** R-25 认证开关：新建时关闭认证会清空 SimNow 预填的 AppID/AuthCode，
 *  避免把默认值误写进 NSight 账号；重新开启且为空时恢复预填。
 *  编辑时不改回显值——AppID 可清空提交，AuthCode 留空仍表示“不修改”。 */
function onAuthRequiredChange(value: boolean): void {
  form.auth_required = value;
  if (editingId.value !== null) return;
  if (!value) {
    if (form.app_id === "simnow_client_test") form.app_id = "";
    if (form.auth_code === "0000000000000000") form.auth_code = "";
  } else {
    if (!form.app_id.trim()) form.app_id = "simnow_client_test";
    if (!form.auth_code.trim()) form.auth_code = "0000000000000000";
  }
}

function submit(): void {
  // 新建时密码必填；编辑时密码留空 = 不修改。
  // R-25：AppID/AuthCode 的必填性跟随认证开关——开启认证时新建必填；
  // 编辑时仅在库内尚无认证码/AppID 为空（如 false→true 或原 NSight 账号）时要求补填。
  const required: Array<"name" | "user_id" | "password" | "auth_code" | "app_id"> =
    editingId.value === null ? ["name", "user_id", "password"] : ["name", "user_id"];
  if (form.auth_required) {
    if (editingId.value === null) {
      required.push("auth_code", "app_id");
    } else {
      if (!form.app_id.trim()) required.push("app_id");
      if (!editingHasAuthCode.value) required.push("auth_code");
    }
  }
  const missing = required.filter((k) => !form[k].trim());
  if (missing.length) {
    emit("error", `请填写：${missing.map((k) => FIELD_LABELS[k]).join("、")}`);
    return;
  }
  // “未设置”等价于不提交 environment，由后端落 UNKNOWN（按实盘 fail-closed）。
  const environment = form.environment === "UNKNOWN" ? null : form.environment;
  if (editingId.value !== null) {
    // 环境不可变：编辑永不提交 environment（即使是同值/旧表单回显）。
    const patch: AccountUpdatePayload = {
      name: form.name,
      broker_id: form.broker_id,
      ctp_session_profile: form.ctp_session_profile,
      user_id: form.user_id,
      password: form.password,
      // 显式提交开关：同值无副作用；false→true 时会触发后端补填校验。
      auth_required: form.auth_required,
      auth_code: form.auth_code,
      // AppID 可回显编辑：关闭认证时清空即提交空串，由后端落空。
      app_id: form.app_id,
      md_front: form.md_front,
      trade_front: form.trade_front,
    };
    // 空值不提交：密码/认证码留空 = 不修改。后端对显式空串/纯空白返回 422，
    // 纯空白视为“留空”；认证码本身可能含前后空格，只用 trim 判断是否留空。
    if (!patch.password) delete patch.password;
    if (!patch.auth_code?.trim()) delete patch.auth_code;
    emit("save", patch, editingId.value);
    return;
  }
  const payload: AccountPayload = {
    name: form.name,
    broker_id: form.broker_id,
    ctp_session_profile: form.ctp_session_profile,
    user_id: form.user_id,
    password: form.password,
    auth_required: form.auth_required,
    // 关闭认证时空串原样提交（后端归一为空且不加密）。
    auth_code: form.auth_code,
    app_id: form.app_id,
    md_front: form.md_front,
    trade_front: form.trade_front,
    ...(environment ? { environment } : {}),
  };
  emit("save", payload, null);
}
</script>

<template>
  <n-card class="form-card" :title="editingId !== null ? '编辑账号' : '添加账号'">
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
        <template v-if="editingId === null">
          <!-- 控件、说明、告警必须纵向堆叠：n-form-item 内容区是 flex 行，
               同层放置会被挤成并排窄列（U-15 760 下尤其明显）。 -->
          <div class="field-stack">
            <n-select
              :value="form.environment"
              :options="environmentOptions"
              data-testid="account-environment"
              @update:value="onEnvironmentChange"
            />
            <span class="form-hint dim">
              环境由账号所有者创建时显式选择，系统不按前置地址或柜台标识自动判断；未设置时按实盘从严校验。创建后不可修改。选择仿真前请确认该账号确为仿真柜台（常见 SimNow/TTS）。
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
              <span :title="brokerHintDetail(form.broker_id)">
                {{ formBrokerWarning }}（可继续保存，系统仍按仿真校验）
              </span>
            </n-alert>
          </div>
        </template>
        <template v-else>
          <n-space align="center">
            <n-tag
              size="small"
              :type="environmentTagType(form.environment)"
              data-testid="account-env-readonly"
            >
              {{ environmentLabel(form.environment) }}
            </n-tag>
            <span class="dim" data-testid="account-env-readonly-hint">
              环境创建后不可修改（避免绑定实例运行中从仿真切到实盘）；如需纠正请联系管理员。
            </span>
          </n-space>
        </template>
      </n-form-item>
      <n-form-item label="CTP 服务窗口">
        <div class="field-stack">
          <n-select
            :value="form.ctp_session_profile"
            :options="ctpSessionProfileOptions"
            data-testid="account-ctp-session-select"
            @update:value="onCtpSessionProfileChange"
          />
          <span class="form-hint dim" data-testid="account-ctp-session-hint">
            {{ CTP_SESSION_PROFILE_HINT }}
            {{ ctpSessionProfileDescription(form.ctp_session_profile) }}
          </span>
        </div>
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
      <n-form-item label="需要看穿式认证">
        <div class="field-stack">
          <n-switch
            :value="form.auth_required"
            data-testid="account-auth-required"
            @update:value="onAuthRequiredChange"
          />
          <span class="form-hint dim" data-testid="account-auth-required-hint">
            {{ authRequiredFormHint(form.auth_required) }}
          </span>
          <span
            v-if="editingId !== null"
            class="form-hint dim"
            data-testid="account-auth-required-edit-hint"
          >
            AppID 清空并保存会清除已保存值；AuthCode 留空表示不修改已保存认证码。
          </span>
        </div>
      </n-form-item>
      <n-form-item label="AuthCode" :required="authCodeRequired">
        <n-input
          v-model:value="form.auth_code"
          :placeholder="
            editingId !== null
              ? '留空则不修改'
              : form.auth_required
                ? 'SimNow 填 0000000000000000'
                : '可留空（已关闭认证）'
          "
          data-testid="account-auth-code"
        />
        <span
          v-if="editingId !== null"
          class="form-hint dim"
          data-testid="account-auth-code-hint"
        >
          留空则不修改已保存的认证码；填写则覆盖。
        </span>
      </n-form-item>
      <n-form-item label="AppID" :required="form.auth_required">
        <div class="field-stack">
          <n-input
            v-model:value="form.app_id"
            :placeholder="form.auth_required ? 'simnow_client_test' : '可留空（已关闭认证）'"
            data-testid="account-app-id"
          />
        </div>
      </n-form-item>
      <n-form-item label="行情前置">
        <n-input v-model:value="form.md_front" placeholder="tcp://..." data-testid="account-md-front" />
      </n-form-item>
      <n-form-item label="交易前置">
        <div class="field-stack">
          <n-input
            v-model:value="form.trade_front"
            placeholder="tcp://..."
            data-testid="account-trade-front"
          />
          <span class="form-hint dim">
            SimNow 仿真 30011/30001 仅交易时段可用；随时测试请用 7x24（40011/40001）
          </span>
        </div>
      </n-form-item>
      <n-form-item>
        <n-space>
          <n-button type="primary" data-testid="account-save" @click="submit">
            保存（密码加密存储）
          </n-button>
          <n-button data-testid="account-cancel" @click="emit('cancel')">取消</n-button>
        </n-space>
      </n-form-item>
    </n-form>
  </n-card>
</template>

<style scoped>
.form-card {
  max-width: 620px;
}
.dim {
  color: #888;
  font-size: 12px;
}
.form-hint {
  display: block;
  width: 100%;
  margin-top: 4px;
}
/* 环境 / CTP 服务窗口：控件独占一行，说明与告警在其下方纵向铺满整行。
   n-form-item 内容区默认是 flex 行，直接放 select + hint + alert 会被并排压缩。 */
.field-stack {
  display: flex;
  flex-direction: column;
  align-items: stretch;
  gap: 6px;
  width: 100%;
  min-width: 0;
}
.field-stack :deep(.n-select) {
  width: 100%;
}
.field-stack .form-hint,
.field-stack .env-form-alert {
  margin-top: 0;
}
.env-form-alert {
  width: 100%;
  margin-top: 6px;
}
</style>
