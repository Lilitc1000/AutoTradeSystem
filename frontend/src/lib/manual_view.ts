/** CTP 手动查看（MANUAL_VIEW）短租状态解析（F80-C1）。
 *
 * 背景：SymbolView 打开/切品种时用 active 交易账号 + symbol 登记一次 CTP 动态
 * 订阅需求，页面停留期间每 30s 续租；后端 TTL 60s，离开/切品种后停止续租即
 * 自然到期，前端不需要（也没有）显式取消接口。
 *
 * 口径：
 * - 订阅只是“行情增强”：失败/无权限不得阻断 K 线/报价/下单等既有链路；
 * - 响应能做宽容解析，但**不能**据此宣称“实时行情”——来源/质量只认
 *   `QuoteSnapshot` 的 `source/quality`（徽标见 `quoteSourceBadge`）；
 * - 权限拒绝优先于 accepted/subscribed：即使响应同时带 accepted=true，
 *   `permission_denied`/`DENIED` 也必须展示无权限；
 * - 未知响应/缺字段按「请求中」处理，不猜测成功。
 *
 * 纯函数不依赖 Vue/DOM，单测直接覆盖。
 */

import type { QuoteUnavailableReason } from "../api/market";
import { quoteReasonText } from "./quote";

/** 续租周期：后端 TTL 60s，取一半留出网络/时钟误差余量。 */
export const MANUAL_VIEW_RENEW_MS = 30_000;

export type ManualViewState =
  | "idle"
  | "pending"
  | "subscribed"
  | "denied"
  | "unavailable"
  | "error";

export interface ManualViewStatus {
  state: ManualViewState;
  /** 面向用户的原因/下一步；无法可信映射时为 null（不展示原始错误码）。 */
  reason: string | null;
}

const SUBSCRIBED_STATUS = new Set([
  "ok",
  "accepted",
  "active",
  "subscribed",
  "success",
]);

const DENIED_STATUS = new Set([
  "denied",
  "permission_denied",
  "ctp_permission_denied",
  "forbidden",
  "not_authorized",
]);

const UNAVAILABLE_STATUS = new Set([
  "unavailable",
  "not_subscribed",
  "ctp_not_subscribed",
  "no_session",
  "session_unavailable",
  "ctp_session_unavailable",
  "rejected",
  "failed",
]);

const KNOWN_REASONS: ReadonlySet<string> = new Set<QuoteUnavailableReason>([
  "NO_ACTIVE_ACCOUNT",
  "CTP_SESSION_UNAVAILABLE",
  "CTP_NOT_SUBSCRIBED",
  "CTP_NO_TICK",
  "CTP_PERMISSION_DENIED",
  "CTP_STALE",
  "MARKET_CLOSED",
  "CONTRACT_MISMATCH",
  "INVALID_PAYLOAD",
  "REDIS_UNAVAILABLE",
  "TQ_NO_SNAPSHOT",
  "TQ_STALE",
  "PRE_SETTLEMENT_MISSING",
  "DEPTH_UNAVAILABLE",
]);

function _text(value: unknown): string | null {
  return typeof value === "string" && value.trim() ? value.trim() : null;
}

/** 后端 reason/code → 中文说明；已知码复用行情原因映射，未知码不展示原文。 */
function _reason(value: unknown): string | null {
  const raw = _text(value);
  if (raw === null) return null;
  const code = raw.toUpperCase();
  if (KNOWN_REASONS.has(code)) return quoteReasonText(code as QuoteUnavailableReason);
  return null;
}

/**
 * MANUAL_VIEW 响应 → 展示状态。
 *
 * 兼容字段：`status` / `subscribed` / `accepted` / `permission_denied` /
 * `permission` / `capability` / `reason`。只做识别，不产生任何价格结论。
 */
export function parseManualViewResult(raw: unknown): ManualViewStatus {
  if (raw === null || raw === undefined || typeof raw !== "object") {
    return { state: "pending", reason: null };
  }
  const data = raw as Record<string, unknown>;
  const status = (_text(data.status) ?? "").toLowerCase();
  const reason = _reason(data.reason ?? data.code ?? data.permission_reason);

  const permissionDenied =
    data.permission_denied === true ||
    data.denied === true ||
    status === "denied" ||
    status === "permission_denied" ||
    status === "ctp_permission_denied" ||
    DENIED_STATUS.has(status) ||
    String(data.permission ?? "").toLowerCase() === "denied" ||
    String(data.capability ?? "").toLowerCase() === "denied";
  if (permissionDenied) {
    return {
      state: "denied",
      reason: reason ?? "当前账号无该合约行情权限；请换用有权限的账号或联系管理员",
    };
  }

  if (data.available === false || UNAVAILABLE_STATUS.has(status)) {
    return { state: "unavailable", reason };
  }

  // 明确成功：subscribed/accepted 为 true，或 status 在白名单。
  // 缺字段/未知状态一律 pending——不能把“已请求”说成“订阅中/实时”。
  if (data.subscribed === true || data.accepted === true || SUBSCRIBED_STATUS.has(status)) {
    return { state: "subscribed", reason: null };
  }
  return { state: "pending", reason: null };
}

export interface ManualViewBadge {
  label: string;
  type: "info" | "warning" | "error" | "default";
  /** 悬浮说明/下一步；不直接展示 API 原文。 */
  note: string | null;
}

/** 状态徽标文案。任何状态都不含“实时”字样，避免把订阅登记误报为实时行情。 */
export function manualViewBadge(
  state: ManualViewState,
  reason: string | null = null,
): ManualViewBadge | null {
  switch (state) {
    case "pending":
      return {
        label: "CTP 订阅请求中",
        type: "info",
        note: "已登记 CTP 行情订阅需求，尚未收到确认；行情是否实时以来源徽标为准",
      };
    case "subscribed":
      return {
        label: "CTP 行情订阅中",
        type: "info",
        note: "已登记 CTP 行情订阅；价格/质量仍以行情来源徽标为准",
      };
    case "denied":
      return {
        label: "CTP 无权限",
        type: "warning",
        note: reason ?? "当前账号无该合约行情权限，请换用有权限的账号或联系管理员",
      };
    case "unavailable":
      return {
        label: "CTP 行情不可用",
        type: "warning",
        note: reason ?? "CTP 行情会话/订阅暂不可用；不影响 K 线与报价轮询",
      };
    case "error":
      return {
        label: "CTP 行情订阅失败",
        type: "warning",
        note: reason ?? "行情订阅是增强能力，不影响 K 线/报价；将按周期自动重试",
      };
    default:
      return null;
  }
}
