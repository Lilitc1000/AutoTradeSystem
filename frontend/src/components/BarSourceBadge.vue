<script setup lang="ts">
/** K 线 bar 来源/完整性徽标（CTP-E）：CTP / TQ / TQ 回退 / 不完整 / 历史。
 *
 *  与 QuoteSourceBadge 区分：那个描述实时行情快照来源，这里描述单根 K 线
 *  的 canonical source；两者不得互相替代。徽标只做展示，缺失来源时显示
 *  「历史」而不是猜测实时来源。样式/语义与 QuoteSourceBadge 保持一致。
 */
import { computed } from "vue";
import { NTag } from "naive-ui";
import type { BarRow } from "../api/market";
import { barSourceDisplay } from "../lib/bar_source";

const props = withDefaults(
  defineProps<{
    row?: BarRow | null;
    /** 账号实际行情环境：LIVE 下 TQ 必须标「TQ 回退」。 */
    environment?: string | null;
    interval?: string;
    /** 紧凑模式：只显示标签，不显示说明。 */
    compact?: boolean;
  }>(),
  { row: null, environment: null, interval: "day", compact: false },
);

const display = computed(() =>
  barSourceDisplay(props.row, {
    environment: props.environment,
    interval: props.interval,
  }),
);
</script>

<template>
  <span class="bar-source-badge" data-testid="bar-source-badge">
    <n-tag
      size="tiny"
      :bordered="false"
      :type="display.type"
      :title="display.note ?? undefined"
      data-testid="bar-source-tag"
    >
      {{ display.label }}
    </n-tag>
    <span
      v-if="!compact && display.note"
      class="bs-note"
      :class="{ 'bs-note-warn': display.warn }"
      :title="display.note"
      data-testid="bar-source-note"
    >
      {{ display.note }}
    </span>
  </span>
</template>

<style scoped>
.bar-source-badge {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}
.bs-note {
  font-size: 11px;
  color: var(--text-tertiary);
}
.bs-note-warn {
  color: var(--warn);
}
</style>
