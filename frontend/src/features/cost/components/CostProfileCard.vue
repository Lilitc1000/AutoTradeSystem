<script setup lang="ts">
/** 单个品种的成本版本卡片（已配置 / 未配置两种形态）。
 *
 *  只负责展示与用户动作转发；数据加载、新增弹窗与 API 调用留在页面。
 *  - 已配置：当前版本摘要 + 可展开历史版本表；
 *  - 未配置：显式 fail-closed 标识 + 补录入入口；
 *  - EXCHANGE_DEFAULT 基准必须显眼提示未校准。
 */
import { computed } from "vue";
import { NButton, NCard, NSpace, NTag } from "naive-ui";
import type { CostProfileVersionView } from "../../../api/cost_profiles";
import { localReceiveTime } from "../../../lib/time_display";
import {
  brokerFeeText,
  bucketCell,
  calibrationText,
  calibrationTone,
  FEE_BUCKETS,
  marginText,
  modeText,
  slippageText,
  sourceNote,
  sourceText,
} from "../lib/costFormat";

const props = defineProps<{
  symbol: string;
  name: string | null;
  exchange: string;
  /** 新→旧；空/缺省表示该品种尚未配置（fail-closed）。 */
  versions?: CostProfileVersionView[] | null;
  expanded: boolean;
  isAdmin: boolean;
}>();

const emit = defineEmits<{
  "toggle-history": [];
  "add-symbol": [];
  "add-missing": [];
}>();

const missing = computed(() => !props.versions || props.versions.length === 0);
const current = computed<CostProfileVersionView | null>(() => props.versions?.[0] ?? null);
</script>

<template>
  <n-card
    size="small"
    class="cost-card"
    :class="{ 'cost-card-missing': missing }"
    :data-testid="missing ? 'cost-row-missing' : 'cost-row'"
    :data-symbol="symbol"
  >
    <div class="cost-head">
      <div class="cost-identity">
        <span class="cost-symbol num">{{ symbol }}</span>
        <span v-if="name" class="cost-name">{{ name }}</span>
        <span class="dim exchange-tag">{{ exchange }}</span>
        <template v-if="current">
          <n-tag size="small" :bordered="false" type="default">
            v{{ current.version }}
          </n-tag>
          <span
            class="source-pill"
            :class="calibrationTone(current.source)"
            :title="sourceText(current.source)"
            data-testid="cost-source-tag"
          >
            {{ calibrationText(current.source) }}
          </span>
          <n-tag size="small" :bordered="false" type="info">
            {{ modeText(current.commission_mode) }}
          </n-tag>
        </template>
        <span v-else class="source-pill source-warn">未配置（将阻断）</span>
      </div>
      <n-space v-if="current" align="center" :size="8">
        <span class="dim num">生效 {{ current.effective_from }}</span>
        <n-button
          size="tiny"
          quaternary
          data-testid="cost-history-toggle"
          @click="emit('toggle-history')"
        >
          历史版本 {{ props.versions?.length }}
        </n-button>
        <n-button
          v-if="isAdmin"
          size="tiny"
          tertiary
          data-testid="cost-add-symbol"
          @click="emit('add-symbol')"
        >
          新增版本
        </n-button>
      </n-space>
      <n-button
        v-else-if="isAdmin"
        size="tiny"
        tertiary
        data-testid="cost-add-missing"
        @click="emit('add-missing')"
      >
        补录
      </n-button>
    </div>

    <template v-if="current">
      <div
        v-if="current.source === 'EXCHANGE_DEFAULT'"
        class="cost-default-strip"
        data-testid="cost-ex-default"
      >
        交易所基准：交易所标准 + 0.01 元/手、保证金交易所、滑点 0；
        请按交易所公告/结算单校准后再用于实盘。
      </div>

      <div class="cost-grid">
        <div v-for="bucket in FEE_BUCKETS" :key="bucket.key" class="num">
          <span class="label">{{ bucket.label }}</span>
          <span
            :class="{ 'bucket-missing': bucketCell(current, bucket.key).missing }"
          >{{ bucketCell(current, bucket.key).text }}</span>
        </div>
        <div class="num">
          <span class="label">保证金</span>{{ marginText(current) }}
        </div>
        <div class="num">
          <span class="label">滑点</span>{{ slippageText(current) }}
        </div>
        <div class="num">
          <span class="label">每手加收</span>{{ brokerFeeText(current.broker_per_lot_fee) }}
        </div>
      </div>

      <div class="cost-note" data-testid="cost-note">
        <span class="label">数据说明</span>
        <span>{{ sourceNote(current.source) }}；按交易所公告/结算单校准。</span>
        <details v-if="current.note" class="cost-note-detail">
          <summary>查看原始说明</summary>
          <p class="cost-note-raw">{{ current.note }}</p>
        </details>
      </div>

      <div v-if="expanded" class="cost-history" data-testid="cost-history">
        <table class="cost-table">
          <thead>
            <tr>
              <th>版本</th>
              <th>生效日</th>
              <th>来源</th>
              <th>手续费模式</th>
              <th>开仓</th>
              <th>保证金</th>
              <th>滑点</th>
              <th>创建人</th>
              <th>创建时间</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="version in versions ?? []" :key="version.effective_from">
              <td class="num">v{{ version.version }}</td>
              <td class="num">{{ version.effective_from }}</td>
              <td>
                {{ sourceNote(version.source) }}
              </td>
              <td>{{ modeText(version.commission_mode) }}</td>
              <td
                class="num"
                :class="{ 'bucket-missing': bucketCell(version, 'open').missing }"
              >
                {{ bucketCell(version, "open").text }}
              </td>
              <td class="num">{{ marginText(version) }}</td>
              <td class="num">{{ slippageText(version) }}</td>
              <td>{{ version.created_by ?? "--" }}</td>
              <td class="num">{{ localReceiveTime(version.created_at, { seconds: true }) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </template>
  </n-card>
</template>

<style scoped>
.cost-card {
  background: var(--bg-surface);
}
.cost-card-missing {
  border: 1px dashed var(--warn);
}
.cost-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}
.cost-identity {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.cost-symbol {
  font-size: 16px;
  font-weight: 600;
  letter-spacing: 0.3px;
}
.cost-name {
  font-size: 12px;
  color: var(--text-secondary);
}
.exchange-tag {
  font-size: 12px;
}
.dim {
  color: var(--text-tertiary);
}
.source-pill {
  display: inline-block;
  padding: 0 8px;
  border: 1px solid var(--border);
  border-radius: 999px;
  font-size: 12px;
  line-height: 20px;
  color: var(--text-secondary);
}
.source-warn {
  border-color: var(--warn);
  color: var(--warn);
}
.source-success {
  border-color: var(--success);
  color: var(--success);
}
.source-info {
  border-color: var(--accent);
  color: var(--accent);
}
.source-neutral {
  border-color: var(--border-strong);
  color: var(--text-secondary);
}
.cost-default-strip {
  margin-top: 10px;
  padding: 6px 10px;
  border-radius: var(--radius-md);
  border: 1px solid var(--warn);
  color: var(--text-primary);
  font-size: 12px;
  line-height: 1.5;
}
.cost-grid {
  margin-top: 10px;
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
  gap: 8px 16px;
  font-size: 13px;
}
.cost-grid .label,
.cost-note .label {
  display: inline-block;
  min-width: 64px;
  margin-right: 6px;
  color: var(--text-tertiary);
  font-size: 12px;
}
.bucket-missing {
  color: var(--warn);
}
.cost-note {
  margin-top: 8px;
  font-size: 12px;
  color: var(--text-secondary);
  line-height: 1.6;
  overflow-wrap: anywhere;
}
.cost-note-detail {
  margin-top: 4px;
}
.cost-note-detail summary {
  cursor: pointer;
  color: var(--accent);
  font-size: 12px;
}
.cost-note-raw {
  margin: 6px 0 0;
  color: var(--text-tertiary);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
.cost-history {
  margin-top: 12px;
  border-top: 1px dashed var(--border);
  padding-top: 10px;
  overflow-x: auto;
}
.cost-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 12px;
}
.cost-table th,
.cost-table td {
  padding: 6px 8px;
  border-bottom: 1px solid var(--border);
  text-align: left;
  white-space: nowrap;
}
.cost-table th {
  color: var(--text-tertiary);
  font-weight: 500;
}
</style>
