/** 交易保护展示纯函数：模式/审批/阈值/风险提示/批量撤单结果 → 用户可读中文。
 *
 *  仅做展示翻译与表单校验，不发起 API；所有模式、审批、阈值语义以后端 /api/trade-guard 为准。
 *  文案回答“当前是什么状态 / 下一步怎么做”，不向用户展示内部错误码或规则名。
 */
import type { TradeGuardApproval, TradeGuardConfig, TradeGuardMode, TradeGuardRiskEvent, TradeGuardStatusView } from "../../api/trade_guard";
import { errorText, parseError } from "../../lib/errors";
import { fmt } from "../../lib/format";
import { severityLabel } from "../../lib/status_text";
import { brokerTradeTime } from "../../lib/time_display";

export interface TradeGuardSettingsSubmit {
  config: TradeGuardConfig;
  /** 仅管理员提交；父组件仅在变更时调用审批接口。 */
  approval: { approved: boolean; reference: string } | null;
}

/** 与后端默认值一致；仅在后端响应缺字段时兜底展示/回填表单。 */
export const DEFAULT_TRADE_GUARD_CONFIG: TradeGuardConfig = {
  max_order_lots: 1000,
  orders_per_sec_warn: 10,
  orders_per_sec_block: 20,
  orders_per_day_warn: 1000,
  orders_per_day_block: 5000,
  cancels_per_sec_warn: 10,
  cancels_per_sec_block: 20,
  cancels_per_day_warn: 1000,
  cancels_per_day_block: 5000,
  duplicate_window_seconds: 10,
  duplicate_warn: 3,
  duplicate_block: 20,
};

const MODE_TEXT: Record<TradeGuardMode, string> = {
  ACTIVE: "正常",
  SUSPEND_OPEN: "暂停新开仓",
  HALT_ALL: "全部暂停",
};

export function tradeGuardModeLabel(mode: string | null | undefined): string {
  if (mode === "ACTIVE" || mode === "SUSPEND_OPEN" || mode === "HALT_ALL") return MODE_TEXT[mode];
  return "状态未知";
}

/** 触发按钮/模式标签的语义色：正常=success，暂停新开仓=warning，全部暂停=error。 */
export type TradeGuardModeTone = "active" | "suspended" | "halted" | "unknown";

export function tradeGuardModeTone(mode: string | null | undefined): TradeGuardModeTone {
  if (mode === "ACTIVE") return "active";
  if (mode === "SUSPEND_OPEN") return "suspended";
  if (mode === "HALT_ALL") return "halted";
  return "unknown";
}

export function tradeGuardModeTagType(mode: string | null | undefined): "success" | "warning" | "error" | "default" {
  const tone = tradeGuardModeTone(mode);
  if (tone === "active") return "success";
  if (tone === "suspended") return "warning";
  if (tone === "halted") return "error";
  return "default";
}

export function environmentLabel(environment: string | null | undefined): string {
  if (environment === "SIM") return "模拟账号";
  if (environment === "LIVE") return "实盘账号";
  return "环境未知";
}

/** 对账/会话状态文案：session 由账号级对账状态推导，不等同于实时 CTP 连接态。 */
export interface TradeGuardSessionDisplay {
  text: string;
  tagType: "success" | "warning" | "error" | "default";
  detail: string | null;
}

export function sessionDisplay(session: TradeGuardStatusView["session"] | null | undefined): TradeGuardSessionDisplay | null {
  if (!session) return null;
  const errorTextValue = typeof session.error === "string" && session.error.trim() !== "" ? session.error.trim() : null;
  const status = session.status ?? "";
  if (session.ready === true || status === "ready") {
    return { text: "对账正常", tagType: "success", detail: errorTextValue };
  }
  if (status === "error" || session.ready === false) {
    return { text: "对账异常", tagType: "error", detail: errorTextValue };
  }
  if (status === "degraded") return { text: "对账降级", tagType: "warning", detail: errorTextValue };
  return { text: "对账状态未知", tagType: "default", detail: errorTextValue };
}

/** 程序化实盘确认状态：模拟账号免确认；实盘未确认时明确写出后果。 */
export function approvalLabel(approval: TradeGuardApproval | null | undefined, environment?: string | null): string {
  if (!approval) return "状态未知";
  if (approval.required === false) {
    const env = environment === "LIVE" ? "实盘账号" : environmentLabel(environment === "LIVE" ? "LIVE" : "SIM");
    return approval.programmatic_approved ? `${env} · 已确认` : `${env} · 无需确认`;
  }
  if (approval.programmatic_approved) return "已确认";
  return "未确认（仅新开仓会被阻断）";
}

export function approvalTagType(approval: TradeGuardApproval | null | undefined): "success" | "warning" | "error" | "default" {
  if (!approval) return "default";
  if (approval.required === false) return approval.programmatic_approved ? "success" : "default";
  return approval.programmatic_approved ? "success" : "error";
}

/** 状态响应缺 config 字段时按默认值兜底（后端缺行即默认值，不伪造其他数字）。 */
export function tradeGuardConfigOf(status: TradeGuardStatusView | null | undefined): TradeGuardConfig {
  if (!status) return { ...DEFAULT_TRADE_GUARD_CONFIG };
  const config = status.config ?? ({} as Partial<TradeGuardConfig>);
  return { ...DEFAULT_TRADE_GUARD_CONFIG, ...config };
}

export type TradeGuardConfigDraft = { [K in keyof TradeGuardConfig]: number | null };

export interface TradeGuardConfigField {
  key: keyof TradeGuardConfig;
  label: string;
  group: string;
}

/** 设置弹窗字段：单列、按组排序；每组内一行一个字段。 */
export const TRADE_GUARD_CONFIG_FIELDS: TradeGuardConfigField[] = [
  { key: "max_order_lots", label: "单笔最大手数", group: "基础限制" },
  { key: "orders_per_sec_warn", label: "每秒报单：警告阈值（笔）", group: "报单频率" },
  { key: "orders_per_sec_block", label: "每秒报单：拦截阈值（笔）", group: "报单频率" },
  { key: "orders_per_day_warn", label: "每日报单：警告阈值（笔）", group: "报单频率" },
  { key: "orders_per_day_block", label: "每日报单：拦截阈值（笔）", group: "报单频率" },
  { key: "cancels_per_sec_warn", label: "每秒撤单：警告阈值（笔）", group: "撤单频率" },
  { key: "cancels_per_sec_block", label: "每秒撤单：拦截阈值（笔）", group: "撤单频率" },
  { key: "cancels_per_day_warn", label: "每日撤单：警告阈值（笔）", group: "撤单频率" },
  { key: "cancels_per_day_block", label: "每日撤单：拦截阈值（笔）", group: "撤单频率" },
  { key: "duplicate_window_seconds", label: "重复报单统计窗口（秒）", group: "重复报单" },
  { key: "duplicate_warn", label: "窗口内重复报单：警告阈值（笔）", group: "重复报单" },
  { key: "duplicate_block", label: "窗口内重复报单：拦截阈值（笔）", group: "重复报单" },
];

/** 表单草稿：从生效 config 复制，所有字段初始化为数值（缺省用默认值）。 */
export function configDraftFrom(config: TradeGuardConfig | null | undefined): TradeGuardConfigDraft {
  const merged = { ...DEFAULT_TRADE_GUARD_CONFIG, ...(config ?? {}) };
  return { ...merged };
}

export interface TradeGuardConfigValidation {
  config: TradeGuardConfig | null;
  fieldErrors: Partial<Record<keyof TradeGuardConfig, string>>;
  formError: string | null;
}

const _WARN_BLOCK_PAIRS: Array<[keyof TradeGuardConfig, keyof TradeGuardConfig, string]> = [
  ["orders_per_sec_warn", "orders_per_sec_block", "报单每秒"],
  ["orders_per_day_warn", "orders_per_day_block", "报单每日"],
  ["cancels_per_sec_warn", "cancels_per_sec_block", "撤单每秒"],
  ["cancels_per_day_warn", "cancels_per_day_block", "撤单每日"],
  ["duplicate_warn", "duplicate_block", "重复报单"],
];

/** 前端先校验（正整数 / max_order_lots>0 / warn<=block）；后端仍是最终权威。 */
export function validateTradeGuardConfig(draft: TradeGuardConfigDraft): TradeGuardConfigValidation {
  const fieldErrors: Partial<Record<keyof TradeGuardConfig, string>> = {};
  let formError: string | null = null;
  for (const field of TRADE_GUARD_CONFIG_FIELDS) {
    const value = draft[field.key];
    if (value === null || !Number.isInteger(value) || value <= 0) {
      fieldErrors[field.key] = "请输入大于 0 的整数";
      if (formError === null) formError = `请检查「${field.label}」：必须填写大于 0 的整数`;
    }
  }
  for (const [warnKey, blockKey, label] of _WARN_BLOCK_PAIRS) {
    const warn = draft[warnKey];
    const block = draft[blockKey];
    if (typeof warn === "number" && typeof block === "number" && warn > block) {
      fieldErrors[blockKey] = "拦截阈值必须大于或等于警告阈值";
      if (formError === null) formError = `${label}：警告阈值不能大于拦截阈值`;
    }
  }
  if (formError !== null) return { config: null, fieldErrors, formError };
  return { config: { ...(draft as TradeGuardConfig) }, fieldErrors, formError: null };
}

/** 管理员勾选“已确认程序化实盘”时，审批依据/编号必填（后端同样强校验）。 */
export function validateTradeGuardApproval(approved: boolean, reference: string): string | null {
  if (approved && reference.trim() === "") return "勾选「程序化实盘已确认」时，请填写审批依据或编号";
  return null;
}

/** 阈值摘要（弹窗内展示，让用户不用逐个输入框反推）。 */
export function configSummaryLines(config: TradeGuardConfig | null | undefined): string[] {
  const c = { ...DEFAULT_TRADE_GUARD_CONFIG, ...(config ?? {}) };
  return [
    `单笔最大 ${fmt(c.max_order_lots, 0)} 手；重复报单 ${fmt(c.duplicate_window_seconds, 0)} 秒内 ${fmt(c.duplicate_warn, 0)} 笔警告 / ${fmt(c.duplicate_block, 0)} 笔拦截`,
    `报单：每秒 ${fmt(c.orders_per_sec_warn, 0)} / ${fmt(c.orders_per_sec_block, 0)}；每日 ${fmt(c.orders_per_day_warn, 0)} / ${fmt(c.orders_per_day_block, 0)}（警告 / 拦截）`,
    `撤单：每秒 ${fmt(c.cancels_per_sec_warn, 0)} / ${fmt(c.cancels_per_sec_block, 0)}；每日 ${fmt(c.cancels_per_day_warn, 0)} / ${fmt(c.cancels_per_day_block, 0)}（警告 / 拦截）`,
  ];
}

/** 控制确认弹窗正文：动作 + 对象 + 影响范围 + 明确“不会做什么”。 */
export function controlImpactText(mode: TradeGuardMode, scope: "account" | "global", targetName: string): string {
  const target = scope === "global" ? "全局（所有账号）" : `当前账号「${targetName}」`;
  if (mode === "SUSPEND_OPEN") {
    return `将对${target}暂停新开仓：新开仓报单会被拒绝；平仓/减仓与撤单仍然允许。`;
  }
  if (mode === "HALT_ALL") {
    return `将对${target}全部暂停：所有新开仓、平仓和保护单触发的新报单都会被拒绝；不会自动平仓，也不会自动撤销现有挂单；撤单仍然允许。`;
  }
  return `将对${target}恢复报单：新开仓、平仓与保护单触发的新报单恢复正常；撤单始终允许。`;
}

export function controlSuccessText(mode: TradeGuardMode, scope: "account" | "global"): string {
  const target = scope === "global" ? "全局" : "当前账号";
  if (mode === "SUSPEND_OPEN") return `已对${target}暂停新开仓`;
  if (mode === "HALT_ALL") return `已对${target}全部暂停`;
  return `已对${target}恢复交易`;
}

export function controlButtonText(mode: TradeGuardMode): string {
  if (mode === "SUSPEND_OPEN") return "确认暂停新开仓";
  if (mode === "HALT_ALL") return "确认全部暂停";
  return "确认恢复";
}

export function controlTitle(mode: TradeGuardMode): string {
  if (mode === "SUSPEND_OPEN") return "确认暂停新开仓";
  if (mode === "HALT_ALL") return "确认全部暂停";
  return "确认恢复交易";
}

const RISK_EVENT_TEXT: Record<string, string> = {
  TRADE_GUARD_BLOCK: "交易保护：报单被拦截",
  TRADE_GUARD_WARN: "交易保护提示：达到告警/阻断阈值",
  TRADE_GUARD_CANCEL_FAILED: "交易保护：撤单记录失败",
  TRADE_GUARD_SUSPEND_OPEN: "交易保护：已暂停新开仓",
  TRADE_GUARD_HALT_ALL: "交易保护：已全部暂停",
  TRADE_GUARD_UNAVAILABLE: "交易保护：校验暂不可用，已拒绝报单",
  LIVE_PROGRAMMATIC_APPROVAL_REQUIRED: "交易保护：程序化实盘确认未完成（仅阻断新开仓）",
  ORDER_RATE_WARN: "交易保护提示：报单频率达到告警阈值",
  ORDER_RATE_BLOCK_REACHED: "交易保护提示：报单频率达到阻断阈值",
  ORDER_RATE_BLOCKED: "交易保护：报单频率超过阈值，本次已拒绝",
  ORDER_DAY_WARN: "交易保护提示：当日报单数量达到告警阈值",
  ORDER_DAY_BLOCK_REACHED: "交易保护提示：当日报单数量达到阻断阈值",
  ORDER_DAY_BLOCKED: "交易保护：当日报单数量超过阈值，本次已拒绝",
  DUPLICATE_ORDER_WARN: "交易保护提示：重复报单次数达到告警阈值",
  DUPLICATE_ORDER_BLOCK_REACHED: "交易保护提示：重复报单次数达到阻断阈值",
  DUPLICATE_ORDER_BLOCKED: "交易保护：重复报单次数超过阈值，本次已拒绝",
  DUPLICATE_ORDER_ATTEMPT: "交易保护：同一报单重复提交，已拒绝",
  CANCEL_RATE_WARN: "交易保护提示：撤单频率达到告警阈值（撤单不会被拒绝）",
  CANCEL_RATE_BLOCK_REACHED: "交易保护提示：撤单频率达到阻断阈值（撤单不会被拒绝）",
  CANCEL_DAY_WARN: "交易保护提示：当日撤单数量达到告警阈值（撤单不会被拒绝）",
  CANCEL_DAY_BLOCK_REACHED: "交易保护提示：当日撤单数量达到阻断阈值（撤单不会被拒绝）",
  CONTRACT_NOT_LISTED: "交易保护：合约不在可交易合约列表，报单被拦截",
  CONTRACT_NOT_TRADING: "交易保护：合约当前不可交易，报单被拦截",
  CONTRACT_NOT_YET_LISTED: "交易保护：合约尚未到上市日，报单被拦截",
  CONTRACT_EXPIRED: "交易保护：合约已到期，报单被拦截",
  LIMIT_PRICE_OUT_OF_BOUNDS: "交易保护：限价超出合约涨跌停范围，报单被拦截",
  CONTRACT_ORDER_VOLUME_OUT_OF_BOUNDS: "交易保护：报单手数超出合约允许范围，报单被拦截",
  CONTRACT_OPEN_VOLUME_OUT_OF_BOUNDS: "交易保护：开仓单笔手数超过合约上限，报单被拦截",
  CONTRACT_OPEN_LIMIT_EXCEEDED: "交易保护：当日累计开仓超过合约限额，报单被拦截",
  CONTRACT_MASTER_UNAVAILABLE: "交易保护：合约主数据暂不可用，已拒绝报单",
  BROKER_REJECTED: "交易保护：柜台拒绝报单",
};

const CJK_RE = /[\u4e00-\u9fa5]/;

function _nonEmpty(value: unknown): string | null {
  if (typeof value !== "string") return null;
  const text = value.trim();
  return text === "" ? null : text;
}

/** 风险提示文案：优先后端中文 message；缺失/英文时按 code 映射，最后给通用中文兜底。 */
export function riskEventMessage(event: TradeGuardRiskEvent): string {
  const detail = event.detail ?? {};
  for (const candidate of [event.message, detail.message, detail.msg]) {
    const text = _nonEmpty(candidate);
    if (text !== null && CJK_RE.test(text)) return text;
  }
  const code = _nonEmpty(event.code) ?? _nonEmpty(detail.code) ?? _nonEmpty(event.event_type) ?? _nonEmpty(event.rule);
  if (code !== null) {
    if (RISK_EVENT_TEXT[code] !== undefined) return RISK_EVENT_TEXT[code];
    if (code.startsWith("TRADE_GUARD")) return "交易保护触发了风险限制";
  }
  return "交易保护触发了风险提示";
}

/** 风险提示时间：ts 为 UTC ISO，按项目时区展示为 MM-DD HH:mm:ss（缺失/非法则原样兜底）。 */
export function riskEventTime(ts: string | null | undefined): string {
  if (!ts) return "--";
  const full = brokerTradeTime(ts);
  const matched = /^\d{4}-(\d{2}-\d{2} \d{2}:\d{2}:\d{2})$/.exec(full);
  return matched?.[1] ?? full;
}

export function riskEventSeverityText(severity: string | null | undefined): string {
  return severityLabel(severity);
}

export function riskEventSeverityTagType(severity: string | null | undefined): "error" | "warning" | "info" | "default" {
  if (severity === "CRITICAL" || severity === "HIGH") return "error";
  if (severity === "MEDIUM") return "warning";
  if (severity === "LOW" || severity === "INFO") return "info";
  return "default";
}

/** 交易保护相关稳定错误码 → 中文主文案（后端 message 缺失/英文时兜底）。
 *  码表与后端 trade_guard*.py 实际抛出的 code 对齐；禁止保留已不存在的旧码。 */
const GUARD_CODE_TITLES: Record<string, string> = {
  ADMIN_ONLY: "仅管理员可执行该操作",
  ACCOUNT_NOT_FOUND: "交易账号不存在或无权访问",
  ACCOUNT_REQUIRED: "报单缺少交易账号",
  TRADE_GUARD_ACCOUNT_REQUIRED: "请先指定交易账号",
  TRADE_GUARD_ACCOUNT_INVALID: "交易账号参数不合法",
  TRADE_GUARD_HALT_ALL: "交易保护：已全部暂停，禁止新报单",
  TRADE_GUARD_SUSPEND_OPEN: "交易保护：已暂停新开仓",
  TRADE_GUARD_CONTROL_INVALID: "交易保护控制状态异常",
  TRADE_GUARD_UNAVAILABLE: "交易保护校验暂不可用",
  LIVE_PROGRAMMATIC_APPROVAL_REQUIRED: "实盘程序化交易确认未完成（仅阻断新开仓）",
  CONTRACT_CODE_INVALID: "合约代码格式不正确",
  CONTRACT_MONTH_INVALID: "合约月份不正确",
  CONTRACT_SYMBOL_MISMATCH: "合约代码与品种不匹配",
  CONTRACT_NOT_REGISTERED: "该品种未注册，不可交易",
  CONTRACT_NOT_LISTED: "合约不在可交易合约列表中",
  CONTRACT_NOT_TRADING: "该合约当前不可交易",
  CONTRACT_NOT_YET_LISTED: "该合约尚未到上市日",
  CONTRACT_EXPIRED: "该合约已到期",
  LIMIT_PRICE_OUT_OF_BOUNDS: "限价超出合约涨跌停范围",
  CONTRACT_ORDER_VOLUME_OUT_OF_BOUNDS: "报单手数超出合约允许范围",
  CONTRACT_OPEN_VOLUME_OUT_OF_BOUNDS: "报单手数超过合约开仓单笔上限",
  CONTRACT_OPEN_LIMIT_EXCEEDED: "当日累计开仓数量达到合约限额",
  CONTRACT_MASTER_UNAVAILABLE: "合约主数据暂不可用，无法校验",
  BROKER_REJECTED: "柜台拒绝报单",
  ORDER_QUANTITY_INVALID: "报单手数不合法",
  ORDER_LOTS_EXCEEDED: "单笔手数超过交易保护上限",
  LIMIT_PRICE_REQUIRED: "限价单缺少限价",
  LIMIT_PRICE_INVALID: "限价不合法",
  INSTRUMENT_TICK_INVALID: "品种最小变动价位配置异常",
  LIMIT_PRICE_TICK_INVALID: "限价未按最小变动价位对齐",
  PRICE_TYPE_INVALID: "不支持的报单价格类型",
  ORDER_RATE_BLOCKED: "报单频率超过交易保护阈值",
  ORDER_DAY_BLOCKED: "当日报单数量超过交易保护阈值",
  DUPLICATE_ORDER_BLOCKED: "重复报单次数超过交易保护阈值",
  DUPLICATE_ORDER_ATTEMPT: "同一报单重复提交已被拦截",
  TRADE_GUARD_CONFIG_INVALID: "交易保护阈值配置不合法",
  TRADE_GUARD_SCOPE_INVALID: "交易保护作用域不合法",
  TRADE_GUARD_MODE_INVALID: "交易保护模式不合法",
  TRADE_GUARD_REASON_REQUIRED: "请填写操作原因",
  TRADE_GUARD_REASON_INVALID: "操作原因超过长度限制",
  TRADE_GUARD_REFERENCE_REQUIRED: "请填写审批依据或编号",
  TRADE_GUARD_APPROVAL_INVALID: "程序化实盘确认信息不合法",
  TRADE_GUARD_BATCH_CANCEL_INVALID: "批量撤单请求不合法",
  TRADE_GUARD_BATCH_CANCEL_FAILED: "批量撤单暂不可用",
  TRADE_GUARD_ACK_INVALID: "风险提示已读请求不合法",
  TRADE_GUARD_ACK_FAILED: "交易保护已读状态暂不可用",
};

/** 可操作下一步：面向用户说明去哪恢复/调整，不展示内部错误码。 */
const GUARD_CODE_HINTS: Record<string, string> = {
  ADMIN_ONLY: "请联系管理员处理",
  ACCOUNT_NOT_FOUND: "请确认当前交易账号后重试",
  ACCOUNT_REQUIRED: "请先激活交易账号后重试",
  TRADE_GUARD_ACCOUNT_REQUIRED: "请先激活交易账号后重试",
  TRADE_GUARD_ACCOUNT_INVALID: "请刷新页面后重试",
  TRADE_GUARD_HALT_ALL: "请到顶栏「交易保护」恢复交易，或联系管理员",
  TRADE_GUARD_SUSPEND_OPEN: "请到顶栏「交易保护」恢复新开仓，或联系管理员",
  TRADE_GUARD_CONTROL_INVALID: "请刷新页面后重试；若持续失败请联系管理员",
  TRADE_GUARD_UNAVAILABLE: "为安全已拒绝本次报单；请稍候重试，若持续失败请联系管理员",
  LIVE_PROGRAMMATIC_APPROVAL_REQUIRED: "请联系管理员在「交易保护」设置中完成程序化实盘确认；平仓/减仓与撤单不受影响",
  CONTRACT_CODE_INVALID: "请确认合约代码格式（1-4 位字母 + 3-4 位数字）后重试",
  CONTRACT_MONTH_INVALID: "请确认合约月份为 01-12 后重试",
  CONTRACT_SYMBOL_MISMATCH: "请重新选择合约与品种后重试",
  CONTRACT_NOT_REGISTERED: "请选择系统已支持的品种",
  CONTRACT_NOT_LISTED: "请核对合约代码与交易所后重试；若确认无误请联系管理员刷新合约主数据",
  CONTRACT_NOT_TRADING: "请核对合约状态或换月后的主力合约；如仍不可交易请联系管理员确认合约状态",
  CONTRACT_NOT_YET_LISTED: "请核对合约上市日期，待上市后再交易",
  CONTRACT_EXPIRED: "请换月到未到期合约后重试，或核对合约代码与到期日",
  LIMIT_PRICE_OUT_OF_BOUNDS: "请按该合约当日涨跌停价调整限价后重试；市价单不受此限制",
  CONTRACT_ORDER_VOLUME_OUT_OF_BOUNDS: "请按该合约单笔手数上下限调整后重试；市价单不受此限制",
  CONTRACT_OPEN_VOLUME_OUT_OF_BOUNDS: "请减少开仓数量后重试，或先平仓/等待下一交易日",
  CONTRACT_OPEN_LIMIT_EXCEEDED: "请减少本次开仓数量，或等待下一交易日、平仓后再试",
  CONTRACT_MASTER_UNAVAILABLE: "请稍后重试；若持续失败请联系管理员刷新合约主数据",
  BROKER_REJECTED: "请核对限价、交易时段、资金和持仓是否满足要求后重新下单；具体原因以柜台回报为准",
  ORDER_QUANTITY_INVALID: "请填写大于 0 的整数手数后重试",
  ORDER_LOTS_EXCEEDED: "请减少数量后重试，或联系管理员调整单笔最大手数",
  LIMIT_PRICE_REQUIRED: "请填写限价后重试",
  LIMIT_PRICE_INVALID: "请填写大于 0 的合法价格后重试",
  INSTRUMENT_TICK_INVALID: "请联系管理员检查品种最小变动价位配置",
  LIMIT_PRICE_TICK_INVALID: "请按合约最小变动价位（tick）调整限价后重试",
  PRICE_TYPE_INVALID: "请选择限价或市价后重试",
  ORDER_RATE_BLOCKED: "请稍候再试，避免连续快速报单",
  ORDER_DAY_BLOCKED: "当日报单数量已达保护阈值，请稍候再试或联系管理员",
  DUPLICATE_ORDER_BLOCKED: "请等待重复报单统计窗口结束后再试，或联系管理员调整阈值",
  DUPLICATE_ORDER_ATTEMPT: "同一报单请勿重复提交；请先到挂单列表确认是否已报入",
  TRADE_GUARD_CONFIG_INVALID: "请检查：所有阈值为正整数、警告阈值不大于拦截阈值、单笔最大手数大于 0",
  TRADE_GUARD_SCOPE_INVALID: "请刷新页面后重试",
  TRADE_GUARD_MODE_INVALID: "请刷新页面后重试",
  TRADE_GUARD_REASON_REQUIRED: "请填写操作原因后重新提交",
  TRADE_GUARD_REASON_INVALID: "请将操作原因控制在 200 字以内",
  TRADE_GUARD_REFERENCE_REQUIRED: "勾选已确认时请填写审批依据或编号",
  TRADE_GUARD_APPROVAL_INVALID: "请检查确认选项与审批依据后重试",
  TRADE_GUARD_BATCH_CANCEL_INVALID: "请刷新挂单列表后重新选择；撤销全部时请清空勾选",
  TRADE_GUARD_BATCH_CANCEL_FAILED: "请稍后重试；未提交的挂单保持不变",
  TRADE_GUARD_ACK_INVALID: "请刷新交易保护状态后重试",
  TRADE_GUARD_ACK_FAILED: "请稍后重试；未读提示会保留",
};

/** 识别交易保护相关错误码：TRADE_GUARD_* 前缀或后端 guard 抛出的稳定前置校验码。 */
const GUARD_PREFIX_CODES = new Set([
  "ADMIN_ONLY",
  "ACCOUNT_NOT_FOUND",
  "ACCOUNT_REQUIRED",
  "LIVE_PROGRAMMATIC_APPROVAL_REQUIRED",
  "CONTRACT_CODE_INVALID",
  "CONTRACT_MONTH_INVALID",
  "CONTRACT_SYMBOL_MISMATCH",
  "CONTRACT_NOT_REGISTERED",
  "CONTRACT_NOT_LISTED",
  "CONTRACT_NOT_TRADING",
  "CONTRACT_NOT_YET_LISTED",
  "CONTRACT_EXPIRED",
  "LIMIT_PRICE_OUT_OF_BOUNDS",
  "CONTRACT_ORDER_VOLUME_OUT_OF_BOUNDS",
  "CONTRACT_OPEN_VOLUME_OUT_OF_BOUNDS",
  "CONTRACT_OPEN_LIMIT_EXCEEDED",
  "CONTRACT_MASTER_UNAVAILABLE",
  "BROKER_REJECTED",
  "ORDER_QUANTITY_INVALID",
  "ORDER_LOTS_EXCEEDED",
  "LIMIT_PRICE_REQUIRED",
  "LIMIT_PRICE_INVALID",
  "INSTRUMENT_TICK_INVALID",
  "LIMIT_PRICE_TICK_INVALID",
  "PRICE_TYPE_INVALID",
  "ORDER_RATE_BLOCKED",
  "ORDER_DAY_BLOCKED",
  "DUPLICATE_ORDER_BLOCKED",
  "DUPLICATE_ORDER_ATTEMPT",
]);
const GUARD_GENERIC_HINT = "请到顶栏「交易保护」查看当前模式与阈值，或联系管理员";

function _explicitCode(error: unknown): string | null {
  if (error !== null && typeof error === "object" && typeof (error as { code?: unknown }).code === "string") {
    return (error as { code: string }).code;
  }
  return null;
}

function _isGuardCode(code: string): boolean {
  return code.startsWith("TRADE_GUARD_") || GUARD_PREFIX_CODES.has(code) || code in GUARD_CODE_TITLES || code in GUARD_CODE_HINTS;
}

/** 取后端 detail.message（若无则返回非 API 模板的中文原始消息）；用于区分“后端中文”与“状态兜底中文”。 */
function _backendMessage(raw: string): string | null {
  const start = raw.indexOf("{");
  if (start >= 0) {
    try {
      const body = JSON.parse(raw.slice(start)) as { detail?: unknown };
      const detail = body.detail;
      if (typeof detail === "string") return detail;
      if (detail !== null && typeof detail === "object") {
        const nested = detail as { message?: unknown };
        if (typeof nested.message === "string") return nested.message;
      }
    } catch {
      // 非 JSON：按纯文本处理
    }
  }
  return CJK_RE.test(raw) && !raw.startsWith("API ") ? raw : null;
}

/** 下单/撤单/设置错误文案：交易保护错误码补中文主文案与恢复指引；其余沿用 errorText。 */
export function tradeGuardErrorText(error: unknown, fallback?: string): string {
  const info = parseError(error, fallback);
  const code = info.code ?? _explicitCode(error);
  if (code === null || !_isGuardCode(code)) return errorText(error, fallback);
  const backend = _backendMessage(info.raw);
  const title = backend !== null && CJK_RE.test(backend) ? backend : (GUARD_CODE_TITLES[code] ?? info.title);
  const hint = GUARD_CODE_HINTS[code] ?? (code.startsWith("TRADE_GUARD_") ? GUARD_GENERIC_HINT : info.hint);
  return hint ? `${title}；${hint}` : title;
}

/** 仅当错误属于交易保护时返回可读文案（用于平仓等已有通用错误文案的路径）。 */
export function guardOnlyErrorText(error: unknown): string | null {
  const info = parseError(error);
  const code = info.code ?? _explicitCode(error);
  if (code !== null && _isGuardCode(code)) return tradeGuardErrorText(error);
  if (CJK_RE.test(info.title) && /交易保护/.test(info.title)) return errorText(error);
  return null;
}
