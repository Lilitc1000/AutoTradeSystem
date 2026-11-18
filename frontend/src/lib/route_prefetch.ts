/** 路由模块空闲预取（行情列表 → 品种详情 SymbolView）。
 *
 * 背景：首次点击品种卡片时 SymbolView 的 chunk 还未下载，点击后要等网络 + 解析，
 * 详情页首屏会慢一拍。列表首屏稳定后利用浏览器空闲提前加载即可（不改变路由，
 * 只加载模块；用户点击仍由 vue-router 正常跳转）。
 *
 * 约定：
 *  - **成功只 import 一次**：模块级 promise 缓存，首屏调度与卡片 hover 共享；
 *    成功后续调用直接复用（loaded 短路），不会重复请求 chunk；
 *  - **失败允许重试一次**：chunk 失败常见于发布瞬间旧文件名 404，保留失败 promise
 *    会让本会话永远不再加载。失败后清空 promise 以便下一次调用重试，但总尝试次数
 *    封顶（初试 + 1 次重试），避免 hover 每次触发都对坏 chunk 发请求形成风暴；
 *  - **失败静默**：预取失败不影响列表渲染/点击——点击时 vue-router 的 import()
 *    会重新按需加载；这里绝不向调用方抛错，调用方可安全 `void prefetchSymbolView()`；
 *  - **空闲调度**：优先 `requestIdleCallback(timeout=2000ms)`，同时 `setTimeout(1000ms)`
 *    兜底（持续高频 tick/动画可能让 rIC 迟迟不触发）；两条路径只执行一次；
 *  - 不阻塞首屏：只在列表已有品种（首屏稳定）后才调度，且执行时机交给空闲/兜底。
 */

/** rIC 的最长等待：即使浏览器一直不空闲，2s 内也执行。 */
export const SYMBOL_VIEW_PREFETCH_IDLE_TIMEOUT_MS = 2_000;

/** setTimeout 兜底：rIC 不可用或迟迟不回调时，1s 后强制预取。 */
export const SYMBOL_VIEW_PREFETCH_FALLBACK_MS = 1_000;

/** 总尝试次数上限：初试失败后只允许重试一次，之后视为放弃（避免坏 chunk 风暴）。 */
export const SYMBOL_VIEW_PREFETCH_MAX_ATTEMPTS = 2;

type ModuleLoader = () => Promise<unknown>;

let _loadPromise: Promise<void> | null = null;
let _loaded = false;
/** 已发生的加载尝试次数（含失败），用于封顶重试。 */
let _attempts = 0;
/** 已有一个空闲调度在等待执行：hover/首屏重复触发不再新增定时器。 */
let _idlePending = false;

/** 预取 SymbolView 模块：并发/重复调用共享同一次尝试；失败后清空 promise 允许重试一次。
 *  无论成功失败都不向调用方抛错。 */
export function prefetchSymbolView(loader: ModuleLoader = _loadSymbolView): Promise<void> {
  if (_loadPromise !== null) return _loadPromise;
  if (_loaded) return Promise.resolve();
  _attempts += 1;
  const attempt = _attempts;
  const promise = (async () => {
    try {
      await loader();
      _loaded = true;
    } catch {
      // 预取失败静默：点击时路由会重新按需加载，列表不能因此报错/阻塞。
      // 达到尝试上限后标记完成（放弃），后续调用不再请求；未达上限保留重试机会。
      if (attempt >= SYMBOL_VIEW_PREFETCH_MAX_ATTEMPTS) _loaded = true;
    }
  })();
  _loadPromise = promise;
  void promise.then(() => {
    // 成功由 _loaded 短路；失败释放 in-flight 标记，让下一次调用发起唯一一次重试。
    if (_loadPromise === promise) _loadPromise = null;
  });
  return promise;
}

/** 是否已完成预取：成功，或失败重试已用尽。首次失败后仍为 false（可重试）。 */
export function isSymbolViewPrefetched(): boolean {
  return _loaded;
}

/** 空闲调度一次 SymbolView 预取：rIC 2s 超时 + setTimeout 1s 兜底，双触发只执行一次。
 *  返回取消函数；只取消「尚未开始的调度」，不会中断已开始的 import。 */
export function prefetchSymbolViewWhenIdle(loader?: ModuleLoader): () => void {
  if (typeof window === "undefined") return () => {};
  // 已加载（或失败重试已用尽）→ 不再调度；失败但仍有重试机会时允许再次调度。
  if (_loaded || _loadPromise !== null || _idlePending) return () => {};
  _idlePending = true;

  let settled = false;
  let idleHandle: number | null = null;
  let fallbackTimer: number | null = null;

  const clearScheduled = (): void => {
    if (idleHandle !== null) {
      if (typeof window.cancelIdleCallback === "function") window.cancelIdleCallback(idleHandle);
      idleHandle = null;
    }
    if (fallbackTimer !== null) {
      window.clearTimeout(fallbackTimer);
      fallbackTimer = null;
    }
  };

  const run = (): void => {
    if (settled) return;
    settled = true;
    _idlePending = false;
    clearScheduled();
    void prefetchSymbolView(loader);
  };

  if (typeof window.requestIdleCallback === "function") {
    idleHandle = window.requestIdleCallback(run, {
      timeout: SYMBOL_VIEW_PREFETCH_IDLE_TIMEOUT_MS,
    });
  }
  // 兜底：rIC 不存在或一直不空闲时也要在列表稳定后加载。rIC 若同步回调（测试替身），
  // 此时已 settled，不再挂多余的 timer。
  if (!settled) {
    fallbackTimer = window.setTimeout(run, SYMBOL_VIEW_PREFETCH_FALLBACK_MS);
  }

  return () => {
    if (settled) return;
    settled = true;
    _idlePending = false;
    clearScheduled();
  };
}

/** 仅供单测/HMR：清空一次性缓存（window 上的定时器由调用方取消）。 */
export function resetSymbolViewPrefetch(): void {
  _loadPromise = null;
  _loaded = false;
  _attempts = 0;
  _idlePending = false;
}

function _loadSymbolView(): Promise<unknown> {
  return import("../views/SymbolView.vue");
}
