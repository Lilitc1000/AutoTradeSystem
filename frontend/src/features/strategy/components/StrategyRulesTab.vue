<script setup lang="ts">
/** 策略详情「规则」tab：只读执行链路、规则卡、IR 条件/动作/状态机表格。 */
import { NAlert, NTag } from "naive-ui";
import type { StrategyDetail, StrategyKind, StrategyRuleSummary, StrategyVersion } from "../../../api/strategies";
import { irStateTransitions } from "../../../lib/strategy_ir";
import StrategyAutoUniverseCard from "./StrategyAutoUniverseCard.vue";
import {
  actionLabels,
  executionModeLabel,
  irActions,
  irConditions,
  irCooldown,
  irEvaluateOn,
  irExecution,
  irRuleOf,
  irRulesOf,
  irTimeframes,
} from "../lib/detail_display";

const props = defineProps<{
  detail: StrategyDetail | null;
  kind: StrategyKind;
  ruleCards: StrategyRuleSummary[];
  ruleChain: string[];
  planSource: string;
  /** 当前查看版本；缺省回退详情当前版本，用于只读品种范围块。 */
  selectedVersion?: StrategyVersion | null;
}>();

function ruleOf(ruleId: string): Record<string, unknown> | null {
  return irRuleOf(irRulesOf(props.detail), ruleId);
}
</script>

<template>
  <div class="rules-tab" data-testid="strategy-rules">
    <strategy-auto-universe-card :detail="props.detail" :version="props.selectedVersion" />
    <n-alert v-if="props.ruleCards.length === 0" type="info" :bordered="false" data-testid="strategy-rules-empty">
      该版本未声明执行计划规则（历史版本只读）。新版本必须同时提供执行计划与规则/代码。
    </n-alert>

    <div v-if="props.ruleChain.length" class="rule-chain">
      <div class="chain-label">执行链路（只读）</div>
      <div class="chain-line">{{ props.ruleChain.join(" → ") }}</div>
    </div>

    <div v-for="card in props.ruleCards" :key="card.id" class="rule-card" :data-testid="`rule-card-${card.id}`">
      <div class="rule-card-head">
        <span class="rule-name">{{ card.name }}</span>
        <n-tag size="tiny" :bordered="false" :type="card.enabled ? 'success' : 'default'">
          {{ card.enabled ? "启用" : "停用" }}
        </n-tag>
        <span class="rule-id num">规则 ID {{ card.id }}</span>
        <span class="rule-exec num"> {{ card.evaluate_on?.join(" / ") || "—" }} 评估 → {{ card.execution.timeframe || "—" }} 下一根开盘 </span>
      </div>
      <div class="rule-summary">{{ card.summary || "—" }}</div>
      <div class="rule-meta num">
        <span>周期 {{ card.timeframes?.join(" / ") || "—" }}</span>
        <span>动作 {{ actionLabels(card.actions, ruleOf(card.id)) }}</span>
        <span v-if="card.state_count !== null && card.state_count !== undefined">状态 {{ card.state_count }}</span>
        <span>执行 {{ executionModeLabel(card.execution.mode) }}</span>
      </div>

      <template v-if="props.kind === 'IR' && ruleOf(card.id)">
        <div class="rule-block">
          <div class="block-label">触发条件</div>
          <div class="block-text">{{ irConditions(ruleOf(card.id)) }}</div>
        </div>
        <div class="rule-block">
          <div class="block-label">动作</div>
          <div class="block-text">
            <span v-for="(action, index) in irActions(ruleOf(card.id))" :key="index" class="action-chip">
              {{ action.text }}
            </span>
            <span v-if="irActions(ruleOf(card.id)).length === 0">—</span>
          </div>
        </div>
        <div v-if="irStateTransitions(ruleOf(card.id)).length" class="rule-block">
          <div class="block-label">状态 × 转移（表格，无画布）</div>
          <div class="state-table">
            <div class="state-row state-head"><span>状态</span><span>转移</span><span>条件</span><span>动作</span></div>
            <div v-for="(transition, index) in irStateTransitions(ruleOf(card.id))" :key="index" class="state-row">
              <span class="num">{{ transition.state }}</span>
              <span class="num">{{ transition.to }}</span>
              <span>{{ transition.when }}</span>
              <span>{{ transition.actions.map((item) => item.text).join(" / ") || "—" }}</span>
            </div>
          </div>
        </div>
        <div class="rule-meta num">
          <span>评估周期 {{ irEvaluateOn(ruleOf(card.id)) }}</span>
          <span>引用周期 {{ irTimeframes(ruleOf(card.id)) }}</span>
          <span>执行 {{ irExecution(ruleOf(card.id)) }}</span>
          <span>冷却 {{ irCooldown(ruleOf(card.id)) }}</span>
        </div>
      </template>

      <div v-else-if="props.kind === 'CODE'" class="rule-block">
        <div class="block-label">自定义代码</div>
        <div class="block-text">阶段/原因由代码声明，本页不展示条件/状态机；未声明时监控页显示「未声明」，不伪造。</div>
      </div>
    </div>

    <div v-if="props.detail?.plan" class="plan-meta num">
      <span>执行计划 v{{ props.detail.plan_schema_version ?? "—" }}</span>
      <span>执行计划指纹 {{ props.detail.plan_hash?.slice(0, 12) ?? "—" }}</span>
      <span>{{ props.planSource }}</span>
      <span v-if="props.detail.compiled_hash">规则指纹 {{ props.detail.compiled_hash.slice(0, 12) }}</span>
    </div>
  </div>
</template>

<style scoped>
.rules-tab {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.rule-chain {
  padding: 10px 12px;
  border: 1px solid var(--border);
  border-radius: 8px;
  background: var(--bg-surface-2);
}
.chain-label {
  font-size: 11px;
  color: var(--text-tertiary);
}
.chain-line {
  margin-top: 4px;
  font-size: 13px;
  color: var(--text-primary);
  line-height: 1.6;
  word-break: break-word;
}
.rule-card {
  padding: 10px 12px;
  border: 1px solid var(--border);
  border-radius: 8px;
}
.rule-card-head {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.rule-name {
  font-size: 13px;
  font-weight: 600;
}
.rule-id {
  font-size: 11px;
  color: var(--text-tertiary);
}
.rule-exec {
  margin-left: auto;
  font-size: 11px;
  color: var(--text-secondary);
}
.rule-summary {
  margin-top: 4px;
  font-size: 12px;
  color: var(--text-secondary);
  line-height: 1.5;
  word-break: break-word;
}
.rule-meta {
  display: flex;
  gap: 14px;
  flex-wrap: wrap;
  margin-top: 6px;
  font-size: 11px;
  color: var(--text-tertiary);
}
.rule-block {
  margin-top: 8px;
}
.block-label {
  font-size: 11px;
  font-weight: 600;
  color: var(--text-secondary);
}
.block-text {
  margin-top: 3px;
  font-size: 12px;
  color: var(--text-secondary);
  line-height: 1.6;
  word-break: break-word;
}
.action-chip {
  display: inline-block;
  margin: 2px 4px 0 0;
  padding: 1px 6px;
  border: 1px solid var(--border);
  border-radius: 4px;
  font-size: 11px;
  color: var(--text-secondary);
}
.state-table {
  margin-top: 4px;
  border: 1px solid var(--border);
  border-radius: 6px;
  overflow-x: auto;
}
.state-row {
  display: grid;
  grid-template-columns: 120px 100px minmax(200px, 1.6fr) minmax(160px, 1fr);
  gap: 8px;
  padding: 6px 8px;
  border-bottom: 1px solid var(--border);
  font-size: 12px;
  min-width: 620px;
}
.state-row:last-child {
  border-bottom: none;
}
.state-head {
  font-size: 11px;
  color: var(--text-tertiary);
  background: var(--bg-surface-2);
}
.plan-meta {
  display: flex;
  gap: 14px;
  flex-wrap: wrap;
  font-size: 11px;
  color: var(--text-tertiary);
}
</style>
