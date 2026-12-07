/** 回测成本/费用展示纯函数（F5-B1，从 BacktestView 抽出，输出不变）。
 *
 *  缺失/旧任务一律“不适用”，不得渲染成 0；未知枚举不回显英文。
 */

import type { BacktestCost, BacktestTrade } from "../../../api/backtest";
import type { StatusTagType } from "./trade_display";
import { fmtNum } from "./trade_display";

export function costMissing(value: unknown): boolean {
  return value === null || value === undefined || value === "" || value === "NOT_APPLICABLE";
}

/** 成本字段：缺失/未记录统一“不适用”，不把缺字段渲染成 0。 */
export function costValue(value: string | number | null | undefined, digits = 2): string {
  if (costMissing(value)) return "不适用";
  return fmtNum(value as string | number, digits);
}

/** 成本金额统一带“元”，与配置页费率金额口径一致；缺失仍为“不适用”。 */
export function costMoneyText(value: string | number | null | undefined, digits = 2): string {
  if (costMissing(value)) return "不适用";
  return `${fmtNum(value as string | number, digits)} 元`;
}

/** 券商每手加收：配置页写作“X 元/手”，缺失不拼出“不适用 元/手”。 */
export function brokerPerLotText(value: string | null | undefined): string {
  return costMissing(value) ? "不适用" : `${costValue(value)} 元/手`;
}

export function costPct(value: string | number | null | undefined): string {
  if (costMissing(value)) return "不适用";
  return `${fmtNum(value as string | number, 2)}%`;
}

export function commissionModeLabel(mode: string | null | undefined): string {
  switch (mode) {
    case "PER_LOT":
      return "按手";
    case "BY_NOTIONAL":
      return "按成交额";
    case "PER_LOT_PLUS_NOTIONAL":
      return "按手 + 按额";
    default:
      // 未知枚举（如历史遗留值）不得直接回显英文；统一为“口径未记录”。
      return costMissing(mode) ? "不适用" : "口径未记录";
  }
}

function slippageModeLabel(mode: string | null | undefined): string {
  switch (mode) {
    case "NONE":
      return "无滑点";
    case "TICKS":
      return "按跳";
    case "BPS":
      return "按 bps";
    default:
      return costMissing(mode) ? "不适用" : "口径未记录";
  }
}

/** 滑点口径 + 合计；旧后端可能只给 mode 或只给 total，缺哪项就标不适用。 */
export function slippageSummary(cost: BacktestCost | null): string {
  if (!cost) return "不适用";
  const mode = slippageModeLabel(cost.slippage_mode);
  const total = costMoneyText(cost.slippage_total, 2);
  return `${mode} · ${total}`;
}

/** 与 CostProfilesView 同一口径：基准未校准 / 已校准，不让用户误读为实盘同源。 */
export function costCalibrationText(source: string | null | undefined): string {
  switch (source) {
    case "EXCHANGE_DEFAULT":
      return "基准未校准";
    case "BROKER_SETTLEMENT":
      return "已校准";
    case "EXCHANGE_RULE":
      // 与配置页 calibrationText 同一短语，跨页不出现两种叫法。
      return "规则";
    case "MANUAL":
      return "手工";
    default:
      return "来源未记录";
  }
}

/** 来源中文名，与配置页 sourceText 一一对应；未知来源不再回显枚举。 */
export function costSourceText(source: string | null | undefined): string {
  switch (source) {
    case "EXCHANGE_DEFAULT":
      return "交易所基准";
    case "EXCHANGE_RULE":
      return "交易所规则";
    case "BROKER_SETTLEMENT":
      return "券商结算单";
    case "MANUAL":
      return "手工录入";
    default:
      return "来源未记录";
  }
}

export function costCalibrationTone(source: string | null | undefined): StatusTagType {
  switch (source) {
    case "EXCHANGE_DEFAULT":
      return "warning";
    case "BROKER_SETTLEMENT":
      return "success";
    case "EXCHANGE_RULE":
      return "info";
    default:
      return "default";
  }
}

/** 平仓桶中文名；开仓不区分今昨。 */
export function closeBucketLabel(trade: BacktestTrade): string {
  if (trade.offset === "OPEN") return "开仓";
  const bucket = trade.fee_detail?.close_bucket;
  if (bucket === "TODAY") return "平今";
  if (bucket === "YESTERDAY") return "平昨";
  return "不适用";
}

/** 费用构成行：缺失项显示“不适用”，与成本块一致；无 fee_detail 时返回 null（不可展开）。 */
export function feeDetailRows(trade: BacktestTrade): { label: string; value: string }[] | null {
  const detail = trade.fee_detail;
  if (!detail) return null;
  const brokerRate = detail.broker_rate;
  const minFee = detail.min_commission_per_order;
  const rows = [
    { label: "计费模式", value: commissionModeLabel(detail.commission_mode) },
    { label: "交易所标准", value: costMoneyText(detail.exchange_fee) },
    { label: "每手加收", value: brokerPerLotText(detail.broker_per_lot_fee) },
    { label: "今昨桶", value: closeBucketLabel(trade) },
  ];
  if (!costMissing(brokerRate)) {
    rows.push({ label: "按额加收", value: `${fmtNum(Number(brokerRate) * 100, 4)}%` });
  }
  if (!costMissing(minFee)) {
    const applied = detail.min_applied === true ? "（已触发）" : "";
    rows.push({ label: "单笔最低", value: `${costMoneyText(minFee)}${applied}` });
  } else {
    rows.push({ label: "单笔最低", value: "不适用" });
  }
  return rows;
}

/** 报告成本块：设计 §7 为 `report.cost`，后端当前落 `config.cost`；优先 report.cost。 */
export function reportCost(report: { cost?: BacktestCost; config: { cost?: BacktestCost } } | null): BacktestCost | null {
  if (!report) return null;
  return report.cost ?? report.config.cost ?? null;
}

/** 换月事件成本列：缺失 / NOT_APPLICABLE 显示“不适用”（不填 0 冒充）。 */
export function rollCostCell(value: string | null | undefined): string {
  if (costMissing(value)) return "不适用";
  return `${fmtNum(value, 2)} 元`;
}

export function rollSourceLabel(event: { source?: string; mapping_override?: string }): string {
  if (event.mapping_override) return "mapping 例外";
  if (event.source === "tqsdk") return "tqsdk 边界价";
  return "TDX";
}

export function rollSourceType(
  event: { source?: string; mapping_override?: string },
): "default" | "warning" | "info" {
  if (event.mapping_override) return "warning";
  if (event.source === "tqsdk") return "info";
  return "default";
}
