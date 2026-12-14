/** 对账展示纯函数：状态/故障分类中文、外部补账兜底、聚合明细行、时间格式。
 *
 *  重点是“旧响应缺字段不冒充正常”和多账号聚合的逐账号独立性。
 */

import { describe, expect, it } from "vitest";
import type {
  AccountReconcileView,
  ReconciliationView,
} from "../src/api/reconciliation";
import {
  reconcileAccountName,
  reconcileBackfill,
  reconcileDiffCount,
  reconcileFailureClass,
  reconcileFailureHint,
  reconcileFailureLabel,
  reconcileRetryCount,
  reconcileRows,
  reconcileState,
  reconcileStateLabel,
  reconcileStateTagType,
  reconcileTimeLabel,
} from "../src/lib/reconciliation";

function row(overrides: Partial<AccountReconcileView> = {}): AccountReconcileView {
  return { ok: true, status: "ready", ...overrides };
}

describe("对账状态", () => {
  it("ready/degraded/error/unknown 原样识别", () => {
    expect(reconcileState(row({ status: "ready" }))).toBe("ready");
    expect(reconcileState(row({ status: "degraded" }))).toBe("degraded");
    expect(reconcileState(row({ status: "error" }))).toBe("error");
    expect(reconcileState(row({ status: "unknown" }))).toBe("unknown");
  });

  it("旧响应无 status 时按 ok 回退；无 ok 的脏值按 unknown，不冒充正常", () => {
    expect(reconcileState({ ok: true })).toBe("ready");
    expect(reconcileState({ ok: false })).toBe("error");
    expect(reconcileState({ status: "bogus" })).toBe("unknown");
    expect(reconcileState(null)).toBe("unknown");
  });

  it("状态文案与标签色：通过不红、异常不绿", () => {
    expect(reconcileStateLabel("ready")).toBe("对账正常");
    expect(reconcileStateLabel("degraded")).toBe("对账降级");
    expect(reconcileStateLabel("error")).toBe("对账异常");
    expect(reconcileStateLabel("unknown")).toBe("状态未知");
    expect(reconcileStateTagType("ready")).toBe("success");
    expect(reconcileStateTagType("degraded")).toBe("warning");
    expect(reconcileStateTagType("error")).toBe("error");
    expect(reconcileStateTagType("unknown")).toBe("default");
  });
});

describe("故障分类", () => {
  it("后端枚举逐项中文映射，不向用户直出英文", () => {
    expect(reconcileFailureLabel(row())).toBe("无故障");
    expect(
      reconcileFailureLabel(row({ status: "error", error_class: "QUERY_UNAVAILABLE" })),
    ).toBe("柜台查询不可用");
    expect(
      reconcileFailureLabel(row({ status: "error", error_class: "LOCAL_DB" })),
    ).toBe("本地数据库异常");
    expect(
      reconcileFailureLabel(row({ status: "error", error_class: "LOCAL_REDIS" })),
    ).toBe("本地状态存储异常");
    expect(
      reconcileFailureLabel(row({ status: "degraded", error_class: "SCHEMA_MISMATCH" })),
    ).toBe("数据库结构不一致");
    expect(
      reconcileFailureLabel(row({ status: "error", error_class: "CONFIG_ERROR" })),
    ).toBe("账号配置错误");
    expect(
      reconcileFailureLabel(row({ status: "error", error_class: "BROKER_DIFF" })),
    ).toBe("柜台与本地存在差异");
    expect(
      reconcileFailureLabel(row({ status: "ready", error_class: "EXTERNAL_BACKFILL" })),
    ).toBe("已补录外部委托/成交");
  });

  it("失败但无分类按 UNKNOWN；状态未知不编造分类", () => {
    expect(reconcileFailureClass(row({ status: "error", error_class: null }))).toBe(
      "UNKNOWN",
    );
    expect(reconcileFailureClass(row({ status: "degraded", error_class: null }))).toBe(
      "UNKNOWN",
    );
    expect(reconcileFailureClass(row({ status: "unknown", error_class: null }))).toBeNull();
    expect(
      reconcileFailureClass(row({ status: "error", error_class: "SOMETHING_NEW" })),
    ).toBe("UNKNOWN");
  });

  it("故障分类给下一步指引；正常/补录不给阻断式文案", () => {
    expect(reconcileFailureHint(row())).toBeNull();
    expect(
      reconcileFailureHint(row({ status: "error", error_class: "QUERY_UNAVAILABLE" })),
    ).toContain("自动重试");
    expect(
      reconcileFailureHint(row({ status: "error", error_class: "BROKER_DIFF" })),
    ).toContain("不会自动放行");
    expect(
      reconcileFailureHint(row({ status: "ready", error_class: "EXTERNAL_BACKFILL" })),
    ).toContain("无需人工放行");
  });
});

describe("外部补账统计", () => {
  it("顶层计数优先；0 是有效值，不被 backfill_stats 覆盖", () => {
    const value = row({
      external_orders: 0,
      external_trades: 2,
      backfill_stats: { external_orders: 9, external_trades: 9 },
    });
    expect(reconcileBackfill(value)).toEqual({ orders: 0, trades: 2 });
  });

  it("顶层缺失时回退 backfill_stats；全缺失为 null", () => {
    expect(
      reconcileBackfill(row({ backfill_stats: { external_orders: 1, external_trades: 3 } })),
    ).toEqual({ orders: 1, trades: 3 });
    expect(reconcileBackfill(row())).toEqual({ orders: null, trades: null });
    expect(reconcileBackfill(null)).toEqual({ orders: null, trades: null });
  });
});

describe("重试与差异计数", () => {
  it("retry_count 缺失/负数按 0，小数取整", () => {
    expect(reconcileRetryCount(row())).toBe(0);
    expect(reconcileRetryCount(row({ retry_count: 3 }))).toBe(3);
    expect(reconcileRetryCount(row({ retry_count: -1 }))).toBe(0);
    expect(reconcileRetryCount(row({ retry_count: 2.8 }))).toBe(2);
  });

  it("差异计数优先细分列表，旧响应回退合并 diffs", () => {
    expect(
      reconcileDiffCount(
        row({
          position_diffs: ["a"],
          order_diffs: ["b", "c"],
          trade_diffs: [],
          diffs: ["a", "b", "c"],
        }),
      ),
    ).toBe(3);
    expect(reconcileDiffCount(row({ diffs: ["a", "b"] }))).toBe(2);
    expect(reconcileDiffCount(row())).toBe(0);
  });
});

describe("时间与聚合明细", () => {
  it("本地时间格式化；缺失/非法为 --", () => {
    expect(reconcileTimeLabel("2026-11-14T10:20:30")).toBe("2026-11-14 10:20:30");
    expect(reconcileTimeLabel(null)).toBe("--");
    expect(reconcileTimeLabel("not-a-time")).toBe("--");
  });

  it("聚合响应按 accounts map 展开并排序，null 账号保留为空记录", () => {
    const payload: ReconciliationView = {
      status: "error",
      accounts: {
        "2": null,
        "1": row({ status: "error", error_class: "QUERY_UNAVAILABLE" }),
      },
    };
    const rows = reconcileRows(payload);
    expect(rows.map((item) => item.accountId)).toEqual([1, 2]);
    expect(rows[0].status?.error_class).toBe("QUERY_UNAVAILABLE");
    expect(rows[1].status).toBeNull();
  });

  it("单账号响应包装为一行；无账号信息返回空列表", () => {
    const single: ReconciliationView = { ...row(), account_id: 7 };
    expect(reconcileRows(single)).toEqual([{ accountId: 7, status: single }]);
    expect(reconcileRows(row())).toEqual([]);
    expect(reconcileRows(null)).toEqual([]);
  });

  it("名称表已加载且 id 缺失按已删除账号；未加载完成不得断言已删除；无 id 才是未知账号", () => {
    expect(reconcileAccountName(1, { 1: "主账号" }, true)).toBe("主账号");
    // 历史对账/对比仍在，但账号已删除：要能归属，不能笼统显示“未知”。
    expect(reconcileAccountName(2, { 1: "主账号" }, true)).toBe("已删除账号");
    expect(reconcileAccountName(null, {}, true)).toBe("未知账号");
    // 列表未加载/加载失败（默认 false）：已有账号名缺失不能被当成删除。
    expect(reconcileAccountName(2, {}, false)).toBe("账号名待确认");
    expect(reconcileAccountName(2, { 1: "主账号" })).toBe("账号名待确认");
    // 名称命中时与 loaded 无关。
    expect(reconcileAccountName(1, { 1: "主账号" }, false)).toBe("主账号");
  });
});
