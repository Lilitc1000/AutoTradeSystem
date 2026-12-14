<script setup lang="ts">
/** 品种详情页：行情头部 + 分时/K线（周期/主副指标）+ 五档 + 下单面板。
 *
 *  页面壳只保留布局；行情编排与生命周期在 `composables/useSymbolPage`，
 *  成交/换月标记、保护单线、CTP 手动查看短租在 `composables/useSymbolTradingLayers`。
 *  KeepAlive include 按组件 name 匹配（路由 name 是 "symbol"，不能用路由名）。
 */
import { NAlert, NButton, NTag } from "naive-ui";
import KLineChart from "../../components/KLineChart.vue";
import TimeShareChart from "../../components/TimeShareChart.vue";
import OrderBook from "../../components/OrderBook.vue";
import OrderPanel from "../../components/OrderPanel.vue";
import QuoteSourceBadge from "../../components/QuoteSourceBadge.vue";
import BarSourceBadge from "../../components/BarSourceBadge.vue";
import TradeDetailModal from "../../components/TradeDetailModal.vue";
import ProtectiveOrderModal from "../../components/ProtectiveOrderModal.vue";
import OrderConfirmModal from "../../components/OrderConfirmModal.vue";
import { useSymbolPage } from "./composables/useSymbolPage";

defineOptions({ name: "SymbolView" });

const {
  market,
  account,
  tradeAccounts,
  ownerScope,
  readOnly,
  symbol,
  interval,
  periods,
  setKlineInterval,
  chartMode,
  barsHint,
  chartPaused,
  loadOlderBars,
  quote,
  instrument,
  bars,
  lastBar,
  barEventNotice,
  barEventOpen,
  formatDateTime,
  intraday,
  quotePrice,
  quotePct,
  quoteOpen,
  quoteHigh,
  quoteLow,
  quoteBaseValue,
  quoteVolume,
  quoteOpenInterest,
  environment,
  openBlockedReason,
  positions,
  closeContracts,
  activeContract,
  positionLines,
  noActiveAccount,
  accountError,
  accountErrorDismissed,
  retryAccount,
  markers,
  tradeMarkerError,
  tradeDetailOpen,
  tradeDetailId,
  loadTradeMarkers,
  openTradeDetail,
  rollEventError,
  rollEventNotice,
  loadRollEvents,
  protectiveError,
  protectiveModalOpen,
  protectiveRevision,
  dragConfirmOpen,
  dragSubmitting,
  dragError,
  protectiveLines,
  protectiveCount,
  dragSummary,
  loadProtectiveOrders,
  openProtectiveModal,
  onProtectiveCreated,
  onProtectiveDrag,
  confirmProtectiveDrag,
  cancelProtectiveDrag,
  manualViewDisplay,
  changeClass,
  fmt,
  fmtPct,
  intervalLabel,
  errorText,
} = useSymbolPage();
</script>

<template>
  <div class="symbol-page">
    <!-- 行情头部 -->
    <div class="quote-header">
      <div class="qh-left">
        <span class="qh-name">{{ instrument?.name ?? symbol }}</span>
        <n-tag size="small" :bordered="false" type="info">{{ instrument?.exchange ?? "--" }}</n-tag>
        <span class="qh-symbol num text-tertiary">{{ symbol }}</span>
        <QuoteSourceBadge :quote="quote" />
        <!-- CTP 手动查看订阅状态；只说明订阅登记/权限，不代表实时行情 -->
        <n-tag
          v-if="manualViewDisplay"
          size="tiny"
          :bordered="false"
          :type="manualViewDisplay.type"
          :title="manualViewDisplay.note ?? undefined"
          data-testid="manual-view-status"
        >
          {{ manualViewDisplay.label }}
        </n-tag>
      </div>
      <div class="qh-price num" :class="changeClass(quotePct)" data-testid="quote-price">
        {{ fmt(quotePrice) }}
        <span class="qh-pct" data-testid="quote-change-pct">{{ fmtPct(quotePct) }}</span>
      </div>
      <div class="qh-stats num text-secondary">
        <span data-testid="quote-open">今开 {{ fmt(quoteOpen) }}</span>
        <span data-testid="quote-high">最高 {{ fmt(quoteHigh) }}</span>
        <span data-testid="quote-low">最低 {{ fmt(quoteLow) }}</span>
        <span data-testid="quote-base">昨结算 {{ fmt(quoteBaseValue) }}</span>
        <span data-testid="quote-volume">成交量 {{ fmt(quoteVolume, 0) }}</span>
        <span data-testid="quote-open-interest">持仓 {{ fmt(quoteOpenInterest, 0) }}</span>
      </div>
    </div>

    <!-- 账号上下文与数据错误 -->
    <n-alert v-if="noActiveAccount" type="warning" data-testid="no-active-account">
      <div class="guide-row">
        <span>未激活交易账号——可查看行情，但无法下单/平仓。</span>
        <n-button size="tiny" type="primary" tertiary @click="$router.push('/accounts')">前往交易账号页</n-button>
      </div>
    </n-alert>
    <n-alert
      v-else-if="accountError && !accountErrorDismissed"
      type="error"
      closable
      data-testid="account-error"
      @close="accountErrorDismissed = true"
    >
      <div class="guide-row">
        <span>持仓数据加载失败：{{ errorText(accountError) }}</span>
        <n-button size="tiny" type="primary" tertiary data-testid="account-retry" @click="retryAccount">重试</n-button>
      </div>
    </n-alert>

    <div class="symbol-grid">
      <!-- 图表区 -->
      <div class="chart-card">
        <div class="chart-toolbar">
          <div class="mode-switch">
            <button :class="{ active: chartMode === 'timeshare' }" @click="chartMode = 'timeshare'">分时</button>
            <button :class="{ active: chartMode === 'kline' }" @click="chartMode = 'kline'">K线</button>
          </div>
          <div v-if="chartMode === 'kline'" class="period-chips">
            <button
              v-for="p in periods"
              :key="p.key"
              :class="{ active: interval === p.key }"
              :data-testid="`symbol-interval-${p.key}`"
              @click="setKlineInterval(p.key)"
            >
              {{ intervalLabel(p) }}
            </button>
          </div>
          <div class="toolbar-actions">
            <BarSourceBadge
              v-if="chartMode === 'kline'"
              :row="lastBar"
              :environment="environment"
              :interval="interval"
            />
            <span v-if="protectiveCount > 0" class="toolbar-note num">保护中 {{ protectiveCount }}</span>
            <n-button
              size="tiny"
              data-testid="protective-entry"
              :disabled="readOnly || tradeAccounts.activeId === null || !!openBlockedReason"
              :title="
                readOnly
                  ? '只读查看他人账号，不能创建保护单'
                  : tradeAccounts.activeId === null
                    ? '未激活交易账号'
                    : (openBlockedReason ?? '为当前持仓创建止损/止盈保护单')
              "
              @click="openProtectiveModal"
            >
              保护单
            </n-button>
          </div>
        </div>

        <!-- CTP-E：canonical 冲突/落盘跳过只做详情页非阻塞提示，不新增轮询 -->
        <n-alert
          v-if="chartMode === 'kline' && barEventNotice && barEventOpen"
          type="warning"
          :bordered="false"
          closable
          class="chart-event-hint"
          data-testid="bar-event-hint"
          @close="barEventOpen = false"
        >
          {{ barEventNotice.text }}
          <span class="text-tertiary">
            （{{ barEventNotice.symbol }}
            <template v-if="barEventNotice.interval"> · {{ barEventNotice.interval }}</template>
            <template v-if="barEventNotice.ts"> · {{ formatDateTime(barEventNotice.ts) }}</template>）
          </span>
        </n-alert>

        <TimeShareChart
          v-if="chartMode === 'timeshare'"
          :points="intraday.points"
          :day-start="intraday.dayStart"
          :prev-close="quoteBaseValue"
          :symbol="symbol"
          :bars-points="intraday.barsPoints"
          :tick-points="intraday.tickPoints"
        />
        <template v-else>
          <div v-if="tradeMarkerError" class="chart-mark-error" data-testid="chart-marker-error">
            <span>成交标记加载失败：{{ tradeMarkerError }}</span>
            <n-button size="tiny" tertiary type="primary" data-testid="chart-marker-retry" @click="loadTradeMarkers">
              重试
            </n-button>
          </div>
          <div v-if="rollEventError" class="chart-mark-error" data-testid="roll-events-error">
            <span>换月标记加载失败：{{ rollEventError }}</span>
            <n-button size="tiny" tertiary type="primary" data-testid="roll-events-retry" @click="loadRollEvents">
              重试
            </n-button>
          </div>
          <!-- 换月事件是辅助信息：文件缺失/损坏/无事件只做轻量提示，不阻断行情。 -->
          <div
            v-if="!rollEventError && rollEventNotice"
            class="chart-mark-note"
            :class="{ 'chart-mark-note-warn': rollEventNotice.warning }"
            data-testid="roll-events-note"
          >
            {{ rollEventNotice.text }}
          </div>
          <div v-if="protectiveError" class="chart-mark-error" data-testid="protective-lines-error">
            <span>保护单加载失败：{{ protectiveError }}</span>
            <n-button size="tiny" tertiary type="primary" data-testid="protective-lines-retry" @click="loadProtectiveOrders">
              重试
            </n-button>
          </div>
          <KLineChart
            v-if="bars.length > 0"
            :bars="bars"
            :symbol="symbol"
            :interval="interval"
            :positions="positionLines"
            :markers="markers"
            :protective-lines="protectiveLines"
            :protective-revision="protectiveRevision"
            :paused="chartPaused"
            :load-older="loadOlderBars"
            @marker-click="openTradeDetail"
            @protective-drag="onProtectiveDrag"
          />
          <div v-else class="chart-empty text-tertiary">
            {{ barsHint ?? "加载中…" }}
          </div>
        </template>
      </div>

      <!-- 右侧：五档 + 下单 -->
      <div class="side-rail">
        <div class="rail-card">
          <div class="rail-title">五档盘口</div>
          <OrderBook :quote="quote" />
        </div>
        <n-alert
          v-if="readOnly"
          type="info"
          :bordered="false"
          data-testid="symbol-owner-readonly"
          style="margin-bottom: 10px"
        >
          正在查看 {{ ownerScope.ownerName ?? "他人账号" }}（只读）：交易操作已禁用，请先返回我的账号。
        </n-alert>
        <OrderPanel
          v-else
          :key="tradeAccounts.activeId ?? 'none'"
          :contract="activeContract"
          :quote="quote"
          :positions="positions"
          :close-contracts="closeContracts"
          :account-id="tradeAccounts.activeId"
          :position-source="account.positionSource"
          :broker-ok="account.brokerOk"
          :broker-checked-at="account.brokerCheckedAt"
          :positions-loading="account.loading"
          :positions-error="account.error"
          :environment="environment"
          compact
          @close-submitted="account.refreshAfterClose"
        />
      </div>
    </div>

    <!-- S-07：K 线买卖点与总览成交动态共用同一成交详情 -->
    <TradeDetailModal v-model:show="tradeDetailOpen" :trade-id="tradeDetailId" />

    <!-- S-05：保护单弹窗只做表单（K 线拖线在本页完成）；不显示账号名 -->
    <ProtectiveOrderModal
      v-model:show="protectiveModalOpen"
      :account-id="tradeAccounts.activeId"
      :positions="positions"
      :instruments="market.instruments"
      :default-symbol="symbol"
      :default-contract="activeContract"
      @created="onProtectiveCreated"
    />
    <!-- S-05：拖线松手二次确认（对象 + 动作 + 旧价→新价） -->
    <OrderConfirmModal
      v-model:show="dragConfirmOpen"
      title="确认更新触发价"
      :summary="dragSummary"
      :submitting="dragSubmitting"
      :error="dragError"
      positive-text="确认更新"
      test-id="protective-drag-confirm"
      @confirm="confirmProtectiveDrag"
      @cancel="cancelProtectiveDrag"
      @dismiss-error="dragError = null"
    />
  </div>
</template>

<style scoped src="./symbol_view.css"></style>
