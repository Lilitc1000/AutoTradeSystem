/** 结算指标卡元数据与格式化（S-10/C21）。
 *
 *  13 项指标由后端用 empyrical-reloaded 按日权益 + 平仓成交 FIFO 计算；
 *  前端只负责展示与 hover 公式说明，不在前端重算/插值。
 *  - null / 非有限数 → `--`（数据不足，不得伪装为 0）；
 *  - 比例类（收益/回撤/胜率）后端返回小数，展示乘 100 加 %；
 *  - 金额/次数/天数按数值格式化并保留等宽；
 *  - total_pnl 是新字段：旧后端响应没有它时按缺失显示 `--`，不要自己用曲线末值相减。
 */

export type SettlementMetricKey =
  | "total_pnl"
  | "total_return"
  | "annual_return"
  | "max_drawdown"
  | "max_drawdown_duration_days"
  | "sharpe"
  | "sortino"
  | "calmar"
  | "profit_factor"
  | "win_rate"
  | "expectancy"
  | "trade_count"
  | "max_consecutive_losses";

export type SettlementMetricKind = "pct" | "ratio" | "money" | "count" | "days";

export interface SettlementMetricMeta {
  key: SettlementMetricKey;
  label: string;
  kind: SettlementMetricKind;
  digits: number;
  /** hover 展示的说明 + 公式（用户可见）。 */
  formula: string;
}

/** 固定 13 项与展示顺序（指标集合与后端 METRIC_FIELDS 一致）。 */
export const SETTLEMENT_METRICS: SettlementMetricMeta[] = [
  {
    key: "total_pnl",
    label: "总盈亏",
    kind: "money",
    digits: 2,
    formula:
      "总盈亏 = 期末权益 − 期初权益\n金额口径（元），按区间内首个与最后一个有效权益点计算，缺失日不插值。",
  },
  {
    key: "total_return",
    label: "累计收益",
    kind: "pct",
    digits: 2,
    formula: "累计收益 = 期末权益 / 期初权益 − 1\n按日权益计算，缺失日不插值。",
  },
  {
    key: "annual_return",
    label: "年化收益",
    kind: "pct",
    digits: 2,
    formula: "年化收益 = (1 + 累计收益)^(252 / 交易日数) − 1\n年度化按 252 个交易日，无风险利率 0。",
  },
  {
    key: "max_drawdown",
    label: "最大回撤",
    kind: "pct",
    digits: 2,
    formula: "最大回撤 = min(当日权益 / 历史峰值 − 1)\n负数表示从峰值回落的最大幅度。",
  },
  {
    key: "max_drawdown_duration_days",
    label: "回撤持续期",
    kind: "days",
    digits: 0,
    formula: "回撤持续期 = 峰值日到恢复日（或区间末）的最大自然日数。",
  },
  {
    key: "sharpe",
    label: "夏普比率",
    kind: "ratio",
    digits: 2,
    formula: "夏普 = 日收益均值 / 日收益标准差 × √252\n无风险利率设为 0。",
  },
  {
    key: "sortino",
    label: "索提诺比率",
    kind: "ratio",
    digits: 2,
    formula: "索提诺 = 日收益均值 / 下行标准差 × √252\n只惩罚下行波动。",
  },
  {
    key: "calmar",
    label: "卡玛比率",
    kind: "ratio",
    digits: 2,
    formula: "卡玛 = 年化收益 / |最大回撤|",
  },
  {
    key: "profit_factor",
    label: "盈亏比",
    kind: "ratio",
    digits: 2,
    formula: "盈亏比 = 平仓盈利总和 / |平仓亏损总和|\n按账号平仓成交 FIFO（今昨）配对，含合约乘数。",
  },
  {
    key: "win_rate",
    label: "胜率",
    kind: "pct",
    digits: 2,
    formula: "胜率 = 盈利平仓笔数 / 平仓总笔数\n平仓盈亏按成交 FIFO 配对。",
  },
  {
    key: "expectancy",
    label: "期望值",
    kind: "money",
    digits: 2,
    formula: "期望值 = 平仓盈亏总和 / 平仓笔数\n每笔平仓的平均盈亏（含合约乘数）。",
  },
  {
    key: "trade_count",
    label: "交易次数",
    kind: "count",
    digits: 0,
    formula: "交易次数 = 区间内可配对的平仓成交笔数（FIFO）。",
  },
  {
    key: "max_consecutive_losses",
    label: "最大连续亏损",
    kind: "count",
    digits: 0,
    formula: "最大连续亏损 = 连续亏损平仓的最大笔数。",
  },
];

export function settlementMetricMeta(key: SettlementMetricKey): SettlementMetricMeta {
  return SETTLEMENT_METRICS.find((item) => item.key === key) ?? SETTLEMENT_METRICS[0];
}

/** 指标值格式化；缺失/非法统一 `--`（不显示 0）。 */
export function formatSettlementMetric(
  key: SettlementMetricKey,
  value: string | number | null | undefined,
): string {
  if (value === null || value === undefined || value === "") return "--";
  const number = Number(value);
  if (!Number.isFinite(number)) return "--";
  const meta = settlementMetricMeta(key);
  if (meta.kind === "pct") {
    const pct = number * 100;
    const text = Math.abs(pct).toLocaleString("zh-CN", {
      minimumFractionDigits: meta.digits,
      maximumFractionDigits: meta.digits,
    });
    // 胜率是比例而非涨跌，不显示正号；其余收益/回撤指标保留正负号。
    const sign = key === "win_rate" ? (pct < 0 ? "−" : "") : pct > 0 ? "+" : pct < 0 ? "−" : "";
    return `${sign}${text}%`;
  }
  if (meta.kind === "ratio") {
    return number.toLocaleString("zh-CN", {
      minimumFractionDigits: meta.digits,
      maximumFractionDigits: meta.digits,
    });
  }
  if (meta.kind === "money") {
    const sign = number > 0 ? "+" : number < 0 ? "−" : "";
    return `${sign}${Math.abs(number).toLocaleString("zh-CN", {
      minimumFractionDigits: meta.digits,
      maximumFractionDigits: meta.digits,
    })}`;
  }
  if (meta.kind === "days") return `${number} 天`;
  return number.toLocaleString("zh-CN", { maximumFractionDigits: 0 });
}

/** 指标颜色：仅方向性盈亏/收益/盈亏比/期望值按正负；最大回撤是风险幅度、其余指标中性（V2/V3）。 */
export function settlementMetricClass(
  key: SettlementMetricKey,
  value: string | number | null | undefined,
): string {
  if (value === null || value === undefined || value === "") return "";
  const number = Number(value);
  if (!Number.isFinite(number) || number === 0) return "";
  if (
    !["total_pnl", "total_return", "annual_return", "profit_factor", "expectancy"].includes(
      key,
    )
  ) {
    return "";
  }
  return number > 0 ? "text-up" : "text-down";
}
