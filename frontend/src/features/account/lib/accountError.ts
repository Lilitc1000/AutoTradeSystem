/** 账号表单错误文案：FastAPI 422 detail → 一句话中文（页面与表单组件共用）。
 *
 *  任何无法解析的错误都走 errorText 的中文兜底，不把 API 路径/JSON 原文展示给用户。
 */
import { errorText } from "../../../lib/errors";

/** 表单字段 → 中文名（422 校验错误翻译用） */
export const FIELD_LABELS: Record<string, string> = {
  name: "账号名称",
  broker_id: "BrokerID",
  environment: "账号环境",
  ctp_session_profile: "CTP 服务窗口",
  user_id: "资金账号",
  password: "交易密码",
  auth_required: "认证开关",
  auth_code: "认证码",
  app_id: "AppID",
  md_front: "行情前置",
  trade_front: "交易前置",
};

export function friendlyError(e: unknown): string {
  const m = e instanceof Error ? e.message : String(e);
  const m422 = m.match(/422: (.+)$/s);
  if (!m422) return errorText(e);
  try {
    const detail = JSON.parse(m422[1]).detail as unknown;
    if (!Array.isArray(detail)) return errorText(e);
    return detail
      .map((item) => {
        const d = item as { loc?: unknown; msg?: unknown };
        const loc = Array.isArray(d.loc) ? d.loc.map(String) : [];
        const field = loc[loc.length - 1] ?? "";
        if (field === "ctp_session_profile") {
          // 后端 Pydantic 的 literal_error / Field required 统一译成可操作的中文，
          // 不展示 “Input should be 'STANDARD', 'DAY_ONLY' or 'SIMNOW_7X24'” 这类英文原文。
          return "CTP 服务窗口只能选择「标准日盘/夜盘」「仅日盘（08:55–15:16，无夜盘）」或「SimNow 7×24（16:00–次日 09:00）」";
        }
        if (field === "auth_required") {
          return "认证开关只能为开或关";
        }
        const label = FIELD_LABELS[field] ?? field;
        const msg = String(d.msg ?? "")
          .replace("String should have at least 1 character", "不能为空")
          .replace("String should have at most", "长度不能超过")
          .replace("Field required", "必填");
        return `${label}${msg.includes("不能为空") || msg.includes("必填") ? msg : `：${msg}`}`;
      })
      .join("；");
  } catch {
    return errorText(e);
  }
}
