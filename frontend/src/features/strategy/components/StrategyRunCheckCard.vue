<script setup lang="ts">
/** 策略详情右栏「运行检查」面板：层级、错误明细、模拟动作与日志。 */
import { NAlert, NCard, NSpin, NTag } from "naive-ui";
import {
  actionLabel,
  actionStatusLabel,
  dryRunErrorsNextStep,
  layerLabel,
  layerStateText,
  type DryRunReport,
} from "../../../lib/strategy_dry_run";
import { dryRunErrorScope } from "../lib/detail_display";

defineProps<{
  busy: string;
  report: DryRunReport | null;
  errorText: string | null;
  hint: string | null;
  verdictText: string;
  verdictType: "success" | "warning" | "error";
  sampleText: string;
}>();
</script>

<template>
  <n-card class="run-check-card" title="运行检查">
    <div class="run-check-body" data-testid="run-check-panel">
      <div v-if="busy === 'check'" class="run-check-running" data-testid="run-check-running">
        <n-spin size="small" />
        <span>正在执行分层检查（静态检查 → 隔离环境 → 样例模拟）…</span>
      </div>

      <template v-else-if="report">
        <div class="run-check-summary">
          <n-tag
            size="small"
            :bordered="false"
            :type="verdictType"
            data-testid="run-check-verdict"
          >
            {{ verdictText }}
          </n-tag>
          <span v-if="report.durationMs !== null" class="run-check-meta num">
            耗时 {{ report.durationMs }} ms
          </span>
          <n-tag
            v-if="report.sample?.simulated"
            size="tiny"
            :bordered="false"
            type="info"
          >
            样例模拟
          </n-tag>
        </div>

        <div class="run-check-layers" data-testid="run-check-layers">
          <div
            v-for="layer in report.layers"
            :key="layer.name"
            class="run-check-layer"
            :data-testid="`run-check-layer-${layer.name}`"
          >
            <span
              class="layer-dot"
              :class="!layer.applicable ? 'layer-na' : layer.ok ? 'layer-ok' : 'layer-fail'"
            ></span>
            <span class="layer-name">{{ layerLabel(layer.name) }}</span>
            <span class="layer-state" :data-applicable="layer.applicable ? 'true' : 'false'">
              {{ layerStateText(layer) }}
              <template v-if="layer.applicable && layer.durationMs !== null">
                · {{ layer.durationMs }} ms
              </template>
            </span>
          </div>
        </div>

        <div v-if="sampleText" class="run-check-sample" data-testid="run-check-sample">
          {{ sampleText }}
        </div>

        <n-alert
          v-if="report.errors.length"
          type="error"
          :bordered="false"
          class="run-check-error-alert"
          data-testid="run-check-errors"
        >
          <div class="run-check-error-title">请先修正以下问题</div>
          <ul class="run-check-error-list">
            <li
              v-for="(item, index) in report.errors"
              :key="`${item.layer}-${index}`"
              class="run-check-error-item"
              data-testid="run-check-error-item"
            >
              <span v-if="item.layer" class="run-check-error-layer">
                {{ layerLabel(item.layer) }}
              </span>
              <span class="run-check-error-msg">{{ item.message }}</span>
              <span v-if="dryRunErrorScope(item)" class="run-check-error-scope num">
                {{ dryRunErrorScope(item) }}
              </span>
            </li>
          </ul>
          <div class="run-check-error-next" data-testid="run-check-error-next">
            {{ dryRunErrorsNextStep(report.errors) }}
          </div>
        </n-alert>

        <div
          v-if="report.actions.length"
          class="run-check-section"
          data-testid="run-check-actions"
        >
          <div class="run-check-section-label">动作（模拟，不产生真实委托）</div>
          <div
            v-for="(action, index) in report.actions"
            :key="action.intent_key || index"
            class="run-check-action"
          >
            <span class="num">{{ action.symbol }}</span>
            <span class="run-check-action-text">
              {{ actionLabel(action) }} · {{ action.quantity }} 手
            </span>
            <n-tag
              size="tiny"
              :bordered="false"
              :type="action.status === 'EXECUTED' ? 'success' : action.status === 'REJECTED' ? 'error' : 'default'"
            >
              {{ actionStatusLabel(action.status) }}
            </n-tag>
          </div>
        </div>

        <details v-if="report.logs.length" class="run-check-logs" data-testid="run-check-logs">
          <summary>日志（{{ report.logs.length }}）</summary>
          <div v-for="(log, index) in report.logs" :key="index" class="run-check-log">
            <span class="run-check-log-level num">{{ log.level }}</span>
            <span class="run-check-log-msg">{{ log.message }}</span>
          </div>
        </details>
      </template>

      <n-alert
        v-else-if="errorText"
        type="error"
        :bordered="false"
        class="run-check-error-alert"
        data-testid="run-check-error"
      >
        {{ errorText }}
      </n-alert>

      <div v-else class="run-check-empty" data-testid="run-check-empty">
        尚未运行检查。保存新版本与启动实例前会强制执行；失败将阻断操作。
      </div>

      <div v-if="hint" class="run-check-hint" data-testid="run-check-hint">
        {{ hint }}
      </div>
    </div>
  </n-card>
</template>

<style scoped>
.run-check-card {
  min-width: 0;
}
.run-check-body {
  display: flex;
  flex-direction: column;
  gap: 8px;
  font-size: 12px;
  color: var(--text-secondary);
}
.run-check-running {
  display: flex;
  align-items: center;
  gap: 8px;
}
.run-check-summary {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.run-check-meta {
  font-size: 11px;
  color: var(--text-tertiary);
}
.run-check-layers {
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.run-check-layer {
  display: flex;
  align-items: center;
  gap: 6px;
}
.layer-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  flex: 0 0 6px;
}
.layer-ok {
  background: var(--success);
}
.layer-fail {
  background: var(--error);
}
.layer-na {
  /* 不适用层（IR 的 sandbox）用灰色，避免和“通过”的绿色混淆。 */
  background: var(--text-tertiary);
}
.layer-name {
  color: var(--text-primary);
}
.layer-state {
  margin-left: auto;
  font-size: 11px;
  color: var(--text-tertiary);
}
.run-check-sample {
  font-size: 11px;
  color: var(--text-tertiary);
  line-height: 1.5;
}
.run-check-section {
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.run-check-section-label {
  font-size: 11px;
  font-weight: 600;
  color: var(--text-secondary);
}
.run-check-error-alert {
  font-size: 12px;
}
.run-check-error-title {
  margin-bottom: 4px;
  font-size: 11px;
  font-weight: 600;
  color: var(--text-primary);
}
.run-check-error-list {
  display: flex;
  flex-direction: column;
  gap: 4px;
  margin: 0;
  padding-left: 16px;
}
.run-check-error-item {
  color: var(--text-primary);
  line-height: 1.5;
  word-break: break-word;
}
.run-check-error-layer {
  display: inline-block;
  margin-right: 6px;
  padding: 0 4px;
  border-radius: 3px;
  background: var(--error-soft);
  color: var(--error);
  font-size: 11px;
}
.run-check-error-msg {
  color: var(--text-primary);
  line-height: 1.5;
  word-break: break-word;
}
.run-check-error-scope {
  margin-top: 2px;
  font-size: 11px;
  color: var(--text-tertiary);
}
.run-check-error-next {
  margin-top: 6px;
  padding-top: 6px;
  border-top: 1px solid var(--border);
  font-size: 11px;
  color: var(--text-secondary);
  line-height: 1.5;
}
.run-check-action {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  padding: 4px 0;
  border-bottom: 1px solid var(--border);
}
.run-check-action:last-child {
  border-bottom: none;
}
.run-check-action-text {
  flex: 1;
  min-width: 0;
}
.run-check-logs summary {
  cursor: pointer;
  font-size: 11px;
  color: var(--text-tertiary);
}
.run-check-log {
  display: flex;
  gap: 6px;
  padding: 3px 0;
  font-size: 11px;
  line-height: 1.5;
}
.run-check-log-level {
  flex: 0 0 52px;
  color: var(--text-tertiary);
}
.run-check-log-msg {
  min-width: 0;
  color: var(--text-secondary);
  word-break: break-word;
}
.run-check-empty {
  color: var(--text-tertiary);
  line-height: 1.6;
}
.run-check-hint {
  font-size: 11px;
  color: var(--text-tertiary);
  line-height: 1.5;
}
</style>
