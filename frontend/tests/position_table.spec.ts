/** F-10 持仓表口径：只保留 4 个数据列（无操作列）；浮盈浮亏只读后端字段。 */

import { describe, expect, it } from "vitest";
import {
  POSITION_COLUMN_TITLES,
  positionPnlClass,
  positionPnlText,
} from "../src/lib/position_table";

describe("持仓表列裁剪", () => {
  it("只暴露合约/方向/持仓数量/浮盈浮亏，不含操作列", () => {
    expect(POSITION_COLUMN_TITLES).toEqual(["合约", "方向", "持仓数量", "浮盈浮亏"]);
    expect(POSITION_COLUMN_TITLES).not.toContain("操作");
    expect(POSITION_COLUMN_TITLES).not.toContain("今/昨");
    expect(POSITION_COLUMN_TITLES).not.toContain("均价");
    expect(POSITION_COLUMN_TITLES).not.toContain("最新价");
    expect(POSITION_COLUMN_TITLES).not.toContain("保证金");
    expect(POSITION_COLUMN_TITLES).not.toContain("可平量");
  });
});

describe("浮盈浮亏只读后端 float_pnl", () => {
  it("后端值直接展示，正红负绿", () => {
    expect(positionPnlText({ float_pnl: "123.45" })).toBe("123.45");
    expect(positionPnlClass({ float_pnl: "123.45" })).toBe("text-up");
    expect(positionPnlClass({ float_pnl: "-20" })).toBe("text-down");
    expect(positionPnlClass({ float_pnl: "0" })).toBe("text-flat");
  });

  it("缺失/null 显示 --（不得显示 0 或本地推算值）", () => {
    expect(positionPnlText({ float_pnl: null })).toBe("--");
    expect(positionPnlText({})).toBe("--");
    expect(positionPnlClass({ float_pnl: null })).toBe("text-flat");
    expect(positionPnlClass({})).toBe("text-flat");
  });
});
