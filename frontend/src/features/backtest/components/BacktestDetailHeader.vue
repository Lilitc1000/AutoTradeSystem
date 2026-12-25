<script setup lang="ts">
/** 回测详情头：标题/状态/换月提示/摘要条/report-meta/6 指标卡。
 *
 *  成本折叠块由父视图经 `#cost` 插槽插入，保持原有 DOM 顺序；组件不接 store/API。
 *  样式外置到 backtest_detail_header.css，避免密集 CSS 展开触发 file-size 净增预算。
 */

import { NAlert, NButton, NTag, NTooltip } from "naive-ui";
import type { BacktestReport, BacktestRunSummary, BacktestTrade } from "../../../api/backtest";
import { errorText } from "../../../lib/errors";
import { BACKTEST_TIMELINE_TOOLTIP } from "../../../lib/backtestUniverse";
import { formatRunRange } from "../../../lib/backtest_display";
import type { SelectedMeta } from "../lib/selected_meta";
import { fmtNum, fmtTime, metricClass, strategyLabel } from "../lib/trade_display";

const props = defineProps<{
  run: BacktestRunSummary;
  report: BacktestReport | null;
  allTrades: BacktestTrade[];
  selectedMeta: SelectedMeta;
  /** 当前任务版本为 CODE 且用户是 admin 时显示扫描入口。 */
  canScan: boolean;
  running: boolean;
  /** 自动跟踪任务/策略：头部品种范围显示统计摘要，不展开全部代码。 */
  autoUniverse?: boolean;
  autoSummaryText?: string;
  /** 自动跟踪策略扫描禁用说明；非空时扫描按钮可见但禁用并常驻说明。 */
  scanDisabledReason?: string | null;
}>();

const emit = defineEmits<{
  "export-report": [];
  "export-csv": [];
  scan: [];
  cancel: [];
}>();

function reportMetric(key: string): string | number | null {
  const value = props.report?.metrics?.[key];
  return value === undefined ? null : value;
}

/** 换月指标卡：短文案 ≥6 字（如「区间内无换月」）按 24px 单行可容纳宽度判断会越界，
 *  一律改文本态（14px、允许换行），数字型短文案才保留大号强调。 */
const ROLL_TEXT_MIN_LENGTH = 6;

function rollValueNeedsText(): boolean {
  return props.selectedMeta.reportMeta.roll.shortText.length >= ROLL_TEXT_MIN_LENGTH;
}
</script>

<template>
  <div class="detail-head">
    <div class="detail-head-main">
      <div class="detail-title" :title="strategyLabel(run)">{{ strategyLabel(run) }}</div>
      <div class="strategy-meta num">
        <span class="meta-run" :title="run.run_id">{{ run.run_id }}</span>
        <span class="meta-dot">·</span>
        <span
          class="meta-universe"
          :title="props.autoUniverse ? BACKTEST_TIMELINE_TOOLTIP : (run.universe || []).join(', ')"
          data-testid="backtest-universe-summary"
        >
          {{ props.autoUniverse ? props.autoSummaryText || "自动跟踪" : (run.universe || []).join(", ") || "-" }}
        </span>
        <span class="meta-dot">·</span>
        <span>v{{ run.param_version }}</span>
        <span class="meta-dot">·</span>
        <span class="meta-time">{{ fmtTime(run.created_at) }}</span>
      </div>
    </div>
    <div class="detail-actions">
      <n-tag v-if="running" size="small" :bordered="false" type="warning">{{ run.progress }}%</n-tag>
      <n-button v-if="report" size="small" @click="emit('export-report')">导出 JSON</n-button>
      <n-button v-if="allTrades.length" size="small" @click="emit('export-csv')">导出 CSV</n-button>
      <n-button
        v-if="canScan"
        size="small"
        :disabled="Boolean(props.scanDisabledReason)"
        :aria-describedby="props.scanDisabledReason ? 'backtest-scan-disabled-note' : undefined"
        data-testid="backtest-scan"
        @click="emit('scan')"
      >
        参数扫描
      </n-button>
      <n-button v-if="running" size="small" type="error" data-testid="backtest-detail-cancel" @click="emit('cancel')">取消</n-button>
    </div>
  </div>
  <div v-if="props.scanDisabledReason" id="backtest-scan-disabled-note" class="scan-disabled-note" data-testid="scan-auto-disabled">
    {{ props.scanDisabledReason }}
  </div>

  <n-alert v-if="run.error" type="error" :bordered="false" class="page-alert">{{ errorText(run.error) }}</n-alert>
  <n-alert v-if="selectedMeta.rollUnverified > 0" type="warning" :bordered="false" class="page-alert">
    换月事件 {{ selectedMeta.rollVerified }} 个已验证，{{ selectedMeta.rollUnverified }} 个未验证；未验证事件可能影响换月附近盈亏。
  </n-alert>
  <n-alert v-if="selectedMeta.rollTqsdk > 0" type="info" :bordered="false" class="page-alert">
    本报告有 {{ selectedMeta.rollTqsdk }} 个换月边界价格来自天勤合约级报价，不是通达信原始逐笔价。
  </n-alert>
  <n-alert v-if="selectedMeta.rollMappingExceptions > 0" type="warning" :bordered="false" class="page-alert">
    其中 {{ selectedMeta.rollMappingExceptions }} 个是显式接受的数据映射例外，换月日期/合约口径需留意。
  </n-alert>

  <!-- R-11.5（Q12=A）：一行主指标 + 次要信息 tooltip；原 6 指标卡保留。 -->
  <div class="summary-strip" data-testid="backtest-summary">
    <div class="summary-main">
      <span class="summary-item">
        <span class="summary-label">总收益</span>
        <span class="summary-value num" :class="metricClass(reportMetric('total_return_pct'))">{{ fmtNum(reportMetric("total_return_pct")) }}%</span>
      </span>
      <span class="summary-item">
        <span class="summary-label">最大回撤</span>
        <span class="summary-value num">{{ fmtNum(reportMetric("max_drawdown_pct")) }}%</span>
      </span>
      <span class="summary-item">
        <span class="summary-label">夏普</span>
        <span class="summary-value num">{{ fmtNum(reportMetric("sharpe"), 3) }}</span>
      </span>
      <span class="summary-item">
        <span class="summary-label">胜率</span>
        <span class="summary-value num">{{ fmtNum(reportMetric("win_rate_pct")) }}%</span>
      </span>
      <span class="summary-item">
        <span class="summary-label">交易数</span>
        <span class="summary-value num">{{ fmtNum(reportMetric("trade_count"), 0) }}</span>
      </span>
    </div>
    <div class="summary-extra">
      <span class="summary-range num" data-testid="backtest-summary-range"> 区间 {{ formatRunRange(run.start_date, run.end_date) }} </span>
      <n-tooltip trigger="hover" placement="top">
        <template #trigger>
          <span class="summary-secondary num" data-testid="backtest-summary-rolls">换月 {{ selectedMeta.reportMeta.roll.shortText }}</span>
        </template>
        <div class="summary-tooltip">
          <div>已验证 {{ selectedMeta.rollVerified }} · 未验证 {{ selectedMeta.rollUnverified }}</div>
          <div>天勤边界价 {{ selectedMeta.rollTqsdk }} · 数据映射例外 {{ selectedMeta.rollMappingExceptions }}</div>
          <div>复权方式 {{ selectedMeta.rollAdjust }}</div>
          <div v-if="selectedMeta.rollAdjustRequested && selectedMeta.rollAdjustRequested !== selectedMeta.rollAdjustActual">
            请求 {{ selectedMeta.rollAdjustRequested }} · 实际
            {{ selectedMeta.rollAdjustActual ?? "未记录" }}
          </div>
          <div>换月口径 {{ selectedMeta.reportMeta.roll.detailText }}</div>
        </div>
      </n-tooltip>
    </div>
  </div>

  <!-- R-11.12：执行/信号/换月三态；历史缺失显示「不适用（历史任务未记录）」，不用 - 冒充。 -->
  <div class="report-meta num" data-testid="backtest-report-meta">
    <span data-testid="backtest-meta-execution"> 执行周期 {{ selectedMeta.reportMeta.timeframe.executionText }} </span>
    <span data-testid="backtest-meta-signals"> 信号周期 {{ selectedMeta.reportMeta.timeframe.signalIntervalsText }} </span>
    <span data-testid="backtest-meta-rolls" :title="selectedMeta.reportMeta.roll.detailText"> 换月 {{ selectedMeta.reportMeta.roll.shortText }} </span>
    <span data-testid="backtest-meta-roll-adjust" :title="selectedMeta.rollAdjust"> 复权 {{ selectedMeta.rollAdjust }} </span>
    <span class="report-meta-note">{{ selectedMeta.reportMeta.roll.detailText }}</span>
  </div>

  <slot name="cost" />

  <div class="metrics">
    <div class="metric">
      <div class="metric-label">总收益</div>
      <div class="metric-value num" :class="metricClass(reportMetric('total_return_pct'))">{{ fmtNum(reportMetric("total_return_pct")) }}%</div>
    </div>
    <div class="metric">
      <div class="metric-label">最大回撤</div>
      <div class="metric-value num">{{ fmtNum(reportMetric("max_drawdown_pct")) }}%</div>
    </div>
    <div class="metric">
      <div class="metric-label">夏普</div>
      <div class="metric-value num">{{ fmtNum(reportMetric("sharpe"), 3) }}</div>
    </div>
    <div class="metric">
      <div class="metric-label">胜率</div>
      <div class="metric-value num">{{ fmtNum(reportMetric("win_rate_pct")) }}%</div>
    </div>
    <div class="metric">
      <div class="metric-label">交易</div>
      <div class="metric-value num">{{ fmtNum(reportMetric("trade_count"), 0) }}</div>
    </div>
    <div class="metric" data-testid="backtest-metric-roll">
      <div class="metric-label">换月</div>
      <div class="metric-value num" :class="{ 'metric-value-text': rollValueNeedsText() }" data-testid="backtest-metric-roll-value">
        {{ selectedMeta.reportMeta.roll.shortText }}
      </div>
    </div>
  </div>
</template>

<style scoped src="./backtest_detail_header.css"></style>
