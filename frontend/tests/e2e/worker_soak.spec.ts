/** T3 真实浏览器最终主线程 soak（2026-11-19 worker-soak）。
 *
 *  派发验收口径：
 *  - 真实登录；列表↔详情 20 次往返，每 2 次采样 heap / DOM nodes / listeners /
 *    EventSource / Worker 存活与处理计数 / KLine init / FPS / longtask；
 *  - 详情静置 5 分钟，期间 hidden/visible 一次；记录增长百分比与 GC 后 baseline；
 *  - 对照 Worker 是否真正解析批量帧（运行时 Worker 实例 + postMessage/回包计数；
 *    Playwright worker 事件 + worker 脚本请求），并单独用 vite build 验证构建产物；
 *  - 目标：DOM/listeners 相对基线 <10%、行情 EventSource=1、KLine=1、无长期增长。
 *
 *  证据：每行 `WORKER_SOAK_SAMPLE {json}`、最终 `WORKER_SOAK_SUMMARY {json}`；
 *  E2E_SHOT_DIR 指向 20261119/worker-soak。
 */
import { expect, test, type Page } from "@playwright/test";
import { login } from "./e2e_helpers";

const EVID_DIR = process.env.E2E_SHOT_DIR || "";
const ROUNDS = 20;
const LIST_MS = 8_000;
const DETAIL_MS = 8_000;
const IDLE_TOTAL_MS = 300_000;
const IDLE_STEP_MS = 60_000;
const GROWTH_LIMIT = 0.1;

test.use({ launchOptions: { args: ["--js-flags=--expose-gc"] } });

interface LooseCdp {
  // CDP 是动态协议：命令返回值/事件负载随 method 变化，保留 any 作为协议边界。
  send(method: string, params?: Record<string, unknown>): Promise<any>;
  on(event: string, handler: (payload: unknown) => void): void;
  off(event: string, handler: (payload: unknown) => void): void;
}

/** CDP `DOM.getDetachedDomNodes` 的最小返回结构（Playwright 未暴露该实验域类型）。 */
interface DetachedNodeDescriptor {
  nodeName?: string;
  treeNode?: { nodeName?: string };
}

/** 允许替换 createElement 的 document（soak 统计 canvas 创建次数）。 */
type PatchedDocument = Document & {
  createElement(tag: string, options?: ElementCreationOptions): HTMLElement;
};

/** soak 脚本注入到 window 上的控制函数。 */
type SoakWindow = Window & { __soakSetHidden: (hidden: boolean) => void };

interface Sample {
  phase: string;
  round: number;
  heapNoGc: number | null;
  heapUsed: number;
  heapTotal: number;
  domNodes: number;
  documents: number;
  listeners: number;
  detached: number;
  esCreated: number;
  esActiveTotal: number;
  esMarketActive: number;
  esMarketUrls: string[];
  workerLive: number;
  workerCreated: number;
  workerPostMessages: number;
  workerResponses: number;
  workerUrls: string[];
  playwrightWorkers: number;
  playwrightWorkerUrls: string[];
  klineContainers: number;
  klineIdentity: boolean;
  canvasCreated: number;
  canvasTotal: number;
  klineCanvases: number;
  scrollHeight: number;
  diag: Record<string, unknown>;
  fps: number;
  longtaskCount: number;
  longtaskTotalMs: number;
  longtaskMaxMs: number;
  longtaskDeltaCount: number;
  longtaskDeltaMs: number;
  at: number;
}

interface Summary {
  symbol: string;
  listCount: number;
  rounds: number;
  baseline: Sample | null;
  final: Sample | null;
  nodeGrowth: number | null;
  listenerGrowth: number | null;
  heapGrowth: number | null;
  maxEsMarketActive: number;
  minEsMarketActive: number;
  klineIdentityStable: boolean;
  canvasCreatedDelta: number;
  detailIdle: Sample[];
  detailIdleHeapGrowth: number | null;
  detailIdleNodeGrowth: number | null;
  detailIdleListenerGrowth: number | null;
  postGc: Sample | null;
  postGcNodeDelta: number | null;
  postGcListenerDelta: number | null;
  postGcHeapDelta: number | null;
  gcAvailable: boolean;
  worker: {
    liveMax: number;
    created: number;
    postMessages: number;
    responses: number;
    responseRatio: number;
    playwrightWorkersMax: number;
    urls: string[];
    networkWorkerRequests: string[];
    used: boolean;
  };
  hidden: Record<string, unknown>;
  screenshotDir: string;
  failures: string[];
}

const samples: Sample[] = [];
const summary: Summary = {
  symbol: "",
  listCount: 0,
  rounds: ROUNDS,
  baseline: null,
  final: null,
  nodeGrowth: null,
  listenerGrowth: null,
  heapGrowth: null,
  maxEsMarketActive: 0,
  minEsMarketActive: 0,
  klineIdentityStable: true,
  canvasCreatedDelta: 0,
  detailIdle: [],
  detailIdleHeapGrowth: null,
  detailIdleNodeGrowth: null,
  detailIdleListenerGrowth: null,
  postGc: null,
  postGcNodeDelta: null,
  postGcListenerDelta: null,
  postGcHeapDelta: null,
  gcAvailable: false,
  worker: {
    liveMax: 0,
    created: 0,
    postMessages: 0,
    responses: 0,
    responseRatio: 0,
    playwrightWorkersMax: 0,
    urls: [],
    networkWorkerRequests: [],
    used: false,
  },
  hidden: {},
  screenshotDir: EVID_DIR,
  failures: [],
};

let prevLong = { count: 0, total: 0 };

async function measureFps(page: Page, ms = 1000): Promise<number> {
  return page.evaluate(
    (windowMs) =>
      new Promise<number>((resolve) => {
        let frames = 0;
        const start = performance.now();
        let done = false;
        const finish = () => {
          if (done) return;
          done = true;
          resolve((frames * 1000) / Math.max(1, performance.now() - start));
        };
        const timer = setTimeout(finish, windowMs + 800);
        const step = (t: number) => {
          frames += 1;
          if (t - start >= windowMs) {
            clearTimeout(timer);
            finish();
            return;
          }
          requestAnimationFrame(step);
        };
        requestAnimationFrame(step);
      }),
    ms,
  );
}

async function sample(
  page: Page,
  cdp: LooseCdp,
  round: number,
  phase: string,
  doGc = true,
): Promise<Sample> {
  const heapNoGc = await page.evaluate(() => {
    const memory = (performance as unknown as { memory?: { usedJSHeapSize?: number } }).memory;
    return typeof memory?.usedJSHeapSize === "number" ? memory.usedJSHeapSize : null;
  });
  if (doGc) {
    await cdp.send("HeapProfiler.collectGarbage");
    await page.waitForTimeout(250);
  }
  const heap = await cdp.send("Runtime.getHeapUsage");
  const dom = await cdp.send("Memory.getDOMCounters");
  let detachedNodes: DetachedNodeDescriptor[];
  try {
    const detached = await cdp.send("DOM.getDetachedDomNodes");
    detachedNodes = Array.isArray(detached?.detachedNodes) ? detached.detachedNodes : [];
  } catch {
    detachedNodes = [];
  }
  const pageState = await page.evaluate(() => {
    const scope = window as unknown as Record<string, unknown>;
    const counters = scope.__soak as {
      created: number;
      instances: Set<EventSource>;
      canvasCreated: number;
      longtasks: { count: number; total: number; max: number };
      workers: {
        created: number;
        postMessages: number;
        responses: number;
        urls: string[];
        live: Set<Worker>;
      };
    };
    let activeTotal = 0;
    let marketActive = 0;
    const marketUrls: string[] = [];
    for (const instance of [...counters.instances]) {
      if (!instance || instance.readyState === 2) {
        counters.instances.delete(instance);
        continue;
      }
      activeTotal += 1;
      let decoded: string;
      try {
        decoded = decodeURIComponent(String(instance.url || ""));
      } catch {
        decoded = String(instance.url || "");
      }
      if (/md\.(tick|bar|quotes)\./.test(decoded)) {
        marketActive += 1;
        marketUrls.push(decoded);
      }
    }
    const kline = document.querySelector<HTMLElement>(".kline-dom");
    return {
      esCreated: counters.created,
      esActiveTotal: activeTotal,
      esMarketActive: marketActive,
      esMarketUrls: marketUrls,
      workerLive: counters.workers.live.size,
      workerCreated: counters.workers.created,
      workerPostMessages: counters.workers.postMessages,
      workerResponses: counters.workers.responses,
      workerUrls: [...counters.workers.urls],
      canvasCreated: counters.canvasCreated,
      longtasks: { ...counters.longtasks },
      canvasTotal: document.querySelectorAll("canvas").length,
      klineContainers: document.querySelectorAll(".kline-dom").length,
      klineCanvases: document.querySelectorAll(".kline-dom canvas").length,
      klineIdentity: Boolean(scope.__soakKlineEl) && scope.__soakKlineEl === kline,
      scrollHeight: document.documentElement.scrollHeight,
      diag: { ...((scope.__ATS_MARKET_DIAG__ as Record<string, unknown>) ?? {}) },
    };
  });
  const playwrightWorkers = page.workers();
  const fps = await measureFps(page);
  const long = pageState.longtasks;
  const value: Sample = {
    phase,
    round,
    heapNoGc,
    heapUsed: heap.usedSize,
    heapTotal: heap.totalSize,
    domNodes: dom.nodes,
    documents: dom.documents,
    listeners: dom.jsEventListeners,
    detached: detachedNodes.length,
    esCreated: pageState.esCreated,
    esActiveTotal: pageState.esActiveTotal,
    esMarketActive: pageState.esMarketActive,
    esMarketUrls: pageState.esMarketUrls,
    workerLive: pageState.workerLive,
    workerCreated: pageState.workerCreated,
    workerPostMessages: pageState.workerPostMessages,
    workerResponses: pageState.workerResponses,
    workerUrls: pageState.workerUrls,
    playwrightWorkers: playwrightWorkers.length,
    playwrightWorkerUrls: playwrightWorkers.map((worker) => worker.url()),
    klineContainers: pageState.klineContainers,
    klineIdentity: pageState.klineIdentity,
    canvasCreated: pageState.canvasCreated,
    canvasTotal: pageState.canvasTotal,
    klineCanvases: pageState.klineCanvases,
    scrollHeight: pageState.scrollHeight,
    diag: pageState.diag,
    fps: Math.round(fps * 10) / 10,
    longtaskCount: long.count,
    longtaskTotalMs: Math.round(long.total * 10) / 10,
    longtaskMaxMs: Math.round(long.max * 10) / 10,
    longtaskDeltaCount: long.count - prevLong.count,
    longtaskDeltaMs: Math.round((long.total - prevLong.total) * 10) / 10,
    at: Date.now(),
  };
  prevLong = { count: long.count, total: long.total };
  samples.push(value);
  console.log(`WORKER_SOAK_SAMPLE ${JSON.stringify(value)}`);
  return value;
}

async function waitForList(page: Page): Promise<void> {
  await page.waitForURL((url) => url.pathname === "/market", { timeout: 20_000 });
  await expect(page.locator('[data-testid="market-card"]').first()).toBeVisible({ timeout: 20_000 });
  await page.waitForTimeout(400);
  const count = await page.locator('[data-testid="market-card"]').count();
  if (count < 50) {
    await expect
      .poll(() => page.locator('[data-testid="market-card"]').count(), { timeout: 20_000 })
      .toBeGreaterThanOrEqual(50);
  }
}

async function openDetail(page: Page, symbol: string): Promise<void> {
  await page.locator(`[data-testid="market-card"][data-symbol="${symbol}"]`).click();
  await page.waitForURL((url) => url.pathname === `/market/${symbol}`, { timeout: 20_000 });
  await expect(page.locator(".kline-dom")).toBeVisible({ timeout: 30_000 });
  await expect(page.locator(".kline-dom")).toHaveAttribute("data-window-bars", /^\d+$/);
  await page.waitForTimeout(500);
}

function pctChange(start: number | null, end: number | null): number | null {
  if (start === null || end === null) return null;
  if (start === 0) return end === 0 ? 0 : Infinity;
  return (end - start) / start;
}

test.describe("最终主线程 soak：列表↔详情 + Worker 实际使用 @real-feed", () => {
  test("20 次往返 + 详情静置 5 分钟 + hidden/visible + GC 基线", async ({ page, context }) => {
    test.setTimeout(1_500_000);
    const pageErrors: string[] = [];
    const consoleLines: string[] = [];
    const workerRequests: string[] = [];
    page.on("pageerror", (error) => pageErrors.push(error.message));
    page.on("console", (message) => consoleLines.push(`${message.type()}: ${message.text()}`));
    page.on("worker", (worker) => {
      console.log(`WORKER_SOAK_WORKER_EVENT ${worker.url()}`);
    });
    page.on("request", (request) => {
      const url = request.url();
      if (/worker/i.test(url) && /\.(ts|js)(\?|$)/.test(url)) workerRequests.push(url);
    });

    await page.addInitScript(() => {
      const scope = window as unknown as Record<string, unknown>;
      const counters = {
        created: 0,
        instances: new Set<EventSource>(),
        canvasCreated: 0,
        longtasks: { count: 0, total: 0, max: 0 },
        workers: {
          created: 0,
          postMessages: 0,
          responses: 0,
          urls: [] as string[],
          live: new Set<Worker>(),
        },
      };
      scope.__soak = counters;
      scope.__soakKlineEl = null;
      // EventSource 存活跟踪（只保留未关闭实例，避免把已关闭连接钉住）。
      try {
        const Native = window.EventSource;
        const TrackedEventSource = function (
          this: unknown,
          url: string | URL,
          init?: EventSourceInit,
        ) {
          const instance = new Native(url, init);
          counters.created += 1;
          counters.instances.add(instance);
          const nativeClose = instance.close.bind(instance);
          instance.close = () => {
            counters.instances.delete(instance);
            nativeClose();
          };
          return instance;
        } as unknown as typeof EventSource;
        TrackedEventSource.prototype = Native.prototype;
        for (const key of ["CONNECTING", "OPEN", "CLOSED"] as const) {
          try {
            Object.defineProperty(TrackedEventSource, key, {
              value: Native[key],
              enumerable: true,
              configurable: true,
            });
          } catch {
            /* 保留原生 */
          }
        }
        scope.EventSource = TrackedEventSource;
      } catch {
        /* EventSource 包装失败不阻塞采样 */
      }
      // canvas 创建计数：klinecharts.init 每次会新建 canvas，用于判断 KLine 是否重建。
      try {
        const createElement = document.createElement.bind(document);
        const patched = document as PatchedDocument;
        patched.createElement = (tag: string, options?: ElementCreationOptions) => {
          if (String(tag).toLowerCase() === "canvas") counters.canvasCreated += 1;
          return createElement(tag, options);
        };
      } catch {
        /* ignore */
      }
      // longtask 观察。
      try {
        new PerformanceObserver((list) => {
          for (const entry of list.getEntries()) {
            counters.longtasks.count += 1;
            counters.longtasks.total += entry.duration;
            counters.longtasks.max = Math.max(counters.longtasks.max, entry.duration);
          }
        }).observe({ entryTypes: ["longtask"] });
      } catch {
        /* ignore */
      }
      // Worker 构造/postMessage/回包计数：证明批量帧确实由 Worker 解析，而非主线程回退。
      try {
        const NativeWorker = window.Worker;
        const track = counters.workers;
        const proto = NativeWorker.prototype;
        const desc = Object.getOwnPropertyDescriptor(proto, "onmessage");
        const TrackedWorker = function (this: unknown, url: string | URL, options?: WorkerOptions) {
          const worker = new NativeWorker(url, options);
          track.created += 1;
          track.urls.push(String(url));
          track.live.add(worker);
          const nativePost = worker.postMessage.bind(worker);
          worker.postMessage = ((message: unknown, transfer?: Transferable[]) => {
            track.postMessages += 1;
            if (transfer === undefined) return nativePost(message);
            return nativePost(message, transfer);
          }) as typeof worker.postMessage;
          let handler: ((event: MessageEvent) => void) | null = null;
          Object.defineProperty(worker, "onmessage", {
            configurable: true,
            get: () => handler,
            set: (fn: ((event: MessageEvent) => void) | null) => {
              handler = typeof fn === "function" ? fn : null;
              const wrapped =
                handler === null
                  ? null
                  : (event: MessageEvent) => {
                      track.responses += 1;
                      handler!(event);
                    };
              if (desc?.set) desc.set.call(worker, wrapped);
              else if (wrapped) worker.addEventListener("message", wrapped);
            },
          });
          const nativeTerminate = worker.terminate.bind(worker);
          worker.terminate = (() => {
            track.live.delete(worker);
            return nativeTerminate();
          }) as typeof worker.terminate;
          return worker;
        } as unknown as typeof Worker;
        TrackedWorker.prototype = NativeWorker.prototype;
        scope.Worker = TrackedWorker;
      } catch {
        /* Worker 包装失败则仍可用 Playwright worker 事件验证 */
      }
      // headless 下等价模拟标签页 hidden/visible。
      scope.__soakSetHidden = (hidden: boolean) => {
        Object.defineProperty(document, "hidden", { configurable: true, get: () => hidden });
        Object.defineProperty(document, "visibilityState", {
          configurable: true,
          get: () => (hidden ? "hidden" : "visible"),
        });
        document.dispatchEvent(new Event("visibilitychange"));
      };
    });

    // 真实登录（run_e2e.sh 播种的临时账号）。
    await login(page);
    await page.goto("/market");
    await waitForList(page);
    summary.gcAvailable = await page.evaluate(
      () => typeof (window as unknown as { gc?: () => void }).gc === "function",
    );

    const symbol = await page.evaluate(() => {
      const target =
        document.querySelector<HTMLElement>('[data-testid="market-card"][data-symbol="rb"]') ??
        document.querySelector<HTMLElement>('[data-testid="market-card"]');
      return target?.dataset.symbol ?? "";
    });
    expect(symbol).not.toBe("");
    summary.symbol = symbol;
    summary.listCount = await page.locator('[data-testid="market-card"]').count();
    if (EVID_DIR) await page.screenshot({ path: `${EVID_DIR}/list-baseline.png` });

    const cdp = (await context.newCDPSession(page)) as unknown as LooseCdp;
    await cdp.send("HeapProfiler.enable");
    await cdp.send("Runtime.enable");
    await cdp.send("DOM.enable");

    // 预热一轮：让列表/详情 KeepAlive 缓存就绪，并记录 KLine 容器身份。
    await openDetail(page, symbol);
    await page.evaluate(() => {
      (window as unknown as Record<string, unknown>).__soakKlineEl =
        document.querySelector(".kline-dom");
    });
    await sample(page, cdp, 0, "detail-warmup");
    if (EVID_DIR) await page.screenshot({ path: `${EVID_DIR}/detail-warmup.png` });
    await page.goBack();
    await waitForList(page);
    const baseline = await sample(page, cdp, 0, "list-baseline");
    summary.baseline = baseline;

    // 20 次往返：每次列表 8s、详情 8s；每 2 次在列表/详情各采样一次。
    for (let round = 1; round <= ROUNDS; round += 1) {
      await openDetail(page, symbol);
      await page.waitForTimeout(DETAIL_MS);
      if (round % 2 === 0) await sample(page, cdp, round, "detail");
      await page.goBack();
      await waitForList(page);
      await page.waitForTimeout(LIST_MS);
      if (round % 2 === 0) await sample(page, cdp, round, "list");
    }
    const final = samples[samples.length - 1];
    summary.final = final;
    summary.nodeGrowth = pctChange(baseline.domNodes, final.domNodes);
    summary.listenerGrowth = pctChange(baseline.listeners, final.listeners);
    summary.heapGrowth = pctChange(baseline.heapUsed, final.heapUsed);
    const marketEs = samples.map((item) => item.esMarketActive);
    summary.maxEsMarketActive = Math.max(...marketEs);
    summary.minEsMarketActive = Math.min(...marketEs);
    summary.klineIdentityStable = samples
      .filter((item) => item.phase.startsWith("detail"))
      .every((item) => item.klineIdentity);
    const warm = samples.find((item) => item.phase === "detail-warmup");
    summary.canvasCreatedDelta = final.canvasCreated - (warm?.canvasCreated ?? final.canvasCreated);
    const allWorkers = samples;
    summary.worker.liveMax = Math.max(...allWorkers.map((item) => item.workerLive));
    summary.worker.created = Math.max(...allWorkers.map((item) => item.workerCreated));
    summary.worker.postMessages = Math.max(...allWorkers.map((item) => item.workerPostMessages));
    summary.worker.responses = Math.max(...allWorkers.map((item) => item.workerResponses));
    summary.worker.playwrightWorkersMax = Math.max(
      ...allWorkers.map((item) => item.playwrightWorkers),
    );
    summary.worker.urls = [...new Set(allWorkers.flatMap((item) => item.workerUrls))];
    summary.worker.networkWorkerRequests = [...new Set(workerRequests)];
    summary.worker.responseRatio =
      summary.worker.postMessages > 0
        ? summary.worker.responses / summary.worker.postMessages
        : 0;
    summary.worker.used =
      summary.worker.created > 0 && summary.worker.postMessages > 0 && summary.worker.responses > 0;

    // 详情静置 5 分钟；期间执行一次 hidden/visible。
    await openDetail(page, symbol);
    const idleStart = await sample(page, cdp, 0, "detail-idle-0");
    summary.detailIdle.push(idleStart);
    if (EVID_DIR) await page.screenshot({ path: `${EVID_DIR}/detail-idle-start.png` });

    let quoteRequests = 0;
    const quoteTimes: { at: number }[] = [];
    page.on("request", (request) => {
      if (/\/api\/market\/quote\?/.test(request.url())) {
        quoteRequests += 1;
        quoteTimes.push({ at: Date.now() });
      }
    });

    let hiddenChecked = false;
    const idleEndAt = Date.now() + IDLE_TOTAL_MS;
    let idleIndex = 0;
    while (Date.now() < idleEndAt) {
      const wait = Math.min(IDLE_STEP_MS, idleEndAt - Date.now());
      if (wait > 0) await page.waitForTimeout(wait);
      idleIndex += 1;
      const value = await sample(page, cdp, idleIndex, `detail-idle-${idleIndex * 60}s`);
      summary.detailIdle.push(value);

      if (!hiddenChecked) {
        hiddenChecked = true;
        const beforeHidden = value;
        const requestsBeforeHide = quoteRequests;
        await page.evaluate(() => (window as unknown as SoakWindow).__soakSetHidden(true));
        await page.waitForTimeout(200);
        const hiddenState = await page.evaluate(() => ({
          hidden: document.hidden,
          visibilityState: document.visibilityState,
        }));
        await page.waitForTimeout(1_300);
        const requestsWhileHidden = quoteRequests - requestsBeforeHide;
        const shownAt = Date.now();
        await page.evaluate(() => (window as unknown as SoakWindow).__soakSetHidden(false));
        await page.waitForTimeout(1_500);
        const visibleState = await page.evaluate(() => ({
          hidden: document.hidden,
          visibilityState: document.visibilityState,
        }));
        const firstAfterShowMs =
          quoteTimes.filter((item) => item.at >= shownAt).map((item) => item.at - shownAt)[0] ??
          null;
        summary.hidden = {
          simulated: true,
          beforeHidden: {
            heapUsed: beforeHidden.heapUsed,
            domNodes: beforeHidden.domNodes,
            listeners: beforeHidden.listeners,
            fps: beforeHidden.fps,
          },
          hiddenState,
          visibleState,
          requestsBeforeHide,
          requestsWhileHidden,
          quoteRequestsAfterShow: quoteRequests,
          refillRequestMs: firstAfterShowMs,
          refillObserved: firstAfterShowMs !== null,
        };
      }
    }
    summary.detailIdleHeapGrowth = pctChange(
      idleStart.heapUsed,
      summary.detailIdle[summary.detailIdle.length - 1].heapUsed,
    );
    summary.detailIdleNodeGrowth = pctChange(
      idleStart.domNodes,
      summary.detailIdle[summary.detailIdle.length - 1].domNodes,
    );
    summary.detailIdleListenerGrowth = pctChange(
      idleStart.listeners,
      summary.detailIdle[summary.detailIdle.length - 1].listeners,
    );

    // GC 后 baseline：优先 window.gc 多次，否则 CDP collectGarbage 多次。
    const gcRounds = await page.evaluate(() => {
      const gc = (window as unknown as { gc?: () => void }).gc;
      if (typeof gc !== "function") return 0;
      gc();
      gc();
      gc();
      return 3;
    });
    if (gcRounds === 0) {
      for (let i = 0; i < 3; i += 1) await cdp.send("HeapProfiler.collectGarbage");
    }
    await page.waitForTimeout(1_000);
    const postGc = await sample(page, cdp, 0, "detail-post-gc");
    summary.postGc = postGc;
    summary.postGcNodeDelta = pctChange(baseline.domNodes, postGc.domNodes);
    summary.postGcListenerDelta = pctChange(baseline.listeners, postGc.listeners);
    summary.postGcHeapDelta = pctChange(baseline.heapUsed, postGc.heapUsed);

    await page.goBack();
    await waitForList(page);
    if (EVID_DIR) await page.screenshot({ path: `${EVID_DIR}/list-final.png` });

    // 判定。
    const failures = summary.failures;
    if (summary.nodeGrowth === null || summary.nodeGrowth >= GROWTH_LIMIT) {
      failures.push(`列表 DOM nodes 增长 ${(100 * (summary.nodeGrowth ?? 0)).toFixed(2)}% ≥ 10%`);
    }
    if (summary.listenerGrowth === null || summary.listenerGrowth >= GROWTH_LIMIT) {
      failures.push(`列表 listeners 增长 ${(100 * (summary.listenerGrowth ?? 0)).toFixed(2)}% ≥ 10%`);
    }
    if (summary.maxEsMarketActive > 1) {
      failures.push(`行情 EventSource 存活峰值 ${summary.maxEsMarketActive} > 1`);
    }
    if (summary.final !== null && summary.final.esMarketActive !== 1) {
      failures.push(`最终列表行情 EventSource=${summary.final.esMarketActive}（目标 1）`);
    }
    if (!summary.klineIdentityStable) failures.push("KLine 容器 .kline-dom 身份在往返中变化（疑似重建）");
    if (summary.canvasCreatedDelta > 0) {
      failures.push(`首次详情后新增 canvas ${summary.canvasCreatedDelta} 个（疑似 KLine 重建）`);
    }
    const detailKlineCounts = samples
      .filter((item) => item.phase.startsWith("detail"))
      .map((item) => item.klineContainers);
    if (detailKlineCounts.some((count) => count !== 1)) {
      failures.push(`详情态 .kline-dom 数量出现 ${[...new Set(detailKlineCounts)].join("/")}（目标恒 1）`);
    }
    if (summary.detailIdleNodeGrowth === null || summary.detailIdleNodeGrowth >= GROWTH_LIMIT) {
      failures.push(`详情静置 DOM 增长 ${(100 * (summary.detailIdleNodeGrowth ?? 0)).toFixed(2)}% ≥ 10%`);
    }
    if (summary.detailIdleListenerGrowth === null || summary.detailIdleListenerGrowth >= GROWTH_LIMIT) {
      failures.push(`详情静置 listeners 增长 ${(100 * (summary.detailIdleListenerGrowth ?? 0)).toFixed(2)}% ≥ 10%`);
    }
    if (!summary.worker.used) {
      failures.push(
        `Worker 未实际处理批量帧（created=${summary.worker.created}, post=${summary.worker.postMessages}, responses=${summary.worker.responses}）`,
      );
    }
    if (summary.worker.liveMax > 1) {
      failures.push(`Worker 存活峰值 ${summary.worker.liveMax} > 1（疑似未 terminate）`);
    }
    if (summary.postGcNodeDelta === null || summary.postGcNodeDelta >= GROWTH_LIMIT) {
      failures.push(`GC 后 DOM 相对基线增长 ${(100 * (summary.postGcNodeDelta ?? 0)).toFixed(2)}% ≥ 10%`);
    }
    if (summary.postGcListenerDelta === null || summary.postGcListenerDelta >= GROWTH_LIMIT) {
      failures.push(`GC 后 listeners 相对基线增长 ${(100 * (summary.postGcListenerDelta ?? 0)).toFixed(2)}% ≥ 10%`);
    }
    if (pageErrors.length > 0) failures.push(`页面错误：${pageErrors.slice(0, 3).join(" | ")}`);

    summary.worker.networkWorkerRequests = [...new Set(workerRequests)];
    console.log(`WORKER_SOAK_SUMMARY ${JSON.stringify(summary)}`);
    expect(failures, JSON.stringify(failures)).toEqual([]);
  });
});
