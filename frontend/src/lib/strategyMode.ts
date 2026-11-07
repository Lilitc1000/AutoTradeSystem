/** 策略实例运行模式（B-015）：用户入口只保留 SIM/LIVE，新建默认 SIM。
 *
 *  历史实例可能仍带 mode=SHADOW；后端迁移完成前前端显示「待迁移」并禁止启动，
 *  避免用户触发一个已废弃的执行路径。SHADOW 仅作历史兼容映射，不再是可选项。
 */

export type StrategyUserMode = "SIM" | "LIVE";

export const DEFAULT_STRATEGY_MODE: StrategyUserMode = "SIM";

export const STRATEGY_MODE_OPTIONS: { label: string; value: StrategyUserMode }[] = [
  { label: "SIM（仿真成交）", value: "SIM" },
  { label: "LIVE（实盘）", value: "LIVE" },
];

/** 仅用于识别历史数据；不得重新加入用户可选模式。 */
export const LEGACY_SHADOW_MODE = "SHADOW";

const MODE_LABELS: Record<string, string> = {
  SIM: "仿真",
  LIVE: "实盘",
  SHADOW: "待迁移",
};

/** 历史影子实例：后端 B-015 迁移前保持只读，禁止启动。 */
export function isLegacyShadowMode(mode: string | null | undefined): boolean {
  return (mode ?? "").toUpperCase() === LEGACY_SHADOW_MODE;
}

export function strategyModeLabel(mode: string | null | undefined): string {
  if (!mode) return "-";
  return MODE_LABELS[mode.toUpperCase()] ?? mode;
}
