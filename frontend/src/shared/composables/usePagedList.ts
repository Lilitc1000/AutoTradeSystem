/** 工作台分页列表（R-26）：每个 Tab 独立 page/limit/filter。
 *
 *  约束：
 *  - 请求序号 + scopeKey 双校验：账号/owner 切换后旧响应绝不写回；
 *  - 当前页越界（total 变小）自动回最后一页并给出提示，不显示空页冒充无数据；
 *  - 失败保留旧数据（error 同时暴露，页面标注“可能是上次成功数据”）；
 *  - limit 只提供 20/50/100 三档（后端允许 1–500，但工作台 UI 不暴露其它值）。
 */
import { computed, ref, type Ref } from "vue";

export const PAGE_SIZES = [20, 50, 100] as const;

/** 分页每页条数的中文选项（NSelect/NPagination size-picker 直接显示 label，避免英文「20 / page」）。 */
export function pageSizeOptions(sizes: readonly number[]): { label: string; value: number }[] {
  return sizes.map((size) => ({ label: `${size} 条/页`, value: size }));
}

export const PAGE_SIZE_OPTIONS = pageSizeOptions(PAGE_SIZES);

export interface PagedResult<T> {
  rows: T[];
  total: number;
}

export type PagedLoader<T> = (page: number, limit: number) => Promise<PagedResult<T>>;

export function usePagedList<T>() {
  const rows = ref([]) as Ref<T[]>;
  const total = ref(0);
  const page = ref(1);
  const limit = ref<number>(PAGE_SIZES[0]);
  const loading = ref(false);
  const error = ref<string | null>(null);
  const loaded = ref(false);
  /** 分页越界/筛选提示（一次性，页面可关闭）。 */
  const notice = ref<string | null>(null);

  let _loader: PagedLoader<T> | null = null;
  let _scopeKey = "";
  let _seq = 0;

  const pageCount = computed(() => Math.max(1, Math.ceil(total.value / limit.value)));
  const hasData = computed(() => rows.value.length > 0);

  /** 绑定 loader 与作用域；作用域变化时立即清空（调用方随后按需加载）。 */
  function bind(loader: PagedLoader<T> | null, scopeKey: string): void {
    _loader = loader;
    if (scopeKey === _scopeKey) return;
    _scopeKey = scopeKey;
    reset();
  }

  function reset(): void {
    _seq += 1;
    rows.value = [];
    total.value = 0;
    page.value = 1;
    loading.value = false;
    error.value = null;
    loaded.value = false;
    notice.value = null;
  }

  async function load(options: { silent?: boolean } = {}): Promise<void> {
    const loader = _loader;
    if (loader === null) return;
    const silent = options.silent === true;
    const seq = ++_seq;
    const scope = _scopeKey;
    if (!silent) {
      loading.value = true;
      error.value = null;
    }
    notice.value = null;
    try {
      const result = await loader(page.value, limit.value);
      if (seq !== _seq || scope !== _scopeKey) return;
      const maxPage = Math.max(1, Math.ceil(result.total / limit.value));
      if (result.total > 0 && page.value > maxPage) {
        const outOfRangeNotice = "当前页已超出范围，已回到最后一页";
        page.value = maxPage;
        if (!silent) loading.value = false;
        // 递归 load 入口会先清空 notice，且自身会递增 seq；结束后按作用域/页码
        // 复核，仍停在同一 scope 的最后一页时恢复提示，保证用户能看到越界回退。
        // 若递归期间作用域或页码再次改变，以新加载为准，不覆盖新状态。
        await load(options);
        if (scope === _scopeKey && page.value === maxPage) {
          notice.value = outOfRangeNotice;
        }
        return;
      }
      rows.value = result.rows;
      total.value = result.total;
      loaded.value = true;
    } catch (e) {
      if (seq !== _seq || scope !== _scopeKey) return;
      error.value = e instanceof Error ? e.message : String(e);
    } finally {
      if (seq === _seq && !silent) loading.value = false;
    }
  }

  /** 筛选变化：回第 1 页并重新请求。 */
  function reload(): Promise<void> {
    page.value = 1;
    return load();
  }

  function setPage(next: number): Promise<void> {
    const target = Math.min(Math.max(1, Math.trunc(next)), pageCount.value);
    if (target === page.value) return Promise.resolve();
    page.value = target;
    return load();
  }

  function setLimit(next: number): Promise<void> {
    const size = PAGE_SIZES.includes(next as (typeof PAGE_SIZES)[number]) ? next : PAGE_SIZES[0];
    if (size === limit.value) return Promise.resolve();
    limit.value = size;
    page.value = 1;
    return load();
  }

  return {
    rows,
    total,
    page,
    limit,
    loading,
    error,
    loaded,
    notice,
    pageCount,
    hasData,
    bind,
    reset,
    load,
    reload,
    setPage,
    setLimit,
  };
}
