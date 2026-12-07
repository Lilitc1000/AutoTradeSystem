<script setup lang="ts">
/** 五档盘口（P1 + F80-C2 不混源）：卖五→买五 + 挂单量；中间最新价/涨跌。
 *
 *  F80 口径：
 *  - 档位只按当前快照 `depth_levels` 渲染：CTP 有几档显示几档，不足 5 档用 `--` 占位，
 *    **不得**用 TQ 档位补齐（INV-80-8）；
 *  - 最新价/涨跌幅走 lib/quote 的展示口径：不可用/研究数据不显示价格，
 *    涨跌幅只认同源 pre_settlement；
 *  - F-70：档位行与中间价行共用同一套 grid 列宽；方向色由显式行类决定
 *    （SimNow 常只给 1 档，按行号切色会把买盘误染成卖盘色）。
 */
import { computed } from "vue";
import type { QuoteSnapshot } from "../api/market";
import { changeClass, fmt, fmtPct } from "../lib/format";
import {
  quoteChangePct,
  quoteDisplayLast,
  quoteDisplayQuality,
  quotePriceVisible,
} from "../lib/quote";

const props = defineProps<{ quote: QuoteSnapshot | null }>();

interface BookRow {
  label: string;
  price: number | null;
  qty: number | null;
  placeholder: boolean;
}

const DEEP_LEVELS = 5;

/** 实际可展示档数：取 depth_levels 与真实档位的较小值（缺失时以真实数组为准）。
 *  行情不可展示（unavailable/research）时直接 0 档——不得展示历史/研究档位。 */
const levels = computed(() => {
  const q = props.quote;
  if (!q || !quotePriceVisible(q)) return 0;
  const actual = Math.min(q.bids?.length ?? 0, q.asks?.length ?? 0);
  const declared = typeof q.depth_levels === "number" ? q.depth_levels : actual;
  return Math.max(0, Math.min(DEEP_LEVELS, declared, actual));
});

function _row(label: string, entry: [string, string] | undefined): BookRow {
  if (!entry) return { label, price: null, qty: null, placeholder: true };
  const price = Number(entry[0]);
  const qty = Number(entry[1]);
  return {
    label,
    price: Number.isFinite(price) ? price : null,
    qty: Number.isFinite(qty) ? qty : null,
    placeholder: false,
  };
}

/** 卖档从卖五到卖一（固定 5 行，不足档位用占位行保持列对齐）。 */
const askRows = computed<BookRow[]>(() => {
  if (levels.value === 0) return [];
  const list = (props.quote?.asks ?? []).slice(0, levels.value);
  const rows: BookRow[] = [];
  for (let level = DEEP_LEVELS; level >= 1; level -= 1) {
    rows.push(_row(`卖${level}`, level <= levels.value ? list[level - 1] : undefined));
  }
  return rows;
});

const bidRows = computed<BookRow[]>(() => {
  if (levels.value === 0) return [];
  const list = (props.quote?.bids ?? []).slice(0, levels.value);
  const rows: BookRow[] = [];
  for (let level = 1; level <= DEEP_LEVELS; level += 1) {
    rows.push(_row(`买${level}`, level <= levels.value ? list[level - 1] : undefined));
  }
  return rows;
});

const last = computed(() => quoteDisplayLast(props.quote));
const changePct = computed(() => quoteChangePct(props.quote));
const priceVisible = computed(() => quotePriceVisible(props.quote));
const quality = computed(() => quoteDisplayQuality(props.quote));
const sourceLabel = computed(() => (props.quote?.source === "ctp" ? "CTP" : "TQ"));

const maxQty = computed(() => {
  const all = [...askRows.value, ...bidRows.value].filter((row) => !row.placeholder);
  return all.reduce((max, row) => Math.max(max, row.qty ?? 0), 0) || 1;
});

/** 档位/时效说明：不补档、不混源、过期不冒充实时。 */
const depthNote = computed<string | null>(() => {
  if (!priceVisible.value) {
    return props.quote ? "当前行情不可用，无盘口" : "暂无实时行情";
  }
  const notes: string[] = [];
  if (levels.value === 0) {
    notes.push("无盘口深度（非交易时段或数据源未提供）");
  } else if (levels.value < DEEP_LEVELS) {
    notes.push(`当前 ${sourceLabel.value} 行情仅 ${levels.value} 档深度（不跨源补档）`);
  }
  if (quality.value === "stale") notes.push("快照已过期，非实时盘口");
  else if (quality.value === "closed") notes.push("已收盘，盘口为最近行情");
  else if (quality.value === "display_only") notes.push("延迟盘口，非实时执行行情");
  return notes.length > 0 ? notes.join("；") : null;
});
</script>

<template>
  <div class="orderbook" v-if="quote">
    <div
      v-for="row in askRows"
      :key="row.label"
      class="ob-row ask-row"
      :class="{ 'ob-placeholder': row.placeholder }"
    >
      <span class="ob-label">{{ row.label }}</span>
      <span class="ob-price num">{{ fmt(row.price) }}</span>
      <span class="ob-qty num">{{ row.qty === null ? "--" : row.qty.toLocaleString() }}</span>
      <span
        v-if="row.qty !== null"
        class="ob-bar"
        :style="{ width: `${(row.qty / maxQty) * 100}%` }"
      />
    </div>
    <div class="ob-last num">
      <span class="ob-label">最新</span>
      <span class="ob-last-price" :class="changeClass(changePct)">{{ fmt(last) }}</span>
      <span class="ob-pct" :class="changeClass(changePct)">{{ fmtPct(changePct) }}</span>
    </div>
    <div
      v-for="row in bidRows"
      :key="row.label"
      class="ob-row bid-row"
      :class="{ 'ob-placeholder': row.placeholder }"
    >
      <span class="ob-label">{{ row.label }}</span>
      <span class="ob-price num">{{ fmt(row.price) }}</span>
      <span class="ob-qty num">{{ row.qty === null ? "--" : row.qty.toLocaleString() }}</span>
      <span
        v-if="row.qty !== null"
        class="ob-bar"
        :style="{ width: `${(row.qty / maxQty) * 100}%` }"
      />
    </div>
    <div v-if="depthNote" class="ob-note text-tertiary" data-testid="orderbook-note">
      {{ depthNote }}
    </div>
  </div>
  <div v-else class="orderbook-empty text-tertiary" data-testid="orderbook-empty">暂无行情</div>
</template>

<style scoped>
.orderbook {
  font-size: 12px;
}
.orderbook-empty {
  padding: 24px 0;
  text-align: center;
  font-size: 12px;
}
/* 档位行与中间价行共用列宽（F-70）：标签 34px / 价格自适应 / 数量右对齐 */
.ob-row,
.ob-last {
  display: grid;
  grid-template-columns: 34px minmax(0, 1fr) auto;
  gap: 8px;
  align-items: center;
}
.ob-row {
  position: relative;
  padding: 3px 6px;
  overflow: hidden;
}
/* 不足档位：保持 5 行高度与列对齐，价格/量显示 --（不补其他源档位） */
.ob-placeholder {
  opacity: 0.45;
}
.ob-bar {
  position: absolute;
  right: 0;
  top: 1px;
  bottom: 1px;
  opacity: 0.5;
}
/* 方向色只认显式行类（不按档位数量/nth-child），1 档深度时买盘仍为买盘色 */
.ask-row .ob-bar {
  background: var(--down-soft);
}
.bid-row .ob-bar {
  background: var(--up-soft);
}
.ask-row .ob-price {
  color: var(--down);
}
.bid-row .ob-price {
  color: var(--up);
}
.ob-label {
  color: var(--text-tertiary);
}
.ob-price {
  font-weight: 600;
}
.ob-qty {
  color: var(--text-secondary);
  text-align: right;
}
.ob-last {
  padding: 6px;
  margin: 2px 0;
  font-size: 16px;
  font-weight: 600;
  background: var(--bg-surface-2);
  border-radius: var(--radius-md);
}
.ob-last-price {
  text-align: left;
}
.ob-pct {
  font-size: 12px;
  text-align: right;
  /* 价格与涨幅之间留空格（不粘连；与档位行的量列右对齐） */
  padding-left: 8px;
}
.ob-note {
  margin-top: 6px;
  font-size: 11px;
  line-height: 1.5;
}
</style>
