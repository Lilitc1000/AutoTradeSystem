/** 策略实例运行模式（B-015）：用户可选 SIM/LIVE，历史 SHADOW 仅显示待迁移。 */

import { describe, expect, it } from "vitest";
import {
  DEFAULT_STRATEGY_MODE,
  STRATEGY_MODE_OPTIONS,
  isLegacyShadowMode,
  strategyModeLabel,
} from "../src/lib/strategyMode";

describe("策略实例运行模式", () => {
  it("用户可选模式只有 SIM/LIVE，新建默认 SIM", () => {
    expect(STRATEGY_MODE_OPTIONS.map((item) => item.value)).toEqual(["SIM", "LIVE"]);
    expect(DEFAULT_STRATEGY_MODE).toBe("SIM");
  });

  it("不再向用户暴露 SHADOW 选项或「影子」文案", () => {
    const labels = STRATEGY_MODE_OPTIONS.map((item) => item.label).join(" ");
    expect(labels).not.toMatch(/SHADOW|影子/);
  });

  it("历史 SHADOW 映射为待迁移，并可识别为不可启动", () => {
    expect(strategyModeLabel("SHADOW")).toBe("待迁移");
    expect(isLegacyShadowMode("SHADOW")).toBe(true);
    expect(isLegacyShadowMode("shadow")).toBe(true);
  });

  it("SIM/LIVE 标签保持中文，未知模式原样兜底", () => {
    expect(strategyModeLabel("SIM")).toBe("仿真");
    expect(strategyModeLabel("LIVE")).toBe("实盘");
    expect(strategyModeLabel("UNKNOWN")).toBe("UNKNOWN");
    expect(strategyModeLabel(null)).toBe("-");
    expect(isLegacyShadowMode("SIM")).toBe(false);
    expect(isLegacyShadowMode(null)).toBe(false);
  });
});
