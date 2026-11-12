/** F-10 人工平仓任务 API：POST /api/trading/close-tasks（202 受理，后台执行）。
 *
 *  契约（设计 §7.1/§7.2）：
 *  - 创建成功后后台自动处理，**UI 不渲染任务 ID/状态/legs/重试次数**；
 *  - 错误体 detail 为 `{code,message,context}`，前端只按 code 决定 toast 文案；
 *  - GET 仅用于内存终态跟踪（失败 toast）：只读 `status` 与 `result.remaining`，
 *    不写入 DOM / URL / localStorage。
 */

export interface CloseTaskIn {
  contract: string;
  /** 报单方向：平多 SHORT / 平空 LONG（与 ManualOrderIn 一致）。 */
  direction: "LONG" | "SHORT";
  offset?: "CLOSE" | "CLOSE_TODAY" | "CLOSE_YESTERDAY";
  quantity: number;
  price_type?: "LIMIT" | "MARKET";
  limit_price?: string | null;
  /** 前端打开确认框时生成：双击/网络重试幂等。 */
  client_request_id?: string;
}

export interface CloseTaskAccepted {
  accepted: boolean;
  task_id: string;
  status: string;
  plan_state: string;
  contract: string;
  legs: { offset: string; planned_quantity: string }[];
  note?: string;
}

export interface CloseTaskResult {
  contract: string;
  /** 后端权威剩余手数（只用于 toast，不渲染任务详情）。 */
  remaining: string | null;
  terminal_status: string;
}

export interface CloseTaskDetail {
  status: string;
  result: CloseTaskResult | null;
}

/** 结构化业务错误：保留 code/remaining 供 toast 映射，不把 API 原文直接展示给用户。 */
export class CloseTaskError extends Error {
  readonly status: number;
  readonly code: string | null;
  readonly remaining: string | null;
  readonly contract: string | null;

  constructor(
    status: number,
    message: string,
    code: string | null = null,
    remaining: string | null = null,
    contract: string | null = null,
  ) {
    super(message);
    this.name = "CloseTaskError";
    this.status = status;
    this.code = code;
    this.remaining = remaining;
    this.contract = contract;
  }
}

const BASE = "/api/trading/close-tasks";

/** 终态轮询：先 1s/2s/5s 退避，之后每 5s 静默查询，直到终态或 30 分钟（与后台预算一致）。 */
const TRACK_DELAYS_MS = [1000, 2000, 5000] as const;
const TRACK_POLL_MS = 5000;
const TRACK_TIMEOUT_MS = 30 * 60 * 1000;

async function _errorFromResponse(resp: Response): Promise<CloseTaskError> {
  const text = await resp.text();
  let code: string | null = null;
  let message = "";
  let remaining: string | null = null;
  let contract: string | null = null;
  try {
    const body = JSON.parse(text) as unknown;
    const detail = (body as { detail?: unknown } | null)?.detail;
    if (detail && typeof detail === "object") {
      const row = detail as { code?: unknown; message?: unknown; context?: unknown };
      if (typeof row.code === "string") code = row.code;
      if (typeof row.message === "string") message = row.message;
      const context = row.context as { remaining?: unknown; contract?: unknown } | undefined;
      if (typeof context?.remaining === "string") remaining = context.remaining;
      if (typeof context?.contract === "string") contract = context.contract;
    } else if (typeof detail === "string") {
      message = detail;
    }
  } catch {
    // 非 JSON 错误体：保留原文仅作调试，UI 用 code/模板兜底。
    message = text.slice(0, 300);
  }
  return new CloseTaskError(
    resp.status,
    message || `平仓请求失败 HTTP ${resp.status}`,
    code,
    remaining,
    contract,
  );
}

async function _req<T>(method: "GET" | "POST", path = "", body?: unknown): Promise<T> {
  const resp = await fetch(`${BASE}${path}`, {
    method,
    credentials: "include",
    headers: body === undefined ? undefined : { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!resp.ok) throw await _errorFromResponse(resp);
  return (await resp.json()) as T;
}

export interface CloseTaskTracker {
  stop(): void;
}

/**
 * 跟踪任务终态：仅 `MANUAL_REQUIRED` 回调一次失败 toast；`COMPLETED/CANCELLED` 静默停止。
 * 轮询失败不打扰用户；页面卸载/账号切换由调用方 `stop()`。
 * 30 分钟预算耗尽时先补最后一次查询：仍无终态则回调 `remaining=null`（UI 显示 --），
 * 因为后端可能在 30:00 之后才转 MANUAL_REQUIRED，静默停止会让用户永远看不到失败提示。
 */
export function trackCloseTask(
  accepted: Pick<CloseTaskAccepted, "task_id" | "contract">,
  onManualRequired: (contract: string, remaining: string | null) => void,
): CloseTaskTracker {
  const startedAt = Date.now();
  let stopped = false;
  let step = 0;
  let timer: ReturnType<typeof setTimeout> | null = null;

  const _nextDelay = (): number => {
    const delay = TRACK_DELAYS_MS[step];
    step += 1;
    return delay ?? TRACK_POLL_MS;
  };

  const _schedule = () => {
    if (stopped) return;
    timer = setTimeout(() => void _poll(), _nextDelay());
  };

  const _poll = async () => {
    if (stopped) return;
    // 超时轮仍要查一次：后端可能恰好刚转 MANUAL_REQUIRED，不能直接丢弃。
    const timedOut = Date.now() - startedAt > TRACK_TIMEOUT_MS;
    try {
      const detail = await closeTaskApi.get(accepted.task_id);
      if (stopped) return;
      if (detail.status === "MANUAL_REQUIRED") {
        stopped = true;
        onManualRequired(accepted.contract, detail.result?.remaining ?? null);
        return;
      }
      if (detail.status === "COMPLETED" || detail.status === "CANCELLED") {
        stopped = true;
        return;
      }
    } catch {
      // 静默：终态查询失败不影响用户操作；超时轮按“remaining 不可得”兜底提示。
      if (stopped) return;
    }
    if (timedOut) {
      // 预算耗尽仍非终态（或查询失败）：remaining 不可得，用 -- 提示人工处理一次。
      stopped = true;
      onManualRequired(accepted.contract, null);
      return;
    }
    _schedule();
  };

  _schedule();
  return {
    stop() {
      stopped = true;
      if (timer !== null) {
        clearTimeout(timer);
        timer = null;
      }
    },
  };
}

export const closeTaskApi = {
  /** 创建平仓任务：202 受理即可，不等待 CTP；调用方 fire-and-forget。 */
  create: (payload: CloseTaskIn) => _req<CloseTaskAccepted>("POST", "", payload),
  /** 内部终态查询（只读 status/result，不接入任何任务列表 UI）。 */
  get: (taskId: string) => _req<CloseTaskDetail>("GET", `/${encodeURIComponent(taskId)}`),
};
