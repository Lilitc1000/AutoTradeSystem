<script setup lang="ts">
/** 交易数据来源徽标：BROKER/SETTLEMENT/LOCAL + 快照时间 + 陈旧提示。
 *  持仓、资金、可平量共用，避免各页面各自解释来源。 */
import { computed } from "vue";
import { NTag } from "naive-ui";
import { SNAPSHOT_STALE_MS, isSnapshotStale, snapshotTimeLabel } from "../lib/freshness";

const props = defineProps<{
  source?: "LOCAL" | "BROKER" | "SETTLEMENT" | null;
  checkedAt?: string | null;
  /** BROKER 时的业务名称（持仓快照/资金快照） */
  brokerLabel?: string;
  /** LOCAL 时的业务名称（本地投影/本地估算） */
  localLabel?: string;
  /** SETTLEMENT 时的业务名称（最后结算单） */
  settlementLabel?: string;
  /** 数据获取失败：即使来源是 BROKER 也提示可能过期 */
  failed?: boolean;
}>();

const isBroker = computed(() => props.source === "BROKER");
const isSettlement = computed(() => props.source === "SETTLEMENT");
const stale = computed(
  () => (isBroker.value || isSettlement.value) && (props.failed || isSnapshotStale(props.checkedAt)),
);
const label = computed(() =>
  isSettlement.value
    ? (props.settlementLabel ?? "最后结算单")
    : isBroker.value
      ? (props.brokerLabel ?? "CTP 柜台")
      : (props.localLabel ?? "本地投影"),
);
</script>

<template>
  <span class="source-badge">
    <n-tag
      size="tiny"
      :bordered="false"
      :type="isBroker || isSettlement ? (stale ? 'warning' : 'success') : 'warning'"
    >
      {{ label }}
    </n-tag>
    <span v-if="isBroker" class="source-time num" :title="`快照时间：${checkedAt ?? '未知'}`">
      {{ snapshotTimeLabel(checkedAt) }}
    </span>
    <span v-if="failed" class="source-stale">刷新失败，展示的可能是上次数据</span>
    <span v-else-if="isSettlement" class="source-stale">历史结算单，非实时资金</span>
    <span v-else-if="stale" class="source-stale">
      快照超过 {{ SNAPSHOT_STALE_MS / 60000 }} 分钟或时间缺失，可能已过期
    </span>
    <span v-else-if="!isBroker" class="source-stale">非柜台权威</span>
  </span>
</template>

<style scoped>
.source-badge {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}
.source-time {
  font-size: 11px;
  color: var(--text-secondary);
}
.source-stale {
  font-size: 11px;
  color: var(--warn);
}
</style>
