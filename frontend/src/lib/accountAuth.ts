/** 交易账号认证开关（R-25）展示纯函数。
 *
 *  - `auth_required=true`（默认）：看穿式认证柜台（SimNow 等），AppID/AuthCode 必填；
 *  - `auth_required=false`：NSight 等不要求认证的柜台，AppID/AuthCode 可为空，
 *    CTP 仍会 ReqAuthenticate 但下发空值；
 *  - 不按 BrokerID/前置地址猜测开关，只渲染后端字段；旧响应缺失按 true 兜底
 *    （与后端历史 NULL→true 口径一致）。
 *
 *  纯函数不依赖 Vue/DOM，单测直接覆盖。
 */

export const AUTH_REQUIRED_HINT =
  "保持开启：AppID/AuthCode 必填（SimNow 等看穿式认证柜台）。";
export const AUTH_OPTIONAL_HINT =
  "关闭后 AppID/AuthCode 可为空（NSight 等非看穿式认证柜台）；CTP 仍会发起认证但下发空值。";

/** 缺失/脏值一律按 true（fail-safe：不因响应缺字段而放宽校验）。 */
export function normalizeAuthRequired(value: unknown): boolean {
  return value !== false;
}

/** 卡片标签带「凭证要求：」前缀：避免与状态徽标（未激活/使用中）同形误读。 */
export function authRequiredLabel(value: unknown): string {
  return normalizeAuthRequired(value) ? "凭证要求：必填" : "凭证要求：可选";
}

/** 卡片标签配色：必填=info，可选=default（不引入额外风险色）。 */
export function authRequiredTagType(value: unknown): "info" | "default" {
  return normalizeAuthRequired(value) ? "info" : "default";
}

/** 表单开关下方的说明文案。 */
export function authRequiredFormHint(required: boolean): string {
  return required ? AUTH_REQUIRED_HINT : AUTH_OPTIONAL_HINT;
}
