/** 手工报单异步拒单提示：window 事件契约 + 错误码 → 可读中文（含错误码与下一步）。
 *
 *  路径：OrderPanel 成功拿到 signal_id → 派发 ats:manual-order-submitted →
 *  OrderStatusNotifier 短时订阅账号订单状态频道 → 仅匹配 instance_id=manual /
 *  status=ERROR / signal_id 的载荷 → toast + ats:manual-order-status-error 回传面板。
 *  错误文案不展示原始堆栈；已知网关拒绝码给明确中文，未知码用清洗后的中文 msg 或通用兜底。
 */
import { guardOnlyErrorText } from "./tradeGuard/view";

export const MANUAL_ORDER_SUBMITTED_EVENT = "ats:manual-order-submitted";
export const MANUAL_ORDER_STATUS_ERROR_EVENT = "ats:manual-order-status-error";
/** 单次手工报单的异步状态监听上限（收到匹配终态/错误会提前清理）。
 *  必须明显长于 outbox 有效期（默认 60s）+ 到期投递调度余量，否则提交满 60s 才
 *  到达的 ORDER_EXPIRED 回执会落在 pending 清理之后而被当成缓冲忽略。 */
export const MANUAL_ORDER_STATUS_WATCH_TTL_MS = 180_000;
const MAX_MESSAGE_LEN = 120;

/** ats:manual-order-submitted detail。 */
export interface ManualOrderSubmittedDetail {
  account_id: number;
  signal_id: string;
  contract: string;
}

/** ats:manual-order-status-error detail（toast 与面板回显使用同一 message）。 */
export interface ManualOrderStatusErrorDetail {
  account_id: number;
  signal_id: string;
  contract: string;
  error_code: string | null;
  message: string;
}

export interface ManualOrderAsyncErrorInput {
  error_code?: string | null;
  msg?: string | null;
  contract?: string | null;
}

interface ErrorCopy {
  title: string;
  hint: string;
}

const GATEWAY_ERROR_COPY: Record<string, ErrorCopy> = {
  ORDER_EXPIRED: {
    title: "报单已过期，未送达交易出口",
    hint: "请确认交易账号会话已恢复后重新下单；本次未报入柜台",
  },
  QUOTE_UNAVAILABLE: {
    title: "实时行情不可用，报单已被拒绝",
    hint: "请等待行情恢复后重新下单；本次未报入柜台",
  },
  MARGIN_DATA_UNAVAILABLE: {
    title: "保证金风控数据不可用，报单已被拒绝",
    hint: "请等待行情或账户同步恢复后重试；本次未报入柜台",
  },
  MARGIN_SYMBOL_LIMIT: {
    title: "品种保证金占比超过风控上限，报单已被拒绝",
    hint: "请减少数量或调整持仓后重试",
  },
  MARGIN_TOTAL_LIMIT: {
    title: "总保证金占比超过风控上限，报单已被拒绝",
    hint: "请减少数量或调整持仓后重试",
  },
  PERMISSION_REVOKED: {
    title: "账号交易权限已变更，报单已被拒绝",
    hint: "请确认账号状态与权限后重试，或联系管理员",
  },
  PERMISSION_ACCOUNT_MISSING: {
    title: "报单缺少交易账号",
    hint: "请先激活交易账号后重试",
  },
  PERMISSION_OWNER_MISSING: {
    title: "交易账号归属异常，报单已被拒绝",
    hint: "请联系管理员检查账号归属后重试",
  },
  PERMISSION_USER_DISABLED: {
    title: "用户已停用，报单已被拒绝",
    hint: "请联系管理员确认账号状态",
  },
  PERMISSION_LIVE_DISABLED: {
    title: "实盘交易权限未开启，报单已被拒绝",
    hint: "请联系管理员确认实盘权限后重试",
  },
  PERMISSION_ACCOUNT_BINDING_MISMATCH: {
    title: "账号与实例绑定不一致，报单已被拒绝",
    hint: "请确认账号归属后重试，或联系管理员",
  },
};

const CJK_RE = /[\u4e00-\u9fa5]/;
const STACK_RE = /Traceback|File\s+"|Error:|Exception:|stack\s*:|at\s+[A-Za-z0-9_.$]+\(/i;

function _safeBackendMessage(msg: unknown): string | null {
  if (typeof msg !== "string") return null;
  const cleaned = msg.replace(/\s+/g, " ").trim();
  if (cleaned === "" || !CJK_RE.test(cleaned) || STACK_RE.test(cleaned)) return null;
  return cleaned.length > MAX_MESSAGE_LEN ? `${cleaned.slice(0, MAX_MESSAGE_LEN)}…` : cleaned;
}

function _withCode(text: string, code: string): string {
  return text.includes(code) ? text : `${text}（错误码：${code}）`;
}

/** 手工报单异步拒单的可读文案：合约前缀 + 中文主文案 + 错误码 + 下一步；不输出原始堆栈。 */
export function manualOrderAsyncErrorText(input: ManualOrderAsyncErrorInput): string {
  const code = typeof input.error_code === "string" ? input.error_code.trim() : "";
  const contract = typeof input.contract === "string" ? input.contract.trim() : "";
  const prefix = contract === "" ? "" : `${contract}：`;
  const known = code === "" ? undefined : GATEWAY_ERROR_COPY[code];
  if (known !== undefined) {
    return `${prefix}${known.title}（错误码：${code}）；${known.hint}`;
  }
  if (code !== "") {
    const guardText = guardOnlyErrorText(Object.assign(new Error(typeof input.msg === "string" ? input.msg : ""), { code }));
    if (guardText !== null) return `${prefix}${_withCode(guardText, code)}`;
    if (code.startsWith("PERMISSION_")) {
      return `${prefix}账号交易权限校验未通过，报单已被拒绝（错误码：${code}）；请确认账号状态、归属与权限后重试，或联系管理员`;
    }
  }
  const safe = _safeBackendMessage(input.msg);
  const title = safe ?? "报单已被网关拒绝";
  const suffix = code === "" ? "" : `（错误码：${code}）`;
  return `${prefix}${title}${suffix}；请到挂单/委托列表核对订单状态后重试；若持续失败请联系管理员`;
}

/** 同一手工报单的同一错误码只提示一次。 */
export function manualOrderStatusDedupeKey(signalId: string, errorCode: string | null | undefined): string {
  const code = typeof errorCode === "string" && errorCode.trim() !== "" ? errorCode.trim() : "UNKNOWN";
  return `${signalId}:${code}`;
}

/** 运行期收窄 ats:manual-order-submitted detail（只接受合法账号/信号/合约）。 */
export function parseManualOrderSubmittedDetail(detail: unknown): ManualOrderSubmittedDetail | null {
  if (detail === null || typeof detail !== "object") return null;
  const row = detail as Record<string, unknown>;
  if (typeof row.account_id !== "number" || !Number.isInteger(row.account_id) || row.account_id <= 0) return null;
  if (typeof row.signal_id !== "string" || row.signal_id.trim() === "") return null;
  if (typeof row.contract !== "string" || row.contract.trim() === "") return null;
  return { account_id: row.account_id, signal_id: row.signal_id.trim(), contract: row.contract.trim() };
}
