/** R-10 策略级保证金风控 UI 换算（`docs/features/system-trading.md`「R-10 策略级保证金风控」）。
 *
 *  职责：百分比输入 ↔ 后端 Decimal 字符串、版本生效值推导、表单校验。
 *  - 后端存的是比例字符串（`"0.30"`），UI 展示百分比（`30`）；
 *  - 键缺失 = 使用默认值（30% / 90%），键为 `null` = 显式关闭该上限；
 *  - 范围 0.01%–100%，步长 1%，输入最多 2 位小数（换算后最多 4 位小数，
 *    满足后端最多 6 位小数校验）。
 *
 *  本文件是纯函数，不依赖 Vue/DOM，可直接单测。
 */

export const DEFAULT_SYMBOL_MARGIN_PCT = "0.30";
export const DEFAULT_TOTAL_MARGIN_PCT = "0.90";

export const RISK_MIN_PERCENT = 0.01;
export const RISK_MAX_PERCENT = 100;
export const RISK_STEP_PERCENT = 1;
export const RISK_PERCENT_PRECISION = 2;

export interface RiskLimitsView {
  max_symbol_margin_pct: string | null;
  max_total_margin_pct: string | null;
}

/** 表单状态：开关关闭时提交 null；percent 保留用于重新开启。 */
export interface RiskFormValue {
  symbolEnabled: boolean;
  symbolPercent: number | null;
  totalEnabled: boolean;
  totalPercent: number | null;
}

/** 默认表单：两项均启用，30% / 90%。 */
export function defaultRiskForm(): RiskFormValue {
  return {
    symbolEnabled: true,
    symbolPercent: 30,
    totalEnabled: true,
    totalPercent: 90,
  };
}

/** 比例字符串 → 百分比数字（"0.30" → 30）；null/非法返回 null。 */
export function decimalToPercent(value: string | null | undefined): number | null {
  if (value === null || value === undefined || value === "") return null;
  const parsed = Number(value);
  if (!Number.isFinite(parsed)) return null;
  // 避免 0.1*100 = 10.000000000000002 这类浮点噪声。
  return Math.round(parsed * 100 * 100) / 100;
}

/** 百分比 → 后端比例字符串（30 → "0.30"，0.01 → "0.0001"）。
 *  保留两位小数的最小精度，与设计文档示例 `"0.30"`/`"0.90"` 一致。 */
export function percentToDecimal(percent: number): string {
  const scaled = (percent / 100).toFixed(4);
  let trimmed = scaled.replace(/0+$/, "");
  if (trimmed.endsWith(".")) {
    trimmed += "00";
  } else if ((trimmed.split(".")[1]?.length ?? 0) < 2) {
    trimmed += "0";
  }
  return trimmed || "0";
}

/** 单个上限 → 表单字段。缺失键用默认值；`null` = 关闭；非法值按默认展示。 */
function _field(
  raw: unknown,
  fallbackDecimal: string,
  present: boolean,
): { enabled: boolean; percent: number | null } {
  const fallbackPercent = decimalToPercent(fallbackDecimal) ?? 0;
  if (!present) return { enabled: true, percent: fallbackPercent };
  if (raw === null) return { enabled: false, percent: fallbackPercent };
  if (typeof raw === "string" || typeof raw === "number") {
    const percent = decimalToPercent(String(raw));
    if (percent !== null) return { enabled: true, percent };
  }
  return { enabled: true, percent: fallbackPercent };
}

/** 版本 `params` → 表单（与后端「缺失=默认、null=关闭」同规则）。 */
export function riskFormFromParams(
  params: Record<string, unknown> | null | undefined,
): RiskFormValue {
  const raw = params?.risk;
  const risk =
    raw && typeof raw === "object" && !Array.isArray(raw)
      ? (raw as Record<string, unknown>)
      : null;
  if (!risk) return defaultRiskForm();
  const symbol = _field(
    risk.max_symbol_margin_pct,
    DEFAULT_SYMBOL_MARGIN_PCT,
    "max_symbol_margin_pct" in risk,
  );
  const total = _field(
    risk.max_total_margin_pct,
    DEFAULT_TOTAL_MARGIN_PCT,
    "max_total_margin_pct" in risk,
  );
  return {
    symbolEnabled: symbol.enabled,
    symbolPercent: symbol.percent,
    totalEnabled: total.enabled,
    totalPercent: total.percent,
  };
}

/** 后端 `risk_limits` 生效值 → 表单；null = 关闭（缺失键同样按默认启用）。 */
export function riskFormFromLimits(
  limits: RiskLimitsView | null | undefined,
): RiskFormValue {
  if (!limits) return defaultRiskForm();
  const symbol = _field(
    limits.max_symbol_margin_pct,
    DEFAULT_SYMBOL_MARGIN_PCT,
    "max_symbol_margin_pct" in limits,
  );
  const total = _field(
    limits.max_total_margin_pct,
    DEFAULT_TOTAL_MARGIN_PCT,
    "max_total_margin_pct" in limits,
  );
  return {
    symbolEnabled: symbol.enabled,
    symbolPercent: symbol.percent,
    totalEnabled: total.enabled,
    totalPercent: total.percent,
  };
}

/** 表单 → 保存版本时的 `params.risk`（关闭提交 null，不省略键）。 */
export function riskPayload(form: RiskFormValue): RiskLimitsView {
  return {
    max_symbol_margin_pct:
      form.symbolEnabled && form.symbolPercent !== null
        ? percentToDecimal(form.symbolPercent)
        : null,
    max_total_margin_pct:
      form.totalEnabled && form.totalPercent !== null
        ? percentToDecimal(form.totalPercent)
        : null,
  };
}

function _percentInvalid(percent: number | null): string | null {
  if (percent === null || !Number.isFinite(percent)) return "请填写百分比";
  if (percent < RISK_MIN_PERCENT || percent > RISK_MAX_PERCENT) {
    return `百分比必须在 ${RISK_MIN_PERCENT}%–${RISK_MAX_PERCENT}% 之间`;
  }
  const rounded = Math.round(percent * 100) / 100;
  if (Math.abs(percent - rounded) > 1e-9) return "百分比最多保留两位小数";
  return null;
}

/** 表单级校验：返回第一条中文错误；null = 通过。 */
export function validateRiskForm(form: RiskFormValue): string | null {
  if (form.symbolEnabled) {
    const message = _percentInvalid(form.symbolPercent);
    if (message) return `单品种保证金占比：${message}`;
  }
  if (form.totalEnabled) {
    const message = _percentInvalid(form.totalPercent);
    if (message) return `策略总保证金占比：${message}`;
  }
  return null;
}

/** 后端 RISK_CONFIG_INVALID → 用户可读文案（表单内展示，不显示 API 原文）。 */
export function riskConfigErrorText(code: string | null): string | null {
  if (code === "RISK_CONFIG_INVALID") {
    return `保证金占比配置无效：请填写 ${RISK_MIN_PERCENT}%–${RISK_MAX_PERCENT}% 之间的数值（最多两位小数），或关闭该维度。`;
  }
  return null;
}

/** 开仓超限拒绝（R-10）错误码 → 中文文案；用于后续展示拒绝摘要。
 *  原因码已与后端对齐为 MARGIN_*；不再识别旧 R10_* 前缀。 */
export function riskRejectText(code: string): string | null {
  if (code === "MARGIN_SYMBOL_LIMIT") return "本单超过单品种保证金占比上限，已拒绝报单";
  if (code === "MARGIN_TOTAL_LIMIT") return "本单超过策略总保证金占比上限，已拒绝报单";
  if (code === "MARGIN_DATA_UNAVAILABLE") {
    return "保证金风控数据不可用，已拒绝报单；请等待行情/账户同步恢复后重试";
  }
  return null;
}
