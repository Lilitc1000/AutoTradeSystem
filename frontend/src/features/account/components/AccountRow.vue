<script setup lang="ts">
/** 账号列表行：状态/环境/服务窗口/测试结果/操作。
 *
 *  只读作用域下隐藏测试/编辑/纠正/删除入口；真实 guard 在页面动作函数内。
 *  - 状态不能只看 is_active：旧账号切换后仍有敞口时继续在线保护（W-MA-A）；
 *  - 环境未设置时额外标注 fail-closed，避免把“未设置”当作仿真；
 *  - 删除不可撤销：二次确认说明停实例、取消 PENDING、清空历史归属。
 */
import { computed } from "vue";
import { NAlert, NButton, NPopconfirm, NSpace, NTag } from "naive-ui";
import type { TradeAccountView } from "../../../api/accounts";
import {
  authRequiredLabel,
  authRequiredTagType,
  normalizeAuthRequired,
} from "../../../lib/accountAuth";
import {
  brokerHintDetail,
  effectiveEnvironment,
  effectiveEnvironmentLabel,
  environmentLabel,
  environmentTagType,
  environmentWarningText,
  normalizeEnvironment,
  unknownEnvironmentHint,
} from "../../../lib/accountEnvironment";
import {
  accountStateDisplay,
  accountUsage,
  retainedReasonHint,
  type AccountStateTagType,
  type AccountUsage,
} from "../../../lib/accountUsage";
import { ctpSessionProfileLabel } from "../../../lib/ctpSessionProfile";
import { errorText } from "../../../lib/errors";

const props = defineProps<{
  row: TradeAccountView;
  myId: number | null;
  myActiveId: number | null;
  viewingOwn: boolean;
  isAdmin: boolean;
  testing: number | null;
  switchTargetId: number | null;
  preflightLoading: boolean;
}>();

const emit = defineEmits<{
  test: [];
  "cancel-test": [];
  edit: [];
  correct: [];
  delete: [];
  activate: [];
}>();

const usage = computed<AccountUsage>(() =>
  accountUsage(props.row, props.myId, props.myActiveId),
);
const state = computed<{ label: string; tagType: AccountStateTagType }>(() =>
  accountStateDisplay(props.row, usage.value),
);
const reason = computed(() => retainedReasonHint(props.row));

function formatTestAt(value: string | null): string {
  if (!value) return "";
  const d = new Date(value);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

/** 卡片实际执行的校验口径：后端字段优先，缺失时按 environment 本地兜底。 */
function effectiveLabel(row: TradeAccountView): string {
  return effectiveEnvironmentLabel(row.effective_environment ?? effectiveEnvironment(row.environment));
}

/** 未设置时额外标注按实盘从严校验，避免用户把“未设置”当作仿真。 */
function effectiveText(row: TradeAccountView): string {
  const suffix = normalizeEnvironment(row.environment) === "UNKNOWN" ? "（未设置，按实盘从严校验）" : "";
  return `实际按${effectiveLabel(row)}校验${suffix}`;
}
</script>

<template>
  <div
    class="account-row"
    role="listitem"
    data-testid="account-row"
    :data-account-id="row.id"
    :data-account-name="row.name"
  >
    <div class="cell cell-name">
      <b class="account-name">{{ row.name }}</b>
      <n-space align="center" :size="6" class="tag-line">
        <n-tag
          :type="state.tagType"
          size="small"
          data-testid="account-state"
          :data-runtime-state="row.runtime_state"
        >
          {{ state.label }}
        </n-tag>
        <!-- R-25：认证开关；旧响应缺失按 true（凭证要求：必填）展示。 -->
        <n-tag
          size="small"
          :type="authRequiredTagType(row.auth_required)"
          data-testid="account-auth-required-tag"
          :data-auth-required="normalizeAuthRequired(row.auth_required)"
        >
          {{ authRequiredLabel(row.auth_required) }}
        </n-tag>
      </n-space>
      <span
        v-if="reason"
        class="dim"
        data-testid="account-retained-reasons"
        :data-runtime-state-available="row.runtime_state_available ?? null"
      >
        {{ reason }}
      </span>
    </div>

    <div class="cell cell-env">
      <span class="cell-label">环境</span>
      <n-tag
        size="small"
        :type="environmentTagType(row.environment)"
        data-testid="account-env-tag"
      >
        {{ environmentLabel(row.environment) }}
      </n-tag>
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
        <!-- 主文案不出现柜台标识/9999；原始细节只作 hover 诊断（title）。 -->
        <span :title="brokerHintDetail(row.broker_id)">
          {{ environmentWarningText(row.environment_warning) }}
        </span>
      </n-alert>
    </div>

    <div class="cell cell-session" data-testid="account-ctp-session">
      <span class="cell-label">服务窗口</span>
      <span>{{ ctpSessionProfileLabel(row.ctp_session_profile) }}</span>
    </div>

    <div class="cell cell-test">
      <span class="cell-label">测试结果</span>
      <template v-if="row.last_test_ok !== null">
        <n-tag :type="row.last_test_ok ? 'success' : 'error'" size="small">
          {{ row.last_test_ok ? "上次测试通过" : "上次测试失败" }}
        </n-tag>
        <span class="dim test-msg" :title="row.last_test_msg ?? undefined">
          {{ row.last_test_msg ? errorText(row.last_test_msg) : "—" }}
          <span v-if="row.last_test_at"> · {{ formatTestAt(row.last_test_at) }}</span>
        </span>
      </template>
      <span v-else class="dim">未测试</span>
    </div>

    <div class="cell cell-actions">
      <!-- 连接测试会向柜台发起登录：查看他人账号时隐藏，页面 test() 内另有 guard。 -->
      <n-button
        v-if="viewingOwn"
        size="small"
        data-testid="account-test"
        :loading="testing === row.id"
        :disabled="testing !== null && testing !== row.id"
        @click="emit('test')"
      >
        连接测试
      </n-button>
      <n-button
        v-if="testing === row.id"
        size="small"
        tertiary
        data-testid="account-test-cancel"
        @click="emit('cancel-test')"
      >
        取消测试
      </n-button>
      <!-- 只能把自己的账号设为使用；查看他人账号时只读，避免 activate 404。 -->
      <n-button
        v-if="usage === 'inactive' && row.owner_id === myId"
        size="small"
        type="primary"
        ghost
        data-testid="account-activate"
        :loading="preflightLoading && switchTargetId === row.id"
        @click="emit('activate')"
      >
        设为使用
      </n-button>
      <n-button
        v-if="viewingOwn"
        size="small"
        data-testid="account-edit"
        @click="emit('edit')"
      >
        编辑
      </n-button>
      <n-button
        v-if="isAdmin && viewingOwn"
        size="small"
        data-testid="account-correct-environment"
        @click="emit('correct')"
      >
        纠正环境
      </n-button>
      <!-- 删除不可撤销：二次确认必须说明停实例、取消 PENDING、清空历史归属。
           查看他人账号时整块隐藏，页面 remove() 内另有 guard。 -->
      <n-popconfirm
        v-if="viewingOwn"
        type="warning"
        :show-icon="true"
        positive-text="确认删除"
        negative-text="取消"
        data-testid="account-delete-popconfirm"
        @positive-click="emit('delete')"
      >
        <template #trigger>
          <n-button size="small" type="error" ghost data-testid="account-delete">
            删除
          </n-button>
        </template>
        <div class="delete-confirm" data-testid="account-delete-confirm">
          <div>删除账号「{{ row.name }}」后将：</div>
          <ul>
            <li>停止该账号绑定的策略实例（运行中的实例将转入保护并停止）；</li>
            <li>取消该账号下所有待执行信号；</li>
            <li>清空该账号的历史归属（订单/成交/权益记录不再归属此账号）。</li>
          </ul>
          <div class="dim">此操作不可撤销，确认删除？</div>
        </div>
      </n-popconfirm>
    </div>
  </div>
</template>

<style scoped>
.account-row {
  display: grid;
  grid-template-columns:
    minmax(0, 1.15fr) minmax(0, 1.35fr) minmax(0, 0.75fr) minmax(0, 1.1fr)
    minmax(150px, 210px);
  gap: 10px 18px;
  align-items: start;
  padding: 12px 0;
  border-bottom: 1px solid var(--border);
  min-width: 0;
}
.account-row:last-child {
  border-bottom: none;
}
.cell {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 4px;
  min-width: 0;
}
.cell-label {
  font-size: 12px;
  color: var(--text-tertiary);
}
.account-name {
  overflow-wrap: anywhere;
}
.tag-line {
  flex-wrap: wrap;
}
.cell-test .test-msg {
  overflow-wrap: anywhere;
  line-height: 1.5;
}
.cell-actions {
  flex-direction: row;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}
@media (max-width: 1100px) {
  .account-row {
    grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
  }
  .cell-actions {
    grid-column: 1 / -1;
  }
}
@media (max-width: 760px) {
  .account-row {
    grid-template-columns: minmax(0, 1fr);
  }
  .cell-actions {
    grid-column: auto;
  }
}
.dim {
  color: #888;
  font-size: 12px;
}
.env-warning {
  font-size: 12px;
}
.delete-confirm {
  max-width: 320px;
  font-size: 13px;
  line-height: 1.6;
}
.delete-confirm ul {
  margin: 6px 0;
  padding-left: 18px;
}
</style>
