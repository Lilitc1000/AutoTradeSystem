<script setup lang="ts">
/** 行情来源/质量徽标（F80-C2 §9.2）：CTP 实盘 / CTP 仿真 / TQ 仿真 / TQ 研究 /
 *  行情不可用 / 已收盘 / 已过期；不可用/过期时附原因文案。
 *
 *  与 SourceBadge.vue 区分：那个是交易数据（持仓/资金）来源，这个是行情快照来源。
 *  徽标只做展示，不改变任何数据；环境/LIVE-SIM 由文案承载，quality 异常时以异常为准。
 *  `closed`（已收盘）保留价格/涨跌幅展示，但绝不标注实时/可执行。 */
import { computed } from "vue";
import { NTag } from "naive-ui";
import type { QuoteSnapshot } from "../api/market";
import {
  quoteDisplayQuality,
  quoteReasonText,
  quoteSourceBadge,
  type ChangeFields,
} from "../lib/quote";

const props = withDefaults(
  defineProps<{
    quote?: (ChangeFields & Partial<QuoteSnapshot>) | null;
    /** 紧凑模式（列表卡片）：只用 mini 标签，不显示原因文本 */
    compact?: boolean;
    /** 无快照时的文案（例如「无实时行情」） */
    emptyLabel?: string;
  }>(),
  { quote: null, compact: false, emptyLabel: "" },
);

const badge = computed(() => quoteSourceBadge(props.quote));
const quality = computed(() => quoteDisplayQuality(props.quote));
/** 展示质量与徽标状态不一致时单独提示（例如可执行快照经时间降级为延迟）。 */
const qualityNote = computed<string | null>(() => {
  if (!props.quote) return props.emptyLabel || null;
  if (quality.value === "unavailable") {
    return quoteReasonText(props.quote.quote_unavailable_reason) ?? "无实时行情";
  }
  if (quality.value === "stale") return "快照已过期，非实时行情";
  if (quality.value === "closed") return "已收盘，展示最近一次行情";
  if (quality.value === "display_only") return "延迟展示，未达实时时效";
  if (quality.value === "research_only") return "研究数据，不可执行";
  return null;
});
</script>

<template>
  <span class="quote-source-badge" data-testid="quote-source-badge">
    <n-tag size="tiny" :bordered="false" :type="badge.type" data-testid="quote-source-tag">
      {{ badge.label }}
    </n-tag>
    <span
      v-if="!compact && qualityNote"
      class="qs-note"
      :class="{ 'qs-note-warn': quality === 'stale' || quality === 'unavailable' }"
      data-testid="quote-source-note"
    >
      {{ qualityNote }}
    </span>
  </span>
</template>

<style scoped>
.quote-source-badge {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}
.qs-note {
  font-size: 11px;
  color: var(--text-tertiary);
}
.qs-note-warn {
  color: var(--warn);
}
</style>
