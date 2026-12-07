<script setup lang="ts">
/** 工作台 · 持仓 Tab（R-26）：只读持仓分页 + 行跳品种详情。
 *
 *  口径沿用 F-10：4 个数据列（合约/方向/数量/浮盈浮亏），无行内平仓；
 *  行点击与最右详情图标都跳 `/market/:symbol`。数据来自
 *  `GET /api/trading/positions?page&limit`（后端稳定排序，total 为全量）。
 *  注意：positions API 不支持 contract 筛选，因此不提供合约输入，
 *  避免「前端当前页过滤 + 后端全量 total」的假筛选语义。
 */
import { computed, h, watch } from "vue";
import { NAlert, NButton, NDataTable, NEmpty, NPagination, NSpin, NTag } from "naive-ui";
import type { DataTableColumns } from "naive-ui";
import { useRouter } from "vue-router";
import { api } from "../../../api/client";
import type { Position } from "../../../api/types";
import RollPlanTag from "../../../components/RollPlanTag.vue";
import SourceBadge from "../../../components/SourceBadge.vue";
import { errorText } from "../../../lib/errors";
import { fieldSourceLabel, positionPnlSource } from "../../../lib/field_source";
import { fmt } from "../../../lib/format";
import { POSITION_COLUMN_TITLES, positionPnlClass, positionPnlText } from "../../../lib/position_table";
import type { RollMarkKind } from "../../../lib/roll_marks";
import { useAccountStore } from "../../../stores/account";
import { useActiveRollsStore } from "../../../stores/activeRolls";
import { usePagedList, PAGE_SIZES } from "../../../shared/composables/usePagedList";

const props = defineProps<{
  accountId: number | null;
  ownerId: number | null;
  readOnly: boolean;
  active: boolean;
  refreshToken: number;
}>();

const router = useRouter();
const account = useAccountStore();
const rolls = useActiveRollsStore();
const list = usePagedList<Position>();
const pageSizes = [...PAGE_SIZES];

const scopeKey = computed(() =>
  props.ownerId !== null ? `owner:${props.ownerId}` : props.accountId !== null ? `account:${props.accountId}` : "none",
);
const hasScope = computed(() => props.accountId !== null || props.ownerId !== null);
const dataFailed = computed(() => account.status === "error");

async function loader(page: number, limit: number) {
  const resp = await api.positions(
    props.ownerId !== null ? null : props.accountId,
    props.ownerId,
    false,
    page,
    limit,
  );
  return { rows: resp.positions, total: resp.total ?? resp.positions.length };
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

watch(scopeKey, () => {
  bind();
  ensureLoaded();
}, { immediate: true });

watch(
  () => props.active,
  (active) => {
    if (active) ensureLoaded();
  },
);

watch(
  () => props.refreshToken,
  () => {
    if (!props.active || !hasScope.value || !list.loaded.value) return;
    void list.load({ silent: true });
  },
);

/** 手动刷新：列表分页 + 资金摘要/来源（沿用旧总览刷新语义）。 */
async function refreshAll(): Promise<void> {
  await Promise.all([list.load(), account.refresh()]);
}

function goSymbol(row: Position): void {
  void router.push(`/market/${encodeURIComponent(row.symbol)}`);
}

function positionRollMark(row: Position): { kind: RollMarkKind; label: string; planId: string | null } | null {
  const accountId = row.account_id ?? (props.readOnly ? null : props.accountId);
  const mark = rolls.markForContract(accountId, row.contract);
  if (mark?.kind === "MIGRATED") return mark;
  if (rolls.isRetainedAccount(accountId)) {
    return { kind: "RETAINED", label: "不自动移仓", planId: null };
  }
  return mark;
}

function positionRowProps(row: Position) {
  return {
    style: "cursor: pointer;",
    onClick: () => goSymbol(row),
  };
}

const columns = computed<DataTableColumns<Position>>(() => [
  {
    title: POSITION_COLUMN_TITLES[0],
    key: "contract",
    render: (row) => {
      const mark = positionRollMark(row);
      return h("div", { class: "contract-cell" }, [
        h("span", { class: "num", "data-testid": "position-contract" }, row.contract),
        ...(mark
          ? [h(RollPlanTag, { kind: mark.kind, label: mark.label, planId: mark.planId, testId: "position-roll-mark" })]
          : []),
      ]);
    },
  },
  {
    title: POSITION_COLUMN_TITLES[1],
    key: "direction",
    render: (row) =>
      h(
        NTag,
        { type: row.direction === "LONG" ? "error" : "success", size: "small", bordered: false },
        () => (row.direction === "LONG" ? "多" : "空"),
      ),
  },
  {
    title: POSITION_COLUMN_TITLES[2],
    key: "quantity",
    render: (row) => h("span", { class: "num", "data-testid": "position-quantity" }, fmt(row.quantity, 0)),
  },
  {
    title: POSITION_COLUMN_TITLES[3],
    key: "float_pnl",
    render: (row) =>
      h("span", { class: `num ${positionPnlClass(row)}`, "data-testid": "position-pnl" }, [
        positionPnlText(row),
        h(
          "span",
          { class: "pnl-source", "data-testid": "position-pnl-source" },
          `（${fieldSourceLabel(positionPnlSource(row))}）`,
        ),
      ]),
  },
  {
    title: "",
    key: "detail",
    width: 56,
    align: "right",
    render: (row) =>
      h(
        NButton,
        {
          size: "tiny",
          quaternary: true,
          "data-testid": `position-detail-${row.contract}-${row.direction}`,
          title: "查看品种详情",
          onClick: () => goSymbol(row),
        },
        () => "详情",
      ),
  },
]);
</script>

<template>
  <div class="tab-body" data-testid="positions-tab">
    <div class="tab-toolbar">
      <div class="filters">
        <n-button size="small" tertiary data-testid="positions-refresh" :loading="list.loading.value" @click="refreshAll">
          刷新
        </n-button>
      </div>
      <span class="total-hint num" data-testid="positions-total">共 {{ list.total.value }} 条</span>
      <SourceBadge
        v-if="hasScope && account.positionSource"
        data-testid="position-source"
        :source="account.positionSource"
        :checked-at="account.brokerCheckedAt"
        broker-label="CTP 柜台快照"
        local-label="本地投影"
        :failed="dataFailed"
      />
      <n-tag
        v-if="hasScope && account.positionSource === 'BROKER' && !account.brokerOk"
        size="tiny"
        type="error"
        :bordered="false"
      >
        对账不一致
      </n-tag>
    </div>

    <n-alert v-if="list.error.value" type="error" closable class="tab-alert" data-testid="positions-error">
      <div class="alert-row">
        <span>
          持仓加载失败：{{ errorText(list.error.value) }}
          <template v-if="list.hasData.value">（当前展示的可能是上次成功数据）</template>
        </span>
        <n-button size="tiny" tertiary type="primary" data-testid="positions-retry" @click="list.load()">重试</n-button>
      </div>
    </n-alert>
    <n-alert v-if="list.notice.value" type="warning" closable class="tab-alert" data-testid="positions-notice" @close="list.notice.value = null">
      {{ list.notice.value }}
    </n-alert>

    <n-spin :show="list.loading.value && !list.hasData.value" class="tab-table-wrap">
      <n-empty v-if="!hasScope" description="未激活交易账号" data-testid="positions-empty" />
      <n-empty
        v-else-if="list.error.value && !list.hasData.value"
        description="持仓数据加载失败，请重试"
        data-testid="positions-error-empty"
      />
      <n-empty
        v-else-if="list.loaded.value && list.total.value === 0"
        description="暂无持仓"
        data-testid="positions-empty"
      />
      <n-data-table
        v-else
        :columns="columns"
        :data="list.rows.value"
        :row-props="positionRowProps"
        :bordered="false"
        size="small"
        :style="{ minHeight: '120px' }"
      />
    </n-spin>

    <div v-if="hasScope && list.total.value > 0" class="tab-pager">
      <n-pagination
        :page="list.page.value"
        :page-size="list.limit.value"
        :page-sizes="pageSizes"
        :item-count="list.total.value"
        show-size-picker
        size="small"
        data-testid="positions-pagination"
        @update:page="(value: number) => list.setPage(value)"
        @update:page-size="(value: number) => list.setLimit(value)"
      />
    </div>
  </div>
</template>
