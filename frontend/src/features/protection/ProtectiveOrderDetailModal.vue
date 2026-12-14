<script setup lang="ts">
/** 保护单只读详情（R-26）：列表行「详情」入口，不发起任何写请求。
 *
 *  数据直接取列表行（列表已含展示字段），不引入第二套保护单详情 API。
 *  缺失字段统一显示「未知」，不伪造 0；trailing NONE 显示「无」（业务上明确无移动止损）。
 *  策略维护单 / 旧 trailing / owner 只读作用域都允许打开，只读弹窗不提供改价/撤销。
 */
import { NDescriptions, NDescriptionsItem, NModal, NTag } from "naive-ui";
import type { ProtectiveOrderView, ProtectiveStatus } from "../../api/protective_orders";
import { fmt } from "../../lib/format";
import { fmtPrice, triggerQuoteSourceLabel } from "../../lib/protective";

const props = defineProps<{
  show: boolean;
  order: ProtectiveOrderView | null;
  /** 合约 tick_size（可选）：有值时按 tick 精度展示价格，与列表一致。 */
  tickSize?: number | null;
}>();

const emit = defineEmits<{
  "update:show": [value: boolean];
}>();

const UNKNOWN = "未知";

const STATUS_LABEL: Record<ProtectiveStatus, string> = {
  ARMED: "保护中",
  TRIGGERED: "已触发",
  EXECUTING: "执行中",
  FILLED: "已平仓",
  CANCELLED: "已撤销",
  REJECTED: "失败",
};

function _text(value: string | null | undefined): string {
  const text = value?.trim();
  return text ? text : UNKNOWN;
}

function statusLabel(status: string): string {
  return STATUS_LABEL[status as ProtectiveStatus] ?? _text(status);
}

function statusType(status: string): "default" | "success" | "warning" | "error" | "info" {
  switch (status) {
    case "ARMED":
      return "info";
    case "TRIGGERED":
    case "EXECUTING":
      return "warning";
    case "FILLED":
      return "success";
    case "REJECTED":
      return "error";
    default:
      return "default";
  }
}

function directionLabel(direction: string | null | undefined): string {
  if (direction === "LONG") return "多";
  if (direction === "SHORT") return "空";
  return UNKNOWN;
}

function kindLabel(kind: string | null | undefined): string {
  if (kind === "STOP_LOSS") return "止损";
  if (kind === "TAKE_PROFIT") return "止盈";
  return UNKNOWN;
}

function triggerCondition(row: ProtectiveOrderView): string {
  if (row.trigger_when === "LTE") return "最新价 ≤ 触发价";
  if (row.trigger_when === "GTE") return "最新价 ≥ 触发价";
  return UNKNOWN;
}

function priceText(value: string | number | null | undefined): string {
  if (value === null || value === undefined || String(value).trim() === "") return UNKNOWN;
  return fmtPrice(value, props.tickSize ?? null);
}

function quantityText(value: string | number | null | undefined): string {
  if (value === null || value === undefined || String(value).trim() === "") return UNKNOWN;
  return fmt(value, 0);
}

/** 移动止损已下线：新保护单显示「无」；历史行显示旧距离（或距离未知），并标明已下线。 */
function trailingText(row: ProtectiveOrderView): string {
  if (row.trailing_mode === "NONE") return "无";
  const distance = priceText(row.trail_distance);
  if (row.trailing_mode === "PERCENT") {
    return row.trail_distance ? `已下线 · ${distance}%` : "已下线 · 距离未知";
  }
  if (row.trailing_mode === "TICKS") {
    return row.trail_distance ? `已下线 · ${distance} tick` : "已下线 · 距离未知";
  }
  if (row.trailing_mode === "ATR") {
    return row.trail_distance ? `已下线 · ATR ${distance}` : "已下线 · 距离未知";
  }
  return _text(row.trailing_mode);
}

function sourceText(row: ProtectiveOrderView): string {
  const base = row.instance_id ? `策略 ${row.instance_id}` : "手动";
  return row.created_by ? `${base}（${row.created_by}）` : base;
}

function rollText(row: ProtectiveOrderView): string {
  const parts: string[] = [];
  if (row.roll_plan_id) parts.push(`换月计划 ${row.roll_plan_id}`);
  if (row.roll_source_protective_id) parts.push(`源自 ${row.roll_source_protective_id}`);
  return parts.length > 0 ? parts.join("；") : UNKNOWN;
}

function triggerSourceText(row: ProtectiveOrderView): string {
  // ARMED 固定「未触发」是业务文案；其余缺失按「未知」展示，不冒充 CTP/TQ。
  const label = triggerQuoteSourceLabel(row.trigger_quote_source, row.status);
  const text = label === "—" ? UNKNOWN : label;
  if (!row.trigger_quote_ts) return text;
  return `${text}（${formatDateTime(row.trigger_quote_ts)}）`;
}

function formatDateTime(value: string | null | undefined): string {
  if (!value) return UNKNOWN;
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  const p = (n: number) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${p(date.getMonth() + 1)}-${p(date.getDate())} ${p(date.getHours())}:${p(
    date.getMinutes(),
  )}:${p(date.getSeconds())}`;
}
</script>

<template>
  <n-modal
    :show="show"
    preset="card"
    title="保护单详情"
    :style="{ width: 'var(--modal-w-md)', maxWidth: 'var(--modal-viewport-cap)' }"
    data-testid="protective-detail-modal"
    @update:show="(value: boolean) => emit('update:show', value)"
  >
    <template v-if="order">
      <n-descriptions :column="2" size="small" bordered label-placement="left" data-testid="protective-detail-body">
        <n-descriptions-item label="合约">
          <span class="num" data-testid="protective-detail-contract">{{ _text(order.contract) }}</span>
        </n-descriptions-item>
        <n-descriptions-item label="品种">
          <span class="num">{{ _text(order.symbol) }}</span>
        </n-descriptions-item>
        <n-descriptions-item label="方向">
          <span :class="order.position_direction === 'LONG' ? 'text-up' : 'text-down'">
            {{ directionLabel(order.position_direction) }}
          </span>
        </n-descriptions-item>
        <n-descriptions-item label="类型">
          <n-tag size="small" :bordered="false" :type="order.kind === 'STOP_LOSS' ? 'warning' : 'success'">
            {{ kindLabel(order.kind) }}
          </n-tag>
        </n-descriptions-item>
        <n-descriptions-item label="触发价">
          <span class="num" data-testid="protective-detail-trigger-price">{{ priceText(order.trigger_price) }}</span>
        </n-descriptions-item>
        <n-descriptions-item label="触发条件">
          <span>{{ triggerCondition(order) }}</span>
        </n-descriptions-item>
        <n-descriptions-item label="数量">
          <span class="num" data-testid="protective-detail-quantity">{{ quantityText(order.quantity) }}</span>
        </n-descriptions-item>
        <n-descriptions-item label="移动止损">
          <span :class="{ 'text-tertiary': order.trailing_mode !== 'NONE' }" data-testid="protective-detail-trailing">
            {{ trailingText(order) }}
          </span>
        </n-descriptions-item>
        <n-descriptions-item label="状态">
          <n-tag size="small" :bordered="false" :type="statusType(order.status)" data-testid="protective-detail-status">
            {{ statusLabel(order.status) }}
          </n-tag>
        </n-descriptions-item>
        <n-descriptions-item label="OCO">
          <span class="num" data-testid="protective-detail-oco">{{ _text(order.oco_group) }}</span>
        </n-descriptions-item>
        <n-descriptions-item label="来源">
          <span data-testid="protective-detail-source">{{ sourceText(order) }}</span>
        </n-descriptions-item>
        <n-descriptions-item label="父订单">
          <span class="num" data-testid="protective-detail-parent-order">{{ _text(order.parent_order_id) }}</span>
        </n-descriptions-item>
        <n-descriptions-item label="换月标记">
          <span data-testid="protective-detail-roll">{{ rollText(order) }}</span>
        </n-descriptions-item>
        <n-descriptions-item label="触发行情来源">
          <span data-testid="protective-detail-trigger-source">{{ triggerSourceText(order) }}</span>
        </n-descriptions-item>
        <n-descriptions-item label="错误">
          <span class="text-down" data-testid="protective-detail-error">{{ _text(order.error) }}</span>
        </n-descriptions-item>
        <n-descriptions-item label="保护单号">
          <span class="num">{{ _text(order.protective_id) }}</span>
        </n-descriptions-item>
        <n-descriptions-item label="创建时间">
          <span class="num" data-testid="protective-detail-created-at">{{ formatDateTime(order.created_at) }}</span>
        </n-descriptions-item>
        <n-descriptions-item label="更新时间">
          <span class="num" data-testid="protective-detail-updated-at">{{ formatDateTime(order.updated_at) }}</span>
        </n-descriptions-item>
      </n-descriptions>
    </template>
    <p v-else class="text-tertiary">未选择保护单</p>
  </n-modal>
</template>
