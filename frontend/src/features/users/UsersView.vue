<script setup lang="ts">
/** 用户管理（M4-F-1）：创建/角色/禁用/实盘授权/配额/重置密码。 */
import { computed, onMounted, reactive, ref } from "vue";
import {
  NAlert,
  NButton,
  NCard,
  NInput,
  NInputNumber,
  NModal,
  NSelect,
  NSpace,
  NSpin,
  NSwitch,
  NTag,
  useMessage,
} from "naive-ui";
import { usersApi, type UserQuota, type UserRole, type UserStatus, type UserView } from "../../api/users";
import { errorText } from "../../lib/errors";

const users = ref<UserView[]>([]);
const loading = ref(false);
/** 页面级错误：仅列表加载/删除失败。弹窗写操作错误走 modalError（F-30）。 */
const error = ref<string | null>(null);
/** 弹窗内错误：4 个弹窗共用，打开任一弹窗前清空，避免旧错误串场（V20）。 */
const modalError = ref<string | null>(null);
const showCreate = ref(false);
const showEdit = ref(false);
const showQuota = ref(false);
const showPassword = ref(false);
const saving = ref(false);
const selected = ref<UserView | null>(null);
const passwordUser = ref<UserView | null>(null);
const message = useMessage();

const roleOptions = [
  { label: "管理员", value: "admin" },
  { label: "普通用户", value: "user" },
];
const statusOptions = [
  { label: "正常", value: "active" },
  { label: "禁用", value: "disabled" },
];

const createForm = reactive({
  username: "",
  password: "",
  role: "user" as UserRole,
  live_enabled: false,
});
const editForm = reactive({
  role: "user" as UserRole,
  status: "active" as UserStatus,
  live_enabled: false,
});
const passwordForm = reactive({ password: "", confirm: "" });
const quotaForm = reactive<UserQuota>({
  max_strategies: 20,
  max_versions_per_strategy: 50,
  max_instances: 5,
  max_live_instances: 1,
  max_daily_backtests: 20,
  max_symbols_per_instance: 10,
});

const quotaFields = [
  ["max_strategies", "最大策略数"],
  ["max_versions_per_strategy", "单策略最大版本数"],
  ["max_instances", "最大实例数"],
  ["max_live_instances", "最大实盘实例数"],
  ["max_daily_backtests", "每日最大回测任务数"],
  ["max_symbols_per_instance", "单实例最大订阅品种数"],
] as const;

const adminCount = computed(() => users.value.filter((u) => u.role === "admin" && u.status === "active").length);

function friendly(e: unknown): string {
  return errorText(e);
}

/** 列表时间统一 `YYYY-MM-DD HH:mm:ss`（最近登录精确到秒；创建时间同步）。 */
function formatAt(value: string | null): string {
  if (!value) return "从未";
  const d = new Date(value);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

async function refresh() {
  loading.value = true;
  error.value = null;
  try {
    users.value = (await usersApi.list()).users;
  } catch (e) {
    error.value = friendly(e);
  } finally {
    loading.value = false;
  }
}

function openCreate() {
  modalError.value = null;
  Object.assign(createForm, { username: "", password: "", role: "user", live_enabled: false });
  showCreate.value = true;
}

async function create() {
  if (saving.value) return;
  modalError.value = null;
  if (!createForm.username.trim() || createForm.password.length < 8) {
    modalError.value = "请填写用户名，密码至少 8 位";
    return;
  }
  saving.value = true;
  try {
    await usersApi.create({ ...createForm, username: createForm.username.trim() });
    showCreate.value = false;
    message.success("用户已创建");
    await refresh();
  } catch (e) {
    modalError.value = friendly(e);
  } finally {
    saving.value = false;
  }
}

function openEdit(user: UserView) {
  modalError.value = null;
  selected.value = user;
  Object.assign(editForm, {
    role: user.role,
    status: user.status,
    live_enabled: user.live_enabled,
  });
  showEdit.value = true;
}

async function saveEdit() {
  if (!selected.value || saving.value) return;
  modalError.value = null;
  saving.value = true;
  try {
    await usersApi.update(selected.value.id, { ...editForm });
    showEdit.value = false;
    message.success("用户权限已更新");
    await refresh();
  } catch (e) {
    modalError.value = friendly(e);
  } finally {
    saving.value = false;
  }
}

function openQuota(user: UserView) {
  modalError.value = null;
  selected.value = user;
  Object.assign(quotaForm, user.quota);
  showQuota.value = true;
}

async function saveQuota() {
  if (!selected.value || saving.value) return;
  modalError.value = null;
  saving.value = true;
  try {
    await usersApi.quota(selected.value.id, { ...quotaForm });
    showQuota.value = false;
    message.success("配额已更新");
    await refresh();
  } catch (e) {
    modalError.value = friendly(e);
  } finally {
    saving.value = false;
  }
}

function openPassword(user: UserView) {
  modalError.value = null;
  passwordUser.value = user;
  passwordForm.password = "";
  passwordForm.confirm = "";
  showPassword.value = true;
}

async function savePassword() {
  if (!passwordUser.value || saving.value) return;
  modalError.value = null;
  if (passwordForm.password.length < 8) {
    modalError.value = "密码至少 8 位";
    return;
  }
  if (passwordForm.password !== passwordForm.confirm) {
    modalError.value = "两次输入的密码不一致";
    return;
  }
  saving.value = true;
  try {
    await usersApi.resetPassword(passwordUser.value.id, passwordForm.password);
    showPassword.value = false;
    message.success("密码已重置");
  } catch (e) {
    modalError.value = friendly(e);
  } finally {
    saving.value = false;
  }
}

async function remove(user: UserView) {
  // S-11：确认文案必须与实际级联影响一致（原生 confirm，多行提升可读性）。
  const confirmed = window.confirm(
    `确定删除用户 ${user.username}？\n\n` +
      "将一并删除该用户的策略/实例/回测、交易账号及保护单。\n" +
      "历史订单/成交/结算会保留，但会失去账号归属。\n" +
      "此操作不可恢复。",
  );
  if (!confirmed) return;
  error.value = null;
  try {
    await usersApi.remove(user.id);
    message.success("用户已删除");
    await refresh();
  } catch (e) {
    error.value = friendly(e);
  }
}

onMounted(refresh);
</script>

<template>
  <n-spin :show="loading">
    <div class="page-head">
      <div>
        <div class="page-title">用户列表</div>
        <div class="page-sub">用户、角色、实盘授权与配额</div>
      </div>
      <n-button type="primary" size="small" data-testid="user-create" @click="openCreate">新建用户</n-button>
    </div>

    <n-alert v-if="error" type="error" :title="error" closable style="margin-bottom: 12px" @close="error = null">
      <n-button size="tiny" tertiary data-testid="users-error-retry" @click="refresh">重试</n-button>
    </n-alert>

    <n-card style="margin-bottom: var(--page-gap)">
      <div class="hint">
        管理员可管理所有用户；普通用户只能看到自己的策略、实例与回测。禁用后旧会话立即失效。
        实盘授权控制绑定实盘账号的策略实例启动/手动报单；仿真账号不受影响（仍要求账号状态正常）。
        实盘授权不替代策略隔离与账号隔离机制。
      </div>

      <div class="table-wrap">
        <table class="user-table">
          <thead>
            <tr>
              <th>用户</th>
              <th>角色</th>
              <th>状态</th>
              <th>实盘</th>
              <th>配额</th>
              <th>最近登录</th>
              <th class="actions">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="user in users" :key="user.id" data-testid="user-row" :data-user-name="user.username">
              <td>
                <b>{{ user.username }}</b>
                <div class="dim">创建于 {{ formatAt(user.created_at) }}</div>
              </td>
              <td>
                <n-tag size="small" :type="user.role === 'admin' ? 'warning' : 'default'">
                  {{ user.role === "admin" ? "管理员" : "普通用户" }}
                </n-tag>
              </td>
              <td>
                <n-tag size="small" :type="user.status === 'active' ? 'success' : 'error'">
                  {{ user.status === "active" ? "正常" : "禁用" }}
                </n-tag>
              </td>
              <td>
                <n-tag size="small" :type="user.live_enabled ? 'info' : 'default'">
                  {{ user.live_enabled ? "已开通" : "未开通" }}
                </n-tag>
              </td>
              <td class="quota-cell">
                策略 {{ user.quota.max_strategies }} / 实例 {{ user.quota.max_instances }}
                / 实盘 {{ user.quota.max_live_instances }} / 日回测 {{ user.quota.max_daily_backtests }}
              </td>
              <td class="dim">{{ formatAt(user.last_login_at) }}</td>
              <td>
                <n-space :size="6" justify="end">
                  <n-button size="tiny" data-testid="user-edit" @click="openEdit(user)">权限</n-button>
                  <n-button size="tiny" data-testid="user-quota" @click="openQuota(user)">配额</n-button>
                  <n-button size="tiny" data-testid="user-reset" @click="openPassword(user)">重置密码</n-button>
                  <n-button
                    size="tiny"
                    type="error"
                    data-testid="user-delete"
                    :disabled="user.role === 'admin' && adminCount <= 1"
                    @click="remove(user)"
                  >
                    删除
                  </n-button>
                </n-space>
              </td>
            </tr>
            <tr v-if="users.length === 0">
              <td colspan="7" class="empty">暂无用户</td>
            </tr>
          </tbody>
        </table>
      </div>
    </n-card>

    <!-- 4 个弹窗：提交中禁止遮罩/ESC/关闭按钮关闭（V9），失败不丢错误（V20）。 -->
    <n-modal
      v-model:show="showCreate"
      preset="card"
      title="新建用户"
      style="width: var(--modal-w-sm); max-width: var(--modal-viewport-cap)"
      data-testid="user-create-modal"
      :mask-closable="!saving"
      :close-on-esc="!saving"
      :closable="!saving"
    >
      <n-space vertical :size="12">
        <n-alert v-if="modalError" type="error" :bordered="false" data-testid="user-create-error">
          {{ modalError }}
        </n-alert>
        <n-input v-model:value="createForm.username" data-testid="user-create-username" placeholder="用户名" />
        <n-input v-model:value="createForm.password" data-testid="user-create-password" type="password" show-password-on="click" placeholder="初始密码（至少 8 位）" />
        <n-select v-model:value="createForm.role" :options="roleOptions" />
        <n-space align="center">
          <n-switch v-model:value="createForm.live_enabled" />
          <span>创建后允许启动绑定实盘账号的实例（管理员始终可用）</span>
        </n-space>
        <n-space justify="end">
          <n-button data-testid="user-create-cancel" :disabled="saving" @click="showCreate = false">取消</n-button>
          <n-button type="primary" :loading="saving" data-testid="user-create-submit" @click="create">创建</n-button>
        </n-space>
      </n-space>
    </n-modal>

    <n-modal
      v-model:show="showEdit"
      preset="card"
      title="用户权限"
      style="width: var(--modal-w-sm); max-width: var(--modal-viewport-cap)"
      data-testid="user-edit-modal"
      :mask-closable="!saving"
      :close-on-esc="!saving"
      :closable="!saving"
    >
      <n-space vertical :size="12">
        <n-alert v-if="modalError" type="error" :bordered="false" data-testid="user-edit-error">
          {{ modalError }}
        </n-alert>
        <div class="dim" v-if="selected">{{ selected.username }}</div>
        <n-select v-model:value="editForm.role" :options="roleOptions" />
        <n-select v-model:value="editForm.status" :options="statusOptions" />
        <n-space align="center">
          <n-switch v-model:value="editForm.live_enabled" />
          <span>允许启动绑定实盘账号的实例</span>
        </n-space>
        <n-space justify="end">
          <n-button data-testid="user-edit-cancel" :disabled="saving" @click="showEdit = false">取消</n-button>
          <n-button type="primary" :loading="saving" data-testid="user-edit-save" @click="saveEdit">保存</n-button>
        </n-space>
      </n-space>
    </n-modal>

    <n-modal
      v-model:show="showQuota"
      preset="card"
      title="配额设置"
      style="width: var(--modal-w-md); max-width: var(--modal-viewport-cap)"
      data-testid="user-quota-modal"
      :mask-closable="!saving"
      :close-on-esc="!saving"
      :closable="!saving"
    >
      <n-space vertical :size="12">
        <n-alert v-if="modalError" type="error" :bordered="false" data-testid="user-quota-error">
          {{ modalError }}
        </n-alert>
        <div v-for="[field, label] in quotaFields" :key="field" class="quota-row">
          <span>{{ label }}</span>
          <n-input-number v-model:value="quotaForm[field]" :min="0" :max="100000" style="width: 180px" />
        </div>
        <n-space justify="end">
          <n-button data-testid="user-quota-cancel" :disabled="saving" @click="showQuota = false">取消</n-button>
          <n-button type="primary" :loading="saving" data-testid="user-quota-save" @click="saveQuota">保存</n-button>
        </n-space>
      </n-space>
    </n-modal>

    <n-modal
      v-model:show="showPassword"
      preset="card"
      title="重置密码"
      style="width: var(--modal-w-sm); max-width: var(--modal-viewport-cap)"
      data-testid="user-password-modal"
      :mask-closable="!saving"
      :close-on-esc="!saving"
      :closable="!saving"
    >
      <n-space vertical :size="12">
        <n-alert v-if="modalError" type="error" :bordered="false" data-testid="user-password-error">
          {{ modalError }}
        </n-alert>
        <div class="dim" v-if="passwordUser">{{ passwordUser.username }}</div>
        <n-input v-model:value="passwordForm.password" type="password" show-password-on="click" placeholder="新密码（至少 8 位）" />
        <n-input v-model:value="passwordForm.confirm" type="password" show-password-on="click" placeholder="确认新密码" />
        <n-space justify="end">
          <n-button data-testid="user-password-cancel" :disabled="saving" @click="showPassword = false">取消</n-button>
          <n-button type="primary" :loading="saving" data-testid="user-password-save" @click="savePassword">重置</n-button>
        </n-space>
      </n-space>
    </n-modal>

    <div class="foot dim">当前可用管理员：{{ adminCount }} 人（至少保留 1 人）</div>
  </n-spin>
</template>

<style scoped>
.page-head {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  margin-bottom: var(--page-gap);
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
.hint {
  margin-bottom: 12px;
  color: var(--text-secondary);
  font-size: 12px;
  line-height: 1.6;
}
.table-wrap {
  overflow-x: auto;
}
.user-table {
  width: 100%;
  min-width: 900px;
  border-collapse: collapse;
  font-size: 13px;
}
.user-table th,
.user-table td {
  padding: 10px 8px;
  border-bottom: 1px solid var(--border);
  text-align: left;
  vertical-align: middle;
}
.user-table th {
  color: var(--text-secondary);
  font-weight: 500;
  font-size: 12px;
}
.user-table .actions {
  text-align: right;
}
/* ≤900：表格在容器内横滚，操作列固定在右侧，避免用户必须拖到最右才能操作。
   背景必须不透明，否则横滚时下方单元格会透出；左侧内阴影作为粘住的分隔线。 */
@media (max-width: 900px) {
  .user-table th.actions,
  .user-table td:last-child:not(.empty) {
    position: sticky;
    right: 0;
    background: var(--bg-surface);
    box-shadow: inset 1px 0 0 var(--border);
  }
}
.user-table .quota-cell {
  color: var(--text-secondary);
  font-size: 12px;
  max-width: 300px;
}
.user-table .empty {
  height: 360px;
  text-align: center;
  padding: 28px;
  color: var(--text-tertiary);
}
.dim {
  color: var(--text-secondary);
  font-size: 12px;
}
.quota-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
.foot {
  margin-top: 8px;
}
@media (max-width: 760px) {
  .page-head { align-items: flex-start; flex-direction: column; gap: 8px; }
}
</style>
