/** 运行检查 API 面与旧 `/validate` 清理（INV-B2-26）。
 *
 *  详情页运行检查已切 `/dry-run`；`POST /validate` 仅后端 deprecated 保留，
 *  前端不得再暴露 `strategiesApi.validate` 或调用它。
 */

import { afterEach, describe, expect, it, vi } from "vitest";
import { strategiesApi } from "../src/api/strategies";

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("策略 API（R-09）", () => {
  it("提供 dryRun，且不再暴露旧 validate 方法", () => {
    expect(typeof strategiesApi.dryRun).toBe("function");
    expect("validate" in strategiesApi).toBe(false);
  });

  it("templates 只接受 {templates} 并把 key 归一化为 id", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(
        async () =>
          new Response(
            JSON.stringify({
              templates: [
                {
                  key: "trend_atr",
                  name: "趋势",
                  description: "",
                  params_schema: {},
                  default_params: {},
                },
              ],
            }),
            { status: 200 },
          ),
      ),
    );
    const list = await strategiesApi.templates();
    expect(list[0]).toMatchObject({ id: "trend_atr", key: "trend_atr", name: "趋势" });
  });
});
