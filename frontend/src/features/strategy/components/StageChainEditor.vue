<script setup lang="ts">
/** B8-D 阶段链编辑器：纵向线性阶段卡，无画布/拖拽/连线/并行分支。
 *
 *  - 每个阶段：阶段名 / 动作 / 冷却 / 进入条件（条件树）；
 *  - 不提供「有效期」字段：intent 只活到下一根执行周期开盘（B8 delta #3）；
 *  - 多阶段校验规则（第 1 段观察、中间不平仓、末段不开仓）由 lib 统一校验，
 *    这里只限制动作下拉；添加/移动/删除后按位置校正动作并提示，避免下拉空白；
 *  - 阶段只是用户可见 phase 链，运行时状态机由 `lib/strategy_ir` 编译。
 */
import { ref, watch } from "vue";
import { NButton, NCard, NInput, NInputNumber, NSelect, NSpace } from "naive-ui";
import ConditionTreeEditor from "./ConditionTreeEditor.vue";
import {
  MAX_STAGES,
  STAGE_ACTION_LABEL,
  conditionText,
  makeBarOperand,
  makeCmp,
  makeGroup,
  makeIndicatorOperand,
  normalizeStageActions,
  type ConditionNode,
  type StageAction,
  type StageDraft,
} from "../../../lib/strategy_ir";

const props = withDefaults(
  defineProps<{
    modelValue: StageDraft[];
    multi?: boolean;
    tfOptions?: string[];
    /** 向导字段级错误（field=stage-<id>）；就近显示在对应阶段卡内。 */
    issues?: { field: string; message: string }[];
  }>(),
  { multi: false, tfOptions: () => [], issues: () => [] },
);

const emit = defineEmits<{ "update:modelValue": [value: StageDraft[]] }>();

const ACTION_OPTIONS = (Object.keys(STAGE_ACTION_LABEL) as StageAction[]).map((value) => ({
  label: STAGE_ACTION_LABEL[value],
  value,
}));

const CLOSE_ACTIONS: StageAction[] = ["CLOSE_LONG", "CLOSE_SHORT", "CLOSE"];
const OPEN_ACTIONS: StageAction[] = ["OPEN_LONG", "OPEN_SHORT"];

/** 动作被位置联动校正后的提示；为空时不渲染。 */
const adjustNotices = ref<string[]>([]);

function _actionNotices(before: StageDraft[], after: StageDraft[]): string[] {
  const changes: string[] = [];
  after.forEach((stage, index) => {
    const previous = before[index]?.action;
    if (previous && previous !== stage.action) {
      changes.push(
        `阶段 ${index + 1}「${stage.name || "未命名"}」动作已按位置调整为「${STAGE_ACTION_LABEL[stage.action]}」`,
      );
    }
  });
  return changes;
}

/** 提交阶段链：按位置校正动作，并把「哪一段被改成什么」告诉用户，避免静默改写。 */
function applyStages(next: StageDraft[], normalize = true) {
  const final = normalize ? normalizeStageActions(next, props.multi) : next;
  adjustNotices.value = normalize ? _actionNotices(next, final) : [];
  emit("update:modelValue", final);
}

function updateStage(index: number, patch: Partial<StageDraft>) {
  emit(
    "update:modelValue",
    props.modelValue.map((stage, idx) => (idx === index ? { ...stage, ...patch } : stage)),
  );
}

function removeStage(index: number) {
  if (props.modelValue.length <= 1) return;
  applyStages(props.modelValue.filter((_, idx) => idx !== index));
}

function move(index: number, delta: number) {
  const target = index + delta;
  if (target < 0 || target >= props.modelValue.length) return;
  const next = [...props.modelValue];
  const [item] = next.splice(index, 1);
  next.splice(target, 0, item);
  applyStages(next);
}

function addStage() {
  if (props.modelValue.length >= MAX_STAGES) return;
  const index = props.modelValue.length;
  const tf = props.tfOptions[0] ?? "15m";
  const condition = makeGroup("AND", [
    makeCmp(makeBarOperand(tf), "CROSS_OVER", makeIndicatorOperand(tf, "sma")),
  ]);
  applyStages([
    ...props.modelValue,
    {
      id: `stage-${Date.now()}-${index}`,
      name: `阶段 ${index + 1}`,
      action: props.multi ? "WATCH" : "OPEN_LONG",
      condition,
      cooldown: 0,
    },
  ]);
}

/** 切换单/多阶段模式时也校正旧动作（例如从单阶段扩成多阶段）。 */
watch(
  () => props.multi,
  (multi) => {
    const next = normalizeStageActions(props.modelValue, multi);
    if (next.some((stage, index) => stage.action !== props.modelValue[index]?.action)) {
      adjustNotices.value = _actionNotices(props.modelValue, next);
      emit("update:modelValue", next);
    }
  },
);

function stageIssues(stage: StageDraft): string[] {
  const field = `stage-${stage.id}`;
  return (props.issues ?? []).filter((issue) => issue.field === field).map((issue) => issue.message);
}

/** 动作下拉：多阶段第 1 段只能观察；中间段不能平仓；末段不能开仓。 */
function actionOptions(index: number): { label: string; value: StageAction }[] {
  if (!props.multi) {
    return ACTION_OPTIONS.filter((item) => !CLOSE_ACTIONS.includes(item.value));
  }
  if (index === 0) return ACTION_OPTIONS.filter((item) => item.value === "WATCH");
  const last = index === props.modelValue.length - 1;
  return ACTION_OPTIONS.filter((item) => {
    if (last) return !OPEN_ACTIONS.includes(item.value);
    return !CLOSE_ACTIONS.includes(item.value);
  });
}

function actionHint(index: number): string {
  if (!props.multi) return "单阶段：条件成立即执行该动作。";
  if (index === 0) return "多阶段第 1 段固定为观察（空仓态）。";
  if (index === props.modelValue.length - 1) return "末阶段不能开仓：用于离场或观察。";
  return "中间阶段不能平仓：用于观察或建仓。";
}
</script>

<template>
  <div class="stage-chain" data-testid="stage-chain">
    <div class="chain-head">
      <span class="section-label">阶段链</span>
      <span class="chain-hint num">1–{{ MAX_STAGES }} 个，线性顺序；没有画布与并行分支</span>
      <n-button size="tiny" tertiary :disabled="modelValue.length >= MAX_STAGES" @click="addStage">
        添加阶段
      </n-button>
    </div>

    <div class="chain-preview num">
      <template v-for="(stage, index) in modelValue" :key="stage.id">
        <span class="chain-chip">[{{ index + 1 }} {{ stage.name || "未命名" }}]</span>
        <span v-if="index < modelValue.length - 1" class="chain-arrow">→</span>
      </template>
    </div>

    <div v-if="adjustNotices.length" class="action-adjust" role="status" data-testid="stage-action-adjust">
      <div v-for="(notice, index) in adjustNotices" :key="index">{{ notice }}</div>
    </div>

    <div
      v-for="(stage, index) in modelValue"
      :key="stage.id"
      :data-issue-field="`stage-${stage.id}`"
    >
    <n-card
      size="small"
      class="stage-card"
      :data-testid="`stage-card-${index}`"
    >
      <template #header>
        <div class="stage-title">
          <span class="stage-index num">阶段 {{ index + 1 }}</span>
          <n-input
            :value="stage.name"
            size="small"
            placeholder="阶段名，例如 观察 / 建仓 / 离场"
            class="name-input"
            :data-testid="`stage-name-${index}`"
            @update:value="(value: string) => updateStage(index, { name: value })"
          />
          <n-space :size="4">
            <n-button size="tiny" tertiary :disabled="index === 0" @click="move(index, -1)">上移</n-button>
            <n-button
              size="tiny"
              tertiary
              :disabled="index === modelValue.length - 1"
              @click="move(index, 1)"
            >
              下移
            </n-button>
            <n-button size="tiny" text type="error" :disabled="modelValue.length <= 1" @click="removeStage(index)">
              移除
            </n-button>
          </n-space>
        </div>
      </template>

      <div class="stage-meta">
        <label class="meta-field">
          <span class="meta-label">动作</span>
          <n-select
            :value="stage.action"
            :options="actionOptions(index)"
            size="small"
            :data-testid="`stage-action-${index}`"
            @update:value="(value: StageAction) => updateStage(index, { action: value })"
          />
        </label>
        <label class="meta-field">
          <span class="meta-label">冷却（执行周期 bar）</span>
          <n-input-number
            :value="stage.cooldown"
            size="small"
            :min="0"
            :max="9999"
            :data-testid="`stage-cooldown-${index}`"
            @update:value="(value: number | null) => updateStage(index, { cooldown: value ?? 0 })"
          />
        </label>
        <span class="meta-hint">0 = 不限制；不提供有效期/等待根数。</span>
      </div>
      <div class="action-hint">{{ actionHint(index) }}</div>

      <div class="condition-title">进入条件</div>
      <condition-tree-editor
        :model-value="stage.condition"
        :tf-options="tfOptions"
        @update:model-value="(value: ConditionNode) => updateStage(index, { condition: value })"
      />
      <div class="condition-preview" :data-testid="`stage-preview-${index}`">
        预览：{{ conditionText(stage.condition) }}
      </div>
      <div v-for="(message, issueIndex) in stageIssues(stage)" :key="issueIndex" class="stage-error">
        {{ message }}
      </div>
    </n-card>
    </div>
  </div>
</template>

<style scoped>
.stage-chain {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.chain-head {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}
.section-label {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-secondary);
}
.chain-hint {
  font-size: 11px;
  color: var(--text-tertiary);
}
.chain-preview {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  padding: 8px 10px;
  border: 1px dashed var(--border);
  border-radius: 6px;
}
.chain-chip {
  font-size: 12px;
  color: var(--accent);
}
.chain-arrow {
  color: var(--text-tertiary);
}
.stage-card {
  min-width: 0;
}
.stage-title {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.stage-index {
  font-size: 12px;
  color: var(--text-tertiary);
}
.name-input {
  width: 220px;
}
.stage-meta {
  display: flex;
  align-items: flex-end;
  gap: 10px;
  flex-wrap: wrap;
  margin-bottom: 4px;
}
.meta-field {
  display: flex;
  flex-direction: column;
  gap: 3px;
  min-width: 130px;
}
.meta-label {
  font-size: 11px;
  color: var(--text-tertiary);
}
.meta-hint {
  font-size: 11px;
  color: var(--text-tertiary);
}
.action-hint {
  margin-bottom: 8px;
  font-size: 11px;
  color: var(--text-tertiary);
}
.condition-title {
  margin: 4px 0 6px;
  font-size: 12px;
  font-weight: 600;
  color: var(--text-secondary);
}
.action-adjust {
  padding: 8px 10px;
  border: 1px solid var(--warn);
  border-radius: 6px;
  font-size: 12px;
  color: var(--text-secondary);
  background: var(--bg-surface-2);
}
.stage-error {
  margin-top: 4px;
  font-size: 12px;
  color: var(--error, #e5484d);
}
.condition-preview {
  margin-top: 6px;
  font-size: 12px;
  color: var(--text-secondary);
  line-height: 1.5;
  word-break: break-word;
}
@media (max-width: 760px) {
  .name-input {
    width: 100%;
  }
}
</style>
