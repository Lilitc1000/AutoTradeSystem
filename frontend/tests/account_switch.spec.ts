/** W-MA-E 切换预检/激活结果展示：容量阻断、旧账号保护说明、新旧响应兼容。 */

import { describe, expect, it } from "vitest";
import {
  activateNotice,
  retainedAfterSwitch,
  switchBlockedInfo,
  switchRetainedText,
} from "../src/lib/accountSwitch";

type Preflight = Parameters<typeof switchBlockedInfo>[0];

function preflight(overrides: Partial<Preflight> = {}): Preflight {
  return {
    current_account_id: 1,
    blocked_reason: null,
    capacity_ok: true,
    current_positions_count: 0,
    current_orders_count: 0,
    ...overrides,
  };
}

describe("switchBlockedInfo", () => {
  it("MD_CAPACITY 阻断并给出可执行下一步", () => {
    const info = switchBlockedInfo(
      preflight({
        capacity_ok: false,
        blocked_reason: "MD_CAPACITY",
        projected_md_sessions: 5,
      }),
    );
    expect(info?.code).toBe("MD_CAPACITY");
    expect(info?.title).toContain("容量不足");
    expect(info?.hint).toContain("预计需要 5 个账号行情会话");
    expect(info?.hint).toContain("请先处理其他“保护中”账号");
  });

  it("仅 capacity_ok=false（旧/缺 blocked_reason）也按容量阻断", () => {
    expect(switchBlockedInfo(preflight({ capacity_ok: false }))?.code).toBe("MD_CAPACITY");
  });

  it("OWNER_DISABLED 阻断并指引恢复用户状态", () => {
    const info = switchBlockedInfo(preflight({ blocked_reason: "OWNER_DISABLED" }));
    expect(info?.title).toContain("所有者已被禁用");
    expect(info?.hint).toContain("恢复该用户状态");
  });

  it("旧响应缺 capacity 字段时不阻断", () => {
    const legacy = {
      current_account_id: 1,
      current_positions_count: 2,
      current_orders_count: 1,
    } as unknown as Preflight;
    expect(switchBlockedInfo(legacy)).toBeNull();
  });

  it("未知阻断原因给通用中文兜底，不暴露服务端错误码", () => {
    const info = switchBlockedInfo(preflight({ blocked_reason: "SOMETHING_NEW" }));
    expect(info?.code).toBe("UNKNOWN");
    expect(info?.title).not.toContain("SOMETHING_NEW");
    expect(info?.hint).toContain("联系管理员");
  });
});

describe("switchRetainedText", () => {
  it("retained_after_switch=true 展示原因并说明继续在线保护", () => {
    const text = switchRetainedText(
      preflight({
        retained_after_switch: true,
        retained_reasons: ["POSITION", "PROTECTIVE", "OPEN_ORDERS"],
      }),
    );
    expect(text).toContain("仍保持在线保护（持仓、保护单、未完成委托）");
    expect(text).toContain("继续减仓、撤单与对账");
    expect(text).toContain("不会迁移到新账号");
  });

  it("retained_after_switch=false 说明延迟窗口后自动断开", () => {
    expect(
      switchRetainedText(preflight({ retained_after_switch: false })),
    ).toContain("自动断开");
  });

  it("旧响应缺该字段时返回 null（前端不猜测）", () => {
    expect(switchRetainedText(preflight())).toBeNull();
  });

  it("当前没有激活账号时不渲染旧账号说明", () => {
    expect(
      switchRetainedText(preflight({ current_account_id: null, retained_after_switch: false })),
    ).toBeNull();
  });
});

describe("retainedAfterSwitch（旧响应兜底）", () => {
  it("新字段优先", () => {
    expect(
      retainedAfterSwitch(
        preflight({ retained_after_switch: false, current_positions_count: 3 }),
      ),
    ).toBe(false);
  });

  it("旧响应按持仓/挂单/保护单/待执行信号推断", () => {
    expect(retainedAfterSwitch(preflight({ current_positions_count: 1 }))).toBe(true);
    expect(retainedAfterSwitch(preflight({ current_orders_count: 1 }))).toBe(true);
    expect(retainedAfterSwitch(preflight({ current_protective_count: 1 }))).toBe(true);
    expect(retainedAfterSwitch(preflight({ current_pending_count: 1 }))).toBe(true);
    expect(retainedAfterSwitch(preflight())).toBe(false);
  });
});

describe("activateNotice", () => {
  it("新响应：实例转 DRAINING + 旧账号仍保护", () => {
    expect(
      activateNotice({
        draining_instance_ids: ["si-1"],
        retained_previous_ids: [7],
      }),
    ).toBe(
      "已切换激活交易账号；1 个策略实例已转入保护执行（DRAINING），请在新账号手动启动；旧账号仍有敞口，将继续在线保护",
    );
  });

  it("旧响应：stopped_instance_ids 仍提示“已停止”", () => {
    const text = activateNotice({ stopped_instance_ids: ["si-old"] });
    expect(text).toContain("已停止 1 个实例");
    expect(text).not.toContain("DRAINING");
  });

  it("新响应空数组不回退旧字段（避免误报已停止）", () => {
    const text = activateNotice({
      draining_instance_ids: [],
      stopped_instance_ids: ["si-old"],
    });
    expect(text).not.toContain("已停止");
    expect(text).toContain("交易网关将自动重连");
  });

  it("无实例变化/无 retained 时给通用成功提示", () => {
    expect(activateNotice({ draining_instance_ids: [], retained_previous_ids: [] })).toBe(
      "已切换激活交易账号（交易网关将自动重连）",
    );
  });
});
