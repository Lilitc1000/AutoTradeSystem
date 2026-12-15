<script setup lang="ts">
/** 交易工作台（R-26）：/dashboard 就地升级。
 *
 *  结构：账号上下文/资金摘要（迁移自 HomeView）+ 五 Tab（持仓/挂单/委托/成交/保护单）。
 *  - 默认持仓；每 Tab 独立分页/筛选，切 Tab 保留；账号/owner 切换重置全部状态；
 *  - 账号/owner 隔离与只读边界沿用现有 store；无 active 账号不发交易类请求；
 *  - K 线定位 = 工作台内抽屉（成交 Tab 的 K 线图标打开），不写 URL、不产生 history；
 *  - 删除旧 /protective-orders 管理页后，保护单 Tab 是唯一用户管理入口。
 */
import { computed, ref, watch } from "vue";
import { NAlert, NButton, NSpin } from "naive-ui";
import SourceBadge from "../../components/SourceBadge.vue";
import { errorText } from "../../lib/errors";
import { snapshotTimeLabel } from "../../lib/freshness";
import { fieldSourceLabel, summaryFieldSource } from "../../lib/field_source";
import { changeClass, fmt } from "../../lib/format";
import { useDeskAccount } from "./composables/useDeskAccount";
import { useKLineDrawer } from "./composables/useKLineDrawer";
import PositionsTab from "./components/PositionsTab.vue";
import OpenOrdersTab from "./components/OpenOrdersTab.vue";
import AllOrdersTab from "./components/AllOrdersTab.vue";
import TradesTab from "./components/TradesTab.vue";
import ProtectiveOrdersTab from "./components/ProtectiveOrdersTab.vue";
import KLineDrawer from "./components/KLineDrawer.vue";
import type { TradeListItem } from "../../api/trades";
import "./trading_desk.css";

const {
  account,
  ownerScope,
  readOnly,
  hasAccount,
  accountId,
  ownerId,
  scopeKey,
  tradeAccount,
  accountsLoading,
  noActiveAccount,
  accountsError,
  accountError,
  dataFailed,
  firstLoad,
  streamIssue,
  streamActionText,
  refreshToken,
  handleStreamAction,
  retry,
} = useDeskAccount();

const { open: drawerOpen, target: drawerTarget, token: drawerToken, openTrade, reset: resetDrawer } = useKLineDrawer();

type TabKey = "positions" | "open-orders" | "all-orders" | "trades" | "protective";
const activeTab = ref<TabKey>("positions");
const TABS: Array<{ key: TabKey; label: string }> = [
  { key: "positions", label: "持仓" },
  { key: "open-orders", label: "挂单" },
  { key: "all-orders", label: "委托" },
  { key: "trades", label: "成交" },
  { key: "protective", label: "保护单" },
];

const summary = computed(() => account.summary);
const updatedAtLabel = computed(() => snapshotTimeLabel(account.lastUpdatedAt));

/** 只有柜台 Balance（客户权益）才视为账户资金可用；本地日切只包含策略切片，
 *  不能冒充账户总权益。旧后端无 funds_available 时回退 source==="BROKER"。 */
const fundsAvailable = computed(() => {
  const value = summary.value;
  if (!value) return false;
  return value.funds_available ?? value.source === "BROKER";
});

function money(value: string | null | undefined): string {
  return hasAccount.value && fundsAvailable.value ? fmt(value) : "--";
}

function riskText(): string {
  if (!hasAccount.value || !fundsAvailable.value || !summary.value) return "--";
  const ratio = summary.value.risk_ratio;
  if (ratio === undefined || ratio === null || ratio === "") return "--";
  return `${(Number(ratio) * 100).toFixed(1)}%`;
}

function openKline(trade: TradeListItem): void {
  openTrade(trade);
}

// 账号/owner 切换：关闭抽屉并清空目标（避免指向他人成交）。
watch(scopeKey, () => resetDrawer());
</script>

<template>
  <div class="desk">
    <!-- 账号上下文三态（迁移自 HomeView） -->
    <n-alert v-if="accountsLoading" type="default" :bordered="false" class="desk-alert" data-testid="accounts-loading"> 正在加载交易账号… </n-alert>
    <n-alert v-else-if="accountsError" type="error" closable class="desk-alert" data-testid="accounts-error">
      <div class="alert-row">
        <span>交易账号加载失败：{{ errorText(accountsError) }}</span>
        <n-button size="tiny" type="primary" tertiary data-testid="accounts-retry" @click="retry">重试</n-button>
      </div>
    </n-alert>
    <n-alert v-else-if="readOnly" type="info" :bordered="false" class="desk-alert" data-testid="owner-readonly-banner">
      正在查看
      {{ ownerScope.ownerName ?? "他人账号" }}（只读）：数据为该用户全部账号汇总，不能下单、撤单、改单。
    </n-alert>
    <n-alert v-else-if="noActiveAccount" type="warning" class="desk-alert" data-testid="no-active-account">
      <div class="alert-row">
        <span>未激活交易账号——资金、持仓与下单均不可用（数据源为激活的 CTP 账号）。</span>
        <n-button size="tiny" type="primary" tertiary @click="$router.push('/accounts')">前往交易账号页</n-button>
      </div>
    </n-alert>
    <n-alert v-else-if="tradeAccount !== null" type="info" :bordered="false" class="desk-alert" style="--n-padding: 6px 12px">
      当前交易账号：{{ tradeAccount.name }}
      <span v-if="tradeAccount.last_test_ok === false" class="text-down" :title="tradeAccount.last_test_msg ?? undefined">
        （最近连接测试失败：{{ tradeAccount.last_test_msg ? errorText(tradeAccount.last_test_msg) : "未知原因" }}）
      </span>
    </n-alert>

    <n-alert v-if="accountError && !accountsError" type="error" closable class="desk-alert" data-testid="account-error">
      <div class="alert-row">
        <span>
          交易数据加载失败：{{ errorText(accountError) }}
          <template v-if="hasAccount">（当前展示的可能是上次成功数据）</template>
        </span>
        <n-button size="tiny" type="primary" tertiary data-testid="account-retry" @click="retry">重试</n-button>
      </div>
    </n-alert>

    <n-alert v-if="streamIssue" :type="streamIssue.retryable && streamIssue.status !== 401 ? 'warning' : 'error'" class="desk-alert" data-testid="stream-error">
      <div class="alert-row">
        <span>
          实时动态：{{ streamIssue.message }}
          <span v-if="streamIssue.retryable" class="text-tertiary">（已保留定时刷新兜底）</span>
        </span>
        <n-button size="tiny" type="primary" tertiary data-testid="stream-retry" @click="handleStreamAction">
          {{ streamActionText }}
        </n-button>
      </div>
    </n-alert>

    <!-- 资金摘要（六项）与来源/新鲜度 -->
    <div v-if="hasAccount && summary" class="data-source" data-testid="summary-source">
      <span class="source-caption">资金来源</span>
      <SourceBadge
        :source="summary.source"
        :checked-at="summary.funds_checked_at ?? summary.broker_checked_at"
        broker-label="柜台资金快照"
        settlement-label="最后结算单"
        :local-label="fundsAvailable ? '本地估算' : '资金不可用'"
        :failed="dataFailed"
      />
      <span v-if="summary.funds_as_of" class="source-caption num" data-testid="funds-as-of">最后结算 {{ summary.funds_as_of }}</span>
      <span v-if="summary.daily_pnl_available === false" class="source-caption">日切快照不可用</span>
      <span v-if="account.lastUpdatedAt" class="source-caption num update-time" data-testid="summary-updated-at"> 更新于 {{ updatedAtLabel }} </span>
    </div>
    <n-alert v-if="hasAccount && summary && !fundsAvailable" type="warning" :bordered="false" class="desk-alert" data-testid="funds-unavailable">
      柜台资金不可用，权益/可用资金/保证金暂不展示
    </n-alert>

    <n-spin :show="firstLoad && hasAccount">
      <div class="metrics">
        <div class="metric">
          <div class="metric-label">
            总权益<span v-if="fundsAvailable && summary" class="metric-source" data-testid="summary-equity-source"
              >（{{ fieldSourceLabel(summaryFieldSource(summary, "equity", summary.equity)) }}）</span
            >
          </div>
          <div class="metric-value num" :class="{ 'text-tertiary': !hasAccount || !fundsAvailable }" data-testid="summary-equity">
            {{ money(summary?.equity) }}
          </div>
        </div>
        <div class="metric">
          <div class="metric-label">可用资金</div>
          <div class="metric-value num" :class="{ 'text-tertiary': !hasAccount || !fundsAvailable }" data-testid="summary-available">
            {{ money(summary?.available) }}
          </div>
        </div>
        <div class="metric">
          <div class="metric-label">
            保证金占用<span v-if="fundsAvailable && summary" class="metric-source" data-testid="summary-margin-source"
              >（{{ fieldSourceLabel(summaryFieldSource(summary, "margin_used", summary.margin_used)) }}）</span
            >
          </div>
          <div class="metric-value num" :class="{ 'text-tertiary': !hasAccount || !fundsAvailable }" data-testid="summary-margin">
            {{ money(summary?.margin_used) }}
          </div>
        </div>
        <div class="metric">
          <div class="metric-label">风险度</div>
          <div class="metric-value num" :class="fundsAvailable && summary && Number(summary.risk_ratio) > 0.5 ? 'text-up' : ''" data-testid="summary-risk">
            {{ riskText() }}
          </div>
        </div>
        <div class="metric">
          <div class="metric-label">
            浮动盈亏<span v-if="fundsAvailable && summary" class="metric-source" data-testid="summary-unrealized-source"
              >（{{ fieldSourceLabel(summaryFieldSource(summary, "unrealized", summary.unrealized)) }}）</span
            >
          </div>
          <div
            class="metric-value num"
            :class="fundsAvailable && summary?.unrealized ? changeClass(Number(summary.unrealized)) : ''"
            data-testid="summary-unrealized"
          >
            {{ money(summary?.unrealized) }}
          </div>
        </div>
        <div class="metric">
          <div class="metric-label">当日已实现</div>
          <div
            class="metric-value num"
            :class="fundsAvailable && summary?.realized ? changeClass(Number(summary.realized)) : ''"
            data-testid="summary-realized"
          >
            {{ money(summary?.realized) }}
          </div>
        </div>
      </div>
    </n-spin>

    <!-- Tab 导航：自定义按钮 + v-show，切 Tab 保留各自分页/筛选与组件状态。 -->
    <div class="desk-tabs" role="tablist" data-testid="trading-desk-tabs">
      <button
        v-for="tab in TABS"
        :key="tab.key"
        type="button"
        role="tab"
        class="desk-tab"
        :class="{ active: activeTab === tab.key }"
        :aria-selected="activeTab === tab.key"
        :data-testid="`desk-tab-${tab.key}`"
        @click="activeTab = tab.key"
      >
        {{ tab.label }}
      </button>
    </div>

    <div class="tab-panels">
      <PositionsTab
        v-show="activeTab === 'positions'"
        :account-id="accountId"
        :owner-id="ownerId"
        :read-only="readOnly"
        :active="activeTab === 'positions'"
        :refresh-token="refreshToken"
      />
      <OpenOrdersTab
        v-show="activeTab === 'open-orders'"
        :account-id="accountId"
        :owner-id="ownerId"
        :read-only="readOnly"
        :active="activeTab === 'open-orders'"
        :refresh-token="refreshToken"
      />
      <AllOrdersTab
        v-show="activeTab === 'all-orders'"
        :account-id="accountId"
        :owner-id="ownerId"
        :read-only="readOnly"
        :active="activeTab === 'all-orders'"
        :refresh-token="refreshToken"
      />
      <TradesTab
        v-show="activeTab === 'trades'"
        :account-id="accountId"
        :owner-id="ownerId"
        :read-only="readOnly"
        :active="activeTab === 'trades'"
        :refresh-token="refreshToken"
        @open-kline="openKline"
      />
      <ProtectiveOrdersTab
        v-show="activeTab === 'protective'"
        :account-id="accountId"
        :owner-id="ownerId"
        :read-only="readOnly"
        :active="activeTab === 'protective'"
        :refresh-token="refreshToken"
      />
    </div>

    <KLineDrawer
      v-if="drawerOpen"
      :key="drawerToken"
      :show="drawerOpen"
      :trade="drawerTarget"
      :account-id="accountId"
      :owner-id="ownerId"
      @update:show="
        (value: boolean) => {
          if (!value) resetDrawer();
        }
      "
    />
  </div>
</template>

<style scoped>
.desk {
  display: flex;
  flex-direction: column;
  gap: var(--page-gap);
}
.desk-alert .alert-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
.metrics {
  display: grid;
  grid-template-columns: repeat(6, minmax(0, 1fr));
  gap: var(--metric-gap);
}
.metric {
  background: var(--bg-surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  padding: 12px 14px;
}
.metric-label {
  font-size: 12px;
  color: var(--text-secondary);
  margin-bottom: 6px;
}
.metric-value {
  font-size: 20px;
  font-weight: 600;
}
.metric-source {
  margin-left: 2px;
  font-size: 11px;
  color: var(--text-tertiary);
}
.data-source {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  font-size: 11px;
  color: var(--text-tertiary);
}
.source-caption {
  color: var(--text-tertiary);
  font-size: 11px;
}
.update-time {
  min-width: 96px;
  color: var(--text-secondary);
}
.desk-tabs {
  display: flex;
  gap: 4px;
  border-bottom: 1px solid var(--border);
}
.desk-tab {
  padding: 8px 16px;
  font-family: inherit;
  font-size: 13px;
  color: var(--text-secondary);
  background: transparent;
  border: none;
  border-bottom: 2px solid transparent;
  cursor: pointer;
  transition: var(--transition);
}
.desk-tab:hover {
  color: var(--text-primary);
  background: var(--bg-hover);
}
.desk-tab.active {
  color: var(--accent);
  border-bottom-color: var(--accent);
  font-weight: 500;
}
.tab-panels {
  min-width: 0;
}
@media (max-width: 1100px) {
  .metrics {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }
}
@media (max-width: 760px) {
  .metrics {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .desk-tabs {
    overflow-x: auto;
  }
  .desk-tab {
    white-space: nowrap;
    padding: 8px 12px;
  }
}
</style>
