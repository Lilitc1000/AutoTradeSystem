/** 成本配置 API（Wave RC-C1）：路径/载荷、结构化错误体交 errorText 解析。
 *
 *  只 mock fetch，不启动后端；验证前端不吞掉 detail JSON，也不把原始 JSON 上屏。
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { costProfilesApi } from "../src/api/cost_profiles";
import { errorText, parseError } from "../src/lib/errors";

interface FetchCall {
  url: string;
  init?: RequestInit;
}

let calls: FetchCall[] = [];
let impl: (url: string, init?: RequestInit) => Promise<Response> = async () =>
  new Response("{}", { status: 200 });

beforeEach(() => {
  calls = [];
  impl = async () => new Response("{}", { status: 200 });
  vi.stubGlobal(
    "fetch",
    vi.fn((url: string, init?: RequestInit) => {
      calls.push({ url, init });
      return impl(url, init);
    }),
  );
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("成本配置 API", () => {
  it("versions 使用 /{symbol}/versions 并对 symbol 编码", async () => {
    impl = async () => new Response(JSON.stringify({ symbol: "rb", versions: [] }), { status: 200 });
    const result = await costProfilesApi.versions("rb 2701");
    expect(calls[0].url).toBe("/api/cost-profiles/rb%202701/versions");
    expect(calls[0].init?.method).toBe("GET");
    expect(result.versions).toEqual([]);
  });

  it("current 携带 symbol 与可选 as_of", async () => {
    impl = async () => new Response(JSON.stringify({ profile: { symbol: "rb" } }), { status: 200 });
    await costProfilesApi.current("rb", "2026-11-21");
    expect(calls[0].url).toBe("/api/cost-profiles?symbol=rb&as_of=2026-11-21");
    await costProfilesApi.current("rb");
    expect(calls[1].url).toBe("/api/cost-profiles?symbol=rb");
  });

  it("create 原样提交结构化字段（费率为字符串，不做前端换算）", async () => {
    impl = async () => new Response(JSON.stringify({ symbol: "rb", version: 2 }), { status: 201 });
    await costProfilesApi.create("rb", {
      effective_from: "2026-12-01",
      exchange: "SHFE",
      commission_mode: "BY_NOTIONAL",
      margin_exchange_rate: "0.12",
      open_rate: "0.0001",
      slippage_mode: "NONE",
      slippage_value: "0",
      source: "MANUAL",
    });
    expect(calls[0].url).toBe("/api/cost-profiles/rb");
    expect(calls[0].init?.method).toBe("POST");
    expect(JSON.parse(String(calls[0].init?.body))).toMatchObject({
      effective_from: "2026-12-01",
      exchange: "SHFE",
      commission_mode: "BY_NOTIONAL",
      margin_exchange_rate: "0.12",
      open_rate: "0.0001",
      source: "MANUAL",
    });
  });

  it("409 结构化错误：保留 detail 原文供 errorText 解析，不展示原始 JSON", async () => {
    impl = async () =>
      new Response(
        JSON.stringify({
          detail: {
            code: "COST_PROFILE_OVERLAP",
            message: "rb 已存在 2026-01-01 版本，新版本生效日必须更晚",
            context: { latest_effective_from: "2026-01-01" },
          },
        }),
        { status: 409 },
      );
    const error = await costProfilesApi
      .create("rb", {
        effective_from: "2026-01-01",
        exchange: "SHFE",
        commission_mode: "PER_LOT",
        margin_exchange_rate: "0.12",
      })
      .catch((e: unknown) => e);
    expect(error).toBeInstanceOf(Error);
    expect((error as Error).message).toContain("COST_PROFILE_OVERLAP");

    const info = parseError(error);
    expect(info.code).toBe("COST_PROFILE_OVERLAP");
    expect(info.title).toContain("新版本生效日必须更晚");
    expect(info.hint).toContain("生效日必须晚于");
    expect(errorText(error)).not.toContain("{");
  });

  it("404 未配置：中文提示说明 fail-closed，而非使用近似默认值", async () => {
    impl = async () =>
      new Response(
        JSON.stringify({
          detail: {
            code: "COST_PROFILE_NOT_FOUND",
            message: "zz 在 2026-11-21 没有适用的成本配置",
            context: {},
          },
        }),
        { status: 404 },
      );
    const error = await costProfilesApi.current("zz").catch((e: unknown) => e);
    const info = parseError(error);
    expect(info.code).toBe("COST_PROFILE_NOT_FOUND");
    expect(info.hint).toContain("尚未配置成本版本");
  });
});
