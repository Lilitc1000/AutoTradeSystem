<script setup lang="ts">
/** K 线副图工具条：副图指标单选（可清空）与数值。
 *
 *  工具条位于图表区域之下（不遮挡绘图区）；数值只算当前可视窗口。
 */
import { NSelect } from "naive-ui";
import KLineParamButton from "./KLineParamButton.vue";

const stack = defineModel<string>("stack", { required: true });
defineProps<{
  stackOptions: { label: string; value: string }[];
  stackValues: { label: string; value: string }[];
}>();

const emit = defineEmits<{ "open-params": [] }>();
</script>

<template>
  <div class="kline-toolbar kline-subtoolbar">
    <n-select
      v-model:value="stack"
      :options="stackOptions"
      size="tiny"
      placeholder="无副图"
      class="kline-select"
      style="width: 110px"
    />
    <KLineParamButton @click="emit('open-params')" />
    <div class="kline-values num">
      <span v-if="!stack" class="text-tertiary" style="font-size: 12px">未选择副图指标</span>
      <span v-for="v in stackValues" :key="v.label" class="kline-value">
        <i class="kline-value-label">{{ v.label }}</i>{{ v.value }}
      </span>
    </div>
  </div>
</template>

<style scoped>
.kline-toolbar {
  display: flex;
  align-items: center;
  gap: 10px;
  min-height: 26px;
  flex-wrap: wrap;
}
.kline-values {
  display: flex;
  gap: 12px;
  font-size: 12px;
  color: var(--text-primary);
  flex-wrap: wrap;
}
.kline-value-label {
  font-style: normal;
  color: var(--text-tertiary);
  margin-right: 4px;
  font-size: 11px;
}
</style>
