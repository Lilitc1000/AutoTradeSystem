<script setup lang="ts">
/** 换月标记标签（设计 §14.4）：保护单/策略/持仓共用。
 *
 *  - 有 planId 时整块可点击，跳到 `/rolls?plan_id=...` 自动打开计划详情；
 *  - 无 planId（如 retained 提示/外部保护单）只作静态提示，不伪造链接；
 *  - 文案/颜色由 `lib/roll_marks` 统一，页面不要自造换月文案。
 */
import { computed } from "vue";
import { NTag } from "naive-ui";
import { ROLL_MARK_LABELS, rollTagType, rollsPath, type RollMarkKind } from "../lib/roll_marks";

const props = defineProps<{
  kind: RollMarkKind;
  /** 覆盖默认文案（如保护单固定“换月迁移中”、已迁移带新合约）。 */
  label?: string | null;
  planId?: string | null;
  testId?: string;
}>();

const text = computed(() => props.label ?? ROLL_MARK_LABELS[props.kind]);
const type = computed(() => rollTagType(props.kind));
const to = computed(() => (props.planId ? rollsPath(props.planId) : null));
</script>

<template>
  <router-link
    v-if="to"
    :to="to"
    class="roll-plan-tag-link"
    :title="`查看换月计划 ${planId}`"
    @click.stop
  >
    <n-tag size="small" :bordered="false" :type="type" :data-testid="testId">{{ text }}</n-tag>
  </router-link>
  <n-tag v-else size="small" :bordered="false" :type="type" :data-testid="testId">{{ text }}</n-tag>
</template>

<style scoped>
.roll-plan-tag-link {
  display: inline-flex;
  text-decoration: none;
  vertical-align: middle;
}
.roll-plan-tag-link:hover {
  filter: brightness(1.08);
}
</style>
