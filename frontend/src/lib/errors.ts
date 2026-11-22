/** 错误文案统一映射（S-12）：API 原文只作调试信息，界面展示中文主文案 + 下一步。
 *
 *  API 层错误格式不统一（见 docs/agents/frontend.md §4）：
 *  - 大多数域：`API <path> -> <status>: <detail>`（detail 可能是字符串/对象/422 数组）
 *  - 下单：直接取后端 `detail` 字符串
 *  - 网络失败：`TypeError: Failed to fetch`
 *  这里只做展示层翻译，不改变 store/API 抛错语义，也不吞掉原文。
 */

export interface ErrorInfo {
  /** 面向用户的主文案（中文，不含 API 路径/状态码/JSON）。 */
  title: string;
  /** 下一步动作；没有合适建议时为 null。 */
  hint: string | null;
  /** 原始错误消息，仅用于 title 属性/调试，不直接展示。 */
  raw: string;
  /** HTTP 状态码；非 HTTP 错误为 null。 */
  status: number | null;
  /** 后端错误码（新版 `{detail:{code,message}}` 结构）。 */
  code: string | null;
}

const API_RE = /API\s+(\S+)\s+->\s+(\d{3})(?:\s*:\s*([\s\S]*))?/;
const CJK_RE = /[\u4e00-\u9fa5]/;
const NETWORK_RE =
  /failed to fetch|networkerror|network error|load failed|fetch failed|econnrefused|etimedout|timed out|timeout/i;
const MAX_DETAIL = 160;

function _clean(text: string | null | undefined): string {
  return (text ?? "").replace(/\s+/g, " ").trim();
}

function _clip(text: string): string {
  return text.length > MAX_DETAIL ? `${text.slice(0, MAX_DETAIL)}…` : text;
}

/** 从 API 的 detail 原文里取可展示的 message/code；解析失败按纯文本处理。 */
function _extractDetail(detailRaw: string): { message: string; code: string | null } {
  const text = detailRaw.trim();
  if (!text) return { message: "", code: null };
  if (!text.startsWith("{") && !text.startsWith("[")) {
    return { message: text, code: null };
  }
  try {
    const body = JSON.parse(text) as unknown;
    const detail = (body as { detail?: unknown } | null)?.detail ?? body;
    const outerCode =
      body && typeof body === "object" && typeof (body as { code?: unknown }).code === "string"
        ? (body as { code: string }).code
        : null;
    if (typeof detail === "string") return { message: detail, code: outerCode };
    if (Array.isArray(detail)) {
      // FastAPI 422：保留 msg，字段名交给页面自己的字段翻译（如 AccountsView）。
      const parts = detail
        .map((item) => {
          if (item && typeof item === "object") {
            const msg = (item as { msg?: unknown }).msg;
            if (typeof msg === "string") return msg;
          }
          return null;
        })
        .filter((item): item is string => item !== null);
      return { message: parts.join("；"), code: outerCode };
    }
    if (detail && typeof detail === "object") {
      const nested = detail as { message?: unknown; code?: unknown };
      return {
        message: typeof nested.message === "string" ? nested.message : "",
        code: typeof nested.code === "string" ? nested.code : outerCode,
      };
    }
  } catch {
    // detail 不是 JSON：按原文处理（可能本身就是中文业务提示）
  }
  return { message: text, code: null };
}

/** 新版结构化错误码 → 下一步建议（保护单 C07–C09 等）。
 *  文案回答“下一步怎么办”，code 比中文关键词更稳定。 */
const CODE_HINTS: Record<string, string> = {
  // 挂单 amend/撤单（C05/C04，system-trading.md「挂单 amend 与撤单失败语义」）：
  // 504 绝不重下、502 旧单已撤需手动重下，下一步必须按 code 说清。
  ORDER_NOT_FOUND: "请刷新挂单列表；该单可能已成交、已撤销或不属于当前账号",
  NO_ACTIVE_ACCOUNT: "请先在“交易账号”页激活账号后再操作",
  ORDER_NOT_AMENDABLE: "仅 PENDING/SUBMITTED 的手动单可改；部分成交或已终态请撤单后手动重下",
  ORDER_NOT_AMENDABLE_STRATEGY: "策略单不能改价/改量，请撤单后由策略重新下单",
  ORDER_AMEND_IN_PROGRESS: "该挂单正在处理上一次改单，请勿重复提交，稍候刷新确认结果",
  AMEND_NO_CHANGE: "请修改限价或目标总数量后再提交",
  AMEND_PRICE_INVALID: "请填写大于 0 的合法数字价格后重试",
  AMEND_PRICE_TYPE: "仅限价单可改价；市价单请撤单后重新下单",
  AMEND_QUANTITY_BELOW_FILLED: "目标总数量必须大于已成交量；已部分成交建议先撤单再手动重下",
  AMEND_CANCEL_PUBLISH_FAILED: "订单未变更，可稍后重试改单；若持续失败请联系管理员",
  CANCEL_NOT_CONFIRMED: "原挂单可能仍然有效，本次不会自动重下；请刷新挂单确认后再决定是否重试",
  REPLACE_FAILED:
    "原挂单已撤销且未重下，请手动重新下单（按原方向、价格与剩余数量）；不要再次改单",
  NO_POSITION: "请确认该账号该合约存在对应方向持仓后再试",
  POSITION_UNAVAILABLE: "请等待柜台对账恢复后重试",
  POSITION_AVG_UNAVAILABLE: "请等待持仓投影同步后重试",
  INSTRUMENT_UNKNOWN: "该品种缺少合约元数据，请联系管理员",
  PRICE_NOT_ALIGNED_TICK: "请按最小变动价位（tick）填写触发价",
  TRIGGER_PRICE_OUT_OF_RANGE: "请按持仓均价调整触发价：多头止损需低于均价、止盈需高于均价",
  TRAILING_DEPRECATED: "移动止损已下线，请改为手动更新止损价",
  TRAILING_LEGACY_READONLY: "该保护单使用已下线的移动止损，只能查看或撤销",
  PROTECTIVE_NOT_ARMED: "仅“保护中”的保护单可修改，请刷新确认状态",
  OCO_NOT_EDITABLE: "OCO 组内已有触发或撤销的腿，请刷新后确认",
  OCO_NOT_FOUND: "OCO 组不存在或已被撤销，请刷新列表",
  OCO_NO_CHANGE: "请先修改价格再提交",
  OCO_PRICE_INVALID: "请填写有效的触发价",
  OCO_LEG_MISSING: "OCO 组缺少该类型的腿，请刷新后确认",
  // 换月计划（rolls.py / roll_service）：预检阻断需展示原因，不能只提示“冲突”。
  ROLL_PRECHECK_BLOCKED: "请按预检阻断原因调整账号/合约后重新预检；真实创建前不会下单",
  ROLL_NOT_FOUND: "该换月计划不存在或已被清理，请刷新列表",
  ROLL_STATE_INVALID: "计划状态已变化，请刷新后按当前状态操作",
  ROLL_FORBIDDEN: "该计划不属于当前账号/本人，请确认账号后重试",
  ROLL_PLAN_EXISTS: "已存在进行中的同品种换月计划，请刷新列表查看",
  VALIDATION_ERROR: "请检查必填项与格式后重试",
  // 成本配置（Wave RC-C1）：未配置 fail-closed，不提示“使用默认值”。
  COST_PROFILE_NOT_FOUND: "该品种尚未配置成本版本（回测/实盘会 fail-closed），请由管理员新增版本",
  COST_PROFILE_INCOMPLETE: "成本字段缺失或非法，请检查交易所保证金率、费率与生效日后重试",
  COST_PROFILE_OVERLAP: "新版本生效日必须晚于该品种最新版本，请调整生效日期",
  COST_PROFILE_FORBIDDEN: "仅管理员可新增成本版本，请联系管理员",
};

/** 挂单 amend/撤单错误码的中文主文案：仅当后端 message 缺失或非中文时使用，
 *  保证旧版/上游英文 detail 也不会把 API 原文展示给用户。 */
const CODE_TITLES: Record<string, string> = {
  ORDER_NOT_FOUND: "挂单不存在或当前不可操作",
  NO_ACTIVE_ACCOUNT: "当前没有激活的交易账号",
  ORDER_NOT_AMENDABLE: "该挂单当前不可改价/改量",
  ORDER_NOT_AMENDABLE_STRATEGY: "策略单不支持改价/改量",
  ORDER_AMEND_IN_PROGRESS: "该挂单正在改单处理中",
  AMEND_NO_CHANGE: "价格和数量均未变化",
  AMEND_PRICE_INVALID: "限价格式非法",
  AMEND_PRICE_TYPE: "该订单不支持修改价格",
  AMEND_QUANTITY_BELOW_FILLED: "目标总量必须大于已成交量",
  AMEND_CANCEL_PUBLISH_FAILED: "撤单请求投递失败，订单未变更",
  CANCEL_NOT_CONFIRMED: "撤单未确认，本次未重新下单",
  REPLACE_FAILED: "原挂单已撤销，但重新下单失败",
};

function _businessHint(message: string): string | null {
  if (/重复撤单|订单已撤销/.test(message)) {
    return "无需重复操作，请刷新挂单列表确认";
  }
  if (/可平量不足|可平数量不足|可用持仓不足|平仓数量/.test(message)) {
    return "请刷新持仓，按柜台可平数量调整后重试";
  }
  if (/未激活交易账号|未登录交易账号/.test(message)) {
    return "请先在“交易账号”页激活账号";
  }
  if (/柜台同步中|快照不可用|对账未通过/.test(message)) {
    return "请稍候刷新持仓后重试";
  }
  if (/策略实例|实例运行|运行中的实例|运行中实例/.test(message)) {
    return "请先停止运行中的策略实例后重试";
  }
  if (/密码/.test(message)) {
    return "请重新输入后重试";
  }
  if (/权限/.test(message)) {
    return "请联系管理员确认权限";
  }
  if (/重复|已存在|冲突/.test(message)) {
    return "请刷新页面确认当前状态后重试";
  }
  return null;
}

function _statusFallback(status: number, path: string): { title: string; hint: string | null } {
  switch (status) {
    case 401:
      if (/\/login$|\/bootstrap$/.test(path)) {
        return { title: "用户名或密码错误", hint: "请检查用户名和密码后重试" };
      }
      return { title: "登录状态已失效", hint: "请重新登录后重试" };
    case 403:
      return { title: "没有权限执行该操作", hint: "请联系管理员确认权限" };
    case 404:
      return { title: "请求的数据不存在或无权访问", hint: "请刷新页面后重试" };
    case 409:
      return { title: "操作与当前状态冲突", hint: "请刷新页面确认当前状态后重试" };
    case 422:
      return { title: "提交内容有误", hint: "请检查必填项与格式后重试" };
    case 429:
      return { title: "操作太频繁", hint: "请稍候再试" };
    default:
      if (status >= 500) {
        return { title: "服务暂时不可用", hint: "请稍后重试；若持续失败请联系管理员" };
      }
      return { title: "操作未完成", hint: "请重试；若持续失败请联系管理员" };
  }
}

/** 把任意异常/错误字符串转成可展示的中文文案 + 下一步。 */
export function parseError(error: unknown, fallback = "操作失败，请重试"): ErrorInfo {
  const raw = error instanceof Error ? error.message : String(error ?? "");
  const text = _clean(raw);

  const matched = API_RE.exec(text);
  if (matched) {
    const path = matched[1] ?? "";
    const status = Number(matched[2]);
    const detail = _extractDetail(matched[3] ?? "");
    const fallbackInfo = _statusFallback(status, path);
    const message = _clean(detail.message);
    // 后端中文业务提示优先（如“可平量不足…”）；英文/技术 detail 用错误码/状态码兜底文案。
    const title =
      message && CJK_RE.test(message)
        ? _clip(message)
        : (detail.code ? CODE_TITLES[detail.code] : undefined) ?? fallbackInfo.title;
    const isLoginPath = /\/login$|\/bootstrap$/.test(path);
    // 登录 401 的下一步固定为“检查用户名和密码”，不被通用“密码”关键词覆盖。
    const hint =
      isLoginPath && status === 401
        ? fallbackInfo.hint
        : (detail.code ? CODE_HINTS[detail.code] : undefined) ??
          _businessHint(message || title) ??
          fallbackInfo.hint;
    return { title, hint, raw, status, code: detail.code };
  }

  if (NETWORK_RE.test(text)) {
    return {
      title: "无法连接服务器",
      hint: "请检查网络或稍后重试",
      raw,
      status: null,
      code: null,
    };
  }

  if (text && CJK_RE.test(text)) {
    const title = _clip(text);
    return {
      title,
      hint: _businessHint(title),
      raw,
      status: null,
      code: null,
    };
  }

  return {
    title: fallback,
    hint: "请重试；若持续失败请联系管理员",
    raw,
    status: null,
    code: null,
  };
}

/** 一句话错误文案（主文案 + 下一步），用于页面 n-alert/message 直接展示。 */
export function errorText(error: unknown, fallback?: string): string {
  const info = parseError(error, fallback);
  return info.hint ? `${info.title}；${info.hint}` : info.title;
}

/** 改价/改量失败文案（C05）：优先按后端 code 映射；旧后端无 code 时按 504/502 语义兜底。
 *  504 = 撤单未确认（原单可能仍活动，绝不重下）；502 = 原单已撤但重下失败（需手动重下）。 */
export function amendErrorText(error: unknown): string {
  const info = parseError(error);
  if (info.code !== null) return errorText(error);
  if (info.status === 504) {
    return "撤单未确认，本次不会自动重下；原挂单可能仍有效，请刷新挂单确认后再操作。";
  }
  if (info.status === 502) {
    return "原挂单已撤销，重新下单失败；请手动重新下单。";
  }
  return errorText(error);
}
