/** 对账状态卡：状态/故障分类/最近成功/重试/外部补账展示，三态与只读约束。
 *
 *  只读硬约束：卡片只能有“刷新/重试”，不得出现放行、忽略差异、强制对账等入口。
 */

import { mount } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ReconciliationView } from "../src/api/reconciliation";
import ReconciliationCard from "../src/components/ReconciliationCard.vue";

class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}

function status(overrides: Partial<ReconciliationView> = {}): ReconciliationView {
  return {
    ok: true,
    status: "ready",
    account_id: 7,
    ...overrides,
  };
}

function mountCard(props: {
  status: ReconciliationView | null;
  loading?: boolean;
  error?: string | null;
  accountNames?: Record<number, string>;
  accountNamesLoaded?: boolean;
  scopeLabel?: string;
}) {
  return mount(ReconciliationCard, { props });
}

beforeEach(() => {
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("对账状态卡：正常与外部补账", () => {
  it("ready 显示正常、最近成功/同步、重试 0、外部补账计数", () => {
    const wrapper = mountCard({
      status: status({
        error_class: "EXTERNAL_BACKFILL",
        last_sync_at: "2026-11-14T10:20:30",
        last_success_at: "2026-11-14T10:20:30",
        retry_count: 0,
        next_retry_at: null,
        external_orders: 1,
        external_trades: 2,
      }),
      accountNames: { 7: "主账号" },
      scopeLabel: "本人账号",
    });

    expect(wrapper.get('[data-testid="reconciliation-state"]').text()).toBe("对账正常");
    expect(wrapper.get('[data-testid="reconciliation-failure"]').text()).toContain(
      "已补录外部委托/成交",
    );
    expect(wrapper.get('[data-testid="reconciliation-last-success"]').text()).toBe(
      "2026-11-14 10:20:30",
    );
    expect(wrapper.get('[data-testid="reconciliation-last-sync"]').text()).toBe(
      "2026-11-14 10:20:30",
    );
    expect(wrapper.get('[data-testid="reconciliation-retry-count"]').text()).toBe("0");
    expect(wrapper.get('[data-testid="reconciliation-next-retry"]').text()).toBe("--");
    expect(wrapper.get('[data-testid="reconciliation-external-orders"]').text()).toBe("1");
    expect(wrapper.get('[data-testid="reconciliation-external-trades"]').text()).toBe("2");
    expect(wrapper.get('[data-testid="reconciliation-hint"]').text()).toContain(
      "无需人工放行",
    );
    expect(wrapper.get('[data-testid="reconciliation-account"]').text()).toContain("主账号");
    expect(wrapper.get('[data-testid="reconciliation-scope"]').text()).toBe("本人账号");
  });

  it("旧响应缺新字段：时间/补账显示 --，重试按 0，不冒充正常数据", () => {
    const wrapper = mountCard({
      status: status({
        status: "error",
        ok: false,
        error_class: null,
        last_success_at: null,
        last_sync_at: null,
        retry_count: null,
        external_orders: null,
        external_trades: null,
        backfill_stats: null,
      }),
    });

    expect(wrapper.get('[data-testid="reconciliation-state"]').text()).toBe("对账异常");
    expect(wrapper.get('[data-testid="reconciliation-failure"]').text()).toContain(
      "未知故障",
    );
    expect(wrapper.get('[data-testid="reconciliation-last-success"]').text()).toBe("--");
    expect(wrapper.get('[data-testid="reconciliation-last-sync"]').text()).toBe("--");
    expect(wrapper.get('[data-testid="reconciliation-retry-count"]').text()).toBe("0");
    expect(wrapper.get('[data-testid="reconciliation-external-orders"]').text()).toBe("--");
    expect(wrapper.get('[data-testid="reconciliation-external-trades"]').text()).toBe("--");
  });
});

describe("对账状态卡：故障与恢复指引", () => {
  it("error + 柜台查询不可用：中文分类、下一步、差异计数，且不提供绕过入口", () => {
    const wrapper = mountCard({
      status: status({
        ok: false,
        status: "error",
        error_class: "QUERY_UNAVAILABLE",
        diffs: ["持仓不一致", "委托不一致"],
      }),
    });

    expect(wrapper.get('[data-testid="reconciliation-state"]').text()).toBe("对账异常");
    expect(wrapper.get('[data-testid="reconciliation-failure"]').text()).toContain(
      "柜台查询不可用",
    );
    expect(wrapper.get('[data-testid="reconciliation-hint"]').text()).toContain(
      "自动重试",
    );
    expect(wrapper.get('[data-testid="reconciliation-diffs"]').text()).toContain("2 处");

    const buttonTexts = wrapper.findAll("button").map((item) => item.text());
    expect(buttonTexts.some((text) => /放行|忽略|强制|跳过/.test(text))).toBe(false);
  });

  it("degraded + 结构缺失：提示需要迁移后再对账", () => {
    const wrapper = mountCard({
      status: status({
        ok: false,
        status: "degraded",
        error_class: "SCHEMA_MISMATCH",
      }),
    });

    expect(wrapper.get('[data-testid="reconciliation-state"]').text()).toBe("对账降级");
    expect(wrapper.get('[data-testid="reconciliation-failure"]').text()).toContain(
      "数据库结构不一致",
    );
    expect(wrapper.get('[data-testid="reconciliation-hint"]').text()).toContain(
      "数据库迁移",
    );
  });
});

describe("对账状态卡：三态与聚合明细", () => {
  it("首次加载显示 loading，不先闪空态", () => {
    const wrapper = mountCard({ status: null, loading: true });
    expect(wrapper.find('[data-testid="reconciliation-loading"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="reconciliation-empty"]').exists()).toBe(false);
  });

  it("无记录显示空态", () => {
    const wrapper = mountCard({ status: null, loading: false });
    expect(wrapper.get('[data-testid="reconciliation-empty"]').text()).toContain(
      "暂无对账记录",
    );
  });

  it("加载失败可重试；已有旧数据时保留并标注可能过期", async () => {
    const wrapper = mountCard({
      status: status({ status: "ready" }),
      error: "对账状态接口不可用",
    });

    expect(wrapper.get('[data-testid="reconciliation-error"]').text()).toContain(
      "可能是上次成功数据",
    );
    expect(wrapper.find('[data-testid="reconciliation-state"]').exists()).toBe(true);

    await wrapper.get('[data-testid="reconciliation-retry"]').trigger("click");
    expect(wrapper.emitted("refresh")).toHaveLength(1);
  });

  it("聚合 accounts：逐账号展示名称与状态，无记录账号明确标注", () => {
    const wrapper = mountCard({
      status: status({
        status: "error",
        ok: false,
        accounts: {
          "1": status({
            status: "error",
            ok: false,
            error_class: "LOCAL_DB",
            account_id: 1,
          }),
          "2": null,
        },
      }),
      accountNames: { 1: "主账号", 2: "备用账号" },
      scopeLabel: "只读查看 alice 的账号",
    });

    const rows = wrapper.findAll('[data-testid="reconciliation-account"]');
    expect(rows).toHaveLength(2);
    expect(rows[0].text()).toContain("主账号");
    expect(rows[0].text()).toContain("本地数据库异常");
    expect(rows[1].text()).toContain("备用账号");
    expect(rows[1].text()).toContain("暂无对账记录");
    expect(wrapper.get('[data-testid="reconciliation-scope"]').text()).toBe(
      "只读查看 alice 的账号",
    );
  });

  it("历史账号已删除：名称表已加载且 accountId 有值但名称缺失才显示已删除账号", () => {
    const wrapper = mountCard({
      status: status({
        accounts: {
          "9": status({ account_id: 9, status: "ready", ok: true }),
        },
      }),
      accountNames: {},
      accountNamesLoaded: true,
    });

    const rows = wrapper.findAll('[data-testid="reconciliation-account"]');
    expect(rows).toHaveLength(1);
    expect(rows[0].text()).toContain("已删除账号");
    expect(rows[0].text()).not.toContain("未知账号");
    // 不暴露内部账号 id。
    expect(rows[0].text()).not.toContain("9");
  });

  it("账号列表未加载完成/加载失败：已有账号不得显示为已删除账号", () => {
    const wrapper = mountCard({
      status: status({
        accounts: {
          "9": status({ account_id: 9, status: "ready", ok: true }),
        },
      }),
      accountNames: {},
      accountNamesLoaded: false,
    });

    const row = wrapper.get('[data-testid="reconciliation-account"]');
    expect(row.text()).not.toContain("已删除账号");
    expect(row.text()).toContain("账号名待确认");
  });
});
