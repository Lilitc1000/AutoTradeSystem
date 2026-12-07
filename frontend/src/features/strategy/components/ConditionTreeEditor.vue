<script setup lang="ts">
/** B8-D 条件树编辑器（递归 AND/OR/NOT/CMP）：无画布、无拖拽、无连线。
 *
 *  - 组头切换「满足全部 / 满足任一」；「非」把整组包成 NOT；
 *  - 条件行：操作数 / 运算符 / 操作数 / 非 / 删除，子组按层级缩进；
 *  - 根为单个 CMP 时自动包成 AND 组（语义等价），保证根条件可编辑；
 *  - 子行的字段/运算数编辑只替换对应 child，不能回写根组；
 *  - 前端只构造结构，求值以后端为准；深度/节点数只做可判定提示；
 *  - 禁止字符串表达式、函数调用、JSON 文本域。
 */
import { computed, onMounted, watch } from "vue";
import { NButton, NInput, NInputNumber, NSelect, NSpace, NSwitch } from "naive-ui";
import {
  BAR_FIELD_LABEL,
  CMP_LABEL,
  INDICATOR_SPECS,
  POSITION_FIELD_LABEL,
  TIMEFRAMES,
  TIMEFRAME_LABEL,
  defaultIndicatorParams,
  ensureGroupRoot,
  indicatorParamDefault,
  makeBarOperand,
  makeCmp,
  makeGroup,
  type CmpOp,
  type ConditionNode,
  type OperandDraft,
  type OperandKind,
} from "../../../lib/strategy_ir";

const props = withDefaults(
  defineProps<{
    modelValue: ConditionNode;
    depth?: number;
    maxDepth?: number;
    tfOptions?: string[];
  }>(),
  { depth: 1, maxDepth: 4, tfOptions: () => [...TIMEFRAMES] },
);

const emit = defineEmits<{ "update:modelValue": [value: ConditionNode] }>();

const CMP_OPTIONS = (Object.keys(CMP_LABEL) as CmpOp[]).map((value) => ({
  label: CMP_LABEL[value],
  value,
}));
const FIELD_OPTIONS = Object.entries(BAR_FIELD_LABEL).map(([value, label]) => ({ label, value }));
const POSITION_OPTIONS = Object.entries(POSITION_FIELD_LABEL).map(([value, label]) => ({
  label,
  value,
}));
const INDICATOR_OPTIONS = INDICATOR_SPECS.map((item) => ({ label: item.label, value: item.value }));
const OPERAND_KIND_OPTIONS: { label: string; value: OperandKind }[] = [
  { label: "行情字段", value: "BAR_FIELD" },
  { label: "指标", value: "INDICATOR" },
  { label: "数值", value: "CONST" },
  { label: "持仓", value: "POSITION" },
];

function _collectTfs(node: ConditionNode, out: Set<string>): void {
  if (node.kind === "cmp") {
    for (const operand of [node.left, node.right]) {
      if ((operand.kind === "BAR_FIELD" || operand.kind === "INDICATOR") && operand.tf) {
        out.add(operand.tf);
      }
    }
    return;
  }
  for (const child of node.children) _collectTfs(child, out);
}

/** 周期下拉 = 向导允许的周期 + 当前树引用周期，避免外部周期变更后 select 空白。 */
const tfSelectOptions = computed(() => {
  const values = new Set<string>(props.tfOptions.length ? props.tfOptions : TIMEFRAMES);
  _collectTfs(props.modelValue, values);
  const order = (tf: string) => (TIMEFRAMES as string[]).indexOf(tf);
  return [...values]
    .sort((a, b) => {
      const aIndex = order(a);
      const bIndex = order(b);
      if (aIndex === -1 && bIndex === -1) return a.localeCompare(b);
      if (aIndex === -1) return 1;
      if (bIndex === -1) return -1;
      return aIndex - bIndex;
    })
    .map((value) => ({
      label: TIMEFRAME_LABEL[value as keyof typeof TIMEFRAME_LABEL] ?? value,
      value,
    }));
});

function patch(next: Partial<ConditionNode>) {
  emit("update:modelValue", { ...props.modelValue, ...next });
}

function replaceChild(index: number, child: ConditionNode) {
  const children = props.modelValue.children.map((item, idx) => (idx === index ? child : item));
  patch({ children });
}

function removeChild(index: number) {
  patch({ children: props.modelValue.children.filter((_, idx) => idx !== index) });
}

function addCmp() {
  patch({ children: [...props.modelValue.children, makeCmp()] });
}

function addGroup() {
  patch({ children: [...props.modelValue.children, makeGroup("AND")] });
}

function patchChild(index: number, next: Partial<ConditionNode>) {
  const child = props.modelValue.children[index];
  if (!child) return;
  replaceChild(index, { ...child, ...next });
}

function setChildOperand(index: number, side: "left" | "right", next: OperandDraft) {
  patchChild(index, { [side]: next } as Partial<ConditionNode>);
}

function _operandAfterKind(base: OperandDraft, kind: OperandKind): OperandDraft {
  if (kind === "BAR_FIELD") {
    return makeBarOperand(base.tf || props.tfOptions[0] || "15m");
  }
  if (kind === "INDICATOR") {
    return {
      ...base,
      kind,
      name: base.name || "sma",
      params: defaultIndicatorParams(base.name || "sma"),
    };
  }
  if (kind === "CONST") return { ...base, kind, value: base.value || "0" };
  if (kind === "POSITION") {
    return { ...base, kind, positionField: base.positionField || "quantity" };
  }
  return { ...base, kind, name: base.name || "" };
}

function onChildOperandKind(index: number, side: "left" | "right", kind: OperandKind) {
  const child = props.modelValue.children[index];
  if (!child) return;
  setChildOperand(index, side, _operandAfterKind(child[side], kind));
}

function onChildIndicator(index: number, side: "left" | "right", name: string) {
  const child = props.modelValue.children[index];
  if (!child) return;
  setChildOperand(index, side, {
    ...child[side],
    kind: "INDICATOR",
    name,
    params: defaultIndicatorParams(name),
  });
}

function setChildParam(
  index: number,
  side: "left" | "right",
  key: string,
  value: string | number | null,
) {
  const child = props.modelValue.children[index];
  if (!child) return;
  const params = { ...child[side].params };
  if (value === null || value === "") delete params[key];
  else params[key] = value;
  setChildOperand(index, side, { ...child[side], params });
}

function setChildCmp(index: number, value: CmpOp) {
  patchChild(index, { cmp: value });
}

function indicatorSpec(name: string) {
  return INDICATOR_SPECS.find((item) => item.value === name) ?? INDICATOR_SPECS[0];
}

/** 编辑框显示实际生效值：缺失参数用指标默认值，与预览/IR 保持一致。 */
function paramValue(operand: OperandDraft, key: string): number {
  const fallback = Number(indicatorParamDefault(operand.name, key));
  const raw = operand.params[key];
  const value = raw === undefined || raw === null || raw === "" ? fallback : Number(raw);
  if (!Number.isFinite(value) || value <= 0) return Number.isFinite(fallback) ? fallback : 1;
  return value;
}

function paramLabel(key: string): string {
  const labels: Record<string, string> = {
    period: "参数周期",
    fast: "快线",
    slow: "慢线",
    signal: "信号",
    std: "标准差",
    band: "轨道",
  };
  return labels[key] ?? key;
}

function operandKindLabel(kind: OperandKind): string {
  return OPERAND_KIND_OPTIONS.find((item) => item.value === kind)?.label ?? kind;
}

/** 根为单个 CMP 时统一包成 AND 组，否则根行会退化成只读展示。 */
function _ensureGroupRoot() {
  if (props.modelValue.kind === "cmp") {
    emit("update:modelValue", ensureGroupRoot(props.modelValue));
  }
}

onMounted(_ensureGroupRoot);
watch(() => props.modelValue.kind, _ensureGroupRoot);
</script>

<template>
  <div class="condition-node" :class="{ 'is-cmp': modelValue.kind === 'cmp' }">
    <template v-if="modelValue.kind === 'group'">
      <div class="group-head">
        <n-select
          :value="modelValue.op"
          :options="[
            { label: '满足全部（AND）', value: 'AND' },
            { label: '满足任一（OR）', value: 'OR' },
          ]"
          size="tiny"
          class="op-select"
          :disabled="depth === 1 && modelValue.children.length <= 1"
          @update:value="(value: string) => patch({ op: value === 'OR' ? 'OR' : 'AND' })"
        />
        <label class="negate">
          <n-switch
            :value="modelValue.negate"
            size="small"
            @update:value="(value: boolean) => patch({ negate: value })"
          />
          <span>非</span>
        </label>
        <span class="node-hint">第 {{ depth }} 层</span>
        <n-space :size="4">
          <n-button size="tiny" tertiary @click="addCmp">添加条件</n-button>
          <n-button size="tiny" tertiary :disabled="depth >= maxDepth" @click="addGroup">
            添加子组
          </n-button>
        </n-space>
      </div>

      <div v-if="modelValue.children.length === 0" class="empty-group">条件组不能为空</div>
      <div class="children">
        <div v-for="(child, index) in modelValue.children" :key="child.id" class="child">
          <div v-if="child.kind === 'group'" class="child-group">
            <condition-tree-editor
              :model-value="child"
              :depth="depth + 1"
              :max-depth="maxDepth"
              :tf-options="tfOptions"
              @update:model-value="(next: ConditionNode) => replaceChild(index, next)"
            />
            <n-button size="tiny" text type="error" class="remove-group" @click="removeChild(index)">
              移除子组
            </n-button>
          </div>

          <div v-else class="cmp-row">
            <n-select
              :value="child.left.kind"
              :options="OPERAND_KIND_OPTIONS"
              size="tiny"
              class="kind-select"
              @update:value="(value: OperandKind) => onChildOperandKind(index, 'left', value)"
            />
            <template v-if="child.left.kind === 'BAR_FIELD'">
              <n-select
                :value="child.left.field"
                :options="FIELD_OPTIONS"
                size="tiny"
                class="field-select"
                @update:value="(value: string) => setChildOperand(index, 'left', { ...child.left, field: value })"
              />
            </template>
            <template v-else-if="child.left.kind === 'INDICATOR'">
              <n-select
                :value="child.left.name"
                :options="INDICATOR_OPTIONS"
                size="tiny"
                class="indicator-select"
                @update:value="(value: string) => onChildIndicator(index, 'left', value)"
              />
              <span
                v-for="key in indicatorSpec(child.left.name).params.filter((item) => item !== 'band')"
                :key="key"
                class="param-field"
              >
                <span class="param-label">{{ paramLabel(key) }}</span>
                <n-input-number
                  :value="paramValue(child.left, key)"
                  size="tiny"
                  class="param-input"
                  :min="1"
                  @update:value="(value: number | null) => setChildParam(index, 'left', key, value)"
                />
              </span>
              <n-select
                v-if="child.left.name === 'boll'"
                :value="String(child.left.params.band ?? 'middle')"
                :options="[
                  { label: '上轨', value: 'upper' },
                  { label: '中轨', value: 'middle' },
                  { label: '下轨', value: 'lower' },
                ]"
                size="tiny"
                class="field-select"
                @update:value="(value: string) => setChildParam(index, 'left', 'band', value)"
              />
            </template>
            <n-input
              v-else-if="child.left.kind === 'CONST'"
              :value="child.left.value"
              size="tiny"
              class="value-input"
              placeholder="数值"
              @update:value="(value: string) => setChildOperand(index, 'left', { ...child.left, value })"
            />
            <n-select
              v-else-if="child.left.kind === 'POSITION'"
              :value="child.left.positionField"
              :options="POSITION_OPTIONS"
              size="tiny"
              class="field-select"
              @update:value="(value: string) => setChildOperand(index, 'left', { ...child.left, positionField: value })"
            />
            <n-input
              v-else
              :value="child.left.name"
              size="tiny"
              class="value-input"
              placeholder="参数名"
              @update:value="(value: string) => setChildOperand(index, 'left', { ...child.left, name: value })"
            />
            <n-select
              v-if="child.left.kind === 'BAR_FIELD' || child.left.kind === 'INDICATOR'"
              :value="child.left.tf"
              :options="tfSelectOptions"
              size="tiny"
              class="tf-select"
              @update:value="(value: string) => setChildOperand(index, 'left', { ...child.left, tf: value })"
            />

            <n-select
              :value="child.cmp"
              :options="CMP_OPTIONS"
              size="tiny"
              class="cmp-select"
              @update:value="(value: CmpOp) => setChildCmp(index, value)"
            />

            <n-select
              :value="child.right.kind"
              :options="OPERAND_KIND_OPTIONS"
              size="tiny"
              class="kind-select"
              @update:value="(value: OperandKind) => onChildOperandKind(index, 'right', value)"
            />
            <template v-if="child.right.kind === 'BAR_FIELD'">
              <n-select
                :value="child.right.field"
                :options="FIELD_OPTIONS"
                size="tiny"
                class="field-select"
                @update:value="(value: string) => setChildOperand(index, 'right', { ...child.right, field: value })"
              />
            </template>
            <template v-else-if="child.right.kind === 'INDICATOR'">
              <n-select
                :value="child.right.name"
                :options="INDICATOR_OPTIONS"
                size="tiny"
                class="indicator-select"
                @update:value="(value: string) => onChildIndicator(index, 'right', value)"
              />
              <span
                v-for="key in indicatorSpec(child.right.name).params.filter((item) => item !== 'band')"
                :key="key"
                class="param-field"
              >
                <span class="param-label">{{ paramLabel(key) }}</span>
                <n-input-number
                  :value="paramValue(child.right, key)"
                  size="tiny"
                  class="param-input"
                  :min="1"
                  @update:value="(value: number | null) => setChildParam(index, 'right', key, value)"
                />
              </span>
              <n-select
                v-if="child.right.name === 'boll'"
                :value="String(child.right.params.band ?? 'middle')"
                :options="[
                  { label: '上轨', value: 'upper' },
                  { label: '中轨', value: 'middle' },
                  { label: '下轨', value: 'lower' },
                ]"
                size="tiny"
                class="field-select"
                @update:value="(value: string) => setChildParam(index, 'right', 'band', value)"
              />
            </template>
            <n-input
              v-else-if="child.right.kind === 'CONST'"
              :value="child.right.value"
              size="tiny"
              class="value-input"
              placeholder="数值"
              @update:value="(value: string) => setChildOperand(index, 'right', { ...child.right, value })"
            />
            <n-select
              v-else-if="child.right.kind === 'POSITION'"
              :value="child.right.positionField"
              :options="POSITION_OPTIONS"
              size="tiny"
              class="field-select"
              @update:value="(value: string) => setChildOperand(index, 'right', { ...child.right, positionField: value })"
            />
            <n-input
              v-else
              :value="child.right.name"
              size="tiny"
              class="value-input"
              placeholder="参数名"
              @update:value="(value: string) => setChildOperand(index, 'right', { ...child.right, name: value })"
            />
            <n-select
              v-if="child.right.kind === 'BAR_FIELD' || child.right.kind === 'INDICATOR'"
              :value="child.right.tf"
              :options="tfSelectOptions"
              size="tiny"
              class="tf-select"
              @update:value="(value: string) => setChildOperand(index, 'right', { ...child.right, tf: value })"
            />

            <label class="negate">
              <n-switch
                :value="child.negate"
                size="small"
                @update:value="(value: boolean) => replaceChild(index, { ...child, negate: value })"
              />
              <span>非</span>
            </label>
            <n-button
              size="tiny"
              text
              type="error"
              data-testid="condition-remove"
              @click="removeChild(index)"
            >
              删除
            </n-button>
          </div>
        </div>
      </div>
    </template>

    <div v-else class="cmp-row single">
      <span class="single-hint">{{ operandKindLabel(modelValue.left.kind) }}</span>
      <n-input
        :value="modelValue.left.kind === 'BAR_FIELD' ? modelValue.left.field : modelValue.left.name"
        size="tiny"
        readonly
        class="value-input"
      />
    </div>
  </div>
</template>

<style scoped>
.condition-node {
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 8px;
  background: var(--bg-surface-2);
}
.condition-node.is-cmp {
  background: transparent;
}
.group-head {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  margin-bottom: 6px;
}
.op-select {
  width: 150px;
}
.node-hint {
  font-size: 11px;
  color: var(--text-tertiary);
}
.negate {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 12px;
  color: var(--text-secondary);
}
.children {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.child {
  min-width: 0;
}
.child-group {
  position: relative;
  padding-left: 14px;
  border-left: 2px solid var(--border-strong);
}
.remove-group {
  margin: 2px 0 0 14px;
}
.cmp-row {
  display: flex;
  align-items: center;
  gap: 4px;
  flex-wrap: wrap;
  padding: 4px 0;
}
.kind-select {
  width: 88px;
}
.field-select {
  width: 92px;
}
.indicator-select {
  width: 120px;
}
.tf-select {
  width: 96px;
}
.cmp-select {
  width: 92px;
}
.value-input {
  width: 96px;
}
.param-field {
  display: inline-flex;
  align-items: center;
  gap: 3px;
}
.param-label {
  font-size: 11px;
  color: var(--text-tertiary);
  white-space: nowrap;
}
.param-input {
  width: 76px;
}
.empty-group {
  padding: 6px 8px;
  border: 1px dashed var(--border);
  border-radius: 6px;
  font-size: 12px;
  color: var(--text-tertiary);
}
.single {
  color: var(--text-secondary);
}
.single-hint {
  font-size: 12px;
}
@media (max-width: 760px) {
  .kind-select,
  .field-select,
  .indicator-select,
  .tf-select,
  .cmp-select,
  .value-input,
  .param-input {
    width: 100%;
  }
  .cmp-row {
    flex-direction: column;
    align-items: stretch;
  }
}
</style>
