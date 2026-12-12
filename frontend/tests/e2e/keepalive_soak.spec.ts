/** T3 真实浏览器 soak 验收：行情中心 ↔ 活跃品种详情 KeepAlive 往返内存/订阅/DOM 稳定性。
 *
 *  判据（派发口径）：
 *  - 20 次 /market ↔ /market/:symbol 往返，每 2 次采样 heap / DOM nodes / listeners /
 *    EventSource / detached DOM / KLine 容器复用 / 列表卡片复用 / rAF FPS / longtask；
 *  - DOM nodes、jsEventListeners 相对基线增长 < 10%；行情 EventSource 存活 ≤ 1；
 *    KLine 图表实例仅 1（.kline-dom 元素身份复用 + canvas 新建数不增）；返回列表不重建卡片；
 *  - 详情页静置 5 分钟，heap/DOM/listener 不持续增长；页面隐藏暂停图表几何、恢复补一次报价；
 *  - 若仍有线性增长，抓 allocation sampling top 与 detached 节点 retainer 链。
 *
 *  证据：每行 `KEEPALIVE_SAMPLE {json}`、最终 `KEEPALIVE_SUMMARY {json}`，
 *  运行脚本重定向到 20261119/keepalive-soak/。截图目录走 E2E_SHOT_DIR（宿主预建）。
 */
import { expect, test, type Page } from "@playwright/test";
import { login } from "./e2e_helpers";

const EVID_DIR = process.env.E2E_SHOT_DIR || "";
const ROUNDS = 20;
const IDLE_TOTAL_MS = 300_000;
const IDLE_STEP_MS = 60_000;
const GROWTH_LIMIT = 0.1;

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

/** soak 脚本在列表卡片上打的 DOM 复用标记。 */
type SoakCardElement = HTMLElement & { __soakCard?: number };

/** 允许替换 createElement 的 document（soak 统计 canvas 创建次数）。 */
type PatchedDocument = Document & {
  createElement(tag: string, options?: ElementCreationOptions): HTMLElement;
};

/** soak 脚本注入到 window 上的控制函数。 */
type SoakWindow = Window & { __soakSetHidden: (hidden: boolean) => void };

interface Sample {
  phase: string;
  round: number;
  heapUsed: number;
  heapTotal: number;
  domNodes: number;
  documents: number;
  listeners: number;
  detached: number;
  detachedTop: string[];
  esCreated: number;
  esActiveTotal: number;
  esMarketActive: number;
  esMarketUrls: string[];
  canvasCreated: number;
  canvasTotal: number;
  klineContainers: number;
  klineCanvases: number;
  klineIdentity: boolean;
  cards: number;
  cardsReused: number;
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
  baselineCards: number;
  rounds: number;
  baseline: Sample | null;
  final: Sample | null;
  nodeGrowth: number | null;
  listenerGrowth: number | null;
  heapGrowth: number | null;
  maxEsMarketActive: number;
  klineIdentityStable: boolean;
  canvasCreatedDelta: number;
  cardsRebuilt: boolean;
  detailIdle: Sample[];
  detailIdleHeapGrowth: number | null;
  detailIdleNodeGrowth: number | null;
  detailIdleListenerGrowth: number | null;
  hidden: Record<string, unknown>;
  allocationTop: [string, number][];
  detachedRetainers: unknown;
  failures: string[];
}

const samples: Sample[] = [];
const detailIdle: Sample[] = [];
const summary: Summary = {
  symbol: "",
  listCount: 0,
  baselineCards: 0,
  rounds: ROUNDS,
  baseline: null,
  final: null,
  nodeGrowth: null,
  listenerGrowth: null,
  heapGrowth: null,
  maxEsMarketActive: 0,
  klineIdentityStable: true,
  canvasCreatedDelta: 0,
  cardsRebuilt: true,
  detailIdle: [],
  detailIdleHeapGrowth: null,
  detailIdleNodeGrowth: null,
  detailIdleListenerGrowth: null,
  hidden: {},
  allocationTop: [],
  detachedRetainers: null,
  failures: [],
};

let prevLong = { count: 0, total: 0 };

function logSample(sample: Sample): void {
  samples.push(sample);
  console.log(`KEEPALIVE_SAMPLE ${JSON.stringify(sample)}`);
}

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

async function sample(page: Page, cdp: LooseCdp, round: number, phase: string): Promise<Sample> {
  await cdp.send("HeapProfiler.collectGarbage");
  await page.waitForTimeout(250);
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
    const counters = (scope.__soak ?? {
      created: 0,
      instances: new Set<EventSource>(),
      canvasCreated: 0,
      longtasks: { count: 0, total: 0, max: 0 },
    }) as {
      created: number;
      instances: Set<EventSource>;
      canvasCreated: number;
      longtasks: { count: number; total: number; max: number };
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
    const cards = [...document.querySelectorAll<HTMLElement>('[data-testid="market-card"]')];
    const kline = document.querySelector<HTMLElement>(".kline-dom");
    return {
      initError: scope.__soakInitError ?? null,
      esCreated: counters.created,
      esActiveTotal: activeTotal,
      esMarketActive: marketActive,
      esMarketUrls: marketUrls,
      canvasCreated: counters.canvasCreated,
      longtasks: { ...counters.longtasks },
      canvasTotal: document.querySelectorAll("canvas").length,
      klineContainers: document.querySelectorAll(".kline-dom").length,
      klineCanvases: document.querySelectorAll(".kline-dom canvas").length,
      klineIdentity: Boolean(scope.__klineEl) && scope.__klineEl === kline,
      klineConnected: Boolean(kline && kline.isConnected),
      cards: cards.length,
      cardsReused: cards.filter((el) => (el as SoakCardElement).__soakCard !== undefined).length,
    };
  });
  const fps = await measureFps(page);
  const long = pageState.longtasks;
  if (pageState.initError) console.log(`KEEPALIVE_INIT_ERROR ${String(pageState.initError)}`);
  const sampleValue: Sample = {
    phase,
    round,
    heapUsed: heap.usedSize,
    heapTotal: heap.totalSize,
    domNodes: dom.nodes,
    documents: dom.documents,
    listeners: dom.jsEventListeners,
    detached: detachedNodes.length,
    detachedTop: detachedNodes
      .map((node) => String(node?.treeNode?.nodeName ?? node?.nodeName ?? "?"))
      .slice(0, 5),
    esCreated: pageState.esCreated,
    esActiveTotal: pageState.esActiveTotal,
    esMarketActive: pageState.esMarketActive,
    esMarketUrls: pageState.esMarketUrls,
    canvasCreated: pageState.canvasCreated,
    canvasTotal: pageState.canvasTotal,
    klineContainers: pageState.klineContainers,
    klineCanvases: pageState.klineCanvases,
    klineIdentity: pageState.klineIdentity,
    cards: pageState.cards,
    cardsReused: pageState.cardsReused,
    fps: Math.round(fps * 10) / 10,
    longtaskCount: long.count,
    longtaskTotalMs: Math.round(long.total * 10) / 10,
    longtaskMaxMs: Math.round(long.max * 10) / 10,
    longtaskDeltaCount: long.count - prevLong.count,
    longtaskDeltaMs: Math.round((long.total - prevLong.total) * 10) / 10,
    at: Date.now(),
  };
  prevLong = { count: long.count, total: long.total };
  logSample(sampleValue);
  return sampleValue;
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

async function snapshotJson(cdp: LooseCdp): Promise<any> {
  const chunks: string[] = [];
  const handler = (payload: unknown) =>
    chunks.push(String((payload as { chunk?: string }).chunk ?? ""));
  cdp.on("HeapProfiler.addHeapSnapshotChunk", handler);
  try {
    await cdp.send("HeapProfiler.takeHeapSnapshot", {
      reportProgress: false,
      treatGlobalObjectsAsRoots: true,
      captureNumericValue: false,
    });
  } finally {
    cdp.off("HeapProfiler.addHeapSnapshotChunk", handler);
  }
  return JSON.parse(chunks.join(""));
}

/** 从 heap snapshot 找 detached 节点并回溯 retainer 链（仅增长超标时调用）。 */
function analyzeDetached(snapshot: any): unknown {
  const meta = snapshot.snapshot.meta;
  const nodeFields: string[] = meta.node_fields;
  const edgeFields: string[] = meta.edge_fields;
  const nodeTypes: string[] = meta.node_types[0];
  const edgeTypes: string[] = meta.edge_types[0];
  const nodeIndex = Object.fromEntries(nodeFields.map((name, i) => [name, i]));
  const edgeIndex = Object.fromEntries(edgeFields.map((name, i) => [name, i]));
  const strings: string[] = snapshot.strings;
  const nodes: number[] = snapshot.nodes;
  const edges: number[] = snapshot.edges;
  const nf = nodeFields.length;
  const ef = edgeFields.length;
  const nodeCount = nodes.length / nf;
  const nodeName = (i: number) => strings[nodes[i * nf + nodeIndex.name]];
  const nodeType = (i: number) => nodeTypes[nodes[i * nf + nodeIndex.type]];
  const detachedIndexes: number[] = [];
  for (let i = 0; i < nodeCount; i += 1) {
    const name = nodeName(i);
    const detachedness = nodeIndex.detachedness === undefined ? 0 : nodes[i * nf + nodeIndex.detachedness];
    if (name.startsWith("Detached ") || detachedness === 2) detachedIndexes.push(i);
  }
  const reverse = new Map<number, { from: number; edge: string }[]>();
  let cursor = 0;
  for (let i = 0; i < nodeCount; i += 1) {
    const count = nodes[i * nf + nodeIndex.edge_count];
    for (let k = 0; k < count; k += 1, cursor += 1) {
      const to = edges[cursor * ef + edgeIndex.to_node];
      const type = edgeTypes[edges[cursor * ef + edgeIndex.type]];
      const raw = edges[cursor * ef + edgeIndex.name_or_index];
      const name = type === "element" || type === "hidden" ? String(raw) : strings[raw] ?? String(raw);
      const list = reverse.get(to) ?? [];
      list.push({ from: i, edge: name });
      reverse.set(to, list);
    }
  }
  const chains: { node: string; chain: string[] }[] = [];
  for (const index of detachedIndexes.slice(0, 5)) {
    const chain: string[] = [];
    let current = index;
    const seen = new Set<number>();
    for (let depth = 0; depth < 10; depth += 1) {
      seen.add(current);
      const parents = reverse.get(current) ?? [];
      const parent = parents.find((item) => !seen.has(item.from));
      if (!parent) break;
      chain.push(`${nodeType(parent.from)}:${nodeName(parent.from)}(.${parent.edge})`);
      current = parent.from;
    }
    chains.push({ node: `${nodeType(index)}:${nodeName(index)}`, chain });
  }
  const names: Record<string, number> = {};
  for (const index of detachedIndexes) names[nodeName(index)] = (names[nodeName(index)] ?? 0) + 1;
  return {
    detachedCount: detachedIndexes.length,
    topNames: Object.entries(names).sort((a, b) => b[1] - a[1]).slice(0, 10),
    chains,
  };
}

/** allocation sampling：按函数聚合 selfSize，返回 top N。 */
function allocationTop(profile: any, limit = 15): [string, number][] {
  const totals = new Map<string, number>();
  const walk = (node: any) => {
    const frame = node.callFrame ?? {};
    const url = String(frame.url ?? "").replace(/^https?:\/\/[^/]+/, "");
    const key = `${frame.functionName || "(anonymous)"} @ ${url}:${frame.lineNumber ?? 0}`;
    totals.set(key, (totals.get(key) ?? 0) + Number(node.selfSize ?? 0));
    for (const child of node.children ?? []) walk(child);
  };
  for (const node of profile?.head?.children ?? []) walk(node);
  return [...totals.entries()].sort((a, b) => b[1] - a[1]).slice(0, limit);
}

test.describe("KeepAlive 行情列表↔详情真实浏览器 soak @real-feed", () => {
  test("20 次往返 + 详情静置 5 分钟 + 可见性暂停/恢复", async ({ page }) => {
    test.setTimeout(1_200_000);
    const pageErrors: string[] = [];
    page.on("pageerror", (error) => pageErrors.push(error.message));

    await page.addInitScript(() => {
      const scope = window as unknown as Record<string, unknown>;
      const counters = {
        created: 0,
        // 只保留尚未关闭的连接：如果这里长期持有已关闭 EventSource，会把浏览器
        // 内部监听器一起钉住，jsEventListeners 会随往返线性增长（假泄漏）。
        instances: new Set<EventSource>(),
        canvasCreated: 0,
        longtasks: { count: 0, total: 0, max: 0 },
      };
      // 先挂上统计对象：后续任一 hook 抛错也不影响采样主流程。
      scope.__soak = counters;
      scope.__soakInitError = null;
      try {
        const Native = window.EventSource;
        // 不用 class extends：EventSource 的静态常量是只读属性，Object.assign 会抛错。
        // 用函数包装并返回原生实例，保证 readyState/close 行为完全是浏览器的。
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
            /* 保留原生行为即可 */
          }
        }
        scope.EventSource = TrackedEventSource;
      } catch (error) {
        scope.__soakInitError = `EventSource: ${String(error)}`;
      }
      try {
        const createElement = document.createElement.bind(document);
        const patched = document as PatchedDocument;
        patched.createElement = (tag: string, options?: ElementCreationOptions) => {
          if (String(tag).toLowerCase() === "canvas") counters.canvasCreated += 1;
          return createElement(tag, options);
        };
      } catch (error) {
        scope.__soakInitError = `${String(scope.__soakInitError ?? "")} createElement: ${String(error)}`;
      }
      try {
        new PerformanceObserver((list) => {
          for (const entry of list.getEntries()) {
            counters.longtasks.count += 1;
            counters.longtasks.total += entry.duration;
            counters.longtasks.max = Math.max(counters.longtasks.max, entry.duration);
          }
        }).observe({ entryTypes: ["longtask"] });
      } catch {
        /* longtask 不可用则保持 0 */
      }
      // 模拟标签页隐藏/恢复（真实 hidden 由浏览器控制，headless 下用事件等价模拟）。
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

    const symbol = await page.evaluate(() => {
      const target =
        document.querySelector<HTMLElement>('[data-testid="market-card"][data-symbol="rb"]') ??
        document.querySelector<HTMLElement>('[data-testid="market-card"]');
      return target?.dataset.symbol ?? "";
    });
    expect(symbol).not.toBe("");
    summary.symbol = symbol;

    // 标记列表卡片元素，用于判断返回列表是否复用同一批 DOM。
    const listCount = await page.evaluate(() => {
      const cards = [...document.querySelectorAll<HTMLElement>('[data-testid="market-card"]')];
      cards.forEach((el, index) => ((el as SoakCardElement).__soakCard = index));
      return cards.length;
    });
    summary.listCount = listCount;
    summary.baselineCards = listCount;
    if (EVID_DIR) await page.screenshot({ path: `${EVID_DIR}/list-baseline.png`, fullPage: false });

    // 预热一轮：让 MarketView/SymbolView 都进入 KeepAlive 缓存后再取基线。
    await openDetail(page, symbol);
    const cdp = (await page.context().newCDPSession(page)) as unknown as LooseCdp;
    await cdp.send("HeapProfiler.enable");
    await cdp.send("Runtime.enable");
    await cdp.send("DOM.enable");
    // 首次进入详情：记录图表容器身份与 canvas 基线。
    await page.evaluate(() => {
      const scope = window as unknown as Record<string, unknown>;
      scope.__klineEl = document.querySelector(".kline-dom");
    });
    await sample(page, cdp, 0, "detail-warmup");
    if (EVID_DIR) await page.screenshot({ path: `${EVID_DIR}/detail-warmup.png`, fullPage: false });
    await page.goBack();
    await waitForList(page);
    const baseline = await sample(page, cdp, 0, "list-baseline");
    summary.baseline = baseline;

    // 20 次往返；每 2 次在详情态与列表态各采样一次。
    for (let round = 1; round <= ROUNDS; round += 1) {
      await openDetail(page, symbol);
      if (round % 2 === 0) await sample(page, cdp, round, "detail");
      await page.goBack();
      await waitForList(page);
      if (round % 2 === 0) await sample(page, cdp, round, "list");
    }
    const final = samples[samples.length - 1];
    summary.final = final;
    summary.nodeGrowth = pctChange(baseline.domNodes, final.domNodes);
    summary.listenerGrowth = pctChange(baseline.listeners, final.listeners);
    summary.heapGrowth = pctChange(baseline.heapUsed, final.heapUsed);
    summary.maxEsMarketActive = Math.max(...samples.map((item) => item.esMarketActive));
    const detailSamples = samples.filter((item) => item.phase === "detail" || item.phase === "detail-warmup");
    summary.klineIdentityStable = detailSamples.every((item) => item.klineIdentity);
    summary.canvasCreatedDelta = final.canvasCreated - (detailSamples[0]?.canvasCreated ?? final.canvasCreated);
    const finalCards = await page.evaluate(() => {
      const cards = [...document.querySelectorAll<HTMLElement>('[data-testid="market-card"]')];
      return {
        total: cards.length,
        reused: cards.filter((el) => (el as SoakCardElement).__soakCard !== undefined).length,
      };
    });
    summary.cardsRebuilt = finalCards.total !== summary.listCount || finalCards.reused !== finalCards.total;

    // 详情静置 5 分钟：每 60s 采样 heap/DOM/listener；期间做一次隐藏/恢复。
    await openDetail(page, symbol);
    if (EVID_DIR) await page.screenshot({ path: `${EVID_DIR}/detail-idle-start.png`, fullPage: false });
    const idleStart = await sample(page, cdp, 0, "detail-idle-0");
    detailIdle.push(idleStart);

    // allocation sampling 覆盖静置窗口（若最终判定线性增长，可直接看 top）。
    await cdp.send("HeapProfiler.startSampling", {
      samplingInterval: 65536,
      includeObjectsCollectedByMajorGC: false,
      includeObjectsCollectedByMinorGC: false,
    });

    let quoteRequests = 0;
    const quoteTimes: { url: string; at: number }[] = [];
    page.on("request", (request) => {
      if (/\/api\/market\/quote\?/.test(request.url())) {
        quoteRequests += 1;
        quoteTimes.push({ url: request.url(), at: Date.now() });
      }
    });

    let hiddenChecked = false;
    const idleEndAt = Date.now() + IDLE_TOTAL_MS;
    let idleIndex = 0;
    while (Date.now() < idleEndAt) {
      const wait = Math.min(IDLE_STEP_MS, idleEndAt - Date.now());
      if (wait > 0) await page.waitForTimeout(wait);
      idleIndex += 1;
      const sampleValue = await sample(page, cdp, idleIndex, `detail-idle-${idleIndex * 60}s`);
      detailIdle.push(sampleValue);

      if (!hiddenChecked) {
        hiddenChecked = true;
        const kline = page.locator(".kline-dom");
        await kline.scrollIntoViewIfNeeded();
        const box = await kline.boundingBox();
        expect(box).not.toBeNull();
        const readHover = async () => Number((await kline.getAttribute("data-hover-index")) ?? -1);
        const hoverAt = async (xRatio: number) => {
          await page.mouse.move(
            box!.x + box!.width * xRatio,
            box!.y + box!.height * 0.45,
            { steps: 6 },
          );
        };
        // 先在可见状态把 hover 建立起来（否则隐藏后 index=-1 无法区分“暂停”与“鼠标没进去”）。
        await page.mouse.move(0, 0);
        await page.waitForTimeout(200);
        let indexBefore = -1;
        for (const ratio of [0.45, 0.5, 0.4, 0.55]) {
          await hoverAt(ratio);
          await page.waitForTimeout(400);
          indexBefore = await readHover();
          if (indexBefore >= 0) break;
        }
        // 隐藏：同一元素内换一个点，mousemove 被 paused 分支丢弃，index 应保持不变。
        await page.evaluate(() => (window as unknown as SoakWindow).__soakSetHidden(true));
        await page.waitForTimeout(300);
        await hoverAt(0.7);
        await page.waitForTimeout(700);
        const indexHidden = await readHover();
        const requestsBeforeShow = quoteRequests;
        const shownAt = Date.now();
        await page.evaluate(() => (window as unknown as SoakWindow).__soakSetHidden(false));
        await page.waitForTimeout(2500);
        const requestsAfterShow = quoteRequests;
        const firstAfterShowMs =
          quoteTimes.filter((item) => item.at >= shownAt).map((item) => item.at - shownAt)[0] ?? null;
        await hoverAt(0.3);
        await page.waitForTimeout(900);
        const indexShown = await readHover();
        summary.hidden = {
          indexBefore,
          indexHidden,
          indexShown,
          hoverBaselineValid: indexBefore >= 0,
          hoverFrozenWhileHidden: indexBefore >= 0 && indexHidden === indexBefore,
          hoverRestoredAfterShow: indexShown >= 0 && indexShown !== indexHidden,
          quoteRequestsBeforeShow: requestsBeforeShow,
          quoteRequestsAfterShow: requestsAfterShow,
          refillRequestMs: firstAfterShowMs,
          refillObserved: requestsAfterShow > requestsBeforeShow,
          simulated: true,
        };
      }
    }
    summary.detailIdle = detailIdle;
    summary.detailIdleHeapGrowth = pctChange(detailIdle[0].heapUsed, detailIdle[detailIdle.length - 1].heapUsed);
    summary.detailIdleNodeGrowth = pctChange(idleStart.domNodes, detailIdle[detailIdle.length - 1].domNodes);
    summary.detailIdleListenerGrowth = pctChange(idleStart.listeners, detailIdle[detailIdle.length - 1].listeners);

    try {
      const sampling = await cdp.send("HeapProfiler.stopSampling");
      summary.allocationTop = allocationTop(sampling?.profile);
    } catch {
      summary.allocationTop = [];
    }

    await page.goBack();
    await waitForList(page);
    if (EVID_DIR) await page.screenshot({ path: `${EVID_DIR}/list-final.png`, fullPage: false });

    // 判定。
    const failures = summary.failures;
    if (summary.nodeGrowth === null || summary.nodeGrowth >= GROWTH_LIMIT) {
      failures.push(`DOM nodes 增长 ${(100 * (summary.nodeGrowth ?? 0)).toFixed(2)}% ≥ 10%`);
    }
    if (summary.listenerGrowth === null || summary.listenerGrowth >= GROWTH_LIMIT) {
      failures.push(`listeners 增长 ${(100 * (summary.listenerGrowth ?? 0)).toFixed(2)}% ≥ 10%`);
    }
    if (summary.maxEsMarketActive > 1) {
      failures.push(`行情 EventSource 存活峰值 ${summary.maxEsMarketActive} > 1`);
    }
    if (!summary.klineIdentityStable) failures.push("KLine 容器 .kline-dom 元素身份在往返中变化（疑似重建）");
    if (summary.canvasCreatedDelta > 0) failures.push(`首次详情后新增 canvas ${summary.canvasCreatedDelta} 个（疑似图表重建）`);
    if (summary.cardsRebuilt) failures.push("返回列表卡片 DOM 未全量复用（疑似重建）");
    if (summary.detailIdleNodeGrowth === null || summary.detailIdleNodeGrowth >= GROWTH_LIMIT) {
      failures.push(`详情静置 DOM 增长 ${(100 * (summary.detailIdleNodeGrowth ?? 0)).toFixed(2)}% ≥ 10%`);
    }
    if (summary.detailIdleListenerGrowth === null || summary.detailIdleListenerGrowth >= GROWTH_LIMIT) {
      failures.push(`详情静置 listeners 增长 ${(100 * (summary.detailIdleListenerGrowth ?? 0)).toFixed(2)}% ≥ 10%`);
    }
    const hidden = summary.hidden;
    if (hidden.hoverBaselineValid !== true) failures.push("隐藏前未能建立图表 hover 基线（坐标/命中问题）");
    if (hidden.hoverFrozenWhileHidden !== true) failures.push("页面隐藏期间图表 hover 仍更新（未暂停）");
    if (hidden.hoverRestoredAfterShow !== true) failures.push("恢复可见后图表 hover 未恢复");
    if (hidden.refillObserved !== true) failures.push("恢复可见后未补一次报价");
    if (pageErrors.length > 0) failures.push(`页面错误：${pageErrors.slice(0, 3).join(" | ")}`);

    // 增长超标才深挖 detached retainer 链（成本较高）。
    if (summary.nodeGrowth !== null && summary.nodeGrowth >= GROWTH_LIMIT) {
      try {
        const snapshot = await snapshotJson(cdp);
        summary.detachedRetainers = analyzeDetached(snapshot);
      } catch (error) {
        summary.detachedRetainers = { error: String(error).slice(0, 300) };
      }
    }

    console.log(`KEEPALIVE_SUMMARY ${JSON.stringify(summary)}`);
    expect(failures, JSON.stringify(failures)).toEqual([]);
  });
});
