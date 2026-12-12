/** CDP / V8 动态协议边界的最小类型（soak 用例共享）。
 *
 *  Playwright 的 CDPSession 对实验域（DOM.getDetachedDomNodes）与 heap snapshot /
 *  allocation profile 没有暴露类型，这里只声明 soak 真正读取的字段：
 *  - 用 method → 返回类型的映射给 send() 收窄，未列出的 method 在编译期不可调用；
 *  - heap snapshot / allocation profile 按需声明最小接口，不引入完整 V8 协议类型。
 *  新增 method 或读取新字段时在此扩展，不要在用例里另写 any 或分散的本地类型。
 */

/** CDP `DOM.getDetachedDomNodes` 的最小返回结构（Playwright 未暴露该实验域类型）。 */
export interface DetachedNodeDescriptor {
  nodeName?: string;
  treeNode?: { nodeName?: string };
}

/** allocation profile 的调用帧（只声明按函数聚合 selfSize 所需字段）。 */
export interface AllocationCallFrame {
  functionName?: string;
  url?: string;
  lineNumber?: number;
}

/** allocation profile 的树节点。 */
export interface AllocationNode {
  callFrame?: AllocationCallFrame;
  selfSize?: number;
  children?: AllocationNode[];
}

/** `HeapProfiler.stopSampling` 返回的 sampling profile。 */
export interface AllocationProfile {
  head?: AllocationNode;
}

/** `HeapProfiler.takeHeapSnapshot` 序列化后的 strings/nodes/edges 结构（只声明分析所需字段）。 */
export interface HeapSnapshot {
  snapshot: {
    meta: {
      node_fields: string[];
      edge_fields: string[];
      node_types: string[][];
      edge_types: string[][];
    };
  };
  strings: string[];
  nodes: number[];
  edges: number[];
}

/** soak 用到的 CDP method → 返回类型；未登记的 method 不允许调用。 */
export interface CdpMethodResults {
  "HeapProfiler.enable": Record<string, never>;
  "HeapProfiler.collectGarbage": Record<string, never>;
  "HeapProfiler.takeHeapSnapshot": Record<string, never>;
  "HeapProfiler.startSampling": Record<string, never>;
  "HeapProfiler.stopSampling": { profile: AllocationProfile };
  "Runtime.enable": Record<string, never>;
  "Runtime.getHeapUsage": { usedSize: number; totalSize: number };
  "Memory.getDOMCounters": { documents: number; nodes: number; jsEventListeners: number };
  "DOM.enable": Record<string, never>;
  "DOM.getDetachedDomNodes": { detachedNodes: DetachedNodeDescriptor[] };
}

export type CdpMethod = keyof CdpMethodResults;

/** 按 method 收窄返回值的最小 CDP session 视图。 */
export interface LooseCdp {
  send<M extends CdpMethod>(method: M, params?: Record<string, unknown>): Promise<CdpMethodResults[M]>;
  on(event: string, handler: (payload: unknown) => void): void;
  off(event: string, handler: (payload: unknown) => void): void;
}
