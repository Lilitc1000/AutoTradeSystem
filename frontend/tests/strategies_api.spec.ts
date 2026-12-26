/** 运行检查 API 面与旧 `/validate` 清理（INV-B2-26）。
 *
 *  详情页运行检查已切 `/dry-run`；`POST /validate` 仅后端 deprecated 保留，
 *  前端不得再暴露 `strategiesApi.validate` 或调用它。
 */

import { describe, expect, it } from "vitest";
import { strategiesApi } from "../src/api/strategies";

describe("策略 API（R-09）", () => {
  it("提供 dryRun，且不再暴露旧 validate 方法", () => {
    expect(typeof strategiesApi.dryRun).toBe("function");
    expect("validate" in strategiesApi).toBe(false);
  });

  it("不再暴露模板清单/模板创建方法", () => {
    expect("templates" in strategiesApi).toBe(false);
    expect("createFromTemplate" in strategiesApi).toBe(false);
  });
});
