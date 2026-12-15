<script setup lang="ts">
/** K 线指标参数浮层（自绘——n-modal 在本组件多根结构下未 teleport，会渲染到页面上）。
 *
 *  只负责草稿解析与保存事件；参数持久化（localStorage + 服务端）与重画由父组件完成。
 */
import { reactive, watch } from "vue";
import { NButton, NInput } from "naive-ui";
import { DEFAULT_PARAMS, PARAM_FIELDS, type IndicatorParams } from "../../lib/indicatorParams";

const props = defineProps<{
  show: boolean;
  params: IndicatorParams;
}>();

const emit = defineEmits<{
  "update:show": [value: boolean];
  save: [params: IndicatorParams];
  reset: [];
}>();

const draft = reactive<Record<string, string>>({});

function seed(): void {
  const p = props.params;
  draft.MA = p.MA.join(",");
  draft.EMA = p.EMA.join(",");
  draft.BOLL = p.BOLL.join(",");
  draft.MACD = p.MACD.join(",");
  draft.KDJ = p.KDJ.join(",");
  draft.RSI = p.RSI.join(",");
}

watch(
  () => [props.show, props.params] as const,
  ([show]) => {
    if (show) seed();
  },
  { immediate: true },
);

function parseList(text: string, fallback: number[]): number[] {
  const nums = text
    .split(/[,，\s]+/)
    .map((s) => Number(s.trim()))
    .filter((n) => Number.isFinite(n) && n >= 2 && n <= 250);
  return nums.length > 0 ? nums : fallback;
}

function parsePair(text: string, fallback: [number, number]): [number, number] {
  const nums = text
    .split(/[,，\s]+/)
    .map((s) => Number(s.trim()))
    .filter((n) => Number.isFinite(n));
  if (nums.length < 2) return fallback;
  return [nums[0], nums[1]];
}

function parseTriple(text: string, fallback: [number, number, number]): [number, number, number] {
  const nums = text
    .split(/[,，\s]+/)
    .map((s) => Number(s.trim()))
    .filter((n) => Number.isFinite(n));
  if (nums.length < 3) return fallback;
  return [nums[0], nums[1], nums[2]];
}

function doSave(): void {
  const next: IndicatorParams = {
    MA: parseList(draft.MA, DEFAULT_PARAMS.MA),
    EMA: parseList(draft.EMA, DEFAULT_PARAMS.EMA),
    BOLL: parsePair(draft.BOLL, DEFAULT_PARAMS.BOLL),
    MACD: parseTriple(draft.MACD, DEFAULT_PARAMS.MACD),
    KDJ: parseTriple(draft.KDJ, DEFAULT_PARAMS.KDJ),
    RSI: parseList(draft.RSI, DEFAULT_PARAMS.RSI),
  };
  emit("save", next);
}

function requestClose(): void {
  emit("update:show", false);
}
</script>

<template>
  <div v-if="show" class="param-mask" @click.self="requestClose">
    <div class="param-dialog">
      <div class="param-title">指标参数设置</div>
      <div class="param-form">
        <div v-for="f in PARAM_FIELDS" :key="f.key" class="param-row">
          <label class="param-label">{{ f.label }}</label>
          <n-input v-model:value="draft[f.key]" size="small" :placeholder="f.hint" />
        </div>
      </div>
      <div class="param-footer">
        <n-button size="small" @click="emit('reset')">恢复默认</n-button>
        <div class="param-actions">
          <n-button size="small" @click="requestClose">取消</n-button>
          <n-button size="small" type="primary" @click="doSave">保存</n-button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.param-mask {
  position: fixed;
  inset: 0;
  z-index: 2000;
  display: flex;
  align-items: center;
  justify-content: center;
  background: rgba(0, 0, 0, 0.45);
}
.param-dialog {
  width: 460px;
  max-width: 92vw;
  padding: 16px 18px;
  border-radius: 8px;
  background: var(--n-color, #1a2029);
  color: var(--n-text-color, #c8cdd5);
  border: 1px solid var(--n-border-color, #2a3441);
  box-shadow: 0 8px 32px rgba(0, 0, 0, 0.4);
}
.param-title {
  font-size: 15px;
  font-weight: 600;
  margin-bottom: 12px;
}
.param-footer {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-top: 14px;
}
.param-actions {
  display: flex;
  gap: 8px;
}
.param-form {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.param-row {
  display: flex;
  align-items: center;
  gap: 10px;
}
.param-label {
  flex: 0 0 150px;
  font-size: 12px;
  color: var(--n-text-color, #8a8f99);
}
</style>
