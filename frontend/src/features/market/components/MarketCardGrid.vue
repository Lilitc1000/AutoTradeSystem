<script setup lang="ts">
/** 行情列表卡片网格：由 MarketView 传入单个板块的卡片模型，渲染一层卡片列表。
 *
 * v-memo 必须与 v-for 放在同一元素，且模板内不能再嵌套外层 v-for
 * （eslint-plugin-vue 只把最外层 v-for 记为容器，嵌套时会误报 v-memo 无效）；
 * 因此板块头/分组壳留在 MarketView，这里只保留卡片这一层 v-for。
 * 卡片模型引用未变化时 v-memo 跳过整棵子树 patch，高频 tick 只更新变化品种。 */
import { NTag } from "naive-ui";
import Sparkline from "../../../components/Sparkline.vue";
import QuoteSourceBadge from "../../../components/QuoteSourceBadge.vue";
import { changeClass, fmt, fmtPct } from "../../../lib/format";
import type { MarketCardModel } from "../../../lib/market_list_cache";

defineProps<{
  items: MarketCardModel[];
}>();

const emit = defineEmits<{
  open: [symbol: string];
  prefetch: [];
}>();
</script>

<template>
  <div class="market-grid">
    <!-- v-memo：模型未变化的卡片整棵子树跳过 patch，高频 tick 只更新变化品种 -->
    <div
      v-for="model in items"
      :key="model.item.symbol"
      v-memo="[model]"
      class="market-card"
      data-testid="market-card"
      :data-symbol="model.item.symbol"
      @pointerenter="emit('prefetch')"
      @click="emit('open', model.item.symbol)"
    >
      <div class="mc-head">
        <span class="mc-name">{{ model.item.name }}</span>
        <n-tag size="small" :bordered="false" type="info">{{ model.item.exchange }}</n-tag>
      </div>
      <div class="mc-symbol num text-tertiary">{{ model.item.symbol }}</div>
      <div class="mc-price num" :class="changeClass(model.pct)">
        {{ fmt(model.last) }}
        <span class="mc-pct">{{ fmtPct(model.pct) }}</span>
      </div>
      <div class="mc-source">
        <QuoteSourceBadge :quote="model.quote" compact />
      </div>
      <div class="mc-spark">
        <Sparkline
          :values="model.spark?.values ?? []"
          :ts="model.spark?.ts"
          :symbol="model.item.symbol"
          :day-start="model.spark?.dayStart ?? null"
          :up="model.up"
        />
      </div>
    </div>
  </div>
</template>

<style scoped>
.market-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(var(--card-grid-min), 1fr));
  gap: 12px;
}
.market-card {
  background: var(--bg-surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  padding: 12px 14px;
  cursor: pointer;
  /* 列表卡片悬停反馈要「跟随指针」：全局 --transition 是 0.18s，86 张卡片逐张 180ms
   * 过渡会让 hover 高亮显得迟滞；这里只压卡片自身的 hover 时长，不改全局变量。 */
  transition: 80ms ease;
  /* 显式声明可交互：父级/全局若有 pointer-events:none（如加载遮罩残留）不得波及卡片 */
  pointer-events: auto;
  /* 86 张卡片只渲染视口附近：跳过屏外卡片的布局/绘制，滚动与高频 tick 不再触发
   * 全量 layout。整数高度按卡片实际内容约 160px 估，`auto` 让浏览器记住真实尺寸，
   * 未支持 auto 关键字的浏览器回退到固定估值（不会塌成 0 引起滚动条跳动）。 */
  content-visibility: auto;
  contain-intrinsic-size: 160px;
  contain-intrinsic-size: auto 160px;
}
/* hover 必须独立成块、放在 `.market-card` 之后：任何后置的通用卡片规则不得覆盖它 */
.market-card:hover {
  border-color: var(--accent);
  transform: translateY(-1px);
}
.market-card:focus-visible {
  outline: 2px solid var(--accent);
  outline-offset: 2px;
}
.mc-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
}
.mc-name {
  font-size: 14px;
  font-weight: 600;
}
.mc-symbol {
  font-size: 11px;
  margin: 2px 0 6px;
}
.mc-price {
  font-size: 18px;
  font-weight: 600;
}
.mc-pct {
  font-size: 12px;
  margin-left: 6px;
}
.mc-source {
  margin-top: 2px;
}
.mc-spark {
  margin-top: 8px;
}
</style>
