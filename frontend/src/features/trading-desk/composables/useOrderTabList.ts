/** 工作台订单 Tab 列表：分页 loader + scope 绑定的公共样板。
 *
 *  两 Tab 的查询条件不同（全部委托带状态/方向/开平筛选，挂单固定 open=true），
 *  其余行为必须一致：账号/owner 作用域、分页、首次加载、筛选刷新；
 *  旧响应由 `usePagedList` 的 scopeKey + 请求序号丢弃。
 */
import { computed } from "vue";
import { ordersApi, type OrdersQuery } from "../../../api/orders";
import type { Order } from "../../../api/types";
import { usePagedList } from "../../../shared/composables/usePagedList";

export interface OrderTabFilters {
  open?: boolean;
  status?: string | null;
  contract?: string | null;
  direction?: string | null;
  offset?: string | null;
  start?: string | null;
  end?: string | null;
  instanceId?: string | null;
}

export interface OrderTabListOptions {
  accountId: () => number | null;
  ownerId: () => number | null;
  active: () => boolean;
  /** 各 Tab 的额外筛选；page/limit/accountId/ownerId 由本 composable 统一注入。 */
  filters?: () => OrderTabFilters;
}

export function useOrderTabList(options: OrderTabListOptions) {
  const list = usePagedList<Order>();

  const hasScope = computed(
    () => options.accountId() !== null || options.ownerId() !== null,
  );
  const scopeKey = computed(() => {
    const ownerId = options.ownerId();
    const accountId = options.accountId();
    return ownerId !== null ? `owner:${ownerId}` : accountId !== null ? `account:${accountId}` : "none";
  });

  async function loader(page: number, limit: number) {
    const ownerId = options.ownerId();
    const accountId = options.accountId();
    const query: OrdersQuery = {
      accountId: ownerId !== null ? null : accountId,
      ownerId,
      ...options.filters?.(),
      page,
      limit,
    };
    const resp = await ordersApi.query(query);
    return { rows: resp.orders, total: resp.total ?? resp.orders.length };
  }

  function bind(): void {
    list.bind(loader, scopeKey.value);
  }

  function ensureLoaded(): void {
    if (!options.active()) return;
    bind();
    if (!hasScope.value) {
      list.reset();
      return;
    }
    if (!list.loaded.value) void list.load();
  }

  function applyFilter(): void {
    void list.reload();
  }

  return { list, hasScope, scopeKey, bind, ensureLoaded, applyFilter };
}
