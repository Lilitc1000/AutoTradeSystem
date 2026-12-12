<script setup lang="ts">
/** 切换交易账号确认弹窗（B-016）。
 *
 *  - 容量/owner 禁用才阻断；旧账号敞口不阻断，转 retained 继续在线保护；
 *  - 有活动策略实例时由用户显式选择“让实例转入保护并切换”；
 *  - 预检数据不可用时提示自行核对；弹窗内错误就地渲染（F-30）。
 */
import { computed } from "vue";
import { NAlert, NButton, NModal, NSpace } from "naive-ui";
import type { SwitchPreflight, TradeAccountView } from "../../../api/accounts";
import {
  retainedAfterSwitch,
  switchRetainedText,
  type SwitchBlockInfo,
} from "../../../lib/accountSwitch";

const props = defineProps<{
  show: boolean;
  target: TradeAccountView | null;
  preflight: SwitchPreflight | null;
  switching: boolean;
  error: string | null;
  accounts: TradeAccountView[];
  block: SwitchBlockInfo | null;
}>();

const emit = defineEmits<{
  "update:show": [value: boolean];
  confirm: [stopInstances: boolean];
  close: [];
}>();

const activeCount = computed(() => props.preflight?.active_instances.length ?? 0);
const positions = computed(() => props.preflight?.current_positions_count ?? 0);
const orders = computed(() => props.preflight?.current_orders_count ?? 0);
const protective = computed(() => props.preflight?.current_protective_count ?? 0);
const pending = computed(() => props.preflight?.current_pending_count ?? 0);
const dataUnavailable = computed(
  () =>
    !!props.preflight &&
    (!props.preflight.positions_available ||
      !props.preflight.orders_available ||
      !props.preflight.protective_available ||
      !props.preflight.pending_available),
);
const retainedHint = computed(() =>
  props.preflight ? switchRetainedText(props.preflight) : null,
);
const retained = computed(() =>
  props.preflight ? retainedAfterSwitch(props.preflight) : false,
);
/** 容量结论由后端预检给出。 */
const capacityText = computed(() => {
  const p = props.preflight;
  if (!p) return null;
  const projected = p.projected_md_sessions ?? "—";
  return `切换后预计占用 ${projected} 个账号行情会话：${p.capacity_ok ? "容量充足" : "容量不足"}`;
});
const currentName = computed(() => {
  const id = props.preflight?.current_account_id ?? null;
  if (id === null) return "无激活账号";
  // V18：界面不暴露内部账号 ID；找不到名称时给可操作的兜底文案。
  return props.accounts.find((item) => item.id === id)?.name || "未知账号（请刷新后重试）";
});

function requestClose(): void {
  emit("close");
  emit("update:show", false);
}

function onConfirm(stopInstances: boolean): void {
  emit("confirm", stopInstances);
}
</script>

<template>
  <n-modal
    :show="show"
    preset="card"
    title="切换交易账号"
    style="width: var(--modal-w-md); max-width: var(--modal-viewport-cap)"
    data-testid="account-switch-modal"
    @update:show="(value: boolean) => (value ? emit('update:show', true) : requestClose())"
  >
    <n-space vertical :size="12">
      <n-alert
        v-if="error"
        key="switch-error"
        type="error"
        :bordered="false"
        data-testid="account-switch-error"
      >
        {{ error }}
      </n-alert>
      <n-alert
        v-if="block"
        key="switch-blocked"
        type="error"
        :bordered="false"
        data-testid="account-switch-blocked"
      >
        <b>{{ block.title }}</b>
        <div style="margin-top: 4px">{{ block.hint }}</div>
      </n-alert>
      <span key="switch-context">
        即将从 <b>{{ currentName }}</b> 切换到
        <b>{{ target?.name }}</b>。切换后，新订单与新策略实例默认使用目标账号；旧账号不会被强制断开。
      </span>
      <n-alert
        key="switch-policy"
        type="info"
        :bordered="false"
        data-testid="account-switch-policy"
      >
        切换只影响新订单默认账号：旧账号有敞口时继续在线保护；旧账号未执行的 OPEN 待执行信号会被取消，CLOSE 减仓信号与保护单保留。
      </n-alert>
      <span
        v-if="capacityText"
        key="switch-capacity"
        class="dim"
        data-testid="account-switch-capacity"
      >
        {{ capacityText }}
      </span>
      <n-alert
        v-if="activeCount > 0"
        key="switch-active-instances"
        type="warning"
        :bordered="false"
        data-testid="account-switch-active-instances"
      >
        有 {{ activeCount }} 个策略实例正在运行。切换后旧实例将转入保护执行（DRAINING）：不再产生新开仓，未执行的 OPEN 待执行信号会被取消；CLOSE 减仓信号与保护单继续执行。之后需在新账号手动启动新实例。
      </n-alert>
      <n-alert
        v-if="positions > 0 || orders > 0 || protective > 0 || pending > 0"
        key="switch-old-account-data"
        type="warning"
        :bordered="false"
        data-testid="account-switch-old-account-data"
      >
        旧账号仍有 {{ positions }} 个持仓 / {{ orders }} 个挂单<template
          v-if="protective > 0"
        > / {{ protective }} 个保护单</template><template v-if="pending > 0">
          / {{ pending }} 个待执行减仓信号</template>；不会迁移到新账号，切换后由旧账号继续在线保护（减仓、撤单、对账），无需切回旧账号自行处理。
      </n-alert>
      <n-alert
        v-if="retainedHint"
        key="switch-retained"
        :type="retained ? 'warning' : 'info'"
        :bordered="false"
        data-testid="account-switch-retained"
      >
        {{ retainedHint }}
      </n-alert>
      <n-alert
        v-if="dataUnavailable"
        key="switch-data-unavailable"
        type="warning"
        :bordered="false"
        data-testid="account-switch-data-unavailable"
      >
        无法确认旧账号持仓/挂单，请自行核对；保护单与待执行信号也可能存在。
      </n-alert>
    </n-space>
    <template #footer>
      <n-space justify="end">
        <n-button
          v-if="block"
          key="blocked-close"
          size="small"
          type="primary"
          data-testid="account-switch-blocked-close"
          @click="requestClose"
        >
          知道了
        </n-button>
        <template v-else>
          <n-button
            key="cancel"
            size="small"
            data-testid="account-switch-cancel"
            @click="requestClose"
          >
            取消
          </n-button>
          <n-button
            v-if="activeCount > 0"
            key="drain-instances"
            size="small"
            type="warning"
            :loading="switching"
            data-testid="account-switch-stop-instances"
            @click="onConfirm(true)"
          >
            让实例转入保护并切换
          </n-button>
          <n-button
            v-else
            key="confirm"
            size="small"
            type="primary"
            :loading="switching"
            data-testid="account-switch-confirm"
            @click="onConfirm(false)"
          >
            仍要切换
          </n-button>
        </template>
      </n-space>
    </template>
  </n-modal>
</template>

<style scoped>
.dim {
  color: #888;
  font-size: 12px;
}
</style>
