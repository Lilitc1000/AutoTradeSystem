/** 工作台 K 线抽屉状态（R-26）。
 *
 *  约束：
 *  - 抽屉开关不写 URL / localStorage，不产生 history 条目（浏览器返回不参与开关）；
 *  - 周期单独由 `useKlineInterval` 持久化，与抽屉开关无关（打开/关闭不改周期）；
 *  - 关闭只清抽屉自身状态，Tab/页码/筛选/行高亮由成交 Tab 持有，不受影响；
 *  - 每次打开递增 token，KLineDrawer 用 `v-if` + token 重建实例，关闭即销毁图表。
 */
import { ref } from "vue";
import type { TradeListItem } from "../../../api/trades";

export function useKLineDrawer() {
  const open = ref(false);
  /** 打开时定位的目标成交；关闭后保留供再次打开复用。 */
  const target = ref<TradeListItem | null>(null);
  /** 每次打开递增：强制重建 KLineChart 实例（销毁旧 canvas/监听）。 */
  const token = ref(0);

  function openTrade(trade: TradeListItem): void {
    target.value = trade;
    token.value += 1;
    open.value = true;
  }

  function close(): void {
    open.value = false;
  }

  /** 账号/owner 切换：关闭并清空目标，避免指向他人成交。 */
  function reset(): void {
    open.value = false;
    target.value = null;
    token.value += 1;
  }

  return { open, target, token, openTrade, close, reset };
}
