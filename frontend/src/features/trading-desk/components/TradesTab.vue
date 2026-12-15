<script setup lang="ts">
/** 工作台 · 成交 Tab（R-26）：分页 + 时间范围/合约/方向/开平筛选。
 *
 *  口径：
 *  - 默认时间范围 = 今日（本地日 CST）00:00:00–23:59:59.999；可自定义起止；
 *    起止按本地自然日计算并以 UTC ISO（带 Z）发送，后端按 UTC 比较，
 *    避免无时区值被后端当 UTC 导致 CST 00:00–08:00 漏单/偏移 8 小时；
 *    起 > 止前端拦截，不发请求（后端另有 422 TRADE_TIME_RANGE_INVALID）。
 *  - 行操作：详情（复用 TradeDetailModal）+ K 线（打开工作台内抽屉，URL 不变）。
 *  - 点击 K 线图标同时高亮目标行；翻页/改筛选/切 Tab/切账号时清除高亮。
 */
import { computed, h, ref, watch } from "vue";
import { NAlert, NButton, NDataTable, NDatePicker, NEmpty, NInput, NPagination, NSelect, NSpin, NTag } from "naive-ui";
import type { DataTableColumns } from "naive-ui";
import { tradesApi, type TradeListItem } from "../../../api/trades";
import { errorText } from "../../../lib/errors";
import { changeClass, fmt } from "../../../lib/format";
import { orderDirectionLabel, orderOffsetLabel } from "../../../lib/status_text";
import { brokerTradeTime } from "../../../lib/time_display";
import TradeDetailModal from "../../../components/TradeDetailModal.vue";
import { isSameRange, todayLocalRange, tradeRangeIso } from "../../../lib/trade_range";
import { usePagedList, PAGE_SIZE_OPTIONS } from "../../../shared/composables/usePagedList";

const props = defineProps<{
  accountId: number | null;
  ownerId: number | null;
  readOnly: boolean;
  active: boolean;
  refreshToken: number;
}>();

const emit = defineEmits<{
  "open-kline": [trade: TradeListItem];
}>();

const list = usePagedList<TradeListItem>();
const contractFilter = ref("");
const directionFilter = ref<string | null>(null);
const offsetFilter = ref<string | null>(null);
const detailOpen = ref(false);
const detailTradeId = ref<number | null>(null);
const highlightId = ref<number | null>(null);

const _initialRange: [number, number] = todayLocalRange();
/** 上一次的默认「今日」边界：用于识别 dateRange 是否仍未被用户自定义。
 *  工作台常驻可能跨午夜，默认区间本身会过期，必须在进入 Tab 时实时重算。 */
let _knownDefaultRange: [number, number] = _initialRange;
const dateRange = ref<[number, number] | null>([..._initialRange]);
const rangeError = ref<string | null>(null);

const directionOptions = [
  { label: "多", value: "LONG" },
  { label: "空", value: "SHORT" },
];
const offsetOptions = [
  { label: "开仓", value: "OPEN" },
  { label: "平仓", value: "CLOSE" },
];

const hasScope = computed(() => props.accountId !== null || props.ownerId !== null);
const scopeKey = computed(() => (props.ownerId !== null ? `owner:${props.ownerId}` : props.accountId !== null ? `account:${props.accountId}` : "none"));

/** 本地自然日边界 → UTC ISO；后端按 UTC 解释，CST 00:00–08:00 不会漏。
 *  fallback 用实时今天：跨午夜后旧默认区间不应继续兜底。 */
function _range(): { start: string; end: string } | null {
  return tradeRangeIso(dateRange.value, todayLocalRange());
}

async function loader(page: number, limit: number) {
  const range = _range();
  if (range === null) return { rows: [], total: 0 };
  const resp = await tradesApi.list({
    account_id: props.ownerId !== null ? null : props.accountId,
    owner_id: props.ownerId,
    contract: contractFilter.value.trim() || null,
    direction: directionFilter.value,
    offset: offsetFilter.value,
    start: range.start,
    end: range.end,
    page,
    limit,
  });
  return { rows: resp.trades, total: resp.total ?? resp.trades.length };
}

function bind(): void {
  list.bind(loader, scopeKey.value);
}

function ensureLoaded(): void {
  if (!props.active) return;
  bind();
  if (!hasScope.value) {
    list.reset();
    return;
  }
  if (!list.loaded.value) void list.load();
}

watch(
  scopeKey,
  () => {
    // 账号/owner 切换：筛选与高亮全部回默认，分页由 usePagedList.bind 重置到第 1 页；
    // 同一 scope 内翻页/筛选仍各自保留。默认区间实时取今天（工作台可能已跨午夜）。
    const today = todayLocalRange();
    contractFilter.value = "";
    directionFilter.value = null;
    offsetFilter.value = null;
    highlightId.value = null;
    detailOpen.value = false;
    detailTradeId.value = null;
    rangeError.value = null;
    _knownDefaultRange = today;
    dateRange.value = [...today];
    bind();
    ensureLoaded();
  },
  { immediate: true },
);

watch(
  () => props.active,
  (active) => {
    if (!active) {
      // 切 Tab：行高亮指向的行可能已不可见，清除避免误解。
      highlightId.value = null;
      return;
    }
    // 进入成交 Tab：若仍停留在上一个默认区间（或清空），说明用户没自定义，
    // 跨午夜后要滚到新的「今天」并 reload；用户手选区间保持不动。
    const today = todayLocalRange();
    const stillDefault = dateRange.value === null || isSameRange(dateRange.value, _knownDefaultRange);
    _knownDefaultRange = today;
    if (!stillDefault) {
      ensureLoaded();
      return;
    }
    dateRange.value = [...today];
    rangeError.value = null;
    highlightId.value = null;
    if (!hasScope.value) {
      list.reset();
      return;
    }
    bind();
    void list.reload();
  },
);

watch(
  () => props.refreshToken,
  () => {
    if (!props.active || !hasScope.value || !list.loaded.value) return;
    void list.load({ silent: true });
  },
);

function applyFilter(): void {
  if (_range() === null) {
    rangeError.value = "开始时间不能晚于结束时间";
    return;
  }
  rangeError.value = null;
  highlightId.value = null;
  void list.reload();
}

function resetToToday(): void {
  const today = todayLocalRange();
  _knownDefaultRange = today;
  dateRange.value = [...today];
  rangeError.value = null;
  highlightId.value = null;
  void list.reload();
}

function changePage(value: number): void {
  highlightId.value = null;
  void list.setPage(value);
}

function clearHighlightOnPageSize(value: number): void {
  highlightId.value = null;
  void list.setLimit(value);
}

function openDetail(row: TradeListItem): void {
  detailTradeId.value = row.id;
  detailOpen.value = true;
}

function openKline(row: TradeListItem): void {
  highlightId.value = row.id;
  emit("open-kline", row);
}

function _action(row: TradeListItem): string {
  const close = row.offset === "CLOSE" || row.offset === "CLOSE_TODAY" || row.offset === "CLOSE_YESTERDAY";
  if (close) {
    if (row.direction === "SHORT") return "平多";
    if (row.direction === "LONG") return "平空";
    return "平仓";
  }
  if (row.direction === "LONG") return "买多";
  if (row.direction === "SHORT") return "卖空";
  return orderOffsetLabel(row.offset ?? "");
}

function rowProps(row: TradeListItem) {
  return {
    class: highlightId.value === row.id ? "trade-row-highlight" : "",
  };
}

const columns = computed<DataTableColumns<TradeListItem>>(() => [
  {
    title: "成交时间",
    key: "ts",
    render: (row) => h("span", { class: "num", "data-testid": "trade-ts" }, brokerTradeTime(row.ts)),
  },
  {
    title: "合约",
    key: "contract",
    render: (row) => h("span", { class: "num" }, row.contract ?? "未知"),
  },
  {
    title: "方向",
    key: "direction",
    render: (row) =>
      h(NTag, { type: row.direction === "LONG" ? "error" : "success", size: "small", bordered: false }, () =>
        row.direction ? orderDirectionLabel(row.direction) : "未知",
      ),
  },
  {
    title: "动作",
    key: "action",
    render: (row) => h("span", { class: row.offset?.startsWith("CLOSE") ? "text-flat" : "" }, _action(row)),
  },
  { title: "价格", key: "price", render: (row) => h("span", { class: "num" }, fmt(row.price)) },
  {
    title: "手数",
    key: "quantity",
    render: (row) => h("span", { class: "num" }, fmt(row.quantity, 0)),
  },
  {
    title: "盈亏",
    key: "pnl",
    render: (row) =>
      h(
        "span",
        {
          class: row.pnl === null || row.pnl === undefined ? "num text-tertiary" : `num ${changeClass(Number(row.pnl))}`,
        },
        row.pnl === null || row.pnl === undefined ? "未知" : fmt(row.pnl),
      ),
  },
  {
    title: "",
    key: "actions",
    width: 132,
    align: "right",
    render: (row) =>
      h("div", { class: "row-actions" }, [
        h(
          NButton,
          {
            size: "tiny",
            quaternary: true,
            "data-testid": `trade-detail-${row.id}`,
            title: "成交详情",
            onClick: () => openDetail(row),
          },
          () => "详情",
        ),
        h(
          NButton,
          {
            size: "tiny",
            quaternary: true,
            type: "primary",
            "data-testid": `trade-kline-${row.id}`,
            title: "K 线定位",
            onClick: () => openKline(row),
          },
          () => "K 线",
        ),
      ]),
  },
]);
</script>

<template>
  <div class="tab-body" data-testid="trades-tab">
    <div class="tab-toolbar">
      <div class="filters">
        <n-date-picker
          v-model:value="dateRange"
          type="daterange"
          size="small"
          clearable
          :is-date-disabled="() => false"
          start-placeholder="开始日期"
          end-placeholder="结束日期"
          style="width: 260px"
          data-testid="trades-date-range"
        />
        <n-button size="small" tertiary data-testid="trades-today" @click="resetToToday">今日</n-button>
        <n-input
          v-model:value="contractFilter"
          size="small"
          clearable
          placeholder="合约"
          style="width: 140px"
          data-testid="trades-contract-filter"
          @keyup.enter="applyFilter"
        />
        <n-select
          v-model:value="directionFilter"
          size="small"
          clearable
          :options="directionOptions"
          placeholder="方向"
          style="width: 96px"
          data-testid="trades-direction"
        />
        <n-select
          v-model:value="offsetFilter"
          size="small"
          clearable
          :options="offsetOptions"
          placeholder="开平"
          style="width: 96px"
          data-testid="trades-offset"
        />
        <n-button size="small" type="primary" tertiary data-testid="trades-apply" @click="applyFilter">查询</n-button>
      </div>
      <span class="total-hint num" data-testid="trades-total">共 {{ list.total.value }} 条</span>
    </div>

    <n-alert v-if="rangeError" type="error" closable class="tab-alert" data-testid="trades-range-error" @close="rangeError = null">
      {{ rangeError }}
    </n-alert>
    <n-alert v-if="list.error.value" type="error" closable class="tab-alert" data-testid="trades-error">
      <div class="alert-row">
        <span>
          成交加载失败：{{ errorText(list.error.value) }}
          <template v-if="list.hasData.value">（当前展示的可能是上次成功数据）</template>
        </span>
        <n-button size="tiny" tertiary type="primary" data-testid="trades-retry" @click="list.load()">重试</n-button>
      </div>
    </n-alert>
    <n-alert v-if="list.notice.value" type="warning" closable class="tab-alert" @close="list.notice.value = null">
      {{ list.notice.value }}
    </n-alert>

    <n-spin :show="list.loading.value && !list.hasData.value" class="tab-table-wrap">
      <n-empty v-if="!hasScope" description="未激活交易账号" data-testid="trades-empty" />
      <n-empty v-else-if="list.error.value && !list.hasData.value" description="成交数据加载失败，请重试" data-testid="trades-error-empty" />
      <n-empty v-else-if="!list.loaded.value" description="成交加载中…" data-testid="trades-loading" />
      <n-empty v-else-if="list.total.value === 0" description="当前时间范围内暂无成交" data-testid="trades-empty" />
      <n-data-table
        v-else
        :columns="columns"
        :data="list.rows.value"
        :row-props="rowProps"
        :bordered="false"
        size="small"
        :row-key="(row: TradeListItem) => row.id"
        :scroll-x="820"
        :style="{ minHeight: '80px' }"
      />
    </n-spin>

    <div v-if="hasScope && list.total.value > 0" class="tab-pager">
      <n-pagination
        :page="list.page.value"
        :page-size="list.limit.value"
        :page-sizes="PAGE_SIZE_OPTIONS"
        :item-count="list.total.value"
        show-size-picker
        size="small"
        data-testid="trades-pagination"
        @update:page="changePage"
        @update:page-size="clearHighlightOnPageSize"
      />
    </div>

    <TradeDetailModal v-model:show="detailOpen" :trade-id="detailTradeId" />
  </div>
</template>
