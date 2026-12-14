/** 成本卡片来源文案：来源与校准状态为同义后缀时不重复显示。 */

import { describe, expect, it } from "vitest";
import { sourceNote } from "../src/features/cost/lib/costFormat";

describe("成本来源文案", () => {
  it("手工录入 / 交易所规则：同义后缀不重复", () => {
    expect(sourceNote("MANUAL")).toBe("手工录入");
    expect(sourceNote("EXCHANGE_RULE")).toBe("交易所规则");
  });

  it("交易所基准 / 券商结算单：保留校准状态", () => {
    expect(sourceNote("EXCHANGE_DEFAULT")).toBe("交易所基准（基准未校准）");
    expect(sourceNote("BROKER_SETTLEMENT")).toBe("券商结算单（已校准）");
  });
});
