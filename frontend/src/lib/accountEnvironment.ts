/** 交易账号环境（B-014）展示纯函数：与后端 account_environment.py 判定保持一致。
 *
 *  - environment：账号声明的三态值 LIVE / SIM / UNKNOWN；
 *  - effective_environment：出口实际判定值——只有显式 SIM 才是 SIM，其余一律 LIVE；
 *  - environment_warning：声明 SIM 但 broker_id 不在仿真提示集合（9999）时的黄色提示，
 *    不改变判定、不阻止保存。
 *
 *  前端只做展示兜底与表单预览，权限判定以服务端为准；禁止按前置地址/BrokerID 反推环境。
 *  纯函数不依赖 Vue/DOM，单测直接覆盖。
 */

export type AccountEnvironment = "LIVE" | "SIM" | "UNKNOWN";
export type EffectiveEnvironment = "LIVE" | "SIM";

/** SimNow/TTS 常见仿真运营商编码；仅用于提示，不参与环境判定。 */
export const SIM_BROKER_HINT_IDS: readonly string[] = ["9999"];
export const BROKER_NOT_IN_SIM_HINTS = "BROKER_NOT_IN_SIM_HINTS";

/** 未设置环境的 fail-closed 说明（产品口径）。 */
export const UNKNOWN_ENVIRONMENT_HINT =
  "未设置环境按实盘从严校验，不能手动下单或启动实盘策略";
/** 主界面只给用户可读结论；具体柜台标识/常见运营商编码放 tooltip 诊断。 */
export const BROKER_HINT_WARNING =
  "账号声明的仿真环境与当前柜台标识不一致，请确认后再使用";

/** 告警的原始细节（tooltip/诊断层，不直接作为主文案）。 */
export function brokerHintDetail(brokerId: unknown): string {
  const broker = String(brokerId ?? "").trim() || "未填写";
  return `柜台标识：${broker}；常见仿真运营商：${SIM_BROKER_HINT_IDS.join(" / ")}`;
}

const LABELS: Record<AccountEnvironment, string> = {
  LIVE: "实盘",
  SIM: "仿真",
  UNKNOWN: "未设置",
};

/** 后端契约外的脏值/缺失一律归 UNKNOWN（渲染层兜底，不抛错）。 */
export function normalizeEnvironment(value: unknown): AccountEnvironment {
  const raw = String(value ?? "").trim().toUpperCase();
  return raw === "LIVE" || raw === "SIM" ? raw : "UNKNOWN";
}

export function environmentLabel(value: unknown): string {
  return LABELS[normalizeEnvironment(value)];
}

/** effective_environment 兜底：只有显式 SIM 为 SIM，其余按 LIVE。 */
export function effectiveEnvironment(value: unknown): EffectiveEnvironment {
  return normalizeEnvironment(value) === "SIM" ? "SIM" : "LIVE";
}

export function effectiveEnvironmentLabel(value: unknown): string {
  return environmentLabel(effectiveEnvironment(value));
}

export type EnvironmentTagType = "success" | "error" | "warning";

/** 标签语义：仿真=绿、实盘=红（风险）、未设置=黄（需用户确认）。 */
export function environmentTagType(value: unknown): EnvironmentTagType {
  const env = normalizeEnvironment(value);
  if (env === "SIM") return "success";
  if (env === "LIVE") return "error";
  return "warning";
}

/** UNKNOWN 的黄色提示；SIM/LIVE 返回 null。 */
export function unknownEnvironmentHint(value: unknown): string | null {
  return normalizeEnvironment(value) === "UNKNOWN" ? UNKNOWN_ENVIRONMENT_HINT : null;
}

/** 表单/卡片预览：声明 SIM 但 BrokerID 不在提示集合 → 文案；不阻止保存。 */
export function brokerHintWarning(environment: unknown, brokerId: unknown): string | null {
  if (normalizeEnvironment(environment) !== "SIM") return null;
  const broker = String(brokerId ?? "").trim();
  return SIM_BROKER_HINT_IDS.includes(broker) ? null : BROKER_HINT_WARNING;
}

/** 后端 environment_warning 码 → 用户可读文案；未知码不直接展示给用户。 */
export function environmentWarningText(code: string | null | undefined): string | null {
  if (!code) return null;
  if (code === BROKER_NOT_IN_SIM_HINTS) return BROKER_HINT_WARNING;
  return null;
}
